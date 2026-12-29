"""T2.5 guards: controller-side C6 persistence and pump lifecycle."""
from __future__ import annotations

import json
import threading
import time

import pytest

from pulse.agent.blockers import (
    BlockerLog,
    BlockerPump,
    normalize_blocker_event,
)


def event(event_id: str = "blk_1", **overrides) -> dict:
    payload = {
        "type": "blocker",
        "id": event_id,
        "coro": "block",
        "co_qualname": "Worker.block",
        "await_chain": ["handle", "block"],
        "await_chain_qualnames": ["Worker.handle", "Worker.block"],
        "await_chain_files": ["app.py", "app.py"],
        "blocked_ms": 51.2,
        "threshold_ms": 20.0,
        "file": "app.py",
        "line": 18,
        "ts": "2026-12-28T10:00:00Z",
        "thread_id": 4242,
        "task": "Task-8",
        "unknown_additive": {"kept": True},
    }
    payload.update(overrides)
    return payload


def test_normalize_strips_transport_type_and_keeps_additive_fields() -> None:
    payload = normalize_blocker_event(event())
    assert payload is not None
    assert "type" not in payload
    assert payload["id"] == "blk_1"
    assert payload["unknown_additive"] == {"kept": True}
    # The original event is not mutated.
    assert event()["type"] == "blocker"


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "not a dict",
        event(type="hello"),
        {k: v for k, v in event().items() if k != "id"},
        event(id=""),
        event(id=123),
        event(blocked_ms=-1),
        event(blocked_ms=float("nan")),
        event(blocked_ms=True),
        event(line=0),
        event(line="18"),
    ],
)
def test_normalize_rejects_non_blockers_and_malformed_events(bad) -> None:
    assert normalize_blocker_event(bad) is None


def test_log_writes_lf_only_compact_json_and_dedupes(tmp_path) -> None:
    path = tmp_path / "blockers.jsonl"
    with BlockerLog(path) as log:
        assert log.append(event("blk_a")) is True
        assert log.append(event("blk_a")) is False
        assert log.append(event("blk_b", blocked_ms=250.0)) is True
        assert log.append(event("blk_b", blocked_ms=250.0, line=18)) is False
        assert log.append(event("blk_c", blocked_ms=-1)) is False
        assert log.append({"type": "hello"}) is False

    raw = path.read_bytes()
    assert b"\r" not in raw
    assert raw.count(b"\n") == 2
    assert raw.endswith(b"\n")
    lines = raw.decode("utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    second = json.loads(lines[1])
    assert first["id"] == "blk_a"
    assert second["id"] == "blk_b"
    assert second["blocked_ms"] == 250.0
    assert "type" not in first
    assert '": ' not in lines[0]
    assert log.written == 2
    assert log.duplicates == 2
    assert log.skipped == 2


def test_log_reloads_existing_ids_so_restarts_do_not_duplicate(tmp_path) -> None:
    path = tmp_path / "blockers.jsonl"
    path.write_bytes(
        json.dumps(event("blk_old")).encode("utf-8") + b"\n"
        + b"not-json\n"
        + b"\n"
        + json.dumps(event("blk_other")).encode("utf-8")
        + b"\r\n"
    )

    log = BlockerLog(path)
    assert log.append(event("blk_old")) is False
    assert log.append(event("blk_other")) is False
    assert log.append(event("blk_new")) is True
    log.close()

    raw = path.read_bytes()
    # Only the appended line is new; it must end in LF, never CRLF.
    assert raw.endswith(b"\n")
    assert not raw.endswith(b"\r\n")
    assert b'{"id":"blk_new","coro":"block"' in raw
    ids = []
    for line in raw.split(b"\n"):
        try:
            ids.append(json.loads(line)["id"])
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    assert ids == ["blk_old", "blk_other", "blk_new"]


def test_log_open_failure_does_not_invent_a_line(tmp_path) -> None:
    # A directory at the log path cannot be opened for append; the exception propagates
    # so the pump records the failure instead of silently dropping real events.
    path = tmp_path / "blockers.jsonl"
    path.mkdir()
    log = BlockerLog(path)
    with pytest.raises(OSError):
        log.append(event("blk_a"))
    assert log.written == 0


class FakeSource:
    def __init__(self, events: list[dict]) -> None:
        self._events = list(events)
        self._lock = threading.Lock()
        self.closed = False
        self.waits: list[float] = []

    def push(self, payload: dict) -> None:
        with self._lock:
            self._events.append(payload)

    def next_event(self, timeout_s: float | None = 1.0) -> dict | None:
        if timeout_s is not None:
            self.waits.append(timeout_s)
        with self._lock:
            if self._events:
                return self._events.pop(0)
        if timeout_s:
            time.sleep(min(timeout_s, 0.01))
        return None


def test_pump_writes_events_and_stop_drains_leftovers(tmp_path) -> None:
    path = tmp_path / "blockers.jsonl"
    log = BlockerLog(path)
    source = FakeSource(
        [
            {"type": "hello", "pid": 1},
            event("blk_1"),
            event("blk_2"),
        ]
    )
    pump = BlockerPump(source, log, poll_s=0.01)
    pump.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and log.written < 2:
        time.sleep(0.01)
    assert log.written == 2

    # Events that arrive after the pump thread is stopped must still be drained by stop().
    source.push(event("blk_3"))
    pump.stop()
    log.close()

    ids = [
        json.loads(line)["id"]
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert ids == ["blk_1", "blk_2", "blk_3"]
    assert pump.error is None


def test_pump_records_agent_errors_without_crashing(tmp_path) -> None:
    class BrokenSource:
        closed = False

        def next_event(self, timeout_s: float | None = 1.0) -> dict | None:
            raise RuntimeError("socket broke")

    log = BlockerLog(tmp_path / "blockers.jsonl")
    pump = BlockerPump(BrokenSource(), log, poll_s=0.01)
    pump.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and pump.error is None:
        time.sleep(0.01)
    pump.stop()
    log.close()
    assert "RuntimeError: socket broke" in (pump.error or "")


def test_pump_validates_poll_interval(tmp_path) -> None:
    log = BlockerLog(tmp_path / "blockers.jsonl")
    with pytest.raises(ValueError):
        BlockerPump(FakeSource([]), log, poll_s=0)
    with pytest.raises(ValueError):
        BlockerPump(FakeSource([]), log, poll_s=-1)
