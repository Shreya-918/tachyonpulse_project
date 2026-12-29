"""T1.9 guards: C4 WebSocket streaming, hub fan-out and backpressure."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_FOLDED = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"
FIXTURE_TREE = ROOT / "fixtures" / "contracts" / "tree.json"
SESSION_ID = "s_20261219T100000_4242"

sys.path.insert(0, str(ROOT))
from pulse.engine.tasks import normalize_task_tree
from pulse.server.app import create_app
from pulse.server.ws import filter_tree, offer_latest

META_KEYS = {"samples", "rate_hz", "errors", "captured_at", "fallback"}


def write_session(
    tmp_path: Path,
    *,
    session_id: str = SESSION_ID,
    pid: int | None = None,
    status: str = "complete",
    folded_source: Path | None = FIXTURE_FOLDED,
    folded_text: str | None = None,
    total_samples: int = 4063,
    fallback: bool = False,
) -> dict:
    run_dir = tmp_path / session_id
    chunks = run_dir / "chunks"
    chunks.mkdir(parents=True, exist_ok=True)
    manifest = {
        "id": session_id,
        "label": None,
        "pid": os.getpid() if pid is None else pid,
        "captured_at": "2026-12-19T10:00:00Z",
        "duration_s": 2.0,
        "rate_hz": 500,
        "mode": "wall",
        "async_aware": False,
        "async_mode": None,
        "fallback": fallback,
        "blocker": False,
        "blocker_threshold_ms": None,
        "total_samples": total_samples,
        "folded": f"runs/{session_id}/chunks/000001.folded",
        "binary": f"runs/{session_id}/samples.bin",
        "git_sha": "abc1234",
        "host": "test-host",
        "python_version": "3.15.2",
        "status": status,
    }
    (run_dir / "session.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    if folded_text is not None:
        (chunks / "000001.folded").write_text(folded_text, encoding="utf-8")
    elif folded_source is not None:
        shutil.copyfile(folded_source, chunks / "000001.folded")
    return manifest


def write_chunk_meta(
    tmp_path: Path,
    seq: int,
    *,
    samples: int,
    errors: int = 0,
    rate_hz: int = 500,
    session_id: str = SESSION_ID,
    fallback: bool = False,
) -> None:
    payload = {
        "seq": seq,
        "ts_ns": 1765440000000000 + seq,
        "samples": samples,
        "errors": errors,
        "rate_hz": rate_hz,
        "async_aware": False,
        "fallback": fallback,
    }
    path = tmp_path / session_id / "chunks" / f"{seq:06d}.json"
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


def test_ws_sends_heartbeat_when_idle(tmp_path) -> None:
    app = create_app(tmp_path, heartbeat_s=0.05)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        assert ws.receive_json() == {"type": "heartbeat"}


def test_ws_subscribe_sends_c3_frame_and_c4_meta(tmp_path) -> None:
    write_session(tmp_path)
    expected_tree = normalize_task_tree(
        json.loads(FIXTURE_TREE.read_text(encoding="utf-8"))
    )

    app = create_app(tmp_path)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json({"type": "subscribe", "session": SESSION_ID, "interval_ms": 100})
        message = ws.receive_json()

    assert message["type"] == "frame"
    assert message["seq"] == 1
    assert message["tree"] == expected_tree
    assert message["tree"]["value"] == 4063
    assert "[task 30]" in json.dumps(message["tree"])
    assert "<task>:Task-30:0" not in json.dumps(message["tree"])
    assert set(message["meta"]) == META_KEYS
    assert message["meta"] == {
        "samples": 4063,
        "rate_hz": 500,
        "errors": 0,
        "captured_at": "2026-12-19T10:00:00Z",
        "fallback": False,
    }


def test_ws_meta_aggregates_chunk_metadata(tmp_path) -> None:
    write_session(tmp_path, total_samples=10, folded_source=None)
    chunks = tmp_path / SESSION_ID / "chunks"
    (chunks / "000001.folded").write_text("tid:1;app.py:hot:7 5\n", encoding="utf-8")
    (chunks / "000002.folded").write_text("tid:1;app.py:hot:7 5\n", encoding="utf-8")
    write_chunk_meta(tmp_path, 1, samples=5, errors=1, rate_hz=250)
    write_chunk_meta(tmp_path, 2, samples=5, errors=2, rate_hz=250)

    app = create_app(tmp_path)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json({"type": "subscribe", "session": SESSION_ID, "interval_ms": 100})
        message = ws.receive_json()

    assert message["tree"]["value"] == 10
    assert message["meta"]["samples"] == 10
    assert message["meta"]["errors"] == 3
    assert message["meta"]["rate_hz"] == 250
    assert message["meta"]["fallback"] is False


def test_ws_meta_propagates_fallback_from_chunk_metadata(tmp_path) -> None:
    write_session(tmp_path, total_samples=5, folded_source=None)
    chunks = tmp_path / SESSION_ID / "chunks"
    (chunks / "000001.folded").write_text("tid:1;app.py:hot:7 5\n", encoding="utf-8")
    write_chunk_meta(tmp_path, 1, samples=5, fallback=True)

    app = create_app(tmp_path)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json({"type": "subscribe", "session": SESSION_ID, "interval_ms": 100})
        message = ws.receive_json()

    assert message["meta"]["samples"] == 5
    assert message["meta"]["fallback"] is True


def test_ws_meta_propagates_fallback_from_manifest(tmp_path) -> None:
    write_session(tmp_path, fallback=True)

    app = create_app(tmp_path)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json({"type": "subscribe", "session": SESSION_ID, "interval_ms": 100})
        message = ws.receive_json()

    assert message["meta"]["fallback"] is True


def test_ws_filter_prunes_non_matching_branches(tmp_path) -> None:
    write_session(tmp_path)

    app = create_app(tmp_path)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json(
            {
                "type": "subscribe",
                "session": SESSION_ID,
                "interval_ms": 100,
                "filter": "block",
            }
        )
        tree = ws.receive_json()["tree"]

    assert tree["name"] == "root"
    assert tree["value"] == 4063
    assert [child["name"] for child in tree["children"]] == ["tid:3636"]
    names = []

    def walk(node: dict) -> None:
        names.append(node["name"])
        for child in node["children"]:
            walk(child)

    walk(tree)
    assert "app.py:block:18" in names
    assert "app.py:cpu:22" not in names


def test_ws_two_clients_and_one_disconnect_keeps_streaming(tmp_path) -> None:
    write_session(tmp_path)
    app = create_app(tmp_path)
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws/stream") as first,
        client.websocket_connect("/ws/stream") as second,
    ):
        first.send_json(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 100}
        )
        second.send_json(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 100}
        )
        first_frame = first.receive_json()
        second_frame = second.receive_json()
        assert first_frame["type"] == "frame"
        assert second_frame["type"] == "frame"
        first.close()
        # The first tab is gone; the second must keep receiving frames.
        later = second.receive_json()
        assert later["type"] == "frame"
        assert later["seq"] > second_frame["seq"]


def test_ws_unsubscribe_stops_frames(tmp_path) -> None:
    write_session(tmp_path)
    app = create_app(tmp_path, heartbeat_s=0.1)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json({"type": "subscribe", "session": SESSION_ID, "interval_ms": 100})
        assert ws.receive_json()["type"] == "frame"
        ws.send_json({"type": "unsubscribe"})
        # Drain anything already queued, then the idle connection heartbeats.
        for _ in range(10):
            message = ws.receive_json()
            if message["type"] == "heartbeat":
                break
        else:
            raise AssertionError("expected heartbeat after unsubscribe")
        assert message == {"type": "heartbeat"}


def test_ws_invalid_messages_return_c4_errors(tmp_path) -> None:
    write_session(tmp_path)
    app = create_app(tmp_path)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_text("{not json")
        assert ws.receive_json() == {"type": "error", "message": "invalid JSON message"}

        for payload, fragment in (
            (["not", "an", "object"], "JSON object"),
            ({"type": "bogus"}, "unknown message type"),
            ({"type": "subscribe"}, "session id"),
            ({"type": "subscribe", "session": SESSION_ID, "interval_ms": 10}, "interval_ms"),
            ({"type": "subscribe", "session": SESSION_ID, "filter": 5}, "filter"),
            ({"type": "subscribe", "session": "s_20990101T000000_1"}, "not found"),
        ):
            ws.send_json(payload)
            message = ws.receive_json()
            assert message["type"] == "error"
            assert fragment in message["message"]


def test_ws_target_death_sends_error(tmp_path) -> None:
    write_session(tmp_path, pid=999_999_999, status="created")
    app = create_app(tmp_path)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json({"type": "subscribe", "session": SESSION_ID, "interval_ms": 100})
        messages = [ws.receive_json(), ws.receive_json()]
    assert messages[0]["type"] == "frame"
    assert messages[1] == {"type": "error", "message": "target exited"}


def test_offer_latest_drops_oldest_when_queue_is_full() -> None:
    async def scenario() -> list[dict]:
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=2)
        offer_latest(queue, {"seq": 1})
        offer_latest(queue, {"seq": 2})
        offer_latest(queue, {"seq": 3})
        return [queue.get_nowait(), queue.get_nowait()]

    assert asyncio.run(scenario()) == [{"seq": 2}, {"seq": 3}]


def test_filter_tree_with_no_match_is_empty_root() -> None:
    tree = json.loads(FIXTURE_TREE.read_text(encoding="utf-8"))
    filtered = filter_tree(tree, "does-not-exist")
    assert filtered == {"name": "root", "value": 0, "children": []}
    assert filter_tree(tree, "") == tree
