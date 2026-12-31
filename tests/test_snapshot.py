"""T3.1 guards: durable snapshot store, validation, SQLite index and A/B labels."""
from __future__ import annotations

import json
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
CHAOS_RUN = ROOT / "targets" / "chaos_app" / "run.py"

sys.path.insert(0, str(ROOT))
from pulse.cli import main
from pulse.engine.snapshot import (
    ManifestError,
    SnapshotError,
    load_snapshot,
    save_snapshot,
    update_snapshot_label,
    validate_c5_manifest,
)
from pulse.server.app import create_app
from pulse.server.store import SnapshotNotFound, SnapshotStore


def write_session(
    root: Path,
    session_id: str,
    *,
    folded_text: str | None = None,
    folded_source: Path | None = None,
    total_samples: int | None = None,
    binary: bytes = b"fake-binary-profile",
    label: str | None = None,
    captured_at: str = "2026-12-30T10:00:00Z",
    status: str = "complete",
) -> Path:
    run_dir = root / session_id
    chunks = run_dir / "chunks"
    chunks.mkdir(parents=True, exist_ok=True)
    if folded_source is not None:
        shutil.copyfile(folded_source, chunks / "000001.folded")
        text = folded_source.read_text(encoding="utf-8")
    else:
        text = folded_text or "tid:1;app.py:work:10 5\n"
        (chunks / "000001.folded").write_text(text, encoding="utf-8")
    if total_samples is None:
        total_samples = sum(
            int(line.rsplit(" ", 1)[1]) for line in text.splitlines() if line.strip()
        )
    (run_dir / "samples.bin").write_bytes(binary)
    manifest = {
        "id": session_id,
        "label": label,
        "pid": 4242,
        "captured_at": captured_at,
        "duration_s": 2.0,
        "rate_hz": 1000,
        "mode": "wall",
        "async_aware": False,
        "async_mode": None,
        "fallback": False,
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
    return run_dir


def test_two_labelled_snapshots_survive_restart_and_reload_identical_totals(tmp_path) -> None:
    root = tmp_path / "runs"
    id_a = "s_20261230T100000_1111"
    id_b = "s_20261230T110000_2222"
    write_session(
        root,
        id_a,
        folded_source=FIXTURE_FOLDED,
        captured_at="2026-12-30T10:00:00Z",
    )
    write_session(
        root,
        id_b,
        folded_text="tid:2;app.py:one:1 7\ntid:2;app.py:two:2 5\n",
        captured_at="2026-12-30T11:00:00Z",
    )

    store = SnapshotStore(root)
    snap_a = store.save(id_a)
    snap_b = store.save(id_b)
    assert snap_a.total_samples == 4063
    assert snap_b.total_samples == 12
    store.label(id_a, "A")
    store.label(id_b, "B")

    for snapshot_id in (id_a, id_b):
        run_dir = root / snapshot_id
        assert (run_dir / "manifest.json").is_file()
        assert (run_dir / "folded.txt").is_file()
        assert (run_dir / "samples.bin").is_file()
        assert (run_dir / "session.json").is_file()

    # Simulate a server restart: a new store instance shares only the directory/DB.
    restarted = SnapshotStore(root)
    listed = restarted.list_snapshots()
    assert [row["id"] for row in listed] == [id_b, id_a]
    assert {row["id"]: row["label"] for row in listed} == {id_a: "A", id_b: "B"}
    assert [row["id"] for row in restarted.list_snapshots(label="A")] == [id_a]
    assert [row["id"] for row in restarted.list_snapshots(label="B")] == [id_b]

    loaded_a = restarted.load(id_a)
    loaded_b = restarted.load(id_b)
    assert loaded_a.label == "A"
    assert loaded_b.label == "B"
    assert loaded_a.total_samples == 4063
    assert loaded_b.total_samples == 12
    assert load_snapshot(root / id_a, verify=True).folded_total() == 4063
    assert load_snapshot(root / id_b, verify=True).folded_total() == 12
    assert loaded_a.folded_total() == 4063
    assert loaded_b.folded_total() == 12
    assert loaded_a.tree()["value"] == 4063
    assert loaded_b.tree()["value"] == 12
    assert loaded_a.manifest["source_session"] == id_a
    assert loaded_a.manifest["folded"] == "folded.txt"
    assert loaded_a.manifest["binary"] == "samples.bin"


def test_snapshot_aggregates_duplicate_stacks_and_is_standalone(tmp_path) -> None:
    root = tmp_path / "runs"
    session_id = "s_20261230T100000_3333"
    run_dir = write_session(
        root,
        session_id,
        folded_text="tid:1;app.py:hot:1 3\ntid:1;app.py:hot:1 4\ntid:1;app.py:cold:2 5\n",
        binary=b"binary-bytes",
    )
    session_manifest_before = (run_dir / "session.json").read_text(encoding="utf-8")

    out_dir = tmp_path / "exported" / session_id
    snapshot = save_snapshot(run_dir, out_dir=out_dir, label="A")
    assert snapshot.root == out_dir
    assert snapshot.label == "A"
    assert snapshot.total_samples == 12
    assert snapshot.folded_path.read_text(encoding="utf-8") == (
        "tid:1;app.py:hot:1 7\ntid:1;app.py:cold:2 5\n"
    )
    assert snapshot.binary_path.read_bytes() == b"binary-bytes"
    assert (run_dir / "session.json").read_text(encoding="utf-8") == session_manifest_before
    assert not (run_dir / "manifest.json").exists()

    reloaded = load_snapshot(out_dir, verify=True)
    assert reloaded.manifest["label"] == "A"
    assert reloaded.folded_total() == 12
    assert reloaded.tree()["value"] == 12
    updated = update_snapshot_label(out_dir, "B")
    assert updated.label == "B"
    assert load_snapshot(out_dir).label == "B"


def test_snapshot_manifest_validation_accepts_additive_fields() -> None:
    fixture = json.loads(
        (ROOT / "fixtures" / "contracts" / "session.json").read_text(encoding="utf-8")
    )
    normalized = validate_c5_manifest(fixture)
    assert normalized["id"] == fixture["id"]
    assert normalized["blocker"] is False
    assert normalized["status"] == "created"

    assert normalized["load"] is None
    loaded = validate_c5_manifest({**fixture, "load": "fast"})
    assert loaded["load"] == "fast"

    legacy = {key: value for key, value in fixture.items()}
    for optional in ("fallback", "blocker", "blocker_threshold_ms", "load"):
        legacy.pop(optional)
    validated = validate_c5_manifest(legacy)
    assert validated["fallback"] is False
    assert validated["blocker"] is False
    assert validated["blocker_threshold_ms"] is None
    assert validated["load"] is None


@pytest.mark.parametrize(
    "mutate, match",
    [
        (lambda m: m.pop("pid"), "missing C5"),
        (lambda m: m.update(id="not-a-session"), "invalid session id"),
        (lambda m: m.update(label="C"), "label"),
        (lambda m: m.update(pid=0), "pid"),
        (lambda m: m.update(mode="bogus"), "mode"),
        (lambda m: m.update(async_aware=True, async_mode=None), "async_mode"),
        (lambda m: m.update(async_aware=False, async_mode="all"), "async_mode"),
        (lambda m: m.update(async_aware=True, fallback=True), "fallback"),
        (lambda m: m.update(blocker=True, blocker_threshold_ms=None), "threshold"),
        (lambda m: m.update(blocker=False, blocker_threshold_ms=20), "threshold"),
        (lambda m: m.update(load="   "), "load"),
        (lambda m: m.update(load=123), "load"),
        (lambda m: m.update(total_samples=-1), "total_samples"),
        (lambda m: m.update(folded=""), "folded"),
        (lambda m: m.update(folded_total=-1), "folded_total"),
    ],
)
def test_validate_c5_manifest_rejects_invalid_fields(mutate, match) -> None:
    manifest = json.loads(
        (ROOT / "fixtures" / "contracts" / "session.json").read_text(encoding="utf-8")
    )
    mutate(manifest)
    with pytest.raises(ManifestError, match=match):
        validate_c5_manifest(manifest)


def test_save_snapshot_preserves_interval_total_for_multistack_capture(tmp_path) -> None:
    root = tmp_path / "runs"
    # Three active thread/task stacks were recorded for each of two sampling intervals.
    run_dir = write_session(
        root,
        "s_20261230T100000_4001",
        folded_text=(
            "tid:1;app.py:hot:1 2\n"
            "tid:2;app.py:hot:1 2\n"
            "tid:3;app.py:hot:1 2\n"
        ),
        total_samples=2,
    )
    snapshot = save_snapshot(run_dir)
    assert snapshot.total_samples == 2
    assert snapshot.manifest["total_samples"] == 2
    assert snapshot.manifest["folded_total"] == 6
    assert snapshot.folded_total() == 6
    assert snapshot.tree()["value"] == 6
    assert load_snapshot(snapshot.root, verify=True).folded_total() == 6

    # A manifest claiming zero intervals cannot contain stacks.
    zero_total = write_session(
        root,
        "s_20261230T100000_4003",
        folded_text="tid:1;app.py:hot:1 5\n",
        total_samples=0,
    )
    with pytest.raises(SnapshotError, match="total_samples=0"):
        save_snapshot(zero_total)

    missing_binary = write_session(
        root, "s_20261230T100000_4002", folded_text="tid:1;app.py:hot:1 5\n"
    )
    (missing_binary / "samples.bin").unlink()
    with pytest.raises(SnapshotError, match="binary"):
        save_snapshot(missing_binary)


def test_load_snapshot_rejects_tampering_and_path_escape(tmp_path) -> None:
    root = tmp_path / "runs"
    session_id = "s_20261230T100000_5001"
    write_session(root, session_id, folded_text="tid:1;app.py:hot:1 5\n")
    snapshot = save_snapshot(root / session_id)
    (snapshot.root / "folded.txt").write_text("tid:1;app.py:hot:1 6\n", encoding="utf-8")
    with pytest.raises(SnapshotError, match="size mismatch"):
        load_snapshot(snapshot.root)

    manifest = json.loads((snapshot.root / "manifest.json").read_text(encoding="utf-8"))
    manifest["folded"] = "../outside.folded"
    manifest.pop("folded_bytes", None)
    manifest.pop("folded_sha256", None)
    (snapshot.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(SnapshotError, match="inside|escapes"):
        load_snapshot(snapshot.root)


def test_retention_prunes_oldest_snapshots_and_rebuilds_index(tmp_path) -> None:
    root = tmp_path / "runs"
    ids = [
        "s_20261230T100000_6001",
        "s_20261230T100001_6002",
        "s_20261230T100002_6003",
    ]
    for index, session_id in enumerate(ids):
        write_session(
            root,
            session_id,
            folded_text=f"tid:1;app.py:hot:1 {index + 1}\n",
            captured_at=f"2026-12-30T10:00:0{index}Z",
        )

    store = SnapshotStore(root, max_snapshots=2)
    for session_id in ids:
        store.save(session_id)
    listed = store.list_snapshots()
    assert [row["id"] for row in listed] == [ids[2], ids[1]]
    assert not (root / ids[0]).exists()
    with pytest.raises(SnapshotNotFound):
        store.load(ids[0])

    store.db_path.unlink()
    rebuilt = SnapshotStore(root)
    assert [row["id"] for row in rebuilt.list_snapshots()] == [ids[2], ids[1]]


def test_store_copies_external_session_and_delete_forgets_index(tmp_path) -> None:
    external = tmp_path / "elsewhere"
    session_id = "s_20261230T100000_7001"
    write_session(external, session_id, folded_text="tid:1;app.py:hot:1 4\n")
    root = tmp_path / "runs"

    store = SnapshotStore(root)
    snapshot = store.save(external / session_id)
    assert snapshot.root == root / session_id
    assert (root / session_id / "manifest.json").is_file()
    assert (external / session_id / "manifest.json").exists() is False
    assert store.load(session_id).total_samples == 4

    store.label(session_id, "B")
    assert store.list_snapshots(label="B")[0]["label"] == "B"
    store.delete(session_id)
    assert not (root / session_id).exists()
    assert store.list_snapshots() == []


def test_snapshot_api_lists_labels_loads_and_folds(tmp_path) -> None:
    root = tmp_path
    session_id = "s_20261230T100000_8001"
    write_session(root, session_id, folded_source=FIXTURE_FOLDED)
    store = SnapshotStore(root)
    store.save(session_id)
    store.label(session_id, "A")

    app = create_app(root)
    with TestClient(app) as client:
        listed = client.get("/api/snapshots")
        assert listed.status_code == 200
        assert listed.json()[0]["id"] == session_id
        assert listed.json()[0]["label"] == "A"
        assert client.get("/api/snapshots", params={"label": "A"}).json()[0]["id"] == session_id
        assert client.get("/api/snapshots", params={"label": "B"}).json() == []

        manifest = client.get(f"/api/snapshots/{session_id}")
        assert manifest.status_code == 200
        assert manifest.json()["total_samples"] == 4063
        assert manifest.json()["label"] == "A"

        tree = client.get(f"/api/snapshots/{session_id}/tree")
        assert tree.status_code == 200
        assert tree.json()["value"] == 4063
        assert "[task 30]" in json.dumps(tree.json())

        labeled = client.post(f"/api/snapshots/{session_id}/label", json={"label": "B"})
        assert labeled.status_code == 200
        assert labeled.json()["label"] == "B"
        assert client.get("/api/snapshots", params={"label": "B"}).json()[0]["id"] == session_id

        assert client.get("/api/snapshots/s_20990101T000000_1").status_code == 404
        missing_label = client.post(
            "/api/snapshots/s_20990101T000000_1/label", json={"label": "A"}
        )
        assert missing_label.status_code == 404
        assert client.get("/api/snapshots/s_20990101T000000_1/tree").status_code == 404


def test_create_snapshot_endpoint_materializes_unsaved_session(tmp_path) -> None:
    session_id = "s_20261230T100000_8002"
    write_session(tmp_path, session_id, folded_text="tid:1;app.py:hot:1 3\n")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        response = client.post(f"/api/sessions/{session_id}/snapshot")
        assert response.status_code == 200
        assert response.json()["total_samples"] == 3
        assert (tmp_path / session_id / "manifest.json").is_file()
        assert client.get("/api/snapshots").json()[0]["id"] == session_id


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


def test_cli_attach_saves_snapshot_artifacts_on_every_complete_session(tmp_path) -> None:
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(CHAOS_RUN), "--port", str(port), "--no-workers"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.perf_counter() + 15.0
        while time.perf_counter() < deadline:
            try:
                if httpx.get(f"{base}/health", timeout=0.5).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            raise AssertionError("chaos app did not become healthy")

        code = main(
            [
                "attach",
                "--port",
                str(port),
                "-d",
                "1",
                "--rate",
                "250",
                "--load",
                "fast",
                "--out",
                str(tmp_path),
            ]
        )
        assert code == 0
        run_dir = next(entry for entry in tmp_path.iterdir() if entry.is_dir())
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        source = json.loads((run_dir / "session.json").read_text(encoding="utf-8"))
        assert manifest["id"] == run_dir.name == source["id"]
        assert manifest["label"] == source["label"]
        assert manifest["total_samples"] == source["total_samples"]
        assert manifest["folded"] == "folded.txt"
        assert manifest["binary"] == "samples.bin"
        assert manifest["source_session"] == run_dir.name
        assert manifest["load"] == source["load"] == "fast"
        loaded = load_snapshot(run_dir, verify=True)
        assert manifest["folded_total"] == loaded.folded_total() >= source["total_samples"]
        assert loaded.folded_total() > 0
        assert loaded.binary_path.stat().st_size > 0
    finally:
        kill_tree(proc.pid)
