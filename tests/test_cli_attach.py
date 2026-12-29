"""T1.3 guards: `pulse attach` resolves a target and creates a C5 session on disk."""
from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "targets" / "chaos_app" / "run.py"

sys.path.insert(0, str(ROOT))
from pulse.cli import build_parser, main

SESSION_ID_RE = re.compile(r"^s_\d{8}T\d{6}_\d+$")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_healthy(base: str, proc: subprocess.Popen) -> None:
    deadline = time.perf_counter() + 15.0
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"server exited early with code {proc.returncode}")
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
def server():
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(RUN), "--port", str(port), "--no-workers"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_healthy(f"http://127.0.0.1:{port}", proc)
        yield port, proc
    finally:
        kill_tree(proc.pid)


def test_help_lists_attach_flags(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["attach", "--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--pid", "--port", "--rate", "--duration", "--mode", "--async-aware"):
        assert flag in out


def test_attach_requires_a_target() -> None:
    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args(["attach"])
    assert excinfo.value.code == 2


def test_attach_rejects_both_pid_and_port() -> None:
    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args(["attach", "--pid", "1", "--port", "80"])
    assert excinfo.value.code == 2


def test_attach_by_port_creates_session(server, tmp_path, capsys) -> None:
    port, _ = server
    args = ["attach", "--port", str(port), "-d", "1", "--rate", "250", "--out", str(tmp_path)]
    assert main(args) == 0

    directories = [entry for entry in tmp_path.iterdir() if entry.is_dir()]
    assert len(directories) == 1
    run_dir = directories[0]
    assert SESSION_ID_RE.match(run_dir.name)
    manifest = json.loads((run_dir / "session.json").read_text(encoding="utf-8"))
    assert manifest["id"] == run_dir.name
    assert manifest["duration_s"] == 1.0
    assert manifest["rate_hz"] == 250
    assert manifest["mode"] == "wall"
    assert manifest["async_aware"] is False
    assert manifest["async_mode"] is None
    assert (run_dir / "chunks").is_dir()
    assert manifest["folded"].endswith(f"{run_dir.name}/chunks/000001.folded")
    assert manifest["binary"].endswith(f"{run_dir.name}/samples.bin")
    assert manifest["status"] == "complete"
    assert manifest["total_samples"] > 0

    folded = run_dir / "chunks" / "000001.folded"
    binary = run_dir / "samples.bin"
    assert folded.stat().st_size > 0
    assert binary.stat().st_size > 0
    assert folded.read_text(encoding="utf-8").strip()

    out = capsys.readouterr().out
    assert f"session  {run_dir.name}" in out
    assert "target   pid " in out
    assert "listening on port" in out
    assert "capture  wall" in out
    assert "samples  " in out
    assert "folded   " in out
    assert "binary   " in out
    # Blocker detection is opt-in: a default attach records it as off and leaves the
    # always-created C6 file empty.
    assert manifest["blocker"] is False
    assert manifest["blocker_threshold_ms"] is None
    assert (run_dir / "blockers.jsonl").read_bytes() == b""
    assert "blocker  on" not in out


def test_attach_by_pid_creates_session(server, tmp_path) -> None:
    _, proc = server
    assert main(["attach", "--pid", str(proc.pid), "-d", "1", "--out", str(tmp_path)]) == 0

    manifests = list(tmp_path.glob("*/session.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["pid"] != 0
    assert manifest["duration_s"] == 1.0
    assert manifest["total_samples"] > 0


def test_attach_unknown_port_fails_without_creating_anything(tmp_path, capsys) -> None:
    port = free_port()
    assert main(["attach", "--port", str(port), "--out", str(tmp_path)]) == 1

    err = capsys.readouterr().err
    assert "pulse attach:" in err
    assert list(tmp_path.iterdir()) == []


def test_blocker_flags_are_opt_in_and_validated() -> None:
    defaults = build_parser().parse_args(["attach", "--pid", "1"])
    assert defaults.blocker is False
    assert defaults.blocker_threshold_ms == 20.0

    enabled = build_parser().parse_args(
        ["stream", "--pid", "1", "--blocker", "--blocker-threshold-ms", "12.5"]
    )
    assert enabled.blocker is True
    assert enabled.blocker_threshold_ms == 12.5

    with pytest.raises(SystemExit) as excinfo:
        main(["attach", "--help"])
    assert excinfo.value.code == 0
    for bad in ("0", "-5", "nan", "inf", "abc"):
        with pytest.raises(SystemExit) as excinfo:
            build_parser().parse_args(
                ["attach", "--pid", "1", "--blocker", "--blocker-threshold-ms", bad]
            )
        assert excinfo.value.code == 2


def test_attach_blocker_injection_failure_warns_but_capture_succeeds(
    server, tmp_path, monkeypatch, capsys
) -> None:
    from pulse.agent import inject as inject_module
    from pulse.agent.inject import InjectionError

    def fail(*_args, **_kwargs):
        raise InjectionError("agent refused")

    monkeypatch.setattr(inject_module, "inject_agent", fail)
    port, _ = server
    code = main(
        [
            "attach",
            "--port",
            str(port),
            "--rate",
            "250",
            "-d",
            "1",
            "--blocker",
            "--blocker-threshold-ms",
            "15",
            "--out",
            str(tmp_path),
        ]
    )
    assert code == 0

    captured = capsys.readouterr()
    assert "warning: blocker detection not enabled: agent refused" in captured.err
    assert "blocker  on" not in captured.out
    run_dir = next(tmp_path.iterdir())
    manifest = json.loads((run_dir / "session.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["total_samples"] > 0
    assert manifest["blocker"] is False
    assert manifest["blocker_threshold_ms"] is None
    assert (run_dir / "blockers.jsonl").read_bytes() == b""


def test_attach_async_flags_are_recorded(server, tmp_path) -> None:
    port, _ = server
    args = ["attach", "--port", str(port), "-d", "1", "--async-aware", "--async-mode", "all"]
    assert main([*args, "--out", str(tmp_path)]) == 0

    manifest = json.loads(next(tmp_path.glob("*/session.json")).read_text(encoding="utf-8"))
    assert manifest["async_aware"] is True
    assert manifest["async_mode"] == "all"
    assert manifest["total_samples"] > 0
