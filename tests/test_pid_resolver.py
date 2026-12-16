"""T1.2 guards: resolve the attachable PID, never the launcher.

Real processes only: the chaos app on a free port, and a supervisor that spawns it as a
child. The listener owner is the attachable target; the supervisor must be skipped.
"""
from __future__ import annotations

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
from pulse.agent import pid_resolver as resolver

SUPERVISOR_CODE = """
import subprocess, sys, time
child = subprocess.Popen(
    [sys.executable, sys.argv[1], "--port", sys.argv[2], "--no-workers"],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
time.sleep(60)
"""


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


def tree_pids(pid: int) -> set[int]:
    proc = psutil.Process(pid)
    return {proc.pid, *(child.pid for child in proc.children(recursive=True))}


def test_resolve_port_finds_the_listener(server) -> None:
    port, proc = server
    target = resolver.resolve_port(port)

    # On Windows a venv python.exe launcher spawns the base interpreter as a child, so
    # the attachable process is the listener, not necessarily the Popen PID.
    assert target.pid == resolver.listener_for_port(port).pid
    assert target.pid in tree_pids(proc.pid)
    assert target.port == port
    assert target.via == "port"
    assert target.same_executable is True
    assert target.python_version.startswith("3.15")
    assert "3.15" in target.summary()


def test_resolve_pid_walks_to_the_listening_process(server) -> None:
    port, proc = server
    target = resolver.resolve(pid=proc.pid)

    assert target.pid == resolver.listener_for_port(port).pid
    assert target.via in ("listener", "child-listener")
    assert target.port == port


def test_supervisor_is_skipped_for_its_listening_child() -> None:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    supervisor = subprocess.Popen(
        [sys.executable, "-c", SUPERVISOR_CODE, str(RUN), str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert supervisor.stdout is not None
        child_pid = int(supervisor.stdout.readline().strip())
        wait_healthy(base, supervisor)

        target = resolver.resolve_pid(supervisor.pid)
        listener_pid = resolver.listener_for_port(port).pid
        assert target.pid == listener_pid
        assert target.pid in tree_pids(child_pid)  # may be the child or its own child
        assert target.pid != supervisor.pid
        assert target.via == "child-listener"
        assert target.port == port

        # The port path and the PID path must agree on the same process.
        assert resolver.resolve_port(port).pid == listener_pid
    finally:
        kill_tree(supervisor.pid)


def test_unknown_pid_raises_target_not_found() -> None:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=10)
    with pytest.raises(resolver.TargetNotFound):
        resolver.resolve_pid(dead.pid)


def test_unused_port_raises_target_not_found() -> None:
    port = free_port()
    with pytest.raises(resolver.TargetNotFound, match="nothing is listening"):
        resolver.resolve_port(port)


def test_resolve_needs_pid_or_port() -> None:
    with pytest.raises(ValueError):
        resolver.resolve()


def test_unknown_version_is_refused_when_strict(server, monkeypatch) -> None:
    port, _ = server
    monkeypatch.setattr(resolver, "_interpreter", lambda proc: (None, False))

    with pytest.raises(resolver.UnsupportedTarget, match="cannot prove"):
        resolver.resolve_port(port)

    relaxed = resolver.resolve_port(port, strict=False)
    assert relaxed.python_version is None
    assert relaxed.same_executable is False


def test_version_from_pyvenv_reads_both_layouts(tmp_path) -> None:
    windows = tmp_path / "win"
    (windows / "Scripts").mkdir(parents=True)
    (windows / "pyvenv.cfg").write_text(
        "home = C:\\Python314\nversion = 3.14.2\n", encoding="utf-8"
    )
    assert resolver._version_from_pyvenv(windows / "Scripts" / "python.exe") == "3.14.2"

    posix = tmp_path / "posix"
    (posix / "bin").mkdir(parents=True)
    (posix / "bin" / "pyvenv.cfg").write_text(
        "version_info = 3.15.2.final.0\n", encoding="utf-8"
    )
    assert resolver._version_from_pyvenv(posix / "bin" / "python") == "3.15.2"

    assert resolver._version_from_pyvenv(tmp_path / "missing" / "python") is None


def test_version_hint_from_cmdline() -> None:
    assert resolver._version_from_cmdline(["py", "-3.15", "app.py"]) == "3.15"
    assert resolver._version_from_cmdline(["python3.15", "app.py"]) == "3.15"
    assert resolver._version_from_cmdline(["python", "app.py"]) is None


def test_version_from_runtime_dll(tmp_path) -> None:
    exe = tmp_path / "python.exe"
    (tmp_path / "python3.dll").write_bytes(b"")  # stable-ABI dll, not a version
    (tmp_path / "python314.dll").write_bytes(b"")
    assert resolver._version_from_runtime_dll(exe) == "3.14"

    (tmp_path / "python314.dll").unlink()
    (tmp_path / "python315.dll").write_bytes(b"")
    assert resolver._version_from_runtime_dll(exe) == "3.15"

    assert resolver._version_from_runtime_dll(tmp_path / "missing" / "python.exe") is None
