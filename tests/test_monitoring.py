"""T0.4 guard: monitoring must separate blocking from waiting.

If PY_YIELD is dropped from the watched events, ``wait`` gets measured as ~50 ms and
this test fails — exactly the false positive the blocker detector must never have.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

SPIKES = Path(__file__).resolve().parents[1] / "spikes"
sys.path.insert(0, str(SPIKES))

import _target_blocking as target
import spike_monitoring as spike


@pytest.fixture()
def measurements() -> dict[str, list[float]]:
    monitor = spike.BlockingMonitor(
        [target.block.__code__, target.wait.__code__, target.burn.__code__]
    )
    try:
        asyncio.run(target.main())
    finally:
        monitor.close()
    return {rec.code.co_name: rec.segments_ms for rec in monitor.records()}


def test_time_sleep_is_one_long_segment(measurements: dict[str, list[float]]) -> None:
    block = measurements["block"]
    assert len(block) == 2, block
    assert all(40.0 <= ms <= 500.0 for ms in block), block


def test_await_yields_and_is_not_flagged(measurements: dict[str, list[float]]) -> None:
    wait = measurements["wait"]
    assert len(wait) == 2, wait
    assert max(wait) < 20.0, wait
