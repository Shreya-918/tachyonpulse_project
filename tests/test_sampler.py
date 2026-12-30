"""T1.4 guards: one sampler pass writes folded + binary and reports plain stats."""
from __future__ import annotations

import _remote_debugging as rd
import socket
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from profiling.sampling import CollapsedStackCollector
from profiling.sampling.binary_collector import BinaryCollector
from profiling.sampling.binary_reader import BinaryReader

import httpx
import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "targets" / "chaos_app" / "run.py"

sys.path.insert(0, str(ROOT))
from pulse.agent import pid_resolver as resolver
from pulse.agent.chunks import ChunkWriter
from pulse.agent.sampler import (
    MODE_CONSTANTS,
    Sampler,
    SamplerError,
    SamplerResult,
    _TeeCollector,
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


def test_build_result_counts_folded_lines_without_decoding(tmp_path) -> None:
    folded = tmp_path / "chunks" / "000001.folded"
    folded.parent.mkdir()
    data = b"tid:1;app.py:ok:1 2\n\n\xff\xfe bad bytes 1\r\n"
    folded.write_bytes(data)
    binary = tmp_path / "samples.bin"
    binary.write_bytes(b"x")
    sampler = Sampler(1, folded_path=folded, binary_path=binary, rate_hz=100, duration_s=1.0)
    sampler._chunks = ()
    tee = types.SimpleNamespace(stats={}, intervals=4, errors=1)
    result = sampler._build_result(tee, 1.0)  # type: ignore[arg-type]
    assert result.folded_lines == 2
    assert result.folded_bytes == len(data)
    assert result.binary_bytes == 1
    assert result.samples == 4
    assert result.errors == 1


def test_tee_collector_does_not_batch_timestamps_for_chunk_writer(tmp_path) -> None:
    class FakeBinary:
        def collect(self, frames, **kwargs) -> None:
            pass

        def collect_failed_sample(self) -> None:
            pass

    writer = ChunkWriter(tmp_path / "chunks", interval_s=1.0, rate_hz=100)
    chunk_tee = _TeeCollector(writer, FakeBinary())  # type: ignore[arg-type]
    assert chunk_tee.aggregating is False
    plain_tee = _TeeCollector(
        CollapsedStackCollector(10_000), FakeBinary()  # type: ignore[arg-type]
    )
    assert plain_tee.aggregating is True


def test_tee_collector_sanitizes_surrogate_frames_before_binary_write(tmp_path) -> None:
    location = rd.LocationInfo((1, 1, -1, -1))

    def stack(filename: str, funcname: str) -> list:
        frame = rd.FrameInfo((filename, location, funcname, None))
        thread = rd.ThreadInfo((1234, 0, [frame]))
        return [rd.InterpreterInfo((0, [thread]))]

    bad = stack("app\ud905.py", "bad\ud905func")
    good = stack("app.py", "hot")
    binary_path = tmp_path / "samples.bin"
    writer = ChunkWriter(tmp_path / "chunks", interval_s=1.0, rate_hz=1000)
    binary = BinaryCollector(str(binary_path), 1000)
    tee = _TeeCollector(writer, binary)
    tee.collect(bad)
    tee.collect(good)
    binary.export()
    assert writer.rotate_if_due(now=time.monotonic() + 2.0) is not None

    folded = next((tmp_path / "chunks").glob("*.folded")).read_text(encoding="utf-8")
    assert "app?.py:bad?func" in folded
    assert "app.py:hot" in folded
    with BinaryReader(str(binary_path)) as reader:
        assert reader.get_info()["sample_count"] == 2
        replay = CollapsedStackCollector(1000)
        assert reader.replay_samples(replay) == 2
    replayed = dict(replay.stack_counter)
    assert replayed[((("app?.py", 1, "bad?func"),), 1234)] == 1
    assert replayed[((("app.py", 1, "hot"),), 1234)] == 1


def test_rotate_loop_survives_exceptions_and_keeps_ticking() -> None:
    stop = threading.Event()
    calls: list[int] = []
    errors: list[str] = []

    class FlakyWriter:
        def rotate_if_due(self) -> None:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("bad frame")
            stop.set()

        def note_rotation_error(self, exc: BaseException) -> None:
            errors.append(str(exc))

    thread = threading.Thread(
        target=Sampler._rotate_loop,
        args=(FlakyWriter(), stop),
        daemon=True,
    )
    thread.start()
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert len(calls) == 2
    assert errors == ["bad frame"]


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
