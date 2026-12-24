"""T2.1 guards: event-loop preflight probe and async-aware auto-fallback."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]
CHAOS_RUN = ROOT / "targets" / "chaos_app" / "run.py"

sys.path.insert(0, str(ROOT))
from pulse.agent import sampler as sampler_module
from pulse.agent.pid_resolver import resolve
from pulse.agent.probe import EventLoopProbeResult, probe_event_loop
from pulse.agent.sampler import Sampler
from pulse.cli import main

PURE_THREAD_TARGET = """\
import os
import threading
import time


def burn():
    total = 0
    while True:
        for i in range(5000):
            total += (i * 7) % 13


def main():
    threading.Thread(target=burn, name="burn-worker", daemon=True).start()
    print(f"READY {os.getpid()}", flush=True)
    while True:
        time.sleep(0.02)


if __name__ == "__main__":
    main()
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_healthy(base: str, proc: subprocess.Popen) -> None:
    deadline = time.perf_counter() + 15.0
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"target exited early with code {proc.returncode}")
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


@pytest.fixture(scope="module")
def chaos():
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(CHAOS_RUN), "--port", str(port), "--no-workers"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_healthy(f"http://127.0.0.1:{port}", proc)
        yield resolve(port=port).pid, port
    finally:
        kill_tree(proc.pid)


@pytest.fixture(scope="module")
def pure_thread(tmp_path_factory):
    script = tmp_path_factory.mktemp("pure_thread") / "target.py"
    script.write_text(PURE_THREAD_TARGET, encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line.startswith("READY "), line
    try:
        yield int(line.split()[1])
    finally:
        kill_tree(proc.pid)


def test_probe_finds_running_loop_on_asyncio_target(chaos) -> None:
    pid, _ = chaos
    result = probe_event_loop(pid, timeout_s=5.0)
    assert result.error is None
    assert result.pid == pid
    assert result.running_loop is True
    assert result.tasks >= 1
    assert result.loop_type
    assert result.usable is True
    assert result.latency_ms > 0
    assert "task(s)" in result.summary()


def test_attach_async_aware_on_asyncio_target_has_task_frames(
    chaos, tmp_path, capsys
) -> None:
    pid, port = chaos
    stop = threading.Event()

    def traffic() -> None:
        with httpx.Client(timeout=2.0) as client:
            while not stop.is_set():
                try:
                    client.get(f"http://127.0.0.1:{port}/block")
                except httpx.HTTPError:
                    time.sleep(0.01)

    worker = threading.Thread(target=traffic, daemon=True)
    worker.start()
    try:
        result = main(
            [
                "attach",
                "--pid",
                str(pid),
                "--async-aware",
                "--async-mode",
                "running",
                "--duration",
                "2.0",
                "--rate",
                "500",
                "--out",
                str(tmp_path),
            ]
        )
    finally:
        stop.set()
        worker.join(timeout=5.0)

    assert result == 0
    captured = capsys.readouterr()
    assert "falling back" not in captured.err
    assert "async-aware running" in captured.out

    run_dir = next(entry for entry in tmp_path.iterdir() if entry.is_dir())
    manifest = json.loads((run_dir / "session.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["total_samples"] > 0
    assert manifest["async_aware"] is True
    assert manifest["async_mode"] == "running"
    assert manifest["fallback"] is False

    stacks = []
    for folded in sorted((run_dir / "chunks").glob("*.folded")):
        for line in folded.read_text(encoding="utf-8").splitlines():
            if line.strip():
                stacks.append(line.rsplit(" ", 1)[0])
    assert stacks
    assert any("<task>" in stack for stack in stacks), stacks[:5]
    assert any("app.py:block:18" in stack for stack in stacks)

    for meta_path in sorted((run_dir / "chunks").glob("*.json")):
        chunk = json.loads(meta_path.read_text(encoding="utf-8"))
        assert chunk["async_aware"] is True
        assert chunk["fallback"] is False

    binary = run_dir / "samples.bin"
    assert binary.stat().st_size > 0


def test_probe_reports_no_loop_on_pure_thread_target(pure_thread) -> None:
    result = probe_event_loop(pure_thread, timeout_s=5.0)
    assert result.error is None
    assert result.pid == pure_thread
    assert result.running_loop is False
    assert result.tasks == 0
    assert result.usable is False
    assert "no running asyncio loop" in result.summary()


def test_preflight_keeps_async_and_falls_back_without_loop(monkeypatch, tmp_path, capsys) -> None:
    base = {
        "folded_path": tmp_path / "a.folded",
        "binary_path": tmp_path / "a.bin",
        "async_aware": True,
        "all_threads": False,
        "async_mode": "all",
    }

    monkeypatch.setattr(
        sampler_module,
        "probe_event_loop",
        lambda pid, timeout_s: EventLoopProbeResult(
            pid=pid, running_loop=True, tasks=2, loop_type="SelectorEventLoop"
        ),
    )
    usable = Sampler(4242, **base)
    usable._preflight_async()
    assert usable.async_aware is True
    assert usable.async_mode == "all"
    assert usable.all_threads is False
    assert usable.fallback is False
    assert usable._async_argument == "all"
    assert capsys.readouterr().err == ""

    def no_loop(pid, timeout_s):
        return EventLoopProbeResult(pid=pid, running_loop=False, tasks=0)

    monkeypatch.setattr(sampler_module, "probe_event_loop", no_loop)
    fallback = Sampler(4242, **base)
    fallback._preflight_async()
    assert fallback.async_aware is False
    assert fallback.async_mode is None
    assert fallback.all_threads is True
    assert fallback.fallback is True
    assert fallback._async_argument is False
    assert "falling back to thread sampling" in capsys.readouterr().err
    assert not (fallback.async_aware and fallback.all_threads)


def test_stream_async_aware_falls_back_to_threads(pure_thread, tmp_path, capsys) -> None:
    result = main(
        [
            "stream",
            "--pid",
            str(pure_thread),
            "--async-aware",
            "--async-mode",
            "all",
            "--duration",
            "1.2",
            "--interval",
            "0.6",
            "--rate",
            "250",
            "--out",
            str(tmp_path),
        ]
    )
    assert result == 0
    captured = capsys.readouterr()
    assert "falling back to thread sampling" in captured.err
    assert "fallback thread sampling was used" in captured.out

    run_dir = next(entry for entry in tmp_path.iterdir() if entry.is_dir())
    manifest = json.loads((run_dir / "session.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["total_samples"] > 0
    assert manifest["async_aware"] is False
    assert manifest["async_mode"] is None
    assert manifest["fallback"] is True

    folded_files = sorted((run_dir / "chunks").glob("*.folded"))
    meta_files = sorted((run_dir / "chunks").glob("*.json"))
    assert folded_files and len(folded_files) == len(meta_files)

    total_samples = 0
    for path in folded_files:
        for line in path.read_text(encoding="utf-8").splitlines():
            stack, count = line.rsplit(" ", 1)
            assert stack.startswith("tid:")
            total_samples += int(count)
    assert total_samples > 0

    for path in meta_files:
        meta = json.loads(path.read_text(encoding="utf-8"))
        assert meta["samples"] > 0
        assert meta["async_aware"] is False
        assert meta["fallback"] is True

    binary = run_dir / "samples.bin"
    assert binary.stat().st_size > 0
