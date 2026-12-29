"""T2.5 end-to-end guards: CLI --blocker -> blockers.jsonl -> WS alert < 1 s.

Runs the real chaos target, the real ``pulse stream --blocker`` subprocess and the
real FastAPI WebSocket hub, then triggers ``GET /block`` and measures the time from
the end of that blocking call to the alert arriving over the WebSocket.
"""
from __future__ import annotations

import json
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import psutil
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "targets" / "chaos_app" / "run.py"

sys.path.insert(0, str(ROOT))
from pulse.server.alerts import severity_for_ms
from pulse.server.app import create_app

C6_FIELDS = {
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
}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_healthy(base: str, proc: subprocess.Popen) -> None:
    deadline = time.perf_counter() + 15.0
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"chaos app exited early with code {proc.returncode}")
        try:
            if httpx.get(f"{base}/health", timeout=0.5).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise AssertionError("chaos app did not become healthy in 15 s")


def kill_tree(pid: int) -> None:
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    procs = proc.children(recursive=True) + [proc]
    for item in procs:
        try:
            item.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=5)


@pytest.fixture()
def chaos():
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(RUN), "--port", str(port), "--no-workers"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        wait_healthy(base, proc)
        yield port, base
    finally:
        kill_tree(proc.pid)


def wait_for_marker(proc: subprocess.Popen, marker: str, timeout_s: float = 15.0) -> None:
    lines: queue.Queue[str] = queue.Queue()

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)

    threading.Thread(target=reader, daemon=True).start()
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        try:
            line = lines.get(timeout=0.1)
        except queue.Empty:
            if proc.poll() is not None:
                raise AssertionError(f"stream exited early with code {proc.returncode}")
            continue
        if marker in line:
            return
    raise AssertionError(f"stream did not print {marker!r} within {timeout_s:g}s")


def test_stream_blocker_alert_latency_and_persistence(chaos, tmp_path) -> None:
    port, base = chaos
    app = create_app(tmp_path)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "pulse",
            "stream",
            "--port",
            str(port),
            "--rate",
            "500",
            "--mode",
            "wall",
            "--blocker",
            "--blocker-threshold-ms",
            "20",
            "-d",
            "3",
            "--interval",
            "1",
            "--out",
            str(tmp_path),
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        wait_for_marker(proc, "blocker  on")
        with TestClient(app) as client:
            deadline = time.perf_counter() + 5.0
            sessions = []
            while time.perf_counter() < deadline:
                sessions = client.get("/api/sessions").json()
                if sessions:
                    break
                time.sleep(0.05)
            assert sessions, "stream did not create a session"
            manifest = sessions[0]
            session_id = manifest["id"]
            assert manifest["blocker"] is True
            assert manifest["blocker_threshold_ms"] == 20.0

            with client.websocket_connect("/ws/stream") as ws:
                ws.send_json(
                    {
                        "type": "subscribe",
                        "session": session_id,
                        "interval_ms": 60000,
                    }
                )
                while True:
                    message = ws.receive_json()
                    if message["type"] == "frame":
                        break

                block_result: dict[str, float | int] = {}

                def call_block() -> None:
                    response = httpx.get(f"{base}/block", timeout=5.0)
                    # Measure from the end of the blocking call, per the T2.5 acceptance
                    # definition ("< 1 s" = end of blocking call -> alert over WS).
                    block_result["end"] = time.perf_counter()
                    block_result["status"] = response.status_code

                thread = threading.Thread(target=call_block, daemon=True)
                thread.start()
                alert = None
                alert_at = 0.0
                for _ in range(6):
                    message = ws.receive_json()
                    if message.get("type") == "alert":
                        alert = message
                        alert_at = time.perf_counter()
                        break
                thread.join(timeout=5.0)

                assert block_result.get("status") == 200
                assert alert is not None, "no alert arrived over WebSocket"
                latency = alert_at - float(block_result["end"])
                assert 0.0 <= latency < 1.0, latency

                evidence = alert["evidence"]
                assert alert["session"] == session_id
                assert alert["id"].startswith("blk_")
                assert alert["kind"] == "event_loop_block"
                assert evidence["file"] == "app.py"
                assert evidence["line"] == 18
                assert evidence["co_qualname"] == "block"
                assert evidence["await_chain"][-1] == "block"
                assert evidence["await_chain_qualnames"][-1] == "block"
                assert evidence["await_chain_files"][-1] == "app.py"
                assert len(evidence["await_chain_qualnames"]) == len(evidence["await_chain"])
                assert len(evidence["await_chain_files"]) == len(evidence["await_chain"])
                assert evidence["blocked_ms"] >= 45.0
                assert alert["severity"] == severity_for_ms(evidence["blocked_ms"])

        assert proc.wait(timeout=15.0) == 0, proc.stderr.read() if proc.stderr else ""

        run_dir = tmp_path / session_id
        manifest = json.loads((run_dir / "session.json").read_text(encoding="utf-8"))
        assert manifest["status"] == "complete"
        assert manifest["blocker"] is True
        assert manifest["blocker_threshold_ms"] == 20.0

        raw = (run_dir / "blockers.jsonl").read_bytes()
        assert raw, "no blocker event was persisted"
        assert b"\r" not in raw, "blockers.jsonl must use LF newlines on Windows"
        assert raw.endswith(b"\n")
        events = [json.loads(line) for line in raw.splitlines() if line.strip()]
        assert C6_FIELDS <= set(events[0])
        assert all("type" not in event for event in events)
        ids = [event["id"] for event in events]
        assert len(ids) == len(set(ids))
        assert alert["id"] in ids
        blocking = [event for event in events if event["file"] == "app.py"]
        assert blocking, events
        assert blocking[-1]["line"] == 18
        assert blocking[-1]["coro"] == "block"
    finally:
        kill_tree(proc.pid)
