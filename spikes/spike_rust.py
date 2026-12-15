"""T0.7 spike — build a Rust sidecar and call it from Python.

What it proves
--------------
1. The Rust toolchain builds a release binary on this machine (MSVC linker included).
2. ``pulse_fold tree`` reads C2 folded lines on stdin and writes one C3 JSON document
   to stdout, byte-identical to the Python reference (``_fold_reference.py``).
3. Python calls it through ``subprocess`` — no PyO3, no ABI coupling (ADR-005).
4. Bad input fails loudly: exit code 2, empty stdout, usable stderr message.

The 5 M sample timing here is **indicative**. The real benchmark against the Python
engine is T3.5; this spike only shows the data path is fast enough to be worth building.

Run:
    cargo build --release --manifest-path rust/pulse_fold/Cargo.toml
    python spikes/spike_rust.py
    python spikes/spike_rust.py --lines 50000
"""
from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"
EXE = (
    ROOT
    / "rust"
    / "pulse_fold"
    / "target"
    / "release"
    / f"pulse_fold{'.exe' if os.name == 'nt' else ''}"
)
OUT_DIR = ROOT / "runs" / "spike_rust"

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _fold_reference as reference

# Depth-4 stacks, 5 M samples in total.
FRAMES = [
    ["tid:{tid}", "pulse_target.py:<module>:9", "pulse_target.py:main:41"],
    ["tid:{tid}", "threading.py:Thread.run:1161", "pulse_target.py:burn:4"],
    ["tid:{tid}", "<task>:Task-{n}:0", "app.py:block:18"],
    ["tid:{tid}", "<task>:Task-{n}:0", "h11_impl.py:run_asgi:415", "app.py:block:18"],
]


def run(args: list[str], stdin: bytes) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(EXE), *args],
        input=stdin,
        capture_output=True,
        check=False,
        timeout=300,
    )


def build_large(path: Path, lines: int) -> int:
    """Write ``lines`` folded rows, each count 25, so the total is 25 × lines."""
    rng = random.Random(42)
    total = 0
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for index in range(lines):
            frames = rng.choice(FRAMES)
            stack = ";".join(
                frame.format(tid=rng.randrange(20_000, 30_000), n=index % 500)
                for frame in frames
            )
            handle.write(f"{stack} 25\n")
            total += 25
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description="T0.7: Rust sidecar for folded -> tree")
    parser.add_argument("--lines", type=int, default=200_000, help="rows in the large input")
    args = parser.parse_args()

    if not EXE.exists():
        print(
            f"FAIL: binary missing: {EXE}\n"
            "Build it first: cargo build --release --manifest-path rust/pulse_fold/Cargo.toml",
            file=sys.stderr,
        )
        return 1

    ok = True

    # 0. toolchain identity
    version = run(["--version"], b"")
    print(f"[spike] binary    {EXE}")
    print(f"[spike] size      {EXE.stat().st_size:,} bytes")
    print(f"[spike] version   {version.stdout.decode().strip()} (rc={version.returncode})")

    # 1. the fixture, compared byte-for-byte with the Python reference
    raw = FIXTURE.read_bytes()
    expected = reference.dumps(
        reference.fold_lines(FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True))
    ).encode()
    result = run(["tree"], raw)
    got = result.stdout.rstrip(b"\n")
    print(f"[spike] fixture   rc={result.returncode}, {len(got):,} bytes")
    tree = json.loads(got)
    print(f"[spike] fixture   root={tree['name']!r} value={tree['value']} "
          f"children={len(tree['children'])}")
    print(f"[spike] fixture   byte-identical to Python reference: {got == expected}")
    if result.returncode != 0 or got != expected:
        ok = False
        if result.returncode != 0:
            print(f"[spike]   stderr: {result.stderr.decode(errors='replace').strip()}")

    # 2. empty input is a valid, empty tree (not an error)
    empty = run(["tree"], b"")
    empty_expected = reference.dumps(reference.fold_lines([])).encode()
    empty_ok = empty.returncode == 0 and empty.stdout.rstrip(b"\n") == empty_expected
    print(f"[spike] empty     rc={empty.returncode}, valid empty tree: {empty_ok}")
    ok = ok and empty_ok

    # 3. negative control: a bad count must not print a tree
    bad = run(["tree"], b"a;b nope\n")
    bad_ok = bad.returncode == 2 and bad.stdout == b"" and b"line 1" in bad.stderr
    print(f"[spike] bad input rc={bad.returncode}, empty stdout: {bad.stdout == b''}, "
          f"message: {bad.stderr.decode(errors='replace').strip()}")
    ok = ok and bad_ok

    # 4. large input: Rust vs the Python reference on the same file
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    large_path = OUT_DIR / "large.folded"
    expected_total = build_large(large_path, args.lines)
    large_raw = large_path.read_bytes()

    start = time.perf_counter()
    large = run(["tree"], large_raw)
    rust_s = time.perf_counter() - start
    large_tree = json.loads(large.stdout)
    rust_ok = large.returncode == 0 and large_tree["value"] == expected_total
    print(f"[spike] large     {args.lines:,} rows / {expected_total:,} samples, "
          f"{len(large_raw):,} bytes, rust {rust_s * 1000:.0f} ms, "
          f"{expected_total / rust_s / 1e6:.2f} M samples/s, total ok: {rust_ok}")
    ok = ok and rust_ok

    start = time.perf_counter()
    py_tree = reference.fold_lines(
        large_path.read_text(encoding="utf-8").splitlines(keepends=True)
    )
    py_s = time.perf_counter() - start
    same = reference.dumps(py_tree).encode() == large.stdout.rstrip(b"\n")
    print(f"[spike] large     python reference {py_s * 1000:.0f} ms "
          f"({py_s / rust_s:.1f}x slower than rust), identical tree: {same}")
    ok = ok and same

    print()
    if ok:
        print("RESULT: PASS - Rust sidecar builds, speaks C2/C3 byte-identically, "
              "fails loudly on bad input")
    else:
        print("RESULT: FAIL - see the checks above")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
