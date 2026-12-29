"""Controller-side persistence for T2.4 blocker events (T2.5).

The injected agent sends C6-shaped events over its loopback JSONL socket. The
controller's :class:`BlockerPump` drains that socket on a daemon thread while the
sampler runs and appends each event exactly once to ``runs/<id>/blockers.jsonl``.
The file is also the server-facing handoff (ADR-007): lines are compact UTF-8 JSON
terminated by a single ``\\n`` so binary tailing never has to guess at CRLF.

Layer: ``pulse.agent`` (C0). Standard library only.
"""
from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from typing import Any, Protocol, Self

C6_FIELDS = (
    "id",
    "coro",
    "co_qualname",
    "await_chain",
    "await_chain_qualnames",
    "await_chain_files",
    "blocked_ms",
    "threshold_ms",
    "file",
    "line",
    "ts",
    "thread_id",
    "task",
)
DEFAULT_PUMP_POLL_S = 0.05


def normalize_blocker_event(event: object) -> dict[str, Any] | None:
    """Return a C6 event ready to persist, or ``None`` for a non-blocker/invalid one.

    ``"type": "blocker"`` is the additive in-flight marker on the agent socket; it is
    stripped from the on-disk C6 line. Unknown additive fields are kept so a newer
    agent can add fields without breaking this older controller.
    """
    if not isinstance(event, dict):
        return None
    kind = event.get("type")
    if kind is not None and kind != "blocker":
        return None
    for field in C6_FIELDS:
        if field not in event:
            return None
    event_id = event.get("id")
    if not isinstance(event_id, str) or not event_id:
        return None
    blocked_ms = event.get("blocked_ms")
    if (
        isinstance(blocked_ms, bool)
        or not isinstance(blocked_ms, (int, float))
        or not math.isfinite(blocked_ms)
        or blocked_ms < 0
    ):
        return None
    line = event.get("line")
    if isinstance(line, bool) or not isinstance(line, int) or line <= 0:
        return None
    payload = {key: value for key, value in event.items() if key != "type"}
    return payload


class BlockerLog:
    """Append-only ``blockers.jsonl`` writer with in-memory id deduplication."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.written = 0
        self.duplicates = 0
        self.skipped = 0
        self._lock = threading.Lock()
        self._handle: Any = None
        self._seen_ids: set[str] = set()
        self._load_existing_ids()

    def _load_existing_ids(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = self.path.read_bytes()
        except OSError:
            return
        for line in raw.split(b"\n"):
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                event_id = payload.get("id")
                if isinstance(event_id, str) and event_id:
                    self._seen_ids.add(event_id)

    def _open(self) -> Any:
        if self._handle is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # newline="\n" prevents Windows text-mode CRLF translation, keeping byte
            # offsets stable for the server's binary tailer.
            self._handle = self.path.open("a", encoding="utf-8", newline="\n")
        return self._handle

    def append(self, event: object) -> bool:
        """Write one valid, not-yet-seen event; return True when a line was written."""
        payload = normalize_blocker_event(event)
        if payload is None:
            with self._lock:
                self.skipped += 1
            return False
        event_id = payload["id"]
        with self._lock:
            if event_id in self._seen_ids:
                self.duplicates += 1
                return False
            handle = self._open()
            line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            handle.write(line + "\n")
            handle.flush()
            self._seen_ids.add(event_id)
            self.written += 1
            return True

    def close(self) -> None:
        with self._lock:
            handle = self._handle
            self._handle = None
            if handle is not None:
                try:
                    handle.flush()
                finally:
                    handle.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class EventSource(Protocol):
    """The part of :class:`pulse.agent.inject.InjectedAgent` the pump needs."""

    @property
    def closed(self) -> bool: ...

    def next_event(self, timeout_s: float | None = 1.0) -> dict | None: ...


class BlockerPump:
    """Drain blocker events from the injected agent into a :class:`BlockerLog`."""

    def __init__(
        self,
        agent: EventSource,
        log: BlockerLog,
        *,
        poll_s: float = DEFAULT_PUMP_POLL_S,
    ) -> None:
        if poll_s <= 0:
            raise ValueError("poll_s must be > 0")
        self.agent = agent
        self.log = log
        self.poll_s = float(poll_s)
        self.error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        thread = threading.Thread(
            target=self._run,
            name="pulse-blocker-pump",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def stop(self) -> None:
        """Stop the reader thread, then drain anything already readable."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._thread = None
        self.drain()

    def drain(self) -> int:
        """Persist every currently available message; return how many were written."""
        written = 0
        while True:
            try:
                event = self.agent.next_event(timeout_s=0.0)
            except Exception as exc:  # noqa: BLE001 - surface as pump state, never crash CLI
                self.error = f"{type(exc).__name__}: {exc}"
                break
            if event is None:
                break
            if self.process(event):
                written += 1
        return written

    # ---- processing --------------------------------------------------------
    def process(self, event: object) -> bool:
        if not isinstance(event, dict) or event.get("type") != "blocker":
            return False
        return self.log.append(event)

    def _run(self) -> None:
        # The thread never closes the log; stop() drains and the CLI owns closing.
        while not self._stop.is_set():
            try:
                event = self.agent.next_event(timeout_s=self.poll_s)
            except Exception as exc:  # noqa: BLE001 - report and stop this thread
                self.error = f"{type(exc).__name__}: {exc}"
                return
            if event is not None:
                self.process(event)
            elif getattr(self.agent, "closed", False):
                return
