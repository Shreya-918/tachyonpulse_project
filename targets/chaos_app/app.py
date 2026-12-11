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


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/fast")
async def fast() -> dict[str, int]:
    return {"value": sum(i * i for i in range(100))}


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
