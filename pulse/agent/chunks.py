"""Rolling chunk writer for ``pulse stream`` (contracts C1, C2 and C7).

One folded file per time window plus one C7 metadata file. The binary profile is *not*
chunked: ``samples.bin`` stays a single continuous file for the session (ADR-004).

The sampler aggregates identical stacks, so chunks are flushed by a ticker on wall-clock
time, not by ``collect()`` calls. A lock keeps the ticker's export from racing the
sampling thread's counter updates.

Layer: ``pulse.agent`` (C0). Writes only inside ``chunks/``.
"""
from __future__ import annotations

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


def _write_folded(collector: CollapsedStackCollector, path: Path) -> None:
    """Write C2 folded text exactly like the stdlib collector, without its print()."""
    lines: list[tuple[str, int]] = []
    for (call_tree, thread_id), count in collector.stack_counter.items():
        parts = [f"tid:{thread_id}"]
        for filename, line, funcname in call_tree:
            if filename == "~" and line == 0:
                parts.append(funcname)
            else:
                parts.append(f"{os.path.basename(filename)}:{funcname}:{line}")
        lines.append((";".join(parts), count))

    lines.sort(key=lambda row: (-row[1], row[0]))
    with path.open("w", encoding="utf-8", errors="surrogatepass") as handle:
        for stack, count in lines:
            handle.write(f"{stack} {count}\n")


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
            written = self._close_locked()
            self._current = CollapsedStackCollector(self.sample_interval_usec)
            self._chunk_started_monotonic = current
            self._chunk_started_ns = time.time_ns()
            self._samples = 0
            self._errors = 0
            return written

    def _close_locked(self) -> ChunkInfo | None:
        if self._samples == 0:
            return None
        self._seq += 1
        folded_path = self.chunk_dir / f"{self._seq:06d}.folded"
        meta_path = self.chunk_dir / f"{self._seq:06d}.json"
        _write_folded(self._current, folded_path)

        info = ChunkInfo(
            seq=self._seq,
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
        temporary = meta_path.with_suffix(".json.tmp")
        temporary.write_text(payload, encoding="utf-8", newline="\n")
        os.replace(temporary, meta_path)
        self._chunks.append(info)
        return info

    @property
    def chunks(self) -> tuple[ChunkInfo, ...]:
        with self._lock:
            return tuple(self._chunks)
