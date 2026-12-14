"""T0.6 spike — a differential flamegraph needs a **binary** baseline.

What it proves
--------------
1. ``attach --binary`` produces a reusable baseline file.
2. ``attach --diff-flamegraph BASELINE`` diffs a live capture against that baseline
   and writes red/blue HTML.
3. A **folded** baseline is not accepted: the diff exits non-zero on the file magic and
   writes no HTML. That is why ADR-004 says every session must also record ``samples.bin``.

The target changes which function is hot between variants, so the diff has a real
regression to find (``alpha`` grows, ``beta`` shrinks).

This is NOT product code. It justifies ``pulse/engine/diff.py`` (T3.2).

Run:
    python spikes/spike_diff.py
    python spikes/spike_diff.py --duration 5
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "spikes" / "_target_diff.py"
DEFAULT_OUT = ROOT / "runs" / "spike_diff"


def start_target(heavy: str) -> tuple[subprocess.Popen, int]:
    proc = subprocess.Popen(
        [sys.executable, str(TARGET), "--heavy", heavy],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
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
    raise SystemExit(f"target ({heavy}) did not become ready")


def sample(heavy: str, extra: list[str]) -> subprocess.CompletedProcess:
    proc, pid = start_target(heavy)
    try:
        cmd = [sys.executable, "-m", "profiling.sampling", "attach", str(pid), "-a", *extra]
        return subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=180)
    finally:
        proc.kill()
        proc.wait(timeout=5)


def first_line(result: subprocess.CompletedProcess) -> str:
    text = (result.stderr or result.stdout or "").strip()
    return text.splitlines()[-1] if text else "(no output)"


def embedded_data(html: str) -> dict:
    """Pull the ``const EMBEDDED_DATA = {...}`` payload out of the diff report."""
    marker = "const EMBEDDED_DATA"
    if marker not in html:
        raise SystemExit("diff html has no EMBEDDED_DATA block")
    blob = html[html.index(marker):]
    start = blob.index("{")
    depth = 0
    for pos in range(start, len(blob)):
        char = blob[pos]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(blob[start:pos + 1])
    raise SystemExit("EMBEDDED_DATA block is not closed")


def deltas_by_function(data: dict, wanted: set[str]) -> dict[str, list[float]]:
    """Map function name -> every node's ``diff`` (current - baseline) value."""
    strings = data["strings"]
    found: dict[str, list[float]] = {name: [] for name in wanted}
    stack = [data]
    while stack:
        node = stack.pop()
        funcname = node.get("funcname")
        name = strings[funcname] if isinstance(funcname, int) else funcname
        if name in found:
            found[name].append(float(node.get("diff", 0.0)))
        stack.extend(node.get("children", []))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description="T0.6: binary baseline for the diff engine")
    parser.add_argument("--duration", type=float, default=3.0)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    baseline = out / "baseline.bin"
    diff_html = out / "diff.html"
    folded = out / "beta.folded"
    folded_diff = out / "diff_from_folded.html"
    for stale in (baseline, diff_html, folded, folded_diff):
        stale.unlink(missing_ok=True)

    duration = str(max(1, int(args.duration)))

    # 1. baseline: variant alpha, binary output
    print("[spike] 1/3 capturing baseline (alpha) with --binary ...")
    result = sample("alpha", ["-d", duration, "--binary", "-o", str(baseline)])
    if result.returncode != 0 or not baseline.exists():
        print(f"FAIL: binary baseline not produced: {first_line(result)}", file=sys.stderr)
        return 1
    print(f"[spike] baseline = {baseline} ({baseline.stat().st_size:,} bytes)")

    # 2. current: variant beta, diff against the binary baseline
    print("[spike] 2/3 capturing current (beta) with --diff-flamegraph baseline.bin ...")
    result = sample(
        "beta", ["-d", duration, "--diff-flamegraph", str(baseline), "-o", str(diff_html)]
    )
    if result.returncode != 0 or not diff_html.exists():
        print(f"FAIL: diff html not produced: {first_line(result)}", file=sys.stderr)
        return 1
    text = diff_html.read_text(encoding="utf-8", errors="replace")
    data = embedded_data(text)
    deltas = deltas_by_function(data, {"alpha", "beta"})
    alpha_delta = sum(deltas["alpha"])
    beta_delta = sum(deltas["beta"])
    print(f"[spike] diff html = {diff_html} ({diff_html.stat().st_size:,} bytes)")
    print(f"[spike] delta samples: alpha={alpha_delta:+,.0f} (cooler), "
          f"beta={beta_delta:+,.0f} (hotter)")
    print(f"[spike] nodes with a delta: "
          f"{sum(1 for name in deltas for _ in deltas[name])} "
          f"(alpha {len(deltas['alpha'])}, beta {len(deltas['beta'])})")

    # 3. negative control: same diff, but a folded baseline
    print("[spike] 3/3 capturing folded profile, then diffing against it ...")
    result = sample("beta", ["-d", duration, "--collapsed", "-o", str(folded)])
    if result.returncode != 0 or not folded.exists():
        print(f"FAIL: folded capture failed: {first_line(result)}", file=sys.stderr)
        return 1
    result = sample(
        "beta", ["-d", duration, "--diff-flamegraph", str(folded), "-o", str(folded_diff)]
    )
    folded_size = folded_diff.stat().st_size if folded_diff.exists() else 0
    folded_rejected = result.returncode != 0 or folded_size == 0
    print(f"[spike] folded baseline -> rc={result.returncode}, "
          f"html={'missing' if folded_size == 0 else f'{folded_size:,} bytes'}")
    print(f"[spike] folded rejected: {'yes' if folded_rejected else 'NO'}")
    print(f"[spike]   message: {first_line(result)}")

    ok = (
        alpha_delta < 0 < beta_delta
        and deltas["alpha"]
        and deltas["beta"]
        and diff_html.stat().st_size > 5_000
        and folded_rejected
    )

    print()
    if ok:
        print(
            "RESULT: PASS - binary baseline produces a real diff (alpha cooler, "
            "beta hotter); a folded baseline is refused"
        )
    else:
        print("RESULT: FAIL - see the checks above")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
