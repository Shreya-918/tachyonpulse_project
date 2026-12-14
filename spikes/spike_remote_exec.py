"""T0.5 spike — inject code into an already-running process with ``sys.remote_exec``.

What it proves
--------------
1. Code can be executed inside a live, unmodified process — no restart, no edits.
2. The injected code runs on the **target's main thread**, at the next safe point.
3. The handshake must be a file (or socket): ``sys.remote_exec`` returns immediately
   and there is **no completion callback**.
4. ``--show-gotcha`` demonstrates the trap: an injected script has **no ``__file__``**.
   One that calls ``Path(__file__)`` dies silently, after the injection "succeeded".

This is the mechanism ``pulse/agent/inject.py`` (T2.3) will use to install the blocker
monitor into a running service.

Run:
    python spikes/spike_remote_exec.py
    python spikes/spike_remote_exec.py --pid <PID>
    python spikes/spike_remote_exec.py --show-gotcha
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUSY_TARGET = ROOT / "spikes" / "_target_busy.py"
TEMPLATE = Path(__file__).resolve().parent / "_inject_marker.py"
DEFAULT_OUT = ROOT / "runs" / "spike_remote_exec"

BAD_TEMPLATE = """\
import os

STARTED = {started!r}
DONE = {done!r}

with open(STARTED, "w", encoding="utf-8") as handle:
    handle.write("started")

# THE TRAP: remote-exec scripts have no __file__.
path = __file__

with open(DONE, "w", encoding="utf-8") as handle:
    handle.write(path)
"""


def start_target() -> tuple[subprocess.Popen, int]:
    """Start the busy target and wait until it prints READY <pid>."""
    proc = subprocess.Popen(
        [sys.executable, str(BUSY_TARGET)],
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
            break
    proc.kill()
    raise SystemExit("target did not print READY within 10 seconds")


def build_script(out_dir: Path, marker: Path) -> Path:
    """Bake the absolute marker path into the injected source."""
    source = TEMPLATE.read_text(encoding="utf-8").replace('"__OUTPUT__"', repr(str(marker)))
    script = out_dir / "injected_marker.py"
    script.write_text(source, encoding="utf-8")
    return script


def wait_for_file(path: Path, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.05)
    return path.exists()


def read_json(path: Path, attempts: int = 20) -> dict:
    for _ in range(attempts):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            time.sleep(0.05)
    return {}


def run_gotcha(pid: int, out_dir: Path, wait_s: float = 3.0) -> bool:
    started = out_dir / f"bad_started_{pid}.txt"
    done = out_dir / f"bad_done_{pid}.txt"
    for path in (started, done):
        path.unlink(missing_ok=True)

    script = out_dir / "injected_bad.py"
    script.write_text(
        BAD_TEMPLATE.format(started=str(started), done=str(done)), encoding="utf-8"
    )
    sys.remote_exec(pid, str(script))

    got_started = wait_for_file(started, wait_s)
    got_done = wait_for_file(done, 0.5)

    print()
    print("[gotcha] injected a script that reads __file__")
    print(f"[gotcha]   started marker written: {'yes' if got_started else 'NO'}")
    print(f"[gotcha]   finished marker written: {'yes' if got_done else 'NO'}")
    ok = got_started and not got_done
    if ok:
        print("[gotcha] PASS - it ran, then died silently at __file__ (bake absolute paths)")
    else:
        print("[gotcha] FAIL - __file__ behaved differently than expected; re-check the report")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="T0.5: sys.remote_exec injection spike")
    parser.add_argument("--pid", type=int, default=None, help="inject into this PID")
    parser.add_argument("--timeout", type=float, default=10.0, help="seconds to wait for the marker")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument(
        "--show-gotcha",
        action="store_true",
        help="also prove that __file__ is missing inside injected code",
    )
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    proc: subprocess.Popen | None = None
    if args.pid is None:
        proc, pid = start_target()
        print(f"[spike] target pid = {pid} (spawned {BUSY_TARGET.name})")
    else:
        pid = args.pid
        print(f"[spike] target pid = {pid} (given)")

    marker = out_dir / f"marker_{pid}.json"
    marker.unlink(missing_ok=True)
    script = build_script(out_dir, marker)
    print(f"[spike] injected script = {script}")
    print(f"[spike] marker file     = {marker}")

    try:
        started_at = time.perf_counter()
        sys.remote_exec(pid, str(script))
        arrived = wait_for_file(marker, args.timeout)
        latency_ms = (time.perf_counter() - started_at) * 1000

        payload = read_json(marker) if arrived else {}
        print()
        print(f"[spike] marker appeared: {'yes' if arrived else 'NO'} (after {latency_ms:.0f} ms)")
        if payload:
            print(json.dumps(payload, indent=2))

        same_python = str(payload.get("python", "")).startswith(
            f"{sys.version_info.major}.{sys.version_info.minor}"
        )
        ok = (
            bool(payload)
            and payload.get("pid") == pid
            and bool(payload.get("thread"))
            and same_python
        )

        if args.show_gotcha and arrived:
            ok = run_gotcha(pid, out_dir) and ok

        print()
        if ok:
            print(
                f"RESULT: PASS - code ran inside PID {pid} on thread "
                f"{payload.get('thread')} without touching the target"
            )
        else:
            print("RESULT: FAIL - no valid marker; check same user, same 3.15.x, script path")
        return 0 if ok else 1
    except (OSError, PermissionError) as exc:
        print(f"RESULT: FAIL - sys.remote_exec raised: {exc}", file=sys.stderr)
        return 1
    finally:
        if proc is not None:
            proc.kill()
            proc.wait(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
