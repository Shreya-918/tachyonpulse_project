"""T2.5 guards: WebSocket alert delivery, dedupe, replay, cap and backpressure."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from contextlib import suppress
from pathlib import Path

from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pulse.server.app import create_app
from pulse.server.ws import (
    StreamHub,
    StreamSnapshot,
    offer_alert,
    offer_latest,
)

SESSION_ID = "s_20261228T100000_4242"
OTHER_SESSION = "s_20261228T110000_4242"


def blocker_event(event_id: str = "blk_1", blocked_ms: float = 51.2, **overrides) -> dict:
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


def event_line(event: dict) -> bytes:
    return (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")


def write_session(tmp_path: Path, session_id: str = SESSION_ID) -> Path:
    run_dir = tmp_path / session_id
    (run_dir / "chunks").mkdir(parents=True, exist_ok=True)
    (run_dir / "chunks" / "000001.folded").write_text(
        "tid:1;app.py:block:18 5\n", encoding="utf-8"
    )
    manifest = {
        "id": session_id,
        "label": None,
        "pid": os.getpid(),
        "captured_at": "2026-12-28T10:00:00Z",
        "duration_s": 5.0,
        "rate_hz": 500,
        "mode": "wall",
        "async_aware": False,
        "async_mode": None,
        "fallback": False,
        "blocker": True,
        "blocker_threshold_ms": 20.0,
        "total_samples": 5,
        "folded": f"runs/{session_id}/chunks/000001.folded",
        "binary": f"runs/{session_id}/samples.bin",
        "git_sha": "abc1234",
        "host": "test-host",
        "python_version": "3.15.2",
        "status": "complete",
    }
    (run_dir / "session.json").write_text(json.dumps(manifest), encoding="utf-8")
    (run_dir / "blockers.jsonl").write_bytes(b"")
    return run_dir / "blockers.jsonl"


def append_line(path: Path, data: bytes) -> None:
    with path.open("ab") as handle:
        handle.write(data)
        handle.flush()


def test_offer_alert_does_not_touch_full_frame_queue() -> None:
    async def scenario() -> tuple[list[dict], list[dict]]:
        frames: asyncio.Queue[dict] = asyncio.Queue(maxsize=1)
        alerts: asyncio.Queue[dict] = asyncio.Queue(maxsize=2)
        offer_latest(frames, {"type": "frame", "seq": 1})
        offer_latest(frames, {"type": "frame", "seq": 2})
        offer_alert(alerts, {"type": "alert", "id": "blk_1"})
        offer_alert(alerts, {"type": "alert", "id": "blk_2"})
        # Overfilling alerts only ever evicts the oldest alert, never frames.
        offer_alert(alerts, {"type": "alert", "id": "blk_3"})
        frame_items = [frames.get_nowait()]
        alert_items = [alerts.get_nowait(), alerts.get_nowait()]
        return frame_items, alert_items

    frames, alerts = asyncio.run(scenario())
    assert frames == [{"type": "frame", "seq": 2}]
    assert [item["id"] for item in alerts] == ["blk_2", "blk_3"]


def test_ws_delivers_alert_for_new_blocker_line_with_c4_shape(tmp_path) -> None:
    blockers = write_session(tmp_path)
    app = create_app(tmp_path, heartbeat_s=1.0)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 60000}
        )
        first = ws.receive_json()
        assert first["type"] == "frame"

        append_line(blockers, event_line(blocker_event("blk_live", blocked_ms=50.0)))
        alert = None
        for _ in range(6):
            message = ws.receive_json()
            if message["type"] == "alert":
                alert = message
                break
        assert alert is not None
        assert alert == {
            "type": "alert",
            "id": "blk_live",
            "session": SESSION_ID,
            "kind": "event_loop_block",
            "severity": "medium",
            "evidence": {
                "file": "app.py",
                "line": 18,
                "blocked_ms": 50.0,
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


def test_ws_dedupes_by_id_and_replays_history_to_late_subscriber(tmp_path) -> None:
    blockers = write_session(tmp_path)
    append_line(blockers, event_line(blocker_event("blk_1", blocked_ms=10.0)))
    append_line(blockers, event_line(blocker_event("blk_2", blocked_ms=250.0)))
    # A duplicate line with the same id must never produce a second alert.
    append_line(blockers, event_line(blocker_event("blk_2", blocked_ms=250.0)))

    app = create_app(tmp_path, heartbeat_s=1.0)
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws/stream") as first,
        client.websocket_connect("/ws/stream") as second,
    ):
        first.send_json(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 60000}
        )
        seen = []
        got_frame = False
        for _ in range(12):
            message = first.receive_json()
            if message["type"] == "alert":
                seen.append(message)
            elif message["type"] == "frame":
                got_frame = True
            if got_frame and len(seen) == 2:
                break
        assert got_frame
        assert {item["id"] for item in seen} == {"blk_1", "blk_2"}
        assert len(seen) == 2
        assert {item["severity"] for item in seen} == {"low", "high"}

        # A subscriber joining after the events were polled receives the history.
        second.send_json(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 60000}
        )
        replayed = []
        got_frame = False
        for _ in range(12):
            message = second.receive_json()
            if message["type"] == "alert":
                replayed.append(message)
            elif message["type"] == "frame":
                got_frame = True
            if got_frame and len(replayed) == 2:
                break
        assert got_frame
        assert [item["id"] for item in replayed] == ["blk_1", "blk_2"]


def test_ws_caps_alert_history_at_200(tmp_path) -> None:
    blockers = write_session(tmp_path)
    with blockers.open("ab") as handle:
        for index in range(205):
            handle.write(
                event_line(blocker_event(f"blk_{index:03d}", blocked_ms=float(index)))
            )
        handle.flush()

    app = create_app(tmp_path, heartbeat_s=1.0)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 60000}
        )
        alerts = []
        got_frame = False
        for _ in range(260):
            message = ws.receive_json()
            if message["type"] == "alert":
                alerts.append(message)
            elif message["type"] == "frame":
                got_frame = True
            if got_frame and len(alerts) == 200:
                break
        assert got_frame
        assert len(alerts) == 200
        assert [alert["id"] for alert in alerts] == [
            f"blk_{index:03d}" for index in range(5, 205)
        ]

    # A new hub instance replaying from file keeps the same tail of the history.
    app2 = create_app(tmp_path, heartbeat_s=1.0)
    with TestClient(app2) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 60000}
        )
        replayed = []
        got_frame = False
        for _ in range(260):
            message = ws.receive_json()
            if message["type"] == "alert":
                replayed.append(message)
            elif message["type"] == "frame":
                got_frame = True
            if got_frame and len(replayed) == 200:
                break
        assert got_frame
        assert len(replayed) == 200
        assert [alert["id"] for alert in replayed] == [
            f"blk_{index:03d}" for index in range(5, 205)
        ]


def test_ws_only_sends_alerts_for_subscribed_session(tmp_path) -> None:
    write_session(tmp_path, SESSION_ID)
    other_blockers = write_session(tmp_path, OTHER_SESSION)
    append_line(other_blockers, event_line(blocker_event("blk_other")))

    app = create_app(tmp_path, heartbeat_s=0.2)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 100}
        )
        messages = [ws.receive_json() for _ in range(4)]
        assert all(message["type"] in ("frame", "heartbeat") for message in messages)
        assert not any(message["type"] == "alert" for message in messages)


class FakeSource:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.snapshot_calls = 0

    def get_session(self, session_id: str) -> dict:
        return {"id": session_id}

    def stream_snapshot(self, session_id: str) -> StreamSnapshot:
        self.snapshot_calls += 1
        return StreamSnapshot(
            tree={"name": "root", "value": 1, "children": []},
            meta={"samples": self.snapshot_calls},
            pid=os.getpid(),
            status="complete",
        )

    def read_blockers(self, session_id: str, byte_offset: int = 0):
        new_events = self.events[byte_offset:]
        return list(new_events), len(self.events)


class CollectingWebSocket:
    def __init__(self, subscribe: dict | None = None) -> None:
        self.incoming: list[dict] = [subscribe] if subscribe is not None else []
        self.sent: list[dict] = []
        self.closed = asyncio.Event()
        self.block_frames = False
        self.release_frames = asyncio.Event()

    async def accept(self) -> None:
        return None

    async def receive_json(self) -> dict:
        if self.incoming:
            return self.incoming.pop(0)
        await self.closed.wait()
        raise WebSocketDisconnect()

    async def send_json(self, message: dict) -> None:
        if self.block_frames and message.get("type") == "frame":
            await self.release_frames.wait()
        self.sent.append(message)

    async def close(self) -> None:
        self.closed.set()


async def wait_for(predicate, timeout_s: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition timed out")
        await asyncio.sleep(0.01)


async def run_ws_scenario(hub: StreamHub, ws: CollectingWebSocket, body) -> None:
    task = asyncio.create_task(hub.handle(ws))
    try:
        await body()
    finally:
        ws.closed.set()
        task.cancel()
        with suppress(asyncio.CancelledError, WebSocketDisconnect):
            await task
        await hub.shutdown()


def test_slow_client_alerts_survive_frame_backpressure() -> None:
    async def scenario() -> None:
        source = FakeSource()
        hub = StreamHub(
            source,
            heartbeat_s=5.0,
            queue_size=1,
            blocker_poll_s=0.02,
        )
        ws = CollectingWebSocket(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 100}
        )
        ws.block_frames = True

        async def body() -> None:
            # Let several frames pile up behind the blocked sender. With queue_size=1
            # the frame queue drops everything except the newest frame.
            await asyncio.sleep(0.45)
            assert source.snapshot_calls >= 4, source.snapshot_calls
            for index in range(5):
                source.events.append(blocker_event(f"blk_{index}"))
            await asyncio.sleep(0.15)

            ws.block_frames = False
            ws.release_frames.set()
            await wait_for(
                lambda: len([m for m in ws.sent if m["type"] == "alert"]) == 5
            )
            alerts = [m for m in ws.sent if m["type"] == "alert"]
            frames = [m for m in ws.sent if m["type"] == "frame"]
            assert [m["id"] for m in alerts] == [f"blk_{i}" for i in range(5)]
            assert all(m["session"] == SESSION_ID for m in alerts)
            # Frames were actually dropped (the frame queue overflowed) while no alert
            # was lost.
            assert len(frames) >= 1
            assert len(frames) < source.snapshot_calls

        await run_ws_scenario(hub, ws, body)

    asyncio.run(scenario())


def test_alert_polling_is_independent_of_frame_interval() -> None:
    async def scenario() -> None:
        source = FakeSource()
        hub = StreamHub(source, heartbeat_s=5.0, blocker_poll_s=0.02)
        ws = CollectingWebSocket(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 60000}
        )

        async def body() -> None:
            await wait_for(lambda: any(m["type"] == "frame" for m in ws.sent))
            frames_before = len([m for m in ws.sent if m["type"] == "frame"])
            source.events.append(blocker_event("blk_fast"))
            await wait_for(
                lambda: any(m["type"] == "alert" for m in ws.sent), timeout_s=0.5
            )
            assert source.snapshot_calls == 1
            frames_after = len([m for m in ws.sent if m["type"] == "frame"])
            assert frames_after == frames_before == 1

        await run_ws_scenario(hub, ws, body)

    asyncio.run(scenario())


def test_ws_alert_arrives_within_one_second_of_file_append(tmp_path) -> None:
    blockers = write_session(tmp_path)
    app = create_app(tmp_path)
    with TestClient(app) as client, client.websocket_connect("/ws/stream") as ws:
        ws.send_json(
            {"type": "subscribe", "session": SESSION_ID, "interval_ms": 60000}
        )
        assert ws.receive_json()["type"] == "frame"
        time.sleep(0.05)
        append_line(blockers, event_line(blocker_event("blk_sla")))
        started = time.perf_counter()
        alert = None
        for _ in range(4):
            message = ws.receive_json()
            if message["type"] == "alert":
                alert = message
                break
        elapsed = time.perf_counter() - started
        assert alert is not None and alert["id"] == "blk_sla"
        assert elapsed < 1.0, elapsed


def test_ws_handle_ignores_disconnect_while_closing() -> None:
    class DisconnectingWebSocket:
        def __init__(self) -> None:
            self.accepted = False

        async def accept(self) -> None:
            self.accepted = True

        async def receive_json(self) -> dict:
            raise WebSocketDisconnect(1006)

        async def send_json(self, _message: dict) -> None:
            raise WebSocketDisconnect(1006)

        async def close(self) -> None:
            raise WebSocketDisconnect(1006)

    async def scenario() -> None:
        hub = StreamHub(FakeSource(), heartbeat_s=5.0)
        ws = DisconnectingWebSocket()
        await hub.handle(ws)
        assert ws.accepted is True
        await hub.shutdown()

    asyncio.run(scenario())
