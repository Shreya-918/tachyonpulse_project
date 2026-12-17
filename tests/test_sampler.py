"""T1.4 guards: one sampler pass writes folded + binary and reports plain stats."""
from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from profiling.sampling import CollapsedStackCollector
from profiling.sampling.binary_reader import BinaryReader

import httpx
import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "targets" / "chaos_app" / "run.py"

sys.path.insert(0, str(ROOT))
from pulse.agent import pid_resolver as resolver
from pulse.agent.sampler import (
    MODE_CONSTANTS,
    Sampler,
    SamplerError,
    SamplerResult,
    interval_usec_for,
)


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
        base = f"http://127.0.0.1:{port}"
        wait_healthy(base, proc)
        yield port, base, proc
    finally:
        kill_tree(proc.pid)


class Traffic(threading.Thread):
    def __init__(self, base: str) -> None:
        super().__init__(daemon=True)
        self.base = base
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            for path in ("/block", "/cpu", "/fast"):
                if self._stop.is_set():
                    return
                try:
                    httpx.get(self.base + path, timeout=2)
                except httpx.HTTPError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        self.join(timeout=5)


def target_pid(port: int) -> int:
    return resolver.resolve_port(port).pid


def test_interval_and_mode_validation() -> None:
    assert interval_usec_for(1000) == 1000
    assert interval_usec_for(250) == 4000
    assert interval_usec_for(1_000_001) == 1
    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            interval_usec_for(bad)  # type: ignore[arg-type]

    assert MODE_CONSTANTS["wall"] == 0
    assert MODE_CONSTANTS["cpu"] == 1
    assert MODE_CONSTANTS["gil"] == 2
    assert MODE_CONSTANTS["exception"] == 4


def test_constructor_validation(tmp_path) -> None:
    base = {
        "folded_path": tmp_path / "a.folded",
        "binary_path": tmp_path / "a.bin",
    }
    with pytest.raises(ValueError, match="cannot be combined"):
        Sampler(1, all_threads=True, async_aware=True, **base)
    with pytest.raises(ValueError, match="mode"):
        Sampler(1, mode="bogus", **base)
    with pytest.raises(ValueError, match="async_mode"):
        Sampler(1, async_aware=True, all_threads=False, async_mode="bogus", **base)
    with pytest.raises(ValueError, match="mode='wall'"):
        Sampler(1, async_aware=True, all_threads=False, mode="cpu", **base)
    with pytest.raises(ValueError, match="native"):
        Sampler(1, async_aware=True, all_threads=False, native=True, **base)
    with pytest.raises(ValueError, match="gc=True"):
        Sampler(1, async_aware=True, all_threads=False, gc=False, **base)
    with pytest.raises(ValueError, match="duration_s"):
        Sampler(1, duration_s=0, **base)
    with pytest.raises(ValueError, match="pid"):
        Sampler(0, **base)
    with pytest.raises(ValueError, match="different"):
        Sampler(1, folded_path=tmp_path / "same", binary_path=tmp_path / "same")


def test_thread_sampling_writes_both_outputs(server, tmp_path) -> None:
    port, base, _ = server
    traffic = Traffic(base)
    traffic.start()
    folded = tmp_path / "chunks" / "000001.folded"
    binary = tmp_path / "samples.bin"
    try:
        sampler = Sampler(
            target_pid(port),
            folded_path=folded,
            binary_path=binary,
            rate_hz=500,
            mode="wall",
            all_threads=True,
            duration_s=1.2,
        )
        result = sampler.run()
    finally:
        traffic.stop()

    assert isinstance(result, SamplerResult)
    assert result.samples > 200
    assert result.errors >= 0
    assert result.error_rate_pct < 50.0
    assert 0.8 <= result.duration_s <= 3.0
    assert result.async_aware is False
    assert result.async_mode is None
    assert result.all_threads is True
    assert result.folded_path == folded
    assert result.binary_path == binary
    assert folded.exists() and folded.stat().st_size > 0
    assert binary.exists() and binary.stat().st_size > 0
    assert result.folded_lines > 0
    assert result.folded_bytes == folded.stat().st_size
    assert result.binary_bytes == binary.stat().st_size

    text = folded.read_text(encoding="utf-8")
    assert "app.py:" in text
    for line in text.splitlines():
        stack, count = line.rsplit(" ", 1)
        assert stack.startswith("tid:")
        assert int(count) > 0

    with BinaryReader(str(binary)) as reader:
        info = reader.get_info()
    assert info["sample_count"] > 0
    assert info["mode"] == MODE_CONSTANTS["wall"]
    assert info["capture_config"]["all_threads"] is True

    summary = result.summary()
    assert "wall · all threads · 500 Hz" in summary
    assert str(folded) in summary
    assert str(binary) in summary


def test_start_and_stop_control_an_open_ended_capture(server, tmp_path) -> None:
    port, _, _ = server
    sampler = Sampler(
        target_pid(port),
        folded_path=tmp_path / "open.folded",
        binary_path=tmp_path / "open.bin",
        rate_hz=250,
        duration_s=None,
    )
    sampler.start()
    try:
        time.sleep(0.8)
        result = sampler.stop()
    finally:
        if sampler._thread is not None and sampler._thread.is_alive():
            sampler._thread.join(timeout=5)

    assert result.samples > 50
    assert result.duration_s >= 0.5
    assert result.folded_lines > 0
    assert result.binary_bytes > 0
    with pytest.raises(SamplerError):
        sampler.stop()


def test_async_aware_sampling_captures_tasks(server, tmp_path) -> None:
    port, base, _ = server
    traffic = Traffic(base)
    traffic.start()
    try:
        sampler = Sampler(
            target_pid(port),
            folded_path=tmp_path / "async.folded",
            binary_path=tmp_path / "async.bin",
            rate_hz=500,
            all_threads=False,
            async_aware=True,
            async_mode="running",
            duration_s=2.0,
        )
        result = sampler.run()
    finally:
        traffic.stop()

    assert result.async_aware is True
    assert result.async_mode == "running"
    assert result.samples > 50
    assert result.error_rate_pct < 50.0
    text = result.folded_path.read_text(encoding="utf-8")
    assert "<task>:" in text
    assert "app.py:block:18" in text
    assert result.binary_bytes > 0
    with BinaryReader(str(result.binary_path)) as reader:
        info = reader.get_info()
        assert info["sample_count"] > 0
        replay = CollapsedStackCollector(result.interval_usec)
        assert reader.replay_samples(replay) == info["sample_count"]
    replay_path = tmp_path / "async.replay.folded"
    replay.export(str(replay_path))
    assert "<task>:" in replay_path.read_text(encoding="utf-8")


def test_dead_pid_raises_sampler_error(tmp_path) -> None:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=10)

    sampler = Sampler(
        dead.pid,
        folded_path=tmp_path / "dead.folded",
        binary_path=tmp_path / "dead.bin",
        duration_s=0.5,
    )
    with pytest.raises(SamplerError):
        sampler.run()
    assert not (tmp_path / "dead.folded").exists()
    assert not (tmp_path / "dead.bin").exists()
