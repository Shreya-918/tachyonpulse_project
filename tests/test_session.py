"""T1.3 guards: the session directory and C5 manifest are created exactly once."""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime

import pytest

from pulse.agent.session import Session, SessionError

SESSION_ID_RE = re.compile(r"^s_\d{8}T\d{6}_\d+$")
FIXED_TIME = datetime(2026, 12, 16, 9, 30, 15, tzinfo=UTC)


def make(tmp_path, **overrides) -> Session:
    options = {
        "rate_hz": 500,
        "mode": "wall",
        "duration_s": 2.5,
        "async_aware": True,
        "async_mode": "all",
        "out_root": tmp_path,
        "now": FIXED_TIME,
    }
    options.update(overrides)
    return Session.create(4242, **options)


def test_create_writes_c1_layout_and_c5_manifest(tmp_path) -> None:
    session = make(tmp_path)

    assert SESSION_ID_RE.match(session.id)
    assert session.root == tmp_path / session.id
    assert (session.root / "chunks").is_dir()

    manifest = json.loads((session.root / "session.json").read_text(encoding="utf-8"))
    assert manifest["id"] == "s_20261216T093015_4242"
    assert manifest["label"] is None
    assert manifest["pid"] == 4242
    assert manifest["captured_at"] == "2026-12-16T09:30:15Z"
    assert manifest["duration_s"] == 2.5
    assert manifest["rate_hz"] == 500
    assert manifest["mode"] == "wall"
    assert manifest["async_aware"] is True
    assert manifest["async_mode"] == "all"
    assert manifest["fallback"] is False
    assert manifest["blocker"] is False
    assert manifest["blocker_threshold_ms"] is None
    assert manifest["load"] is None
    assert manifest["total_samples"] == 0
    assert (session.root / "blockers.jsonl").is_file()
    assert (session.root / "blockers.jsonl").read_bytes() == b""

    assert manifest["folded"].endswith(f"{session.id}/chunks/000001.folded")
    assert manifest["binary"].endswith(f"{session.id}/samples.bin")
    assert manifest["python_version"].startswith("3.15")
    assert manifest["host"]
    assert {
        "id", "label", "pid", "captured_at", "duration_s", "rate_hz", "mode",
        "async_aware", "async_mode", "fallback", "total_samples", "folded", "binary",
        "git_sha", "host", "python_version",
    } <= set(manifest)


def test_async_mode_is_none_without_async_aware(tmp_path) -> None:
    session = make(tmp_path, async_aware=False, async_mode="all")
    manifest = json.loads((session.root / "session.json").read_text(encoding="utf-8"))
    assert manifest["async_aware"] is False
    assert manifest["async_mode"] is None


def test_chunk_and_blocker_paths_follow_c1(tmp_path) -> None:
    session = make(tmp_path)
    assert session.folded_path(2).name == "000002.folded"
    assert session.chunk_meta_path(2).name == "000002.json"
    assert session.blockers_path.name == "blockers.jsonl"
    assert session.binary_path.name == "samples.bin"


def test_duplicate_session_is_refused(tmp_path) -> None:
    make(tmp_path)
    with pytest.raises(SessionError, match="already exists"):
        make(tmp_path)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"rate_hz": 0},
        {"duration_s": -1},
        {"mode": "bogus"},
        {"async_aware": True, "async_mode": "bogus"},
        {"label": "C"},
        {"blocker": True, "blocker_threshold_ms": None},
        {"blocker": True, "blocker_threshold_ms": 0},
        {"blocker": True, "blocker_threshold_ms": -5},
        {"blocker": True, "blocker_threshold_ms": float("nan")},
        {"blocker": True, "blocker_threshold_ms": True},
        {"blocker": "yes"},
        {"load": ""},
        {"load": "   "},
        {"load": 123},
    ],
)
def test_invalid_inputs_raise_value_error(tmp_path, kwargs) -> None:
    with pytest.raises(ValueError):
        make(tmp_path, **kwargs)


def test_load_round_trips_the_manifest(tmp_path) -> None:
    session = make(tmp_path)
    loaded = Session.load(session.root)

    assert loaded.id == session.id
    assert loaded.pid == session.pid
    assert loaded.rate_hz == session.rate_hz
    assert loaded.mode == session.mode
    assert loaded.async_aware is True
    assert loaded.async_mode == "all"
    assert loaded.duration_s == session.duration_s
    assert loaded.captured_at == session.captured_at
    assert loaded.root == session.root
    assert loaded.blocker is False
    assert loaded.blocker_threshold_ms is None
    assert loaded.load_label is None


def test_load_label_round_trips_the_manifest(tmp_path) -> None:
    session = make(tmp_path, load="fast")
    manifest = json.loads((session.root / "session.json").read_text(encoding="utf-8"))
    assert manifest["load"] == "fast"
    assert Session.load(session.root).load_label == "fast"


def test_blocker_opt_in_is_recorded_in_manifest(tmp_path) -> None:
    session = make(tmp_path, blocker=True, blocker_threshold_ms=12.5)
    manifest = json.loads((session.root / "session.json").read_text(encoding="utf-8"))
    assert manifest["blocker"] is True
    assert manifest["blocker_threshold_ms"] == 12.5
    loaded = Session.load(session.root)
    assert loaded.blocker is True
    assert loaded.blocker_threshold_ms == 12.5

    # A disabled session never records a stale threshold.
    disabled = make(
        tmp_path, blocker=False, blocker_threshold_ms=5.0,
        now=datetime(2026, 12, 16, 9, 30, 16, tzinfo=UTC),
    )
    disabled_manifest = json.loads(
        (disabled.root / "session.json").read_text(encoding="utf-8")
    )
    assert disabled_manifest["blocker"] is False
    assert disabled_manifest["blocker_threshold_ms"] is None


def test_finish_updates_status_and_samples(tmp_path) -> None:
    session = make(tmp_path)
    session.finish(total_samples=1234)

    manifest = json.loads((session.root / "session.json").read_text(encoding="utf-8"))
    assert manifest["total_samples"] == 1234
    assert manifest["status"] == "complete"
    assert manifest["async_aware"] is True
    assert manifest["fallback"] is False


def test_finish_records_auto_fallback_truthfully(tmp_path) -> None:
    session = make(tmp_path, async_aware=True, async_mode="all")
    session.finish(1234, async_aware=False, async_mode=None, fallback=True)

    manifest = json.loads((session.root / "session.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["total_samples"] == 1234
    assert manifest["async_aware"] is False
    assert manifest["async_mode"] is None
    assert manifest["fallback"] is True
    assert Session.load(session.root).fallback is True


def test_finish_rejects_inconsistent_fallback_flags(tmp_path) -> None:
    session = make(tmp_path)
    with pytest.raises(ValueError, match="fallback"):
        session.finish(10, async_aware=True, async_mode="running", fallback=True)
    with pytest.raises(ValueError, match="async_mode"):
        session.finish(10, async_aware=True, async_mode=None, fallback=False)
