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
import contextlib
import json
import math
import sys
from typing import Any

from pulse import __version__

DEFAULT_BLOCKER_THRESHOLD_MS = 20.0


def _positive_ms(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number, got {text!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"must be > 0, got {text!r}")
    return value


def _non_negative_number(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number, got {text!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {text!r}")
    return value


def _add_load_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--load",
        default=None,
        metavar="LABEL",
        help="workload label recorded in C5; pulse diff requires equal labels",
    )


def _add_blocker_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--blocker",
        action="store_true",
        help="opt in to event-loop blocker detection (injects the monitoring agent)",
    )
    parser.add_argument(
        "--blocker-threshold-ms",
        type=_positive_ms,
        default=DEFAULT_BLOCKER_THRESHOLD_MS,
        metavar="MS",
        help=f"blocked time that triggers an alert with --blocker (default {DEFAULT_BLOCKER_THRESHOLD_MS:g})",
    )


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
    _add_load_argument(attach)
    _add_blocker_arguments(attach)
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
    _add_load_argument(stream)
    _add_blocker_arguments(stream)
    stream.add_argument("--out", default="runs", help="parent directory for the run")

    dump = sub.add_parser("dump", help="one-shot dump of a running PID's stacks")
    dump.add_argument("--pid", type=int, required=True)
    dump.add_argument("--async-aware", action="store_true")
    dump.add_argument("--out", default=None)

    diff = sub.add_parser("diff", help="diff two thread-mode snapshots by self-sample share")
    diff.add_argument("--baseline", required=True, help="earlier snapshot directory")
    diff.add_argument("--current", required=True, help="later snapshot directory")
    diff.add_argument(
        "--noise-floor",
        type=_non_negative_number,
        default=None,
        metavar="SHARE",
        help="absolute self-share delta below which changes are noise (0.01 = 1 pp)",
    )
    diff.add_argument(
        "--aa-baseline",
        default=None,
        metavar="DIR",
        help="first separate A/A snapshot used to calibrate the noise floor",
    )
    diff.add_argument(
        "--aa-current",
        default=None,
        metavar="DIR",
        help="second separate A/A snapshot used to calibrate the noise floor",
    )
    diff.add_argument(
        "--json",
        action="store_true",
        help="print the full diff result as JSON instead of a table",
    )

    serve = sub.add_parser("serve", help="run the dashboard backend")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8050)

    return parser


class _BlockerRuntime:
    """Owns the injected agent, pump thread and append-only C6 log for one capture."""

    def __init__(self, agent: Any, pump: Any, log: Any) -> None:
        self.agent = agent
        self.pump = pump
        self.log = log


def _start_blocker_pipeline(
    session: Any,
    target_pid: int,
    args: argparse.Namespace,
) -> _BlockerRuntime | None:
    """Inject the opt-in monitoring agent and start pumping C6 events to disk."""
    if not getattr(args, "blocker", False):
        return None
    from pulse.agent.blockers import BlockerLog, BlockerPump
    from pulse.agent.inject import inject_agent

    prog = f"pulse {getattr(args, 'command', 'attach')}"
    threshold_ms = float(args.blocker_threshold_ms)
    try:
        agent = inject_agent(target_pid, block_threshold_ms=threshold_ms)
    except Exception as exc:  # noqa: BLE001 - optional add-on must never fail capture
        # Blocker detection is an opt-in add-on; a failed injection must not fail capture.
        session.blocker = False
        session.blocker_threshold_ms = None
        # Keep the original capture running even if this bookkeeping save fails.
        with contextlib.suppress(Exception):
            session.save()
        print(
            f"{prog}: warning: blocker detection not enabled: {exc}",
            file=sys.stderr,
        )
        return None

    log = BlockerLog(session.blockers_path)
    pump = BlockerPump(agent, log)
    pump.start()
    print(f"blocker  on ({threshold_ms:g} ms threshold)")
    return _BlockerRuntime(agent, pump, log)


def _stop_blocker_pipeline(
    runtime: _BlockerRuntime | None,
    prog: str,
) -> None:
    """Stop pumping, detach the agent, drain late events and close the log."""
    if runtime is None:
        return
    detach_error: Exception | None = None
    pump_error = None
    try:
        runtime.pump.stop()
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask capture result
        pump_error = exc
    try:
        runtime.agent.detach()
    except Exception as exc:  # noqa: BLE001 - report detach failure as a warning
        detach_error = exc
    try:
        runtime.pump.drain()
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask capture result
        pump_error = pump_error or exc
    finally:
        runtime.log.close()
    if detach_error is not None:
        print(f"{prog}: warning: blocker agent detach: {detach_error}", file=sys.stderr)
    elif pump_error is not None:
        print(f"{prog}: warning: blocker pipeline: {pump_error}", file=sys.stderr)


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


def _save_snapshot(session: Any, prog: str) -> None:
    """Materialize the durable snapshot files after a successful capture."""
    from pulse.engine.snapshot import SnapshotError, save_snapshot

    try:
        snapshot = save_snapshot(session.root)
    except (SnapshotError, OSError) as exc:
        print(f"{prog}: warning: snapshot not saved: {exc}", file=sys.stderr)
        return
    print(f"snapshot {snapshot.manifest_path} ({snapshot.total_samples} samples)")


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
            blocker=bool(args.blocker),
            blocker_threshold_ms=args.blocker_threshold_ms if args.blocker else None,
            load=args.load,
        )
    except (SessionError, ValueError) as exc:
        print(f"pulse attach: {exc}", file=sys.stderr)
        return 1

    print(f"target   {target.summary()}")
    print(f"session  {session.id}")
    print(f"manifest {session.manifest_path}")

    blocker_runtime = _start_blocker_pipeline(session, target.pid, args)
    sampler = None
    try:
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
        _save_snapshot(session, "pulse attach")
        return 0
    finally:
        _stop_blocker_pipeline(blocker_runtime, "pulse attach")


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
            blocker=bool(args.blocker),
            blocker_threshold_ms=args.blocker_threshold_ms if args.blocker else None,
            load=args.load,
        )
    except (SessionError, ValueError) as exc:
        print(f"pulse stream: {exc}", file=sys.stderr)
        return 1

    print(f"target   {target.summary()}")
    print(f"session  {session.id}")
    print(f"manifest {session.manifest_path}")
    print(f"chunks   {session.chunk_dir} every {args.interval:g}s")

    blocker_runtime = _start_blocker_pipeline(session, target.pid, args)
    sampler = None
    try:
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
        _save_snapshot(session, "pulse stream")
        return 0
    finally:
        _stop_blocker_pipeline(blocker_runtime, "pulse stream")


def _format_pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def _format_delta(value: float) -> str:
    return f"{value * 100:+.2f} pp"


def _format_rows(rows: list[Any]) -> str:
    headers = ["#", "function", "line", "baseline", "current", "delta", "file"]
    table: list[list[str]] = []
    for index, row in enumerate(rows, start=1):
        table.append(
            [
                str(index),
                row.function,
                "-" if row.line is None else str(row.line),
                _format_pct(row.baseline_share),
                _format_pct(row.current_share),
                _format_delta(row.delta_share),
                row.file,
            ]
        )
    widths = [
        max(len(headers[col]), *(len(line[col]) for line in table))
        for col in range(len(headers))
    ]
    output = [
        "  ".join(headers[col].ljust(widths[col]) for col in range(len(headers))).rstrip()
    ]
    output.append("  ".join("-" * widths[col] for col in range(len(headers))))
    for line in table:
        output.append(
            "  ".join(line[col].ljust(widths[col]) for col in range(len(headers))).rstrip()
        )
    return "\n".join(output)


def _format_diff(result: Any) -> str:
    baseline = result.baseline
    current = result.current
    lines = [
        (
            f"baseline  {baseline['id']}  {baseline['mode']} {baseline['rate_hz']} Hz  "
            f"load={baseline['load']}  {baseline['self_samples']} self samples"
        ),
        (
            f"current   {current['id']}  {current['mode']} {current['rate_hz']} Hz  "
            f"load={current['load']}  {current['self_samples']} self samples"
        ),
        (
            f"noise     {result.noise_floor:.6f} "
            f"({result.noise_floor * 100:.2f} pp; {result.noise_floor_source})"
        ),
        "",
    ]
    if result.regressions:
        lines.append("Regressions (delta > noise floor):")
        lines.append(_format_rows(result.regressions))
    else:
        lines.append("Regressions: none above noise floor")
    if result.improvements:
        lines.append("")
        lines.append("Improvements (delta < -noise floor):")
        lines.append(_format_rows(result.improvements))
    return "\n".join(lines)


def _diff(args: argparse.Namespace) -> int:
    from pulse.engine.diff import DiffError, calibrate_noise_floor, diff_snapshots

    try:
        aa_baseline = getattr(args, "aa_baseline", None)
        aa_current = getattr(args, "aa_current", None)
        if (aa_baseline is None) != (aa_current is None):
            raise DiffError(
                "--aa-baseline and --aa-current must be provided together"
            )
        if aa_baseline is not None and args.noise_floor is not None:
            raise DiffError(
                "use either --noise-floor or --aa-baseline/--aa-current, not both"
            )
        if aa_baseline is not None:
            calibration = calibrate_noise_floor(
                aa_baseline,
                aa_current,
                reference=(args.baseline, args.current),
            )
            result = diff_snapshots(
                args.baseline,
                args.current,
                noise_floor=calibration.threshold,
                noise_floor_source=f"A/A {calibration.baseline_id} vs {calibration.current_id}",
            )
        else:
            result = diff_snapshots(
                args.baseline, args.current, noise_floor=args.noise_floor
            )
    except DiffError as exc:
        print(f"pulse diff: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(_format_diff(result))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "attach":
        return _attach(args)

    if args.command == "diff":
        return _diff(args)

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
