"""T0.2 spike - prove we can attach to a live process and capture stacks.

What it does
------------
1. Starts a busy-loop target (or uses a PID you pass with --pid).
2. Attaches the Python 3.15 statistical sampler to it for N seconds.
3. Writes a folded-stack file and verifies it actually contains our functions.

This is NOT product code. It is the experiment that justifies the design of
``pulse/agent/sampler.py``. Run it:

    python spikes/spike_attach.py --duration 3

Expected: two hot functions appear (main thread and worker thread) and
``runs/spike_attach/busy.folded`` contains thousands of samples.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path
from profiling.sampling import CollapsedStackCollector
from profiling.sampling.sample import PROFILING_MODE_WALL, SampleProfiler

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "spikes" / "_target_busy.py"
DEFAULT_OUT = ROOT / "runs" / "spike_attach" / "busy.folded"


def start_target() -> tuple[subprocess.Popen, int]:
    """Start the busy target and wait until it prints READY <pid>."""
    proc = subprocess.Popen(
        [sys.executable, str(TARGET)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None

    deadline = time.time() + 10
    while time.time() < deadline:
        line = proc.stdout.readline()
        if line.startswith("READY "):
            return proc, int(line.split()[1])
        if proc.poll() is not None:
            err = proc.stderr.read() if proc.stderr else ""
            raise SystemExit(f"target exited before READY:\n{err}")

    proc.kill()
    raise SystemExit("target did not become ready within 10 seconds")


def read_folded(path: Path) -> list[tuple[str, int]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        stack, count = line.rsplit(" ", 1)
        rows.append((stack, int(count)))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="T0.2: attach spike")
    parser.add_argument("--pid", type=int, default=None, help="profile this PID instead of spawning one")
    parser.add_argument("--duration", type=float, default=3.0)
    parser.add_argument("--rate", type=int, default=1000, help="samples per second")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--no-all-threads", action="store_true")
    args = parser.parse_args()

    proc: subprocess.Popen | None = None
    pid = args.pid
    if pid is None:
        proc, pid = start_target()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    interval_usec = max(1, 1_000_000 // args.rate)

    print(f"[spike] target pid = {pid}")
    print(f"[spike] rate = {args.rate} Hz ({interval_usec} us), duration = {args.duration}s")

    try:
        profiler = SampleProfiler(
            pid,
            interval_usec,
            not args.no_all_threads,
            mode=PROFILING_MODE_WALL,
        )
        collector = CollapsedStackCollector(interval_usec)
        profiler.sample(collector, args.duration)
        collector.export(str(out))
        captured = profiler.total_samples
    finally:
        if proc is not None:
            proc.kill()
            proc.wait(timeout=5)

    if not out.exists():
        print(f"FAIL: {out} was not written", file=sys.stderr)
        return 1

    rows = read_folded(out)
    total = sum(count for _, count in rows)
    frames = {part.rsplit(":", 2)[1] for stack, _ in rows for part in stack.split(";") if ":" in part}

    print()
    print(f"[spike] folded file : {out}")
    print(f"[spike] unique stacks: {len(rows)}")
    print(f"[spike] thread-samples: {total} (profiler intervals: {captured})")
    if captured and total > captured * 1.5:
        print(
            "        note: with --all-threads each interval yields one sample per thread, so\n"
            "        the folded total is intervals x sampled threads. Compare per-thread totals."
        )
    print("[spike] hottest stacks:")
    for stack, count in sorted(rows, key=lambda r: -r[1])[:5]:
        short = stack if len(stack) <= 110 else "..." + stack[-107:]
        print(f"    {count:6d}  {short}")

    ok = True
    if total == 0:
        print("FAIL: no samples captured", file=sys.stderr)
        ok = False
    if "spike_hot_main" not in frames:
        print("FAIL: main-thread hot function was never sampled", file=sys.stderr)
        ok = False
    if not args.no_all_threads and "spike_hot_thread" not in frames:
        print("FAIL: worker-thread hot function was never sampled", file=sys.stderr)
        ok = False

    print()
    if ok:
        scope = "main thread only" if args.no_all_threads else "main + worker threads"
        print(f"RESULT: PASS - attach works ({scope})")
    else:
        print("RESULT: FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
