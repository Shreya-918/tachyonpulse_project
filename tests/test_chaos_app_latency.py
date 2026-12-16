"""T1.1 proof: two /block clients visibly raise /fast latency.

Spawns the real chaos target (`run.py`, workers disabled) on a free port, measures
/fast while the loop is idle, then fires two concurrent /block requests and probes
/fast from the same client during the blockage. On a healthy event loop the blocked
measurement would be a few milliseconds; here it queues behind ~100 ms of `time.sleep`.
"""
from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "targets" / "chaos_app" / "run.py"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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


def median(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


async def hammer(base: str) -> tuple[list[float], list[float]]:
    async with httpx.AsyncClient(timeout=10.0) as client:

        async def one_block() -> float:
            started = time.perf_counter()
            response = await client.get(f"{base}/block")
            assert response.status_code == 200
            return (time.perf_counter() - started) * 1000

        async def probe_fast(delay: float) -> float:
            await asyncio.sleep(delay)
            started = time.perf_counter()
            response = await client.get(f"{base}/fast")
            assert response.status_code == 200
            return (time.perf_counter() - started) * 1000

        results = await asyncio.gather(
            one_block(),
            one_block(),
            probe_fast(0.005),
            probe_fast(0.015),
            probe_fast(0.025),
        )

    blocks = [float(results[0]), float(results[1])]
    probes = [float(value) for value in results[2:]]
    return blocks, probes


def test_blocking_routes_raise_fast_latency() -> None:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, str(RUN), "--port", str(port), "--no-workers"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_healthy(base, proc)

        with httpx.Client(timeout=10.0) as client:
            idle = []
            for _ in range(5):
                started = time.perf_counter()
                assert client.get(f"{base}/fast").status_code == 200
                idle.append((time.perf_counter() - started) * 1000)

            started = time.perf_counter()
            assert client.get(f"{base}/block").status_code == 200
            single_block_ms = (time.perf_counter() - started) * 1000

        blocks, blocked_fast = asyncio.run(hammer(base))
        assert client_healthy(base)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    assert 45.0 <= single_block_ms <= 1000.0, single_block_ms
    assert min(blocks) >= 45.0, blocks
    # Two blocks on one event loop serialize: the later one waits ~2 x 50 ms.
    assert max(blocks) >= 85.0, blocks

    idle_median = median(idle)
    blocked_median = median(blocked_fast)
    assert blocked_median >= 40.0, (blocked_median, blocked_fast)
    assert blocked_median > idle_median + 30.0, (idle_median, blocked_median)


def client_healthy(base: str) -> bool:
    response = httpx.get(f"{base}/health", timeout=5.0)
    return response.status_code == 200 and response.json()["ok"] is True
