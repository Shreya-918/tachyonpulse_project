"""Async target used by spike_monitoring.py (T0.4).

Two coroutines, same 50 ms, opposite behaviour:

* ``block`` calls ``time.sleep``  -> the whole event loop is frozen for 50 ms.
* ``wait``  awaits ``asyncio.sleep`` -> the loop keeps running; the coroutine suspends.

Plus ``burn``: ordinary CPU work, used to show a non-blocking segment.

Run it directly to see it work (no profiler needed):

    python spikes/_target_blocking.py
"""
from __future__ import annotations

import asyncio
import time

BLOCK_SECONDS = 0.05
BURN_ITERATIONS = 40_000


def burn(n: int = BURN_ITERATIONS) -> int:
    """Plain synchronous CPU work (one uninterrupted segment)."""
    total = 0
    for i in range(n):
        total += (i * i) % 7
    return total


async def block() -> int:
    """BAD: freezes the event loop for 50 ms."""
    time.sleep(BLOCK_SECONDS)  # noqa: ASYNC251 - the fault under test
    return 50


async def wait() -> int:
    """GOOD: yields the loop for 50 ms."""
    await asyncio.sleep(BLOCK_SECONDS)
    return 50


async def main() -> None:
    await block()
    await wait()
    await block()
    burn()


if __name__ == "__main__":
    asyncio.run(main())
    print("target finished")
