"""Target for T0.6: the same process shape, a different hot function.

``--heavy alpha`` spends most time in ``alpha``; ``--heavy beta`` does the opposite.
Diffing a capture of one variant against the other therefore has a real regression
to find.

Run directly:

    python spikes/_target_diff.py --heavy alpha
"""
from __future__ import annotations

import argparse
import os

N = 60_000


def alpha(n: int = N) -> int:
    total = 0
    for i in range(n):
        total += (i * i) % 7
    return total


def beta(n: int = N) -> int:
    total = 0
    for i in range(n):
        total += (i * 3) % 11
    return total


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--heavy", choices=("alpha", "beta"), default="alpha")
    args = parser.parse_args()

    heavy, light = (alpha, beta) if args.heavy == "alpha" else (beta, alpha)
    print(f"READY {os.getpid()}", flush=True)
    while True:
        for _ in range(4):
            heavy()
        light()


if __name__ == "__main__":
    main()
