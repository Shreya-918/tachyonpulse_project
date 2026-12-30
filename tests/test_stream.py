"""T1.4b guards: rolling chunk files (C1/C2) and C7 metadata for `pulse stream`."""
from __future__ import annotations

import _remote_debugging as rd
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from profiling.sampling.binary_reader import BinaryReader

import httpx
import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "targets" / "chaos_app" / "run.py"

sys.path.insert(0, str(ROOT))
from pulse.agent.chunks import ChunkWriter, _sanitize_text, _write_folded
from pulse.cli import main

C7_FIELDS = {
    "seq",
    "ts_ns",
    "samples",
    "errors",
    "rate_hz",
    "async_aware",
    "fallback",
}


def fake_stack() -> list:
    location = rd.LocationInfo((1, 1, -1, -1))
    frame = rd.FrameInfo(("app.py", location, "hot", None))
    thread = rd.ThreadInfo((1234, 0, [frame]))
    return [rd.InterpreterInfo((0, [thread]))]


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
        yield port, base
    finally:
        kill_tree(proc.pid)


def read_folded_total(path: Path) -> tuple[int, int]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    total = 0
    for line in lines:
        stack, count = line.rsplit(" ", 1)
        assert stack.startswith("tid:")
        total += int(count)
    return len(lines), total


def test_chunk_writer_rotates_on_the_clock(tmp_path) -> None:
    writer = ChunkWriter(
        tmp_path / "chunks",
        interval_s=1.0,
        rate_hz=1000,
        async_aware=True,
    )
    writer.collect(fake_stack(), timestamps_us=[1, 2, 3])
    assert writer.rotate_if_due(now=time.monotonic() + 0.5) is None

    first = writer.rotate_if_due(now=time.monotonic() + 1.5)
    assert first is not None
    assert first.seq == 1
    assert first.samples == 3
    assert first.errors == 0
    assert first.rate_hz == 1000
    assert first.async_aware is True
    assert first.fallback is False
    assert first.ts_ns > 0
    assert first.folded_path.name == "000001.folded"
    assert first.meta_path.name == "000001.json"
    assert read_folded_total(first.folded_path) == (1, 3)
    assert "app.py:hot:1 3" in first.folded_path.read_text(encoding="utf-8")

    writer.collect_failed_sample()
    writer.collect(fake_stack(), timestamps_us=[4, 5])
    assert writer.export() is True
    assert writer.export() is False
    assert len(writer.chunks) == 2

    second = writer.chunks[1]
    assert second.seq == 2
    assert second.samples == 2
    assert second.errors == 1
    assert second.meta_path.name == "000002.json"
    assert read_folded_total(second.folded_path) == (1, 2)

    meta = json.loads(second.meta_path.read_text(encoding="utf-8"))
    assert C7_FIELDS <= set(meta)
    assert meta["seq"] == 2
    assert meta["samples"] == 2
    assert meta["errors"] == 1
    assert meta["async_aware"] is True
    assert meta["fallback"] is False
    assert not list((tmp_path / "chunks").glob("*.tmp"))


def test_chunk_writer_skips_empty_windows(tmp_path) -> None:
    writer = ChunkWriter(tmp_path / "chunks", interval_s=0.1, rate_hz=500)
    assert writer.rotate_if_due(now=time.monotonic() + 1.0) is None
    assert writer.export() is False
    assert list((tmp_path / "chunks").iterdir()) == []

    with pytest.raises(ValueError):
        ChunkWriter(tmp_path / "chunks", interval_s=0, rate_hz=500)


def test_write_folded_sanitizes_invalid_utf8_and_control_chars(tmp_path) -> None:
    class FakeCollector:
        def __init__(self) -> None:
            self.stack_counter = {
                ((("~", 0, "<task>\udcf9"), ("app.py", 0, "bad\n;name")), 7): 2,
                ((("app.py", 0, "ok"),), 7): 3,
            }

    path = tmp_path / "000001.folded"
    _write_folded(FakeCollector(), path)  # type: ignore[arg-type]
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    assert "\r" not in text
    lines = [line for line in text.split("\n") if line]
    assert len(lines) == 2
    assert sum(int(line.rsplit(" ", 1)[1]) for line in lines) == 5
    assert "?" in text
    # Extra separators from garbage names must not create extra frames/lines.
    for line in lines:
        stack, count = line.rsplit(" ", 1)
        assert stack.startswith("tid:7;")
        assert all(frame for frame in stack.split(";"))
        assert int(count) > 0


def test_sanitize_text_defeats_hostile_str_subclass(tmp_path) -> None:
    class Hostile(str):
        def __str__(self):
            return self

        def encode(self, *args, **kwargs):
            return b"\xfd\xfe"

    assert _sanitize_text(Hostile("ok;bad\n")) == "ok?bad?"

    class FakeCollector:
        def __init__(self) -> None:
            self.stack_counter = {
                ((("app.py", 0, Hostile("evil;name")),), Hostile("7")): 1,
            }

    path = tmp_path / "hostile.folded"
    _write_folded(FakeCollector(), path)  # type: ignore[arg-type]
    text = path.read_bytes().decode("utf-8")
    assert "tid:7;app.py:evil?name:0 1" in text


def test_chunk_writer_recovers_from_rotation_failure(tmp_path, monkeypatch) -> None:
    import pulse.agent.chunks as chunks_module

    original = chunks_module._write_folded
    calls = {"count": 0}

    def flaky(collector, path):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("transient write failure")
        return original(collector, path)

    monkeypatch.setattr(chunks_module, "_write_folded", flaky)
    writer = ChunkWriter(tmp_path / "chunks", interval_s=1.0, rate_hz=100)
    writer.collect(fake_stack(), timestamps_us=[1, 2])
    now = time.monotonic()
    assert writer.rotate_if_due(now=now + 2.0) is None
    assert writer.rotation_failures == 1
    assert "OSError" in (writer.last_rotation_error or "")
    assert writer.chunks == ()
    assert not list((tmp_path / "chunks").glob("*.folded"))

    first = writer.rotate_if_due(now=now + 2.1)
    assert first is not None
    assert first.seq == 1
    assert first.samples == 2
    assert writer.rotation_failures == 1
    assert not list((tmp_path / "chunks").glob("*.tmp"))


def test_chunk_writer_drops_poisoned_window_after_three_failures(tmp_path, monkeypatch) -> None:
    import pulse.agent.chunks as chunks_module

    original = chunks_module._write_folded
    calls = {"count": 0}

    def poisoned(collector, path):
        calls["count"] += 1
        if calls["count"] <= 3:
            raise OSError("persistent failure")
        return original(collector, path)

    monkeypatch.setattr(chunks_module, "_write_folded", poisoned)
    writer = ChunkWriter(tmp_path / "chunks", interval_s=1.0, rate_hz=100)
    writer.collect(fake_stack(), timestamps_us=[1, 2])
    now = time.monotonic()
    for offset in (2.0, 2.1, 2.2):
        assert writer.rotate_if_due(now=now + offset) is None
    assert writer.rotation_failures == 3

    # The poisoned window was reset at now+2.2; a fresh 1s window writes seq 1.
    writer.collect(fake_stack(), timestamps_us=[3])
    assert writer.rotate_if_due(now=now + 2.9) is None
    first = writer.rotate_if_due(now=now + 4.0)
    assert first is not None
    assert first.seq == 1
    assert first.samples == 1
    assert sorted(p.name for p in (tmp_path / "chunks").iterdir()) == [
        "000001.folded",
        "000001.json",
    ]


def test_stream_cli_writes_chunks_and_manifest(server, tmp_path, capsys) -> None:
    port, base = server
    traffic = Traffic(base)
    traffic.start()
    try:
        result = main(
            [
                "stream",
                "--port",
                str(port),
                "-d",
                "3.2",
                "--interval",
                "1",
                "--rate",
                "500",
                "--out",
                str(tmp_path),
            ]
        )
    finally:
        traffic.stop()
    assert result == 0

    run_dir = next(entry for entry in tmp_path.iterdir() if entry.is_dir())
    manifest = json.loads((run_dir / "session.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["total_samples"] > 0
    assert manifest["duration_s"] == 3.2
    assert manifest["folded"].endswith(f"{run_dir.name}/chunks/000001.folded")

    chunks = sorted((run_dir / "chunks").glob("*.folded"))
    metas = sorted((run_dir / "chunks").glob("*.json"))
    assert len(chunks) >= 2
    assert len(chunks) == len(metas)

    total_samples = 0
    for index, (folded, meta_path) in enumerate(zip(chunks, metas), start=1):
        assert folded.name == f"{index:06d}.folded"
        assert meta_path.name == f"{index:06d}.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert C7_FIELDS <= set(meta)
        assert meta["seq"] == index
        assert meta["samples"] > 0
        assert meta["rate_hz"] == 500
        assert meta["async_aware"] is False
        assert meta["fallback"] is False
        assert meta["ts_ns"] > 0
        lines, count = read_folded_total(folded)
        assert lines > 0
        assert count >= meta["samples"]
        total_samples += meta["samples"]

    assert manifest["total_samples"] >= total_samples
    binary = run_dir / "samples.bin"
    assert binary.stat().st_size > 0
    with BinaryReader(str(binary)) as reader:
        assert reader.get_info()["sample_count"] > 0

    out = capsys.readouterr().out
    assert "chunks   " in out
    assert "capture  wall" in out


def test_stream_requires_a_target() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["stream"])
    assert excinfo.value.code == 2


def test_stream_unknown_port_fails_without_creating_anything(tmp_path, capsys) -> None:
    port = free_port()
    assert main(["stream", "--port", str(port), "--out", str(tmp_path)]) == 1
    assert "pulse stream:" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
