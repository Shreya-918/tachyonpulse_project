"""T0.3 spike — async-aware attach to a real FastAPI app.

What it proves
--------------
1. A third-party FastAPI/uvicorn process can be profiled with task-aware stacks.
2. The PID that accepts the attach is the one owning the listening socket, not the
   launcher (the supervisor PID is rejected — see docs/spike-report.md).
3. Folded output contains synthetic ``<task>:Task-N`` frames and the blocker frame
   ``app.py:block:18``.
4. ``--fallback-demo`` proves the sharp edge: async-aware sampling against a target
   with no running event loop yields 0 samples / 100% error, which is why
   ``pulse.agent`` must fall back to thread sampling (ADR-006).

This is NOT product code. It justifies the design of ``pulse/agent/sampler.py``.

Run:
    python spikes/spike_async.py --duration 5
    python spikes/spike_async.py --fallback-demo
"""
from __future__ import annotations

import argparse
import contextlib
import io
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from profiling.sampling import CollapsedStackCollector
from profiling.sampling.sample import SampleProfiler

import psutil

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "targets" / "chaos_app"
BUSY_TARGET = ROOT / "spikes" / "_target_busy.py"
DEFAULT_OUT = ROOT / "runs" / "spike_async" / "app.folded"
DEFAULT_FALLBACK_OUT = ROOT / "runs" / "spike_async" / "fallback.folded"


# --------------------------------------------------------------------------- helpers
def find_free_port() -> int:
    """Ask the OS for a free TCP port (avoids clashing with a leftover uvicorn)."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start_server(port: int, log_path: Path) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=APP_DIR,
        stdout=log,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return proc


def wait_for_health(
    base_url: str, proc: subprocess.Popen | None, timeout: float = 20.0
) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=1) as resp:
                if resp.status == 200:
                    return True
        except OSError:
            time.sleep(0.2)
    return False


def resolve_serving_pid(port: int, proc: subprocess.Popen) -> tuple[int, str]:
    """The listener owns the port; a launcher/supervisor PID will be rejected."""
    try:
        for conn in psutil.net_connections(kind="inet"):
            if (
                conn.status == psutil.CONN_LISTEN
                and conn.laddr
                and conn.laddr.port == port
                and conn.pid
            ):
                return conn.pid, "listener"
    except psutil.Error:
        pass
    try:
        children = proc.children(recursive=True)
    except psutil.Error:
        children = []
    if children:
        return children[0].pid, "child"
    return proc.pid, "spawned"


class Traffic(threading.Thread):
    """Keeps asyncio tasks alive so async-aware reconstruction has work to walk."""

    def __init__(self, base_url: str) -> None:
        super().__init__(daemon=True, name="spike-traffic")
        self.base_url = base_url
        self._stop = threading.Event()
        self.requests = 0
        self.errors = 0

    def run(self) -> None:
        while not self._stop.is_set():
            for path in ("/block", "/cpu", "/fast"):
                if self._stop.is_set():
                    return
                try:
                    with urllib.request.urlopen(self.base_url + path, timeout=2) as resp:
                        resp.read()
                    self.requests += 1
                except OSError:
                    self.errors += 1

    def stop(self) -> None:
        self._stop.set()


def read_folded(path: Path) -> list[tuple[str, int]]:
    rows: list[tuple[str, int]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        stack, count = line.rsplit(" ", 1)
        rows.append((stack, int(count)))
    return rows


def sample_async(pid: int, duration: float, rate: int, out: Path) -> tuple[int, float]:
    """Return (interval attempts, error rate %).

    ``SampleProfiler.total_samples`` counts intervals, not successes, so the only
    trustworthy measure of usable data is the collector's row count plus the
    ``Error rate`` line the sampler prints.
    """
    interval_usec = max(1, 1_000_000 // rate)
    profiler = SampleProfiler(pid, interval_usec, False)  # async-aware forbids all-threads
    collector = CollapsedStackCollector(interval_usec)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        profiler.sample(collector, duration, async_aware="running")
    report = buffer.getvalue()
    print(report, end="")
    match = re.search(r"Error rate:\s*([0-9.]+)", report)
    error_rate = float(match.group(1)) if match else float("nan")
    collector.export(str(out))
    return profiler.total_samples, error_rate


# --------------------------------------------------------------------------- modes
def _cleanup(proc: subprocess.Popen | None, pid: int | None) -> None:
    if proc is not None and proc.poll() is None:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    if pid:
        try:
            child = psutil.Process(pid)
            if child.is_running():
                child.kill()
        except psutil.Error:
            pass


def run_async(pid: int | None, port: int | None, duration: float, rate: int, out: Path) -> int:
    owns_server = pid is None
    proc: subprocess.Popen | None = None
    base_url = f"http://127.0.0.1:{port or 8011}"

    if owns_server:
        port = port or find_free_port()
        base_url = f"http://127.0.0.1:{port}"
        log_path = out.parent / "uvicorn.log"
        proc = start_server(port, log_path)
        if not wait_for_health(base_url, proc):
            print(f"FAIL: uvicorn did not become healthy; see {log_path}", file=sys.stderr)
            _cleanup(proc, None)
            return 1
        pid, how = resolve_serving_pid(port, proc)
        print(f"[spike] server pid = {pid} (resolved via {how}), url = {base_url}")
    elif not wait_for_health(base_url, None, timeout=3):
        print(f"FAIL: no healthy server at {base_url}", file=sys.stderr)
        return 1

    out.parent.mkdir(parents=True, exist_ok=True)
    traffic = Traffic(base_url)
    traffic.start()
    print("[spike] warm-up 1.5 s while sending traffic ...")
    time.sleep(1.5)

    try:
        attempts, error_rate = sample_async(pid, duration, rate, out)
    finally:
        traffic.stop()
        traffic.join(timeout=3)
        _cleanup(proc, pid if owns_server else None)

    print()
    print(f"[spike] traffic: {traffic.requests} requests, {traffic.errors} errors")
    print(f"[spike] folded file: {out}")
    print(f"[spike] interval attempts: {attempts}, error rate: {error_rate:.2f}%")

    if not out.exists():
        print("FAIL: folded file was not written (100% sample error?)", file=sys.stderr)
        return 1

    rows = read_folded(out)
    stacks = [stack for stack, _ in rows]
    samples = sum(count for _, count in rows)
    has_task = any("<task>" in stack for stack in stacks)
    has_block = any("app.py:block:18" in stack for stack in stacks)

    print(f"[spike] unique stacks: {len(rows)}")
    print(f"[spike] recorded samples: {samples} (async-aware drops idle/no-task intervals)")
    print(f"[spike] <task> frames present: {'yes' if has_task else 'NO'}")
    print(f"[spike] app.py:block:18 present: {'yes' if has_block else 'NO'}")
    print("[spike] hottest stacks:")
    for stack, count in sorted(rows, key=lambda r: -r[1])[:5]:
        short = stack if len(stack) <= 160 else f"{stack[:55]}...{stack[-100:]}"
        print(f"    {count:6d}  {short}")

    ok = samples > 0 and has_task and has_block
    print()
    print("RESULT: PASS - async-aware attach works" if ok else "RESULT: FAIL")
    return 0 if ok else 1


def run_fallback_demo(duration: float, rate: int, out: Path) -> int:
    """Async-aware against a target with no event loop must fail, and that is the point."""
    out.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    try:
        out.unlink(missing_ok=True)
    except OSError:
        pass  # a stale file is harmless: freshness is checked below

    proc = subprocess.Popen(
        [sys.executable, str(BUSY_TARGET)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    pid = int(line.split()[1])

    try:
        attempts, error_rate = sample_async(pid, duration, rate, out)
    finally:
        proc.kill()
        proc.wait(timeout=5)

    fresh = out.exists() and out.stat().st_mtime >= started - 1
    rows = read_folded(out) if fresh else []
    samples = sum(count for _, count in rows)

    print()
    print(f"[spike] non-async target pid = {pid}")
    print(f"[spike] interval attempts: {attempts}, error rate: {error_rate:.2f}%")
    print(f"[spike] folded rows written: {len(rows)} (fresh file: {fresh})")

    ok = samples == 0 and error_rate >= 99.0
    print()
    if ok:
        print(
            "RESULT: PASS - async-aware returns no usable samples on a non-async target.\n"
            "        pulse.agent must auto-fall back to thread sampling (ADR-006)."
        )
    else:
        print("RESULT: FAIL - expected zero usable samples; investigate before T2.1")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="T0.3: async-aware attach spike")
    parser.add_argument("--pid", type=int, default=None, help="profile an existing server")
    parser.add_argument("--port", type=int, default=None, help="port of the server")
    parser.add_argument("--duration", type=float, default=5.0)
    parser.add_argument("--rate", type=int, default=1000)
    parser.add_argument("--out", default=None, help="folded output path")
    parser.add_argument(
        "--fallback-demo",
        action="store_true",
        help="prove async-aware fails on a target with no event loop",
    )
    args = parser.parse_args()

    if args.out:
        out = Path(args.out)
    elif args.fallback_demo:
        out = DEFAULT_FALLBACK_OUT
    else:
        out = DEFAULT_OUT

    if args.fallback_demo:
        return run_fallback_demo(args.duration, args.rate, out)
    return run_async(args.pid, args.port, args.duration, args.rate, out)


if __name__ == "__main__":
    raise SystemExit(main())
