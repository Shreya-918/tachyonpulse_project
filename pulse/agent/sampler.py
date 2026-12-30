"""One sampling capture: stdlib ``profiling.sampling`` wrapped behind a small API.

This is the only module in the product that touches profiler internals (T1.4). It
attaches to a resolved PID, records a folded stack file (contract C2) and the binary
profile (ADR-004, required for differential flamegraphs) from the *same* pass, and
returns plain statistics so callers never parse the profiler's stdout.

The two collectors are fed through a tee: ``CollapsedStackCollector`` aggregates
identical consecutive stacks in batches, while ``BinaryCollector`` needs one write
per timestamp, so the tee expands each batch for the binary side.

Layer: ``pulse.agent`` (C0). Writes only the two files given to it.
"""
from __future__ import annotations

import _remote_debugging
import contextlib
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from profiling.sampling import CollapsedStackCollector
from profiling.sampling.binary_collector import BinaryCollector
from profiling.sampling.collector import iter_async_frames
from profiling.sampling.constants import (
    PROFILING_MODE_CPU,
    PROFILING_MODE_EXCEPTION,
    PROFILING_MODE_GIL,
    PROFILING_MODE_WALL,
)
from profiling.sampling.sample import SampleProfiler
from typing import Self

from pulse.agent.chunks import ChunkInfo, ChunkWriter, _sanitize_text
from pulse.agent.probe import PROBE_TIMEOUT_S, EventLoopProbeResult, probe_event_loop

MODE_CONSTANTS = {
    "wall": PROFILING_MODE_WALL,
    "cpu": PROFILING_MODE_CPU,
    "gil": PROFILING_MODE_GIL,
    "exception": PROFILING_MODE_EXCEPTION,
}
ASYNC_MODES = ("running", "all")
START_TIMEOUT_S = 15.0


class SamplerError(RuntimeError):
    """The sampler could not start, stop, or finish writing its output."""


def interval_usec_for(rate_hz: int) -> int:
    """Convert a sample rate in Hz to the profiler's microsecond interval."""
    if isinstance(rate_hz, bool) or not isinstance(rate_hz, int) or rate_hz <= 0:
        raise ValueError(f"rate_hz must be a positive integer, got {rate_hz!r}")
    return max(1, 1_000_000 // rate_hz)


@dataclass(frozen=True)
class SamplerResult:
    """What one capture produced. Plain data: no profiler objects leak out."""

    pid: int
    mode: str
    async_aware: bool
    async_mode: str | None
    all_threads: bool
    rate_hz: int
    interval_usec: int
    requested_duration_s: float | None
    duration_s: float
    samples: int
    errors: int
    sample_rate_hz: float
    error_rate_pct: float
    missed_pct: float
    folded_path: Path
    binary_path: Path
    folded_lines: int
    folded_bytes: int
    binary_bytes: int
    fallback: bool = False
    fallback_reason: str | None = None
    chunks: tuple[ChunkInfo, ...] = ()

    def summary(self) -> str:
        scope = "async-aware " + (self.async_mode or "running")
        if not self.async_aware:
            scope = "all threads" if self.all_threads else "main thread"
        lines = [
            f"capture  {self.mode} · {scope} · {self.rate_hz} Hz · {self.duration_s:.2f}s",
            (
                f"samples  {self.samples} in {self.duration_s:.2f}s "
                f"({self.sample_rate_hz:.1f} Hz), {self.errors} errors "
                f"({self.error_rate_pct:.2f}%), missed {self.missed_pct:.2f}%"
            ),
            f"binary   {self.binary_path} ({self.binary_bytes} bytes)",
        ]
        if self.chunks:
            lines.insert(
                2,
                (
                    f"chunks   {len(self.chunks)} files in {self.folded_path.parent} "
                    f"({self.folded_lines} stacks, {self.folded_bytes} bytes)"
                ),
            )
        else:
            lines.insert(
                2,
                (
                    f"folded   {self.folded_path} ({self.folded_lines} stacks, "
                    f"{self.folded_bytes} bytes)"
                ),
            )
        if self.fallback:
            reason = f" ({self.fallback_reason})" if self.fallback_reason else ""
            lines.append(f"fallback thread sampling was used{reason}")
        return "\n".join(lines)


def _sanitize_binary_frame(frame):
    """Return ``frame`` with UTF-8-safe text fields, reusing it when already clean.

    Python 3.15's ``BinaryWriter`` encodes frame filenames/functions through a C
    UTF-8 path. A lone surrogate from the unwinder raises ``UnicodeEncodeError`` and
    permanently breaks the writer, killing the whole capture. Sanitizing before the
    write keeps the binary usable; the same text sanitizer keeps it consistent with
    the folded C2 output.
    """
    filename = _sanitize_text(frame.filename)
    funcname = _sanitize_text(frame.funcname)
    if filename is frame.filename and funcname is frame.funcname:
        return frame
    return _remote_debugging.FrameInfo(
        (filename, frame.location, funcname, frame.opcode)
    )


def _sanitize_binary_stacks(stack_frames):
    """Sanitize an ``InterpreterInfo`` stack without rebuilding clean frames."""
    result = []
    changed_stack = False
    for interpreter in stack_frames:
        threads = []
        changed_interpreter = False
        for thread in interpreter.threads:
            frames = []
            changed_thread = False
            for frame in thread.frame_info:
                clean = _sanitize_binary_frame(frame)
                if clean is not frame:
                    changed_thread = True
                frames.append(clean)
            if changed_thread:
                thread = _remote_debugging.ThreadInfo(
                    (thread.thread_id, thread.status, frames)
                )
                changed_interpreter = True
            threads.append(thread)
        if changed_interpreter:
            interpreter = _remote_debugging.InterpreterInfo(
                (interpreter.interpreter_id, threads)
            )
            changed_stack = True
        result.append(interpreter)
    return result if changed_stack else stack_frames


def _async_stacks_for_binary(stack_frames):
    """Wrap async ``AwaitedInfo`` stacks so ``BinaryWriter`` accepts them.

    Python 3.15's stdlib forbids ``--binary`` together with ``--async-aware`` because
    the binary writer expects ``InterpreterInfo``/``ThreadInfo`` structseqs. We rebuild
    those structs from the stdlib's own ``iter_async_frames`` output, so the binary
    baseline and the folded file contain the same task-aware stacks (verified by
    replaying the binary through ``CollapsedStackCollector`` in tests).
    """
    threads = []
    for frames, thread_id, _leaf in iter_async_frames(stack_frames):
        clean_frames = [_sanitize_binary_frame(frame) for frame in frames]
        threads.append(_remote_debugging.ThreadInfo((thread_id, 0, clean_frames)))
    if not threads:
        return []
    return [_remote_debugging.InterpreterInfo((0, threads))]


class _TeeCollector:
    """Feed one sampling pass into both the folded and the binary collector."""

    def __init__(
        self,
        folded: CollapsedStackCollector | ChunkWriter,
        binary: BinaryCollector,
        *,
        async_aware: bool = False,
    ) -> None:
        self.folded = folded
        self.binary = binary
        self.async_aware = async_aware
        # The stdlib sampler's RLE batching passes a list of timestamps to
        # collect() only when the stack changes or the buffer fills. A chunked
        # stream must not attribute samples from earlier seconds to the chunk
        # that happens to be open when a long run of identical stacks flushes.
        # Deliver each sample immediately for chunked runs; keep batching for
        # single-file folded captures where only the total weight matters.
        self.aggregating = not isinstance(folded, ChunkWriter)
        self.sample_interval_usec = folded.sample_interval_usec
        self.running = True
        self.intervals = 0
        self.errors = 0
        self.stats: dict[str, float] = {}

    def collect(self, stack_frames, timestamps_us=None) -> None:
        weight = len(timestamps_us) if timestamps_us else 1
        self.intervals += weight
        self.folded.collect(stack_frames, timestamps_us=timestamps_us)
        binary_frames = stack_frames
        if self.async_aware:
            binary_frames = _async_stacks_for_binary(stack_frames)
            if not binary_frames:
                return
        else:
            binary_frames = _sanitize_binary_stacks(stack_frames)
        if timestamps_us:
            for timestamp_us in timestamps_us:
                self.binary.collect(binary_frames, timestamp_us=timestamp_us)
        else:
            self.binary.collect(binary_frames)

    def collect_failed_sample(self) -> None:
        self.errors += 1
        self.folded.collect_failed_sample()
        self.binary.collect_failed_sample()

    def set_stats(
        self,
        sample_interval_usec,
        duration_sec,
        sample_rate,
        error_rate=None,
        missed_samples=None,
        **kwargs,
    ) -> None:
        self.stats = {
            "duration_s": float(duration_sec),
            "sample_rate_hz": float(sample_rate),
            "error_rate_pct": float(error_rate or 0.0),
            "missed_pct": float(missed_samples or 0.0),
        }
        self.binary.set_stats(
            sample_interval_usec,
            duration_sec,
            sample_rate,
            error_rate,
            missed_samples,
            **kwargs,
        )


class Sampler:
    """Attach, sample once, and write ``folded_path`` + ``binary_path``.

    ``duration_s=None`` samples until ``stop()`` is called (used by streaming later).
    ``start()`` returns once the profiler is attached; ``stop()`` waits for the
    capture to finish, exports both files and returns a :class:`SamplerResult`.
    """

    def __init__(
        self,
        pid: int,
        *,
        folded_path: str | Path,
        binary_path: str | Path,
        rate_hz: int = 1000,
        mode: str = "wall",
        all_threads: bool = True,
        async_aware: bool = False,
        async_mode: str = "running",
        duration_s: float | None = None,
        chunk_interval_s: float | None = None,
        native: bool = False,
        gc: bool = True,
        probe_timeout_s: float = PROBE_TIMEOUT_S,
    ) -> None:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ValueError(f"pid must be a positive integer, got {pid!r}")
        if mode not in MODE_CONSTANTS:
            raise ValueError(f"mode must be one of {tuple(MODE_CONSTANTS)}, got {mode!r}")
        if async_mode not in ASYNC_MODES:
            raise ValueError(f"async_mode must be one of {ASYNC_MODES}, got {async_mode!r}")
        if async_aware:
            if all_threads:
                raise ValueError(
                    "async_aware=True cannot be combined with all_threads=True: Python 3.15's "
                    "sampler rejects that combination; pass all_threads=False with "
                    "--async-aware"
                )
            if mode != "wall":
                raise ValueError("async_aware=True only supports mode='wall'")
            if native:
                raise ValueError("async_aware=True does not support native frames")
            if not gc:
                raise ValueError("async_aware=True requires gc=True")
        if duration_s is not None and duration_s <= 0:
            raise ValueError(f"duration_s must be > 0 or None, got {duration_s!r}")
        if chunk_interval_s is not None and chunk_interval_s <= 0:
            raise ValueError(
                f"chunk_interval_s must be > 0 or None, got {chunk_interval_s!r}"
            )
        if probe_timeout_s <= 0:
            raise ValueError(f"probe_timeout_s must be > 0, got {probe_timeout_s!r}")

        self.pid = pid
        self.rate_hz = rate_hz
        self.interval_usec = interval_usec_for(rate_hz)
        self.mode = mode
        self.mode_constant = MODE_CONSTANTS[mode]
        self.all_threads = bool(all_threads)
        self.async_aware = bool(async_aware)
        self.async_mode = async_mode if async_aware else None
        self.duration_s = duration_s
        self.chunk_interval_s = chunk_interval_s
        self.native = bool(native)
        self.gc = bool(gc)
        self.probe_timeout_s = float(probe_timeout_s)
        self.fallback = False
        self.fallback_reason: str | None = None
        self.probe_result: EventLoopProbeResult | None = None
        self.folded_path = Path(folded_path)
        self.binary_path = Path(binary_path)
        if self.folded_path.resolve() == self.binary_path.resolve():
            raise ValueError("folded_path and binary_path must be different files")

        self._async_argument: str | bool = self.async_mode if self.async_aware else False
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._tee: _TeeCollector | None = None
        self._error: BaseException | None = None
        self._result: SamplerResult | None = None
        self._chunks: tuple[ChunkInfo, ...] = ()

    # ---- lifecycle --------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            raise SamplerError("sampler has already been started")
        # T2.1: never enter async-aware sampling on a target without a running loop;
        # the stdlib unwinder returns 100% sample errors and an empty profile there.
        if self.async_aware:
            self._preflight_async()
        self._check_parents()
        self._ready.clear()
        self._error = None
        self._result = None
        self._chunks = ()
        self._thread = threading.Thread(
            target=self._sample,
            name=f"pulse-sampler-{self.pid}",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(timeout=START_TIMEOUT_S):
            self._thread = None
            raise SamplerError(f"sampler for pid {self.pid} did not start in time")
        if self._error is not None:
            self._thread = None
            raise SamplerError(
                f"cannot sample pid {self.pid}: {self._error}"
            ) from self._error

    def stop(self) -> SamplerResult:
        if self._thread is None:
            raise SamplerError("sampler was not started")
        if self._thread.is_alive():
            if self._tee is not None:
                self._tee.running = False
            timeout = 30.0 + (self.duration_s or 0.0)
            self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            raise SamplerError(f"sampler for pid {self.pid} did not stop in time")
        self._thread = None
        if self._error is not None:
            raise SamplerError(f"sampling pid {self.pid} failed: {self._error}") from self._error
        if self._result is None:
            raise SamplerError(f"sampling pid {self.pid} produced no result")
        return self._result

    def run(self, duration_s: float | None = None) -> SamplerResult:
        """Blocking convenience: start, wait for the capture, return the result."""
        if duration_s is not None:
            if duration_s <= 0:
                raise ValueError(f"duration_s must be > 0, got {duration_s!r}")
            self.duration_s = duration_s
        self.start()
        if self._thread is not None:
            if self.duration_s is None:
                # Open-ended capture: run until Ctrl+C (or another thread calls stop()).
                try:
                    while self._thread is not None and self._thread.is_alive():
                        self._thread.join(timeout=0.5)
                except KeyboardInterrupt:
                    pass
            else:
                self._thread.join(timeout=30.0 + self.duration_s)
        return self.stop()

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            self.stop()
        except SamplerError:
            if exc_type is None:
                raise
        return False

    # ---- worker -----------------------------------------------------------
    def _preflight_async(self) -> None:
        """Confirm the target has a running asyncio loop or switch to thread mode."""
        try:
            probe = probe_event_loop(self.pid, timeout_s=self.probe_timeout_s)
        except Exception as exc:  # noqa: BLE001 - probe failures fall back safely
            probe = EventLoopProbeResult(pid=self.pid, error=str(exc))
        self.probe_result = probe
        if probe.usable:
            return

        if probe.error is not None:
            reason = f"event loop probe failed: {probe.error}"
        elif probe.running_loop:
            reason = "the running event loop has no asyncio tasks"
        else:
            reason = "no running asyncio event loop was found"

        self.fallback = True
        self.fallback_reason = reason
        self.async_aware = False
        self.async_mode = None
        self._async_argument = False
        # Fallback is thread sampling, so all threads are sampled; async_aware is
        # cleared first, so the two modes are never combined.
        self.all_threads = True
        print(
            f"pulse: warning: async-aware sampling requested for pid {self.pid}, but "
            f"{reason}; falling back to thread sampling",
            file=sys.stderr,
            flush=True,
        )

    def _check_parents(self) -> None:
        for path in (self.folded_path, self.binary_path):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise SamplerError(f"cannot create output directory {path.parent}: {exc}") from exc

    def _sample(self) -> None:
        folded: CollapsedStackCollector | ChunkWriter | None = None
        binary: BinaryCollector | None = None
        profiler: SampleProfiler | None = None
        ticker: threading.Thread | None = None
        stop_ticker = threading.Event()
        started = time.perf_counter()
        try:
            try:
                if self.chunk_interval_s is None:
                    folded = CollapsedStackCollector(self.interval_usec)
                else:
                    folded = ChunkWriter(
                        self.folded_path.parent,
                        interval_s=self.chunk_interval_s,
                        rate_hz=self.rate_hz,
                        async_aware=self.async_aware,
                        fallback=self.fallback,
                    )
                binary = BinaryCollector(
                    str(self.binary_path),
                    self.interval_usec,
                    mode=self.mode_constant,
                    capture_config={
                        "all_threads": self.all_threads,
                        "native": self.native,
                        "gc": self.gc,
                    },
                )
                tee = _TeeCollector(folded, binary, async_aware=self.async_aware)
                self._tee = tee
                profiler = SampleProfiler(
                    self.pid,
                    self.interval_usec,
                    self.all_threads,
                    mode=self.mode_constant,
                    native=self.native,
                    gc=self.gc,
                )
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - stdlib raises SystemExit
                self._error = exc
                self._cleanup_failed_start(binary)
                self._ready.set()
                return

            self._ready.set()
            started = time.perf_counter()
            if isinstance(folded, ChunkWriter):
                ticker = threading.Thread(
                    target=self._rotate_loop,
                    args=(folded, stop_ticker),
                    name=f"pulse-chunks-{self.pid}",
                    daemon=True,
                )
                ticker.start()
            try:
                profiler.sample(tee, self.duration_s, async_aware=self._async_argument)
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - forwarded to stop()
                self._error = exc
            elapsed = time.perf_counter() - started

            export_error: Exception | None = None
            stop_ticker.set()
            if ticker is not None:
                ticker.join(timeout=5.0)
            try:
                binary.export()
                folded.export(str(self.folded_path))
            except Exception as exc:  # noqa: BLE001 - keep partial stats, report in stop()
                export_error = exc
            if export_error is not None and self._error is None:
                self._error = export_error
            if isinstance(folded, ChunkWriter):
                self._chunks = folded.chunks
                if folded.rotation_failures:
                    print(
                        f"pulse: warning: {folded.rotation_failures} chunk rotation "
                        f"failure(s): {folded.last_rotation_error}",
                        file=sys.stderr,
                        flush=True,
                    )

            try:
                self._result = self._build_result(tee, elapsed)
            except Exception as exc:  # noqa: BLE001 - surface through stop(), never hang
                if self._error is None:
                    self._error = exc
        finally:
            self._ready.set()

    @staticmethod
    def _rotate_loop(writer: ChunkWriter, stop: threading.Event) -> None:
        while not stop.wait(0.1):
            # The ticker is a daemon thread with no supervisor: an unhandled error
            # would silently stop all future chunk writes, so catch and record.
            try:
                writer.rotate_if_due()
            except Exception as exc:  # noqa: BLE001 - ticker must outlive any bad frame
                with contextlib.suppress(Exception):
                    writer.note_rotation_error(exc)

    def _cleanup_failed_start(self, binary: BinaryCollector | None) -> None:
        if binary is not None:
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                binary.export()
        for path in (self.folded_path, self.binary_path):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    def _build_result(self, tee: _TeeCollector, elapsed: float) -> SamplerResult:
        stats = tee.stats
        duration = stats.get("duration_s", elapsed)
        if not duration:
            duration = elapsed
        rate = stats.get("sample_rate_hz")
        if rate is None:
            rate = tee.intervals / duration if duration > 0 else 0.0
        error_rate = stats.get("error_rate_pct")
        if error_rate is None:
            attempts = tee.intervals + tee.errors
            error_rate = (tee.errors / attempts * 100.0) if attempts else 0.0
        missed = stats.get("missed_pct", 0.0)

        chunks = self._chunks
        folded_paths = [chunk.folded_path for chunk in chunks] or [self.folded_path]
        folded_lines = 0
        folded_bytes = 0
        for path in folded_paths:
            if not path.exists():
                continue
            try:
                folded_bytes += path.stat().st_size
                # Count non-empty lines without decoding: counting stats must never
                # fail on a corrupt/unusual folded byte, and binary iteration is cheap.
                with path.open("rb") as handle:
                    folded_lines += sum(1 for line in handle if line.strip())
            except OSError:
                continue
        return SamplerResult(
            pid=self.pid,
            mode=self.mode,
            async_aware=self.async_aware,
            async_mode=self.async_mode,
            all_threads=self.all_threads,
            rate_hz=self.rate_hz,
            interval_usec=self.interval_usec,
            requested_duration_s=self.duration_s,
            duration_s=duration,
            samples=tee.intervals,
            errors=tee.errors,
            sample_rate_hz=rate,
            error_rate_pct=error_rate,
            missed_pct=missed,
            folded_path=self.folded_path,
            binary_path=self.binary_path,
            folded_lines=folded_lines,
            folded_bytes=folded_bytes,
            binary_bytes=self.binary_path.stat().st_size if self.binary_path.exists() else 0,
            fallback=self.fallback,
            fallback_reason=self.fallback_reason,
            chunks=chunks,
        )
