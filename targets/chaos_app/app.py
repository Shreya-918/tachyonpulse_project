"""Chaos target: a deliberately unhealthy FastAPI service.

Used by the T0.3 async spike and later by the blocker, diff and hung demos.
Never "fix" these faults — they are the test fixtures for the profiler.
"""
from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI

app = FastAPI(title="TachyonPulse chaos target")


@app.get("/block")
async def block() -> dict[str, int]:
    time.sleep(0.05)  # noqa: ASYNC251 - the deliberate event-loop blocker
    return {"slept_ms": 50}


# ---------------------------------------------------------------------------
# Everything below /block stays below it on purpose: `docs/contracts.md` and the
# T0.3 fixture pin the blocking frame to app.py:block:18.
# ---------------------------------------------------------------------------

import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

WORKER_COUNT = 2
WORKER_BURN_ROUNDS = 40_000
WORKER_PAUSE_S = 0.02


@app.get("/health")
async def health() -> dict[str, bool | str]:
    return {"ok": True, "status": "ok"}


def _fast_baseline() -> int:
    return sum(i * i for i in range(100))


def _slow_hotspot(rounds: int = 40_000) -> int:
    """The deliberate regression: `CHAOS_VARIANT=slow` makes /fast call this."""
    total = 0
    for i in range(rounds):
        total += (i * 3) % 11
    return total


def _variant() -> str:
    return os.environ.get("CHAOS_VARIANT", "normal").strip().lower()


@app.get("/fast")
async def fast() -> dict[str, int]:
    value = _fast_baseline()
    if _variant() == "slow":
        value += _slow_hotspot()
    return {"value": value}


_workers: list[threading.Thread] = []
_workers_stop = threading.Event()
_workers_lock = threading.Lock()


def _worker_burn(rounds: int) -> int:
    total = 0
    for i in range(rounds):
        total += (i * 5) % 13
    return total


def _worker_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        _worker_burn(WORKER_BURN_ROUNDS)
        stop.wait(WORKER_PAUSE_S)


def start_workers() -> list[threading.Thread]:
    """Start the CPU-burning daemon threads; idempotent, `CHAOS_WORKERS=0` disables."""
    with _workers_lock:
        if _workers:
            return list(_workers)
        if os.environ.get("CHAOS_WORKERS", "1").strip() == "0":
            return []
        _workers_stop.clear()
        for index in range(WORKER_COUNT):
            thread = threading.Thread(
                target=_worker_loop,
                args=(_workers_stop,),
                name=f"chaos-worker-{index}",
                daemon=True,
            )
            thread.start()
            _workers.append(thread)
        return list(_workers)


def stop_workers(timeout: float = 2.0) -> None:
    with _workers_lock:
        _workers_stop.set()
        for thread in _workers:
            thread.join(timeout)
        _workers.clear()


def running_workers() -> list[str]:
    with _workers_lock:
        return [thread.name for thread in _workers if thread.is_alive()]


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    start_workers()
    try:
        yield
    finally:
        stop_workers()


# `app = FastAPI(...)` sits above the line-18 pin, so attach the lifespan here.
app.router.lifespan_context = _lifespan


@app.get("/wait")
async def wait() -> dict[str, int]:
    await asyncio.sleep(0.05)
    return {"waited_ms": 50}


def _burn(depth: int, n: int = 20_000) -> int:
    """Nested pure-Python work so the flamegraph has depth."""
    total = 0
    for i in range(n):
        total += (i * i) % 7
    if depth:
        total += _burn(depth - 1, n // 2)
    return total


@app.get("/cpu")
def cpu() -> dict[str, int]:
    # sync def: FastAPI runs this in its threadpool, which is the point.
    return {"value": _burn(6)}


_LEAK: list[bytes] = []


@app.get("/leak")
async def leak() -> dict[str, int]:
    _LEAK.append(b"x" * 10_000)
    return {"bytes": len(_LEAK) * 10_000}
