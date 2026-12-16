"""Launch the chaos target on a chosen port and variant.

    python run.py                        # normal, port 8011, 2 background workers
    python run.py --variant slow         # deliberate /fast regression (for A/B diff)
    python run.py --port 8020 --no-workers

`--variant` / `--no-workers` only set the `CHAOS_VARIANT` / `CHAOS_WORKERS` environment
variables before the app is imported — the target code is never edited.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import uvicorn
from app import app


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the TachyonPulse chaos target")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--variant", choices=("normal", "slow"), default="normal")
    parser.add_argument(
        "--no-workers",
        action="store_true",
        help="disable the two background CPU-burn threads (CHAOS_WORKERS=0)",
    )
    args = parser.parse_args()

    os.environ["CHAOS_VARIANT"] = args.variant
    if args.no_workers:
        os.environ["CHAOS_WORKERS"] = "0"

    # Scripts should poll /health before sending traffic: this line prints before uvicorn
    # finishes binding the port.
    print(
        f"chaos app: variant={args.variant} workers={'off' if args.no_workers else 'on'} "
        f"http://{args.host}:{args.port}",
        flush=True,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
