"""T1.8 guards: FastAPI session API, C5 manifests and C3 tree endpoint."""
from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psutil
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_FOLDED = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"
FIXTURE_TREE = ROOT / "fixtures" / "contracts" / "tree.json"
RUN = ROOT / "targets" / "chaos_app" / "run.py"
SESSION_ID_RE = re.compile(r"^s_\d{8}T\d{6}_\d+$")

sys.path.insert(0, str(ROOT))
from pulse.engine.tasks import normalize_task_tree
from pulse.server.app import SessionCreate, SessionManager, create_app

C5_FIELDS = {
    "id",
    "label",
    "pid",
    "captured_at",
    "duration_s",
    "rate_hz",
    "mode",
    "async_aware",
    "async_mode",
    "fallback",
    "blocker",
    "blocker_threshold_ms",
    "total_samples",
    "folded",
    "binary",
    "git_sha",
    "host",
    "python_version",
}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_healthy(base: str, proc: subprocess.Popen) -> None:
    deadline = time.perf_counter() + 15.0
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"process exited early with code {proc.returncode}")
        try:
            if httpx.get(f"{base}/health", timeout=0.5).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise AssertionError("service did not become healthy in 15 s")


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
def chaos_server():
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(RUN), "--port", str(port), "--no-workers"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_healthy(f"http://127.0.0.1:{port}", proc)
        yield port
    finally:
        kill_tree(proc.pid)


def write_manifest(
    run_dir: Path,
    *,
    session_id: str | None = None,
    captured_at: str = "2026-12-19T10:00:00Z",
    pid: int = 4242,
) -> dict:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "chunks").mkdir(exist_ok=True)
    sid = session_id or run_dir.name
    manifest = {
        "id": sid,
        "label": None,
        "pid": pid,
        "captured_at": captured_at,
        "duration_s": 1.0,
        "rate_hz": 500,
        "mode": "wall",
        "async_aware": False,
        "async_mode": None,
        "fallback": False,
        "blocker": False,
        "blocker_threshold_ms": None,
        "total_samples": 4063,
        "folded": f"runs/{sid}/chunks/000001.folded",
        "binary": f"runs/{sid}/samples.bin",
        "git_sha": "abc1234",
        "host": "test-host",
        "python_version": "3.15.2",
        "status": "complete",
    }
    (run_dir / "session.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def test_health_and_empty_session_list(tmp_path) -> None:
    app = create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        response = client.get("/api/sessions")
        assert response.status_code == 200
        assert response.json() == []


def test_get_session_returns_c5_manifest(tmp_path) -> None:
    session_id = "s_20261219T100000_4242"
    run_dir = tmp_path / session_id
    expected = write_manifest(run_dir)

    app = create_app(tmp_path)
    with TestClient(app) as client:
        response = client.get(f"/api/sessions/{session_id}")
        assert response.status_code == 200
        body = response.json()
        assert C5_FIELDS <= set(body)
        assert body == expected


def test_tree_endpoint_matches_c3_fixture(tmp_path) -> None:
    session_id = "s_20261219T100000_4242"
    run_dir = tmp_path / session_id
    write_manifest(run_dir)
    shutil.copyfile(FIXTURE_FOLDED, run_dir / "chunks" / "000001.folded")
    fixture = json.loads(FIXTURE_TREE.read_text(encoding="utf-8"))

    app = create_app(tmp_path)
    with TestClient(app) as client:
        response = client.get(f"/api/sessions/{session_id}/tree")
        assert response.status_code == 200
        tree = response.json()
        assert tree == normalize_task_tree(fixture)
        assert tree["value"] == 4063
        assert "<task>:Task-30:0" not in json.dumps(tree)
        assert "[task 30]" in json.dumps(tree)


def test_tree_merges_multiple_chunks(tmp_path) -> None:
    session_id = "s_20261219T100000_4242"
    run_dir = tmp_path / session_id
    write_manifest(run_dir)
    line = "tid:1;app.py:hot:7 10\n"
    (run_dir / "chunks" / "000001.folded").write_text(line, encoding="utf-8")
    (run_dir / "chunks" / "000002.folded").write_text(line, encoding="utf-8")

    app = create_app(tmp_path)
    with TestClient(app) as client:
        tree = client.get(f"/api/sessions/{session_id}/tree").json()
    assert tree == {
        "name": "root",
        "value": 20,
        "children": [
            {
                "name": "tid:1",
                "value": 20,
                "children": [
                    {"name": "app.py:hot:7", "value": 20, "children": []}
                ],
            }
        ],
    }


def test_empty_running_session_has_empty_tree(tmp_path) -> None:
    session_id = "s_20261219T100000_4242"
    write_manifest(tmp_path / session_id)

    app = create_app(tmp_path)
    with TestClient(app) as client:
        response = client.get(f"/api/sessions/{session_id}/tree")
    assert response.status_code == 200
    assert response.json() == {"name": "root", "value": 0, "children": []}


def test_list_sessions_is_sorted_newest_first(tmp_path) -> None:
    old_id = "s_20261219T090000_1111"
    new_id = "s_20261219T110000_2222"
    write_manifest(tmp_path / old_id, captured_at="2026-12-19T09:00:00Z", pid=1111)
    write_manifest(tmp_path / new_id, captured_at="2026-12-19T11:00:00Z", pid=2222)
    (tmp_path / "not-a-session").mkdir()

    app = create_app(tmp_path)
    with TestClient(app) as client:
        body = client.get("/api/sessions").json()
    assert [row["id"] for row in body] == [new_id, old_id]


def test_delete_session_removes_run_directory(tmp_path) -> None:
    session_id = "s_20261219T100000_4242"
    run_dir = tmp_path / session_id
    write_manifest(run_dir)

    app = create_app(tmp_path)
    with TestClient(app) as client:
        response = client.delete(f"/api/sessions/{session_id}")
        assert response.status_code == 204
        assert not run_dir.exists()
        assert client.get(f"/api/sessions/{session_id}").status_code == 404
        assert client.delete(f"/api/sessions/{session_id}").status_code == 404


@pytest.mark.parametrize(
    "session_id",
    [
        "s_20990101T000000_1",
        "s_20261219T100000_4242",
        "not-a-session",
        "..%2Fs_20261219T100000_4242",
    ],
)
def test_unknown_or_invalid_session_ids_are_404(tmp_path, session_id: str) -> None:
    app = create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get(f"/api/sessions/{session_id}").status_code == 404
        assert client.get(f"/api/sessions/{session_id}/tree").status_code == 404
        assert client.delete(f"/api/sessions/{session_id}").status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"pid": 123, "port": 8000},
        {"pid": 0},
        {"pid": True},
        {"pid": 123, "rate_hz": 0},
        {"pid": 123, "rate_hz": True},
        {"pid": 123, "duration_s": 0},
        {"pid": 123, "mode": "bogus"},
        {"pid": 123, "async_aware": True, "mode": "cpu"},
        {"pid": 123, "async_mode": "bogus"},
        {"pid": 123, "label": "C"},
        {"pid": 123, "unexpected": 1},
        {"pid": 123, "blocker_threshold_ms": 20},
        {"pid": 123, "blocker": True, "blocker_threshold_ms": 0},
        {"pid": 123, "blocker": True, "blocker_threshold_ms": -5},
    ],
)
def test_post_validation_rejects_bad_requests(tmp_path, payload: dict) -> None:
    app = create_app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/api/sessions", json=payload)
    assert response.status_code == 422


def test_command_for_adds_blocker_flags_only_when_opted_in(tmp_path) -> None:
    manager = SessionManager(tmp_path)
    plain = manager._command_for(SessionCreate(pid=123))
    assert "--blocker" not in plain
    assert "--blocker-threshold-ms" not in plain

    enabled = manager._command_for(
        SessionCreate(pid=123, blocker=True, blocker_threshold_ms=12.5)
    )
    assert enabled[-2:] == ["--blocker-threshold-ms", "12.5"]
    assert "--blocker" in enabled

    defaulted = manager._command_for(SessionCreate(pid=123, blocker=True))
    assert "--blocker" in defaulted
    assert "--blocker-threshold-ms" not in defaulted

    loaded = manager._command_for(SessionCreate(pid=123, load="fast"))
    assert loaded[-2:] == ["--load", "fast"]
    assert "--load" not in plain
    with pytest.raises(ValueError):
        SessionCreate(pid=123, load="   ")


def test_post_unknown_target_returns_400_without_creating_session(tmp_path) -> None:
    port = free_port()
    app = create_app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/api/sessions", json={"port": port, "duration_s": 1.0})
        assert response.status_code == 400
        assert "pulse stream:" in response.json()["detail"]
        assert client.get("/api/sessions").json() == []
    assert list(tmp_path.iterdir()) == []


def test_create_list_tree_and_delete_with_live_agent(chaos_server, tmp_path) -> None:
    port = chaos_server
    app = create_app(tmp_path)
    with TestClient(app) as client:
        created = client.post(
            "/api/sessions",
            json={
                "port": port,
                "rate_hz": 250,
                "duration_s": 1.0,
                "mode": "wall",
                "label": "A",
            },
        )
        assert created.status_code == 201
        manifest = created.json()
        session_id = manifest["id"]
        assert SESSION_ID_RE.match(session_id)
        assert C5_FIELDS <= set(manifest)
        assert manifest["label"] == "A"
        assert manifest["duration_s"] == 1.0
        assert manifest["rate_hz"] == 250
        assert manifest["mode"] == "wall"
        assert manifest["async_aware"] is False
        assert manifest["async_mode"] is None
        assert manifest["fallback"] is False
        assert manifest["pid"] > 0

        deadline = time.perf_counter() + 20.0
        while time.perf_counter() < deadline:
            current = client.get(f"/api/sessions/{session_id}").json()
            if current["status"] in ("complete", "failed", "empty"):
                break
            time.sleep(0.1)
        assert current["status"] == "complete"
        assert current["total_samples"] > 0

        listed = client.get("/api/sessions").json()
        assert [row["id"] for row in listed] == [session_id]

        tree = client.get(f"/api/sessions/{session_id}/tree")
        assert tree.status_code == 200
        assert tree.json()["name"] == "root"
        assert tree.json()["value"] > 0

        assert client.delete(f"/api/sessions/{session_id}").status_code == 204
        assert not (tmp_path / session_id).exists()
        assert client.get(f"/api/sessions/{session_id}").status_code == 404


def test_delete_stops_an_active_session(chaos_server, tmp_path) -> None:
    app = create_app(tmp_path)
    with TestClient(app) as client:
        created = client.post(
            "/api/sessions",
            json={"port": chaos_server, "rate_hz": 500, "duration_s": 30.0},
        )
        assert created.status_code == 201
        session_id = created.json()["id"]
        run_dir = tmp_path / session_id
        assert run_dir.is_dir()

        started = time.perf_counter()
        response = client.delete(f"/api/sessions/{session_id}")
        assert response.status_code == 204
        assert time.perf_counter() - started < 10.0
        assert not run_dir.exists()
        assert client.get(f"/api/sessions/{session_id}").status_code == 404


def test_pulse_serve_exposes_health_over_http() -> None:
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "pulse", "serve", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        wait_healthy(base, proc)
        assert httpx.get(f"{base}/health", timeout=2).json() == {"status": "ok"}
        assert isinstance(httpx.get(f"{base}/api/sessions", timeout=2).json(), list)
    finally:
        kill_tree(proc.pid)
