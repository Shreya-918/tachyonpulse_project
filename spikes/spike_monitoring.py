"""T0.4 spike — measure event-loop blocking with ``sys.monitoring`` (PEP 669).

What it proves
--------------
1. ``PY_START``/``PY_RESUME``/``PY_YIELD``/``PY_RETURN`` can time a coroutine body.
2. A ``time.sleep(0.05)`` inside ``async def`` shows up as ONE ~50 ms uninterrupted
   segment — that is what "blocking the event loop" means numerically.
3. ``await asyncio.sleep(0.05)`` takes the same 50 ms of wall time but yields almost
   immediately, so its segments stay near zero. A naive START->RETURN timer would
   report both as 50 ms and cry wolf.
4. Events are enabled per code object (``set_local_events``), so only the functions we
   care about pay the cost. This is why PEP 669 is affordable in production.

Monitoring answers **when** (how long). The sampler (T0.2/T0.3) answers **where**
(file:line). The blocker detector combines the two.

This is NOT product code. It justifies ``pulse/agent/monitor.py``.

Run:
    python spikes/spike_monitoring.py
    python spikes/spike_monitoring.py --threshold 20 --runs 3
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType

SPIKES_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SPIKES_DIR))

import _target_blocking as target

MON = sys.monitoring
TOOL_ID = MON.PROFILER_ID
EVENTS = (
    MON.events.PY_START
    | MON.events.PY_RESUME
    | MON.events.PY_YIELD
    | MON.events.PY_RETURN
    | MON.events.PY_UNWIND
)


@dataclass
class Recorder:
    code: CodeType
    label: str
    segments_ms: list[float] = field(default_factory=list)


class BlockingMonitor:
    """Times uninterrupted runs of the watched code objects.

    A segment opens on PY_START/PY_RESUME and closes on PY_YIELD/PY_RETURN/PY_UNWIND.
    Long segment = the event loop could not run = a blocker.

    It selects the functions to watch, registers the callbacks, records start times,
    computes segment durations and unregisters everything on close.
    """

    def __init__(self, codes: list[CodeType]) -> None:
        self._record = {
            code: Recorder(code, f"{Path(code.co_filename).name}:{code.co_name}") for code in codes
        }
        self._open: dict[tuple[CodeType, int], list[int]] = {}
        self._lock = threading.Lock()

        MON.use_tool_id(TOOL_ID, "tachyonpulse-t04")
        MON.register_callback(TOOL_ID, MON.events.PY_START, self._on_open)
        MON.register_callback(TOOL_ID, MON.events.PY_RESUME, self._on_open)
        MON.register_callback(TOOL_ID, MON.events.PY_YIELD, self._on_close)
        MON.register_callback(TOOL_ID, MON.events.PY_RETURN, self._on_close)
        MON.register_callback(TOOL_ID, MON.events.PY_UNWIND, self._on_close)
        for code in self._record:
            MON.set_local_events(TOOL_ID, code, EVENTS)

    def _on_open(self, code: CodeType, offset: int) -> None:
        with self._lock:
            key = (code, threading.get_ident())
            self._open.setdefault(key, []).append(time.perf_counter_ns())

    def _on_close(self, code: CodeType, *rest: object) -> None:
        # PY_YIELD/PY_RETURN/PY_UNWIND all pass extra arguments; ignore them.
        with self._lock:
            key = (code, threading.get_ident())
            stack = self._open.get(key)
            if not stack:
                return
            started = stack.pop()
            recorder = self._record.get(code)
            if recorder is not None:
                elapsed_ms = (time.perf_counter_ns() - started) / 1_000_000
                recorder.segments_ms.append(elapsed_ms)

    def records(self) -> list[Recorder]:
        return list(self._record.values())

    def close(self) -> None:
        for code in self._record:
            MON.set_local_events(TOOL_ID, code, 0)
        for event in (
            MON.events.PY_START,
            MON.events.PY_RESUME,
            MON.events.PY_YIELD,
            MON.events.PY_RETURN,
            MON.events.PY_UNWIND,
        ):
            MON.register_callback(TOOL_ID, event, None)
        MON.free_tool_id(TOOL_ID)


def main() -> int:
    parser = argparse.ArgumentParser(description="T0.4: sys.monitoring blocker timing spike")
    parser.add_argument("--threshold", type=float, default=20.0, help="blocker threshold in ms")
    parser.add_argument("--runs", type=int, default=1, help="repeat the target N times")
    args = parser.parse_args()

    codes = [target.block.__code__, target.wait.__code__, target.burn.__code__]
    monitor = BlockingMonitor(codes)
    print(f"[mon] tool id {TOOL_ID}, per-code events: START/RESUME/YIELD/RETURN/UNWIND")
    print(f"[mon] watching: {', '.join(rec.label for rec in monitor.records())}")
    print(f"[mon] running target {args.runs}x ...")

    try:
        for _ in range(args.runs):
            asyncio.run(target.main())
    finally:
        monitor.close()

    records = monitor.records()
    print()
    print(f"{'function':<32}{'segments':>9}{'total ms':>10}{'max ms':>9}")
    for rec in records:
        if not rec.segments_ms:
            print(f"{rec.label:<32}{0:>9}{0.0:>10.1f}{0.0:>9.1f}")
            continue
        print(
            f"{rec.label:<32}{len(rec.segments_ms):>9}"
            f"{sum(rec.segments_ms):>10.1f}{max(rec.segments_ms):>9.1f}"
        )

    by_name = {rec.code.co_name: rec for rec in records}
    block_segments = by_name["block"].segments_ms
    wait_segments = by_name["wait"].segments_ms
    alerts = [ms for ms in block_segments if ms >= args.threshold]

    print()
    print(f"[mon] threshold = {args.threshold:.1f} ms -> {len(alerts)} blocking segment(s)")
    for ms in alerts:
        print(f"        block {ms:.1f} ms  (file:line comes from the sampler, not monitoring)")

    block_max = max(block_segments, default=0.0)
    wait_max = max(wait_segments, default=0.0)
    ok = (
        len(block_segments) == 2 * args.runs
        and 40.0 <= block_max <= 500.0
        and wait_max < args.threshold
    )

    print()
    if ok:
        print(
            f"RESULT: PASS - time.sleep(50 ms) measured at {block_max:.1f} ms; "
            f"await asyncio.sleep never exceeded {wait_max:.1f} ms"
        )
    else:
        print(
            f"RESULT: FAIL - block_max={block_max:.1f} ms, wait_max={wait_max:.1f} ms, "
            f"segments={len(block_segments)} (expected {2 * args.runs})"
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
