"""Target-side monitoring agent installed with ``sys.remote_exec`` (T2.3/T2.4).

The controller writes a tiny bootstrap script, injects it into a live target with
``sys.remote_exec``, and waits for the agent to connect back over a loopback TCP socket.
This module is loaded inside the target, so it uses only the standard library and never
imports ``pulse.engine`` or ``pulse.server`` (contract C0).

The injected payload must return immediately: it starts a daemon control thread that owns
the socket and a reserved ``sys.monitoring`` tool id. T2.4 adds the blocker detector:
coroutine/async-generator code is timed across ``PY_START``/``PY_RESUME``/``PY_THROW`` to
``PY_YIELD``/``PY_RETURN``/``PY_UNWIND``; non-async code returns ``DISABLE`` on the
start/resume/yield/return callbacks (never on unwind/throw). A small watchdog thread
samples ``sys._current_frames()`` while a coroutine is running past the threshold so the
event points at the blocking line, not the return line. Events are queued and sent by
the control thread, never from inside a monitoring callback.

Cleanup is local to the target: on a ``detach`` command or when the controller socket
closes, the thread disables events, clears its callbacks, stops the watchdog, clears and
frees the tool id, then closes the socket.
"""
from __future__ import annotations

import contextlib
import inspect
import json
import math
import os
import secrets
import socket
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime

AGENT_NAME = "tachyonpulse-monitor"
PROTOCOL_VERSION = 1
THREAD_NAME = "pulse-agent"
WATCHDOG_THREAD_NAME = "pulse-watchdog"
DEFAULT_BLOCK_THRESHOLD_MS = 20.0

_EVENT_HANDLERS = (
    ("PY_START", "on_start"),
    ("PY_RESUME", "on_resume"),
    ("PY_YIELD", "on_yield"),
    ("PY_RETURN", "on_return"),
    ("PY_UNWIND", "on_unwind"),
    ("PY_THROW", "on_throw"),
)
HOOK_EVENTS = tuple(name for name, _handler in _EVENT_HANDLERS)
_ASYNC_FLAGS = (
    getattr(inspect, "CO_COROUTINE", 0)
    | getattr(inspect, "CO_ASYNC_GENERATOR", 0)
    | getattr(inspect, "CO_ITERABLE_COROUTINE", 0)
)
# Prefer ids not conventionally claimed by debuggers/coverage/profilers/optimizers.
_TOOL_ORDER = (4, 3, 5, 2, 1, 0)
_SOCKET_POLL_S = 0.05
_CONNECT_TIMEOUT_S = 5.0
_MAX_QUEUED_EVENTS = 256
_WATCHDOG_INTERVAL_S = 0.002
_THIS_FILE = os.path.normcase(os.path.abspath(__file__)) if "__file__" in globals() else ""


def _is_async_code(code: object) -> bool:
    flags = getattr(code, "co_flags", 0)
    return bool(flags & _ASYNC_FLAGS)


def _current_task_name() -> str | None:
    asyncio_module = sys.modules.get("asyncio")
    if asyncio_module is None:
        return None
    try:
        getter = getattr(asyncio_module, "current_task", None)
        if getter is None:
            return None
        task = getter()
        if task is None:
            return None
        name = getattr(task, "get_name", None)
        return str(name()) if name is not None else str(task)
    except Exception:  # noqa: BLE001 - task lookup is best-effort inside callbacks
        return None


def pick_tool_id() -> int | None:
    """Return a free ``sys.monitoring`` tool id, or ``None`` when none is free."""
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is None:
        return None
    for tool_id in _TOOL_ORDER:
        try:
            if monitoring.get_tool(tool_id) is None:
                return tool_id
        except ValueError:
            continue
    return None


@dataclass
class _Segment:
    code: object
    coro: str
    qualname: str
    basename: str
    started_ns: int
    chain: tuple[str, ...]
    chain_qualnames: tuple[str, ...]
    chain_files: tuple[str, ...]
    task: str | None
    file: str | None = None
    line: int | None = None
    suppressed: bool = False


class BlockerDetector:
    """Time uninterrupted coroutine runs with ``sys.monitoring`` + a frame watchdog."""

    def __init__(
        self,
        threshold_ms: float = DEFAULT_BLOCK_THRESHOLD_MS,
        *,
        watchdog_interval_s: float = _WATCHDOG_INTERVAL_S,
        max_events: int = _MAX_QUEUED_EVENTS,
    ) -> None:
        if isinstance(threshold_ms, bool) or not isinstance(threshold_ms, (int, float)):
            raise TypeError(f"threshold_ms must be a positive number, got {threshold_ms!r}")
        if not math.isfinite(threshold_ms) or threshold_ms <= 0:
            raise ValueError(f"threshold_ms must be > 0, got {threshold_ms!r}")
        self.threshold_ms = float(threshold_ms)
        self._threshold_ns = self.threshold_ms * 1_000_000.0
        # Start watching frames slightly before the threshold so just-over-threshold
        # blocks still get a blocking-line sample.
        self._sample_after_ns = self._threshold_ns * 0.5
        self._watchdog_interval_s = float(watchdog_interval_s)
        self._lock = threading.Lock()
        self._stacks: dict[int, list[_Segment]] = {}
        self._events: deque[dict] = deque(maxlen=max_events)
        self._stop = threading.Event()
        self._watchdog: threading.Thread | None = None
        monitoring = getattr(sys, "monitoring", None)
        self._disable = getattr(monitoring, "DISABLE", None)

    # ---- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._watchdog is not None and self._watchdog.is_alive():
                return
            self._stop.clear()
            thread = threading.Thread(target=self._watch, name=WATCHDOG_THREAD_NAME, daemon=True)
            self._watchdog = thread
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._watchdog
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lock:
            self._watchdog = None
            self._stacks.clear()
            self._events.clear()

    def pop_event(self) -> dict | None:
        with self._lock:
            return self._events.popleft() if self._events else None

    def drain_events(self) -> list[dict]:
        with self._lock:
            events = list(self._events)
            self._events.clear()
            return events

    # ---- monitoring callbacks ---------------------------------------------
    def on_start(self, code: object, _offset: int, *_args: object) -> object:
        if not _is_async_code(code):
            return self._disable
        with contextlib.suppress(Exception):
            self._open(code)
        return None

    def on_resume(self, code: object, _offset: int, *_args: object) -> object:
        if not _is_async_code(code):
            return self._disable
        with contextlib.suppress(Exception):
            self._open(code)
        return None

    def on_throw(self, code: object, _offset: int, *_args: object) -> None:
        if not _is_async_code(code):
            return
        with contextlib.suppress(Exception):
            self._open(code)

    def on_yield(self, code: object, _offset: int, *_args: object) -> object:
        if not _is_async_code(code):
            return self._disable
        with contextlib.suppress(Exception):
            self._close(code)
        return None

    def on_return(self, code: object, _offset: int, *_args: object) -> object:
        if not _is_async_code(code):
            return self._disable
        with contextlib.suppress(Exception):
            self._close(code)
        return None

    def on_unwind(self, code: object, _offset: int, *_args: object) -> None:
        if not _is_async_code(code):
            return
        with contextlib.suppress(Exception):
            self._close(code)

    def _open(self, code: object) -> None:
        now_ns = time.perf_counter_ns()
        tid = threading.get_ident()
        task = _current_task_name()
        coro = str(getattr(code, "co_name", "?"))
        qualname = str(getattr(code, "co_qualname", coro))
        basename = os.path.basename(str(getattr(code, "co_filename", "<unknown>")))
        with self._lock:
            stack = self._stacks.setdefault(tid, [])
            chain = tuple(seg.coro for seg in stack) + (coro,)
            chain_qualnames = tuple(seg.qualname for seg in stack) + (qualname,)
            chain_files = tuple(seg.basename for seg in stack) + (basename,)
            stack.append(
                _Segment(
                    code=code,
                    coro=coro,
                    qualname=qualname,
                    basename=basename,
                    started_ns=now_ns,
                    chain=chain,
                    chain_qualnames=chain_qualnames,
                    chain_files=chain_files,
                    task=task,
                )
            )

    def _close(self, code: object) -> None:
        now_ns = time.perf_counter_ns()
        tid = threading.get_ident()
        with self._lock:
            stack = self._stacks.get(tid)
            if not stack:
                return
            index = len(stack) - 1
            while index >= 0 and stack[index].code is not code:
                index -= 1
            if index < 0:
                return
            was_top = index == len(stack) - 1
            segment = stack.pop(index)
            if not stack:
                self._stacks.pop(tid, None)
            elapsed_ms = (now_ns - segment.started_ns) / 1_000_000.0
            if elapsed_ms < self.threshold_ms or segment.suppressed or not was_top:
                return
            # Only the innermost coroutine of a nested block alerts. Ancestors still
            # on the stack share the same blocked interval, so suppress them too.
            for ancestor in stack:
                ancestor.suppressed = True
            file = segment.file
            line = segment.line
            if file is None or line is None:
                filename = getattr(segment.code, "co_filename", "<unknown>")
                file = os.path.basename(str(filename))
                line = int(getattr(segment.code, "co_firstlineno", 1))
            threshold = (
                int(self.threshold_ms)
                if self.threshold_ms.is_integer()
                else self.threshold_ms
            )
            ts = (
                datetime.now(UTC)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )
            self._events.append(
                {
                    "type": "blocker",
                    "id": f"blk_{secrets.token_hex(8)}",
                    "coro": segment.coro,
                    "co_qualname": segment.qualname,
                    "await_chain": list(segment.chain) or [segment.coro],
                    "await_chain_qualnames": (
                        list(segment.chain_qualnames) or [segment.qualname]
                    ),
                    "await_chain_files": (
                        list(segment.chain_files) or [segment.basename]
                    ),
                    "blocked_ms": round(elapsed_ms, 3),
                    "threshold_ms": threshold,
                    "file": file,
                    "line": line,
                    "ts": ts,
                    "thread_id": tid,
                    "task": segment.task,
                }
            )

    # ---- watchdog ----------------------------------------------------------
    @staticmethod
    def _frame_location(frame: object) -> tuple[str, int] | None:
        while frame is not None:
            code = getattr(frame, "f_code", None)
            if code is None:
                return None
            filename = str(getattr(code, "co_filename", "<unknown>"))
            normalized = os.path.normcase(os.path.abspath(filename))
            if not _THIS_FILE or normalized != _THIS_FILE:
                return os.path.basename(filename), int(getattr(frame, "f_lineno", 1))
            frame = getattr(frame, "f_back", None)
        return None

    def _watch_once(self) -> None:
        now_ns = time.perf_counter_ns()
        candidates: list[tuple[int, _Segment]] = []
        with self._lock:
            for tid, stack in self._stacks.items():
                if not stack:
                    continue
                segment = stack[-1]
                if (
                    segment.file is None
                    and now_ns - segment.started_ns >= self._sample_after_ns
                ):
                    candidates.append((tid, segment))
        if not candidates:
            return
        frames = sys._current_frames()
        for tid, segment in candidates:
            location = self._frame_location(frames.get(tid))
            if location is None:
                continue
            file, line = location
            with self._lock:
                stack = self._stacks.get(tid)
                if stack and stack[-1] is segment and segment.file is None:
                    segment.file = file
                    segment.line = line

    def _watch(self) -> None:
        while not self._stop.wait(self._watchdog_interval_s):
            with contextlib.suppress(Exception):
                self._watch_once()


class MonitorAgent:
    """Process-local agent that owns one monitoring tool id and one socket."""

    def __init__(
        self,
        port: int,
        token: str,
        *,
        host: str = "127.0.0.1",
        injected_thread: str | None = None,
        block_threshold_ms: float = DEFAULT_BLOCK_THRESHOLD_MS,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.token = token
        self.injected_thread = injected_thread or threading.current_thread().name
        self.block_threshold_ms = float(block_threshold_ms)
        self.tool_id: int | None = None
        self._registered_events: list[int] = []
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._detector = BlockerDetector(block_threshold_ms)

    def start(self) -> None:
        """Start the daemon control thread and return immediately."""
        threading.Thread(target=self._run, name=THREAD_NAME, daemon=True).start()

    @property
    def detector(self) -> BlockerDetector:
        return self._detector

    # ---- monitoring lifecycle ---------------------------------------------
    def _install_monitoring(self) -> int | None:
        monitoring = getattr(sys, "monitoring", None)
        if monitoring is None:
            return None
        for tool_id in _TOOL_ORDER:
            try:
                if monitoring.get_tool(tool_id) is not None:
                    continue
                monitoring.use_tool_id(tool_id, AGENT_NAME)
            except ValueError:
                continue
            self.tool_id = tool_id
            registered: list[int] = []
            mask = 0
            for name, handler_name in _EVENT_HANDLERS:
                event = getattr(monitoring.events, name, None)
                if event is None:
                    continue
                callback = getattr(self._detector, handler_name)
                try:
                    monitoring.register_callback(tool_id, event, callback)
                except ValueError:
                    continue
                registered.append(event)
                mask |= event
            self._registered_events = registered
            restart = getattr(monitoring, "restart_events", None)
            if restart is not None:
                with contextlib.suppress(Exception):
                    restart()
            self._detector.start()
            monitoring.set_events(tool_id, mask)
            return tool_id
        return None

    def _remove_monitoring(self) -> str | None:
        """Disable, clear and free the monitoring tool; return an error string if any."""
        tool_id = self.tool_id
        if tool_id is None:
            self._detector.stop()
            return None
        events = self._registered_events
        self.tool_id = None
        self._registered_events = []
        monitoring = getattr(sys, "monitoring", None)
        errors: list[str] = []
        if monitoring is not None:
            try:
                monitoring.set_events(tool_id, 0)
            except Exception as exc:  # noqa: BLE001 - cleanup must never raise in the target
                errors.append(f"set_events: {exc}")
            for event in events:
                try:
                    monitoring.register_callback(tool_id, event, None)
                except Exception as exc:  # noqa: BLE001 - cleanup must never raise
                    errors.append(f"register_callback: {exc}")
        self._detector.stop()
        if monitoring is not None:
            clear = getattr(monitoring, "clear_tool_id", None)
            if clear is not None:
                try:
                    clear(tool_id)
                except Exception as exc:  # noqa: BLE001 - cleanup must never raise
                    errors.append(f"clear_tool_id: {exc}")
            try:
                monitoring.free_tool_id(tool_id)
            except Exception as exc:  # noqa: BLE001 - cleanup must never raise
                errors.append(f"free_tool_id: {exc}")
        return "; ".join(errors) if errors else None

    # ---- transport ---------------------------------------------------------
    def _send(self, payload: dict) -> None:
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._send_lock:
            sock = self._sock
            if sock is None:
                raise OSError("agent socket is closed")
            sock.sendall(data)

    def send_event(self, payload: dict) -> bool:
        """Send one JSON object to the controller; used by tests and future hooks."""
        try:
            self._send(payload)
        except OSError:
            return False
        return True

    def _flush_blocker_events(self) -> None:
        while True:
            event = self._detector.pop_event()
            if event is None:
                return
            try:
                self._send(event)
            except OSError:
                return

    def _hello_message(self, tool_id: int) -> dict:
        return {
            "type": "hello",
            "agent": AGENT_NAME,
            "version": PROTOCOL_VERSION,
            "pid": os.getpid(),
            "thread": self.injected_thread,
            "python": (
                f"{sys.version_info.major}.{sys.version_info.minor}."
                f"{sys.version_info.micro}"
            ),
            "tool_id": tool_id,
            "token": self.token,
        }

    def _handle_command(self, message: dict) -> bool:
        """Handle one command; return True when the control loop should stop."""
        self._flush_blocker_events()
        kind = message.get("type")
        if kind == "detach":
            tool_id = self.tool_id
            cleanup_error = self._remove_monitoring()
            try:
                self._send(
                    {
                        "type": "bye",
                        "ok": cleanup_error is None,
                        "pid": os.getpid(),
                        "thread": self.injected_thread,
                        "tool_id": tool_id,
                        "error": cleanup_error,
                    }
                )
            except OSError:
                pass
            return True
        try:
            self._send({"type": "error", "error": f"unknown command: {kind!r}"})
        except OSError:
            return True
        return False

    def _run(self) -> None:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=_CONNECT_TIMEOUT_S)
            sock.settimeout(_SOCKET_POLL_S)
            self._sock = sock
            tool_id = self._install_monitoring()
            if tool_id is None:
                self._send(
                    {
                        "type": "error",
                        "pid": os.getpid(),
                        "error": "sys.monitoring is unavailable or has no free tool id",
                    }
                )
                return
            self._send(self._hello_message(tool_id))
            buffer = b""
            while True:
                self._flush_blocker_events()
                try:
                    chunk = sock.recv(4096)
                except TimeoutError:
                    continue
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    raw, buffer = buffer.split(b"\n", 1)
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        message = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send({"type": "error", "error": "invalid JSON command"})
                        continue
                    if not isinstance(message, dict):
                        self._send({"type": "error", "error": "command must be a JSON object"})
                        continue
                    if self._handle_command(message):
                        return
        except BaseException as exc:  # noqa: BLE001 - report any failure before closing
            error = f"{type(exc).__name__}: {exc}"
            if self._sock is not None:
                with contextlib.suppress(OSError):
                    self._send(
                        {
                            "type": "error",
                            "pid": os.getpid(),
                            "error": error,
                        }
                    )
        finally:
            self._remove_monitoring()
            sock = self._sock
            self._sock = None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def start_agent(
    port: int,
    token: str,
    *,
    host: str = "127.0.0.1",
    block_threshold_ms: float = DEFAULT_BLOCK_THRESHOLD_MS,
) -> MonitorAgent:
    """Entry point called by the injected bootstrap script on the target main thread."""
    agent = MonitorAgent(
        port,
        token,
        host=host,
        injected_thread=threading.current_thread().name,
        block_threshold_ms=block_threshold_ms,
    )
    agent.start()
    return agent
