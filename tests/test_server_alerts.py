"""T2.5 guards: C6 -> C4 alert mapping, severity boundaries and binary tailing."""
from __future__ import annotations

import json

import pytest

from pulse.server.alerts import (
    ALERT_HISTORY_LIMIT,
    alert_from_event,
    severity_for_ms,
)
from pulse.server.app import SessionManager

SESSION_ID = "s_20261228T100000_4242"


def event(event_id: str = "blk_a", blocked_ms: float = 51.2, **overrides) -> dict:
    payload = {
        "id": event_id,
        "coro": "block",
        "co_qualname": "block",
        "await_chain": ["handle", "block"],
        "await_chain_qualnames": ["handle", "block"],
        "await_chain_files": ["app.py", "app.py"],
        "blocked_ms": blocked_ms,
        "threshold_ms": 20.0,
        "file": "app.py",
        "line": 18,
        "ts": "2026-12-28T10:00:00Z",
        "thread_id": 4242,
        "task": "Task-8",
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize(
    ("blocked_ms", "expected"),
    [
        (0, "low"),
        (20, "low"),
        (49.9, "low"),
        (50, "medium"),
        (199.9, "medium"),
        (200, "high"),
        (5000, "high"),
    ],
)
def test_severity_boundaries_are_pinned(blocked_ms: float, expected: str) -> None:
    assert severity_for_ms(blocked_ms) == expected


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), True, "50", None])
def test_severity_rejects_invalid_durations(bad) -> None:
    with pytest.raises(ValueError):
        severity_for_ms(bad)


def test_alert_from_event_maps_every_c4_field() -> None:
    alert = alert_from_event(event("blk_x", blocked_ms=200.0), SESSION_ID)
    assert alert == {
        "type": "alert",
        "id": "blk_x",
        "session": SESSION_ID,
        "kind": "event_loop_block",
        "severity": "high",
        "evidence": {
            "file": "app.py",
            "line": 18,
            "blocked_ms": 200.0,
            "coro": "block",
            "co_qualname": "block",
            "threshold_ms": 20.0,
            "thread_id": 4242,
            "task": "Task-8",
            "await_chain": ["handle", "block"],
            "await_chain_qualnames": ["handle", "block"],
            "await_chain_files": ["app.py", "app.py"],
            "ts": "2026-12-28T10:00:00Z",
        },
    }


@pytest.mark.parametrize(
    "bad_event",
    [
        None,
        {},
        event(id=""),
        event(coro=""),
        event(co_qualname=123),
        event(file=None),
        event(line=0),
        event(line=True),
        event(thread_id=0),
        event(task=7),
        event(blocked_ms=-0.1),
        event(blocked_ms="50"),
        event(threshold_ms=0),
        event(threshold_ms=None),
        event(await_chain=[]),
        event(await_chain="handle"),
        event(await_chain=["handle"], await_chain_qualnames=["a"], await_chain_files=["a", "b"]),
        event(await_chain=["handle", "block"], await_chain_qualnames=["handle"]),
        event(await_chain_files=["app.py", 3]),
        event(ts=""),
    ],
)
def test_alert_from_event_ignores_malformed_events(bad_event) -> None:
    assert alert_from_event(bad_event, SESSION_ID) is None


def test_alert_from_event_rejects_bad_session_id() -> None:
    assert alert_from_event(event(), "") is None
    assert alert_from_event(event(), 42) is None


def test_alert_history_limit_is_200() -> None:
    assert ALERT_HISTORY_LIMIT == 200


def make_session(tmp_path) -> tuple[SessionManager, str]:
    root = tmp_path / SESSION_ID
    (root / "chunks").mkdir(parents=True)
    manifest = {
        "id": SESSION_ID,
        "pid": 4242,
        "captured_at": "2026-12-28T10:00:00Z",
        "duration_s": 1.0,
        "rate_hz": 500,
        "mode": "wall",
        "async_aware": False,
        "async_mode": None,
        "folded": f"runs/{SESSION_ID}/chunks/000001.folded",
        "binary": f"runs/{SESSION_ID}/samples.bin",
    }
    (root / "session.json").write_text(json.dumps(manifest), encoding="utf-8")
    return SessionManager(tmp_path), SESSION_ID


def append_raw(path, data: bytes) -> None:
    with path.open("ab") as handle:
        handle.write(data)
        handle.flush()


def test_read_blockers_missing_file_returns_empty(tmp_path) -> None:
    manager, session_id = make_session(tmp_path)
    assert manager.read_blockers(session_id) == ([], 0)


def test_read_blockers_consumes_only_complete_lines(tmp_path) -> None:
    manager, session_id = make_session(tmp_path)
    path = tmp_path / session_id / "blockers.jsonl"
    first = json.dumps(event("blk_1"), separators=(",", ":")).encode("utf-8")
    second = json.dumps(event("blk_2", task="Tâsk-ü"), separators=(",", ":")).encode("utf-8")
    append_raw(path, first + b"\n")
    append_raw(path, second[:10])  # partial line (also covers a split multi-byte char)

    events, offset = manager.read_blockers(session_id, 0)
    assert [item["id"] for item in events] == ["blk_1"]
    assert offset == len(first) + 1
    # Reading again from the returned offset yields nothing while the line is partial.
    assert manager.read_blockers(session_id, offset) == ([], offset)

    rest = second[10:]
    append_raw(path, rest + b"\n")
    events, offset2 = manager.read_blockers(session_id, offset)
    assert [item["id"] for item in events] == ["blk_2"]
    assert events[0]["task"] == "Tâsk-ü"
    assert offset2 == len(first) + 1 + len(second) + 1
    assert manager.read_blockers(session_id, offset2) == ([], offset2)


def test_read_blockers_skips_malformed_and_blank_lines_and_advances_offset(tmp_path) -> None:
    manager, session_id = make_session(tmp_path)
    path = tmp_path / session_id / "blockers.jsonl"
    valid = json.dumps(event("blk_ok"), separators=(",", ":")).encode("utf-8")
    raw = b"not-json\n\n" + valid + b"\n[1,2]\n"
    append_raw(path, raw)

    events, offset = manager.read_blockers(session_id, 0)
    assert [item["id"] for item in events] == ["blk_ok"]
    assert offset == len(raw)
    # Nothing left, malformed lines are not re-read forever.
    assert manager.read_blockers(session_id, offset) == ([], offset)


def test_read_blockers_handles_crlf_and_invalid_offsets(tmp_path) -> None:
    manager, session_id = make_session(tmp_path)
    path = tmp_path / session_id / "blockers.jsonl"
    line = json.dumps(event("blk_crlf")).encode("utf-8")
    raw = line + b"\r\n"
    append_raw(path, raw)

    events, offset = manager.read_blockers(session_id, 0)
    assert [item["id"] for item in events] == ["blk_crlf"]
    assert offset == len(raw)

    # A shrunk/truncated or nonsensical offset restarts at byte 0.
    for bad_offset in (-5, True, 10_000):
        events, fresh_offset = manager.read_blockers(session_id, bad_offset)
        assert [item["id"] for item in events] == ["blk_crlf"]
        assert fresh_offset == len(raw)


def test_read_blockers_uses_binary_byte_offsets_for_multibyte_text(tmp_path) -> None:
    manager, session_id = make_session(tmp_path)
    path = tmp_path / session_id / "blockers.jsonl"
    first = json.dumps(event("blk_ü", task="Tâsk"), separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    second = json.dumps(event("blk_2"), separators=(",", ":")).encode("utf-8")
    append_raw(path, first + b"\n" + second + b"\n")

    events, offset = manager.read_blockers(session_id, 0)
    assert [item["id"] for item in events] == ["blk_ü", "blk_2"]
    assert offset == len(first) + 1 + len(second) + 1


def test_read_blockers_rejects_invalid_session_id(tmp_path) -> None:
    manager, _ = make_session(tmp_path)
    with pytest.raises(LookupError):
        manager.read_blockers("not-a-session")


def test_read_blockers_without_trailing_newline_returns_zeros_when_no_complete_line(
    tmp_path,
) -> None:
    manager, session_id = make_session(tmp_path)
    path = tmp_path / session_id / "blockers.jsonl"
    append_raw(path, b'{"id":"blk_partial"')
    assert manager.read_blockers(session_id, 0) == ([], 0)
