"""TachyonPulse command line interface.

This is the only module allowed to import from every layer (contracts.md C0). The
dashboard starts through `pulse.server.__main__.run`, delegated from the `serve`
subcommand.

Status: `attach` resolves the target, creates the session directory (T1.2/T1.3) and
records one sampling pass into the C1 layout (T1.4). `stream`, `dump` and `diff` gain
behaviour in T2.x/T3.x.
"""
from __future__ import annotations

import argparse
import sys
from typing import Any

from pulse import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pulse",
        description="Zero-overhead profiler for live Python 3.15 services.",
    )
    parser.add_argument("--version", action="version", version=f"tachyonpulse {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    attach = sub.add_parser("attach", help="attach to a running PID and record a profile")
    target = attach.add_mutually_exclusive_group(required=True)
    target.add_argument("--pid", type=int, help="target PID (a launcher PID is resolved)")
    target.add_argument("--port", type=int, help="resolve the PID listening on this port")
    attach.add_argument("--rate", type=int, default=1000, help="samples per second (default 1000)")
    attach.add_argument("-d", "--duration", type=float, default=10.0, help="seconds to profile")
    attach.add_argument(
        "--mode",
        choices=("wall", "cpu", "gil", "exception"),
        default="wall",
        help="sampling mode (default wall)",
    )
    attach.add_argument(
        "--async-aware",
        action="store_true",
        help="task-based stack reconstruction (auto-falls back to threads if no loop)",
    )
    attach.add_argument(
        "--async-mode",
        choices=("running", "all"),
        default="running",
        help="which tasks to include with --async-aware",
    )
    attach.add_argument("--label", choices=("A", "B"), default=None, help="diff label A/B")
    attach.add_argument(
        "--out", default=None, help="parent directory for the run (default: runs)"
    )

    stream = sub.add_parser("stream", help="sample continuously and write 2s chunk files")
    target = stream.add_mutually_exclusive_group(required=True)
    target.add_argument("--pid", type=int, help="target PID (a launcher PID is resolved)")
    target.add_argument("--port", type=int, help="resolve the PID listening on this port")
    stream.add_argument("--rate", type=int, default=1000)
    stream.add_argument("--interval", type=float, default=2.0, help="chunk window in seconds")
    stream.add_argument(
        "-d",
        "--duration",
        type=float,
        default=None,
        help="stop after N seconds (default: until Ctrl+C)",
    )
    stream.add_argument(
        "--mode",
        choices=("wall", "cpu", "gil", "exception"),
        default="wall",
        help="sampling mode (default wall)",
    )
    stream.add_argument(
        "--async-aware",
        action="store_true",
        help="task-based stack reconstruction (auto-falls back to threads if no loop)",
    )
    stream.add_argument(
        "--async-mode",
        choices=("running", "all"),
        default="running",
        help="which tasks to include with --async-aware",
    )
    stream.add_argument("--label", choices=("A", "B"), default=None, help="diff label A/B")
    stream.add_argument("--out", default="runs", help="parent directory for the run")

    dump = sub.add_parser("dump", help="one-shot dump of a running PID's stacks")
    dump.add_argument("--pid", type=int, required=True)
    dump.add_argument("--async-aware", action="store_true")
    dump.add_argument("--out", default=None)

    diff = sub.add_parser("diff", help="diff two recorded sessions")
    diff.add_argument("--baseline", required=True, help="earlier session directory")
    diff.add_argument("--current", required=True, help="later session directory")

    serve = sub.add_parser("serve", help="run the dashboard backend")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8050)

    return parser


def _finish_session(
    session: Any,
    samples: int,
    *,
    status: str = "complete",
    sampler: Any = None,
) -> None:
    """Persist the capture result plus the sampler's effective async mode."""
    if sampler is None:
        session.finish(samples, status=status)
        return
    session.finish(
        samples,
        status=status,
        async_aware=sampler.async_aware,
        async_mode=sampler.async_mode,
        fallback=sampler.fallback,
    )


def _attach(args: argparse.Namespace) -> int:
    from pulse.agent.pid_resolver import PidResolverError, resolve
    from pulse.agent.sampler import Sampler, SamplerError
    from pulse.agent.session import Session, SessionError

    try:
        target = resolve(pid=args.pid, port=args.port)
    except (PidResolverError, ValueError) as exc:
        print(f"pulse attach: {exc}", file=sys.stderr)
        return 1

    try:
        session = Session.create(
            target.pid,
            rate_hz=args.rate,
            mode=args.mode,
            duration_s=args.duration,
            async_aware=args.async_aware,
            async_mode=args.async_mode,
            label=args.label,
            out_root=args.out,
        )
    except (SessionError, ValueError) as exc:
        print(f"pulse attach: {exc}", file=sys.stderr)
        return 1

    print(f"target   {target.summary()}")
    print(f"session  {session.id}")
    print(f"manifest {session.manifest_path}")

    sampler = None
    try:
        sampler = Sampler(
            target.pid,
            folded_path=session.folded_path(1),
            binary_path=session.binary_path,
            rate_hz=session.rate_hz,
            mode=session.mode,
            all_threads=not session.async_aware,
            async_aware=session.async_aware,
            async_mode=session.async_mode or "running",
            duration_s=session.duration_s,
        )
        result = sampler.run()
    except (SamplerError, ValueError) as exc:
        _finish_session(session, 0, status="failed", sampler=sampler)
        print(f"pulse attach: {exc}", file=sys.stderr)
        return 1

    if result.samples == 0:
        _finish_session(session, 0, status="empty", sampler=sampler)
        print(
            "pulse attach: no samples captured "
            f"({result.errors} errors, {result.error_rate_pct:.2f}%); "
            "the target may have exited or returned no stacks.",
            file=sys.stderr,
        )
        return 1

    _finish_session(session, result.samples, sampler=sampler)
    print(result.summary())
    return 0


def _stream(args: argparse.Namespace) -> int:
    from pulse.agent.pid_resolver import PidResolverError, resolve
    from pulse.agent.sampler import Sampler, SamplerError
    from pulse.agent.session import Session, SessionError

    try:
        target = resolve(pid=args.pid, port=args.port)
    except (PidResolverError, ValueError) as exc:
        print(f"pulse stream: {exc}", file=sys.stderr)
        return 1

    try:
        session = Session.create(
            target.pid,
            rate_hz=args.rate,
            mode=args.mode,
            duration_s=args.duration or 0.0,
            async_aware=args.async_aware,
            async_mode=args.async_mode,
            label=args.label,
            out_root=args.out,
        )
    except (SessionError, ValueError) as exc:
        print(f"pulse stream: {exc}", file=sys.stderr)
        return 1

    print(f"target   {target.summary()}")
    print(f"session  {session.id}")
    print(f"manifest {session.manifest_path}")
    print(f"chunks   {session.chunk_dir} every {args.interval:g}s")

    sampler = None
    try:
        sampler = Sampler(
            target.pid,
            folded_path=session.folded_path(1),
            binary_path=session.binary_path,
            rate_hz=session.rate_hz,
            mode=session.mode,
            all_threads=not session.async_aware,
            async_aware=session.async_aware,
            async_mode=session.async_mode or "running",
            duration_s=args.duration,
            chunk_interval_s=args.interval,
        )
        result = sampler.run()
    except (SamplerError, ValueError) as exc:
        _finish_session(session, 0, status="failed", sampler=sampler)
        print(f"pulse stream: {exc}", file=sys.stderr)
        return 1

    if result.samples == 0:
        _finish_session(session, 0, status="empty", sampler=sampler)
        print(
            "pulse stream: no samples captured "
            f"({result.errors} errors, {result.error_rate_pct:.2f}%).",
            file=sys.stderr,
        )
        return 1

    _finish_session(session, result.samples, sampler=sampler)
    print(result.summary())
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "attach":
        return _attach(args)

    if args.command == "stream":
        return _stream(args)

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
