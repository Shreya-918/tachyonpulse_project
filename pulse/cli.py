"""TachyonPulse command line interface.

This is the only module allowed to import from every layer (contracts.md C0). The
dashboard starts through `pulse.server.__main__.run`, delegated from the `serve`
subcommand.

Week 0/1 status: argument surface only. Behaviour is added in T1.3 (`attach`),
T2.x (`stream`, blocker injection) and T3.x (`dump`).
"""
from __future__ import annotations

import argparse
import sys

from pulse import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pulse",
        description="Zero-overhead profiler for live Python 3.15 services.",
    )
    parser.add_argument("--version", action="version", version=f"tachyonpulse {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    attach = sub.add_parser("attach", help="attach to a running PID and record a profile")
    attach.add_argument("--pid", type=int, help="target PID")
    attach.add_argument("--port", type=int, help="resolve the PID listening on this port")
    attach.add_argument("--rate", type=int, default=1000, help="samples per second (default 1000)")
    attach.add_argument("--duration", type=float, default=10.0, help="seconds to profile")
    attach.add_argument(
        "--mode",
        choices=("wall", "cpu", "gil", "exception"),
        default="wall",
        help="sampling mode (default wall)",
    )
    attach.add_argument("--async-aware", action="store_true", help="task-based stack reconstruction")
    attach.add_argument(
        "--async-mode",
        choices=("running", "all"),
        default="running",
        help="which tasks to include with --async-aware",
    )
    attach.add_argument("--out", default=None, help="output directory (default runs/<id>)")

    stream = sub.add_parser("stream", help="sample continuously and write 2s chunk files")
    stream.add_argument("--pid", type=int)
    stream.add_argument("--port", type=int)
    stream.add_argument("--rate", type=int, default=1000)
    stream.add_argument("--interval", type=float, default=2.0, help="chunk window in seconds")
    stream.add_argument("--async-aware", action="store_true")
    stream.add_argument("--out", default="runs")

    dump = sub.add_parser("dump", help="one-shot dump of a running PID's stacks")
    dump.add_argument("--pid", type=int, required=True)
    dump.add_argument("--async-aware", action="store_true")
    dump.add_argument("--out", default=None)

    serve = sub.add_parser("serve", help="run the dashboard backend")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8050)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "serve":
        try:
            from pulse.server.__main__ import run
        except ImportError:
            print(
                "pulse serve is not implemented yet (lands with the FastAPI backend).",
                file=sys.stderr,
            )
            return 2
        return run(host=args.host, port=args.port)

    print(
        f"pulse {args.command}: not implemented yet (see docs/agent.md task list).",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
