"""Rolling chunk writer for ``pulse stream`` (contracts C1, C2 and C7).

One folded file per time window plus one C7 metadata file. The binary profile is *not*
chunked: ``samples.bin`` stays a single continuous file for the session (ADR-004).

The sampler aggregates identical stacks, so chunks are flushed by a ticker on wall-clock
time, not by ``collect()`` calls. A lock keeps the ticker's export from racing the
sampling thread's counter updates.

Layer: ``pulse.agent`` (C0). Writes only inside ``chunks/``.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from profiling.sampling import CollapsedStackCollector


@dataclass(frozen=True)
class ChunkInfo:
    """One written chunk (C7)."""

    seq: int
    ts_ns: int
    samples: int
    errors: int
    rate_hz: int
    async_aware: bool
    fallback: bool
    folded_path: Path
    meta_path: Path

    def manifest(self) -> dict:
        return {
            "seq": self.seq,
            "ts_ns": self.ts_ns,
            "samples": self.samples,
            "errors": self.errors,
            "rate_hz": self.rate_hz,
            "async_aware": self.async_aware,
            "fallback": self.fallback,
        }


def _sanitize_text(value: object) -> str:
    """Make one folded field safe to write as a single valid UTF-8 frame part.

    The stdlib unwinder can occasionally return garbage strings for unknown frames
    (lone surrogates or arbitrary code points). C2 promises UTF-8 lines with one frame
    per ``;`` and one record per line, so replace surrogates/control characters and
    separators instead of emitting WTF-8 or breaking the line structure.
    """
    try:
        # Fast path for ordinary Python filenames/functions: C-level checks avoid a
        # per-character Python loop on every sampled frame.
        if (
            type(value) is str
            and value.isascii()
            and value.isprintable()
            and ";" not in value
        ):
            return value
        text = str(value)
        # Filter code points directly: no decode step means no codec can reject a
        # garbage unwinder string, and replacing lone surrogates keeps UTF-8 output valid.
        # ``"".join`` always returns an exact plain ``str``, even if ``value`` was a
        # ``str`` subclass with an overridden ``encode``. The whole loop is inside the
        # guard because a malformed C-level frame string can even raise SystemError
        # while being constructed or iterated; one bad field must not lose a chunk.
        return "".join(
            "?"
            if ord(char) < 32
            or ord(char) == 127
            or char == ";"
            or 0xD800 <= ord(char) <= 0xDFFF
            else char
            for char in text
        )
    except Exception:  # noqa: BLE001 - sanitization must never fail a chunk write
        return "?"


def _write_folded(collector: CollapsedStackCollector, path: Path) -> None:
    """Write C2 folded text exactly like the stdlib collector, without its print()."""
    aggregated: dict[str, int] = {}
    for (call_tree, thread_id), count in collector.stack_counter.items():
        parts = [f"tid:{_sanitize_text(thread_id)}"]
        for filename, line, funcname in call_tree:
            if filename == "~" and line == 0:
                parts.append(_sanitize_text(funcname))
            else:
                clean_file = _sanitize_text(os.path.basename(_sanitize_text(filename)))
                clean_func = _sanitize_text(funcname)
                parts.append(f"{clean_file}:{clean_func}:{_sanitize_text(line)}")
        stack = ";".join(parts)
        aggregated[stack] = aggregated.get(stack, 0) + int(count)

    lines = sorted(aggregated.items(), key=lambda row: (-row[1], row[0]))
    temporary = path.with_name(f"{path.name}.tmp")
    try:
        # Write bytes explicitly: every line is valid UTF-8 with a bare LF. A temp
        # file + replace keeps a failed rotation from leaving a partial chunk.
        with temporary.open("wb") as handle:
            for stack, count in lines:
                handle.write(f"{stack} {count}\n".encode("utf-8", errors="replace"))
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


class ChunkWriter:
    """A collector-shaped sink that rotates ``chunks/<seq>.folded`` every interval.

    ``collect`` and ``collect_failed_sample`` are called by the sampler thread;
    ``rotate_if_due`` is called by a ticker thread; ``export`` is called once at stop.
    All three share one lock so a rotation never sees a half-updated counter.
    """

    aggregating = True

    def __init__(
        self,
        chunk_dir: str | Path,
        *,
        interval_s: float,
        rate_hz: int,
        async_aware: bool = False,
        fallback: bool = False,
    ) -> None:
        if interval_s <= 0:
            raise ValueError(f"interval_s must be > 0, got {interval_s!r}")
        # Imported here because sampler.py imports this module; the call runs after both
        # modules are loaded.
        from pulse.agent.sampler import interval_usec_for

        self.chunk_dir = Path(chunk_dir)
        self.chunk_dir.mkdir(parents=True, exist_ok=True)
        self.interval_s = float(interval_s)
        self.rate_hz = rate_hz
        self.sample_interval_usec = interval_usec_for(rate_hz)
        self.async_aware = bool(async_aware)
        self.fallback = bool(fallback)

        self._lock = threading.RLock()
        self._current = CollapsedStackCollector(self.sample_interval_usec)
        self._chunk_started_monotonic = time.monotonic()
        self._chunk_started_ns = time.time_ns()
        self._samples = 0
        self._errors = 0
        self._seq = 0
        self._chunks: list[ChunkInfo] = []
        self._closed = False
        self._rotation_failures = 0
        self._last_rotation_error: str | None = None
        self._window_failures = 0

    # ---- collector interface ---------------------------------------------
    def collect(self, stack_frames, timestamps_us=None) -> None:
        weight = len(timestamps_us) if timestamps_us else 1
        with self._lock:
            if self._closed:
                return
            self._current.collect(stack_frames, timestamps_us=timestamps_us)
            self._samples += weight

    def collect_failed_sample(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._errors += 1
            self._current.collect_failed_sample()

    def export(self, filename=None) -> bool:  # filename kept for collector compatibility
        with self._lock:
            if self._closed:
                return False
            self._closed = True
            return self._close_locked() is not None

    # ---- rotation ---------------------------------------------------------
    def rotate_if_due(self, now: float | None = None) -> ChunkInfo | None:
        """Flush the current window if it has reached the interval."""
        current = time.monotonic() if now is None else now
        with self._lock:
            if self._closed:
                return None
            if current - self._chunk_started_monotonic < self.interval_s:
                return None
            try:
                written = self._close_locked()
            except Exception as exc:  # noqa: BLE001 - a bad window must not kill chunking
                self._record_error_locked(exc)
                self._window_failures += 1
                if self._window_failures >= 3:
                    # Give up on a poisoned window after three attempts so later
                    # windows can still be written, and start the next one cleanly.
                    self._current = CollapsedStackCollector(self.sample_interval_usec)
                    self._chunk_started_monotonic = current
                    self._chunk_started_ns = time.time_ns()
                    self._samples = 0
                    self._errors = 0
                    self._window_failures = 0
                return None
            self._window_failures = 0
            self._current = CollapsedStackCollector(self.sample_interval_usec)
            self._chunk_started_monotonic = current
            self._chunk_started_ns = time.time_ns()
            self._samples = 0
            self._errors = 0
            return written

    def note_rotation_error(self, exc: BaseException) -> None:
        """Record an error from the ticker's defensive outer catch."""
        with self._lock:
            self._record_error_locked(exc)

    def _record_error_locked(self, exc: BaseException) -> None:
        self._rotation_failures += 1
        self._last_rotation_error = f"{type(exc).__name__}: {exc}"

    @property
    def rotation_failures(self) -> int:
        with self._lock:
            return self._rotation_failures

    @property
    def last_rotation_error(self) -> str | None:
        with self._lock:
            return self._last_rotation_error

    def _close_locked(self) -> ChunkInfo | None:
        if self._samples == 0:
            return None
        seq = self._seq + 1
        folded_path = self.chunk_dir / f"{seq:06d}.folded"
        meta_path = self.chunk_dir / f"{seq:06d}.json"
        temporary = meta_path.with_suffix(".json.tmp")
        try:
            _write_folded(self._current, folded_path)
            info = ChunkInfo(
                seq=seq,
                ts_ns=self._chunk_started_ns,
                samples=self._samples,
                errors=self._errors,
                rate_hz=self.rate_hz,
                async_aware=self.async_aware,
                fallback=self.fallback,
                folded_path=folded_path,
                meta_path=meta_path,
            )
            payload = json.dumps(info.manifest()) + "\n"
            temporary.write_text(payload, encoding="utf-8", newline="\n")
            os.replace(temporary, meta_path)
        except BaseException:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                folded_path.unlink(missing_ok=True)
            raise
        self._seq = seq
        self._chunks.append(info)
        return info

    @property
    def chunks(self) -> tuple[ChunkInfo, ...]:
        with self._lock:
            return tuple(self._chunks)
