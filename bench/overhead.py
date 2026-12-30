"""T2.6 overhead audit: control vs sampler vs sampler+blocker vs async-aware.

Runs the real chaos target, the real ``pulse stream`` capture path and the raw-socket
load generator in ``bench/load.py``. Every accepted run gets a fresh target process,
fixed concurrency, a warmup window and a measured window; configurations are ordered by
block randomization (one random permutation of the configs per block) with a recorded
seed. Results are written incrementally to a raw CSV plus a summary JSON.

The headline gate is median throughput degradation < 2% at 1 kHz ``wall`` on ``/fast``
with ``--no-workers``. ``--async-aware``, sampler+blocker, the workers-on set, control
drift (>2% => INCONCLUSIVE), generator headroom and capture coverage/rate are all
evaluated separately and never folded into the sampler-only figure.

    python bench/overhead.py --calibrate --target-cpu 8 --load-cpu 10
    python bench/overhead.py --clients 64 --target-cpu 8 --load-cpu 10 --capture-cpu 0

Layer note: this is offline benchmark tooling, not part of the ``pulse`` runtime layers.
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import math
import os
import random
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PYTHON = sys.executable
LOAD_SCRIPT = Path(__file__).resolve().with_name("load.py")
CHAOS_RUN = ROOT / "targets" / "chaos_app" / "run.py"
DEFAULT_WARMUP_S = 10.0
DEFAULT_MEASURE_S = 15.0
DEFAULT_RUNS = 10
DEFAULT_CLIENTS = 64
DEFAULT_SEED = 20261229
DEFAULT_RATE_HZ = 1000
SMALL_RATE_HZ = 100
MODE = "wall"
PATH = "/fast"
CHUNK_INTERVAL_S = 1.0
CAPTURE_TAIL_MARGIN_S = 8.0
BLOCKER_THRESHOLD_MS = 20.0
MIN_SERVER_CPU_PCT = 85.0
MAX_GENERATOR_CPU_PCT = 70.0
OVERHEAD_LIMIT_PCT = 2.0
CONTROL_DRIFT_LIMIT_PCT = 2.0
MIN_RATE_FRACTION = 0.90
GAP_TOLERANCE_S = 0.5
COVERAGE_MARGIN_S = 0.5

RAW_CSV_FIELDS = (
    "order",
    "attempt",
    "batch",
    "block",
    "position",
    "config",
    "rate_hz",
    "mode",
    "workers",
    "clients",
    "warmup_s",
    "measure_s",
    "target_pid",
    "target_cpu",
    "load_cpu",
    "capture_cpu",
    "session_id",
    "run_dir",
    "throughput_rps",
    "requests",
    "errors",
    "p50_ms",
    "p99_ms",
    "avg_ms",
    "max_ms",
    "generator_cpu_pct",
    "server_cpu_pct",
    "elapsed_s",
    "measure_start_ns",
    "measure_end_ns",
    "load_returncode",
    "target_alive",
    "manifest_status",
    "manifest_async_aware",
    "manifest_async_mode",
    "manifest_fallback",
    "manifest_blocker",
    "manifest_blocker_threshold_ms",
    "manifest_total_samples",
    "chunk_count",
    "achieved_hz",
    "successful_hz",
    "capture_error_rate_pct",
    "pre_margin_s",
    "post_margin_s",
    "max_gap_s",
    "coverage_ok",
    "achieved_ok",
    "clean_probe_ok",
    "clean_probe_latency_ms",
    "clean_probe_threads",
    "clean_probe_tools",
    "blocker_file_bytes",
    "pulse_stdout_has_blocker",
    "pulse_returncode",
    "valid",
    "invalid_reasons",
)

CALIBRATION_FIELDS = (
    "clients",
    "warmup_s",
    "measure_s",
    "throughput_rps",
    "p50_ms",
    "p99_ms",
    "errors",
    "generator_cpu_pct",
    "server_cpu_pct",
    "target_cpu",
    "load_cpu",
    "valid",
)

CONFIG_DISPLAY = {
    "control": "control",
    "sampler_only": "sampler only",
    "sampler_blocker": "sampler + blocker",
    "async_aware": "async-aware",
}


@dataclass(frozen=True)
class BatchSpec:
    key: str
    title: str
    workers: bool
    rate_hz: int
    configs: tuple[str, ...]


@dataclass(frozen=True)
class RunSpec:
    order: int
    batch: str
    block: int
    position: int
    config: str


BATCHES: tuple[BatchSpec, ...] = (
    BatchSpec(
        key="no_workers_100hz",
        title="No workers, 100 Hz wall",
        workers=False,
        rate_hz=SMALL_RATE_HZ,
        configs=("control", "sampler_only", "sampler_blocker"),
    ),
    BatchSpec(
        key="no_workers_1khz",
        title="No workers, 1 kHz wall",
        workers=False,
        rate_hz=DEFAULT_RATE_HZ,
        configs=("control", "sampler_only", "sampler_blocker", "async_aware"),
    ),
    BatchSpec(
        key="workers_1khz",
        title="Workers on, 1 kHz wall",
        workers=True,
        rate_hz=DEFAULT_RATE_HZ,
        configs=("control", "sampler_only", "sampler_blocker", "async_aware"),
    ),
)
BATCH_BY_KEY = {batch.key: batch for batch in BATCHES}


def config_flags(config: str) -> dict[str, bool]:
    if config == "control":
        return {"blocker": False, "async_aware": False, "is_control": True}
    if config == "sampler_only":
        return {"blocker": False, "async_aware": False, "is_control": False}
    if config == "sampler_blocker":
        return {"blocker": True, "async_aware": False, "is_control": False}
    if config == "async_aware":
        return {"blocker": False, "async_aware": True, "is_control": False}
    raise ValueError(f"unknown config {config!r}")


def build_stream_command(
    *,
    config: str,
    rate_hz: int,
    pid: int,
    duration_s: float,
    out_dir: Path,
    interval_s: float = CHUNK_INTERVAL_S,
) -> list[str]:
    """Build the real ``pulse stream`` CLI command for a non-control config."""
    flags = config_flags(config)
    if flags["is_control"]:
        raise ValueError("control has no capture command")
    command = [
        PYTHON,
        "-u",
        "-m",
        "pulse",
        "stream",
        "--pid",
        str(pid),
        "--rate",
        str(rate_hz),
        "--mode",
        MODE,
        "--interval",
        f"{interval_s:g}",
        "-d",
        f"{duration_s:g}",
        "--out",
        str(out_dir),
    ]
    if flags["blocker"]:
        command.append("--blocker")
    if flags["async_aware"]:
        command.extend(["--async-aware", "--async-mode", "running"])
    return command


def build_schedule(
    batches: Sequence[BatchSpec] = BATCHES,
    *,
    runs: int = DEFAULT_RUNS,
    seed: int = DEFAULT_SEED,
) -> list[RunSpec]:
    """Block-randomized schedule: each block is a random permutation of its configs."""
    if runs < 1:
        raise ValueError("runs must be >= 1")
    rng = random.Random(seed)
    schedule: list[RunSpec] = []
    order = 0
    for batch in batches:
        for block in range(1, runs + 1):
            names = list(batch.configs)
            rng.shuffle(names)
            for position, name in enumerate(names, start=1):
                order += 1
                schedule.append(
                    RunSpec(
                        order=order,
                        batch=batch.key,
                        block=block,
                        position=position,
                        config=name,
                    )
                )
    return schedule


def control_drift_pct(values: Sequence[float]) -> float:
    """Relative drift between the first-half and last-half medians of control runs."""
    if len(values) < 2:
        raise ValueError("control drift needs at least two values")
    half = len(values) // 2
    first = float(statistics.median(values[:half]))
    last = float(statistics.median(values[-half:]))
    average = (first + last) / 2.0
    if average == 0.0:
        return 0.0 if first == last else math.inf
    return abs(first - last) / abs(average) * 100.0


def cv_pct(values: Sequence[float]) -> float:
    """Sample coefficient of variation in percent (0 for fewer than two values)."""
    if len(values) < 2:
        return 0.0
    mean = statistics.fmean(values)
    if mean == 0.0:
        return 0.0
    return statistics.stdev(values) / mean * 100.0


def validate_manifest(
    manifest: dict,
    *,
    config: str,
    rate_hz: int,
    expected_pid: int,
) -> list[str]:
    """Return C5 manifest mismatches for one attached run (empty means valid)."""
    reasons: list[str] = []
    expected_async = config == "async_aware"
    expected_blocker = config == "sampler_blocker"
    if manifest.get("status") != "complete":
        reasons.append(f"manifest status={manifest.get('status')!r}, expected 'complete'")
    if manifest.get("mode") != MODE:
        reasons.append(f"manifest mode={manifest.get('mode')!r}, expected {MODE!r}")
    if manifest.get("rate_hz") != rate_hz:
        reasons.append(f"manifest rate_hz={manifest.get('rate_hz')!r}, expected {rate_hz}")
    if manifest.get("pid") != expected_pid:
        reasons.append(
            f"manifest pid={manifest.get('pid')!r}, expected target pid {expected_pid}"
        )
    total = manifest.get("total_samples")
    if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
        reasons.append(f"manifest total_samples={total!r}, expected > 0")
    if manifest.get("async_aware") is not expected_async:
        reasons.append(
            f"manifest async_aware={manifest.get('async_aware')!r}, "
            f"expected {expected_async}"
        )
    expected_async_mode = "running" if expected_async else None
    if manifest.get("async_mode") != expected_async_mode:
        reasons.append(
            f"manifest async_mode={manifest.get('async_mode')!r}, "
            f"expected {expected_async_mode!r}"
        )
    if manifest.get("fallback") is not False:
        reasons.append(f"manifest fallback={manifest.get('fallback')!r}, expected False")
    if manifest.get("blocker") is not expected_blocker:
        reasons.append(
            f"manifest blocker={manifest.get('blocker')!r}, expected {expected_blocker}"
        )
    threshold = manifest.get("blocker_threshold_ms")
    if expected_blocker:
        if threshold != BLOCKER_THRESHOLD_MS:
            reasons.append(
                f"manifest blocker_threshold_ms={threshold!r}, "
                f"expected {BLOCKER_THRESHOLD_MS:g}"
            )
    elif threshold is not None:
        reasons.append(f"manifest blocker_threshold_ms={threshold!r}, expected None")
    return reasons


def load_chunk_records(session_dir: Path) -> list[dict]:
    """Read C7 chunk metadata in seq order and attach file close times."""
    records: list[dict] = []
    chunk_dir = session_dir / "chunks"
    if not chunk_dir.is_dir():
        return records
    paths = sorted(chunk_dir.glob("*.json"))
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        try:
            payload["close_ns"] = path.stat().st_mtime_ns
        except OSError:
            payload["close_ns"] = None
        records.append(payload)
    records.sort(key=lambda item: int(item.get("seq", 0)))
    return records


def analyze_chunks(
    chunks: Sequence[dict],
    *,
    measure_start_ns: int,
    measure_end_ns: int,
    rate_hz: int,
    interval_s: float = CHUNK_INTERVAL_S,
    min_rate_fraction: float = MIN_RATE_FRACTION,
    gap_tolerance_s: float = GAP_TOLERANCE_S,
    coverage_margin_s: float = COVERAGE_MARGIN_S,
) -> dict[str, object]:
    """Validate C7 window coverage/gaps and integrate achieved sample rate in-window.

    ``achieved_hz`` is the sampling-attempt cadence (``samples + errors``) integrated
    over the measured window against the requested rate. ``successful_hz`` is the
    successful-stack sample rate; the failed-attempt fraction is reported separately as
    ``error_rate_pct`` rather than folded into the rate gate.
    """
    window_s = (measure_end_ns - measure_start_ns) / 1e9
    if window_s <= 0:
        raise ValueError("measure_end_ns must be greater than measure_start_ns")
    empty = {
        "chunk_count": 0,
        "achieved_hz": 0.0,
        "successful_hz": 0.0,
        "required_hz": round(rate_hz * min_rate_fraction, 3),
        "error_rate_pct": 100.0,
        "pre_margin_s": 0.0,
        "post_margin_s": 0.0,
        "max_gap_s": 0.0,
        "window_covered_fraction": 0.0,
        "seq_ok": False,
        "coverage_ok": False,
        "no_gaps_ok": False,
        "achieved_ok": False,
        "rate_meta_ok": False,
        "clock_ok": False,
        "ok": False,
    }
    if not chunks:
        return empty

    ordered = sorted(chunks, key=lambda item: int(item.get("seq", 0)))
    reasons: list[str] = []
    interval_ns = round(interval_s * 1e9)
    intervals: list[tuple[int, int]] = []
    samples: list[int] = []
    errors: list[int] = []
    seqs: list[int] = []
    rate_meta_ok = True
    clock_ok = True
    for index, chunk in enumerate(ordered):
        try:
            start_ns = int(chunk["ts_ns"])
            sample_count = int(chunk.get("samples", 0))
            error_count = int(chunk.get("errors", 0))
            seq = int(chunk.get("seq", index + 1))
        except (KeyError, TypeError, ValueError):
            clock_ok = False
            reasons.append(f"malformed chunk at index {index}")
            continue
        if sample_count < 0 or error_count < 0:
            clock_ok = False
            reasons.append(f"negative chunk counts at seq {seq}")
        if chunk.get("rate_hz") != rate_hz:
            rate_meta_ok = False
            reasons.append(
                f"chunk seq {seq} rate_hz={chunk.get('rate_hz')!r}, expected {rate_hz}"
            )
        end_ns: int | None = None
        close_ns = chunk.get("close_ns")
        if isinstance(close_ns, (int, float)) and close_ns > start_ns:
            end_ns = int(close_ns)
        elif index + 1 < len(ordered):
            try:
                next_start = int(ordered[index + 1]["ts_ns"])
            except (KeyError, TypeError, ValueError):
                next_start = 0
            if next_start > start_ns:
                end_ns = next_start
        if end_ns is None:
            end_ns = start_ns + interval_ns
        if end_ns <= start_ns:
            clock_ok = False
            end_ns = start_ns + interval_ns
            reasons.append(f"non-increasing chunk window at seq {seq}")
        seqs.append(seq)
        intervals.append((start_ns, end_ns))
        samples.append(sample_count)
        errors.append(error_count)

    if not intervals:
        return {**empty, "seq_ok": False, "rate_meta_ok": rate_meta_ok}

    seq_ok = seqs == list(range(1, len(seqs) + 1))
    if not seq_ok:
        reasons.append(f"chunk seqs are not contiguous from 1: {seqs}")

    margin_ns = round(coverage_margin_s * 1e9)
    required_start = measure_start_ns - margin_ns
    required_end = measure_end_ns + margin_ns
    capture_start_ns = intervals[0][0]
    capture_end_ns = max(end_ns for _start_ns, end_ns in intervals)
    pre_margin_s = (measure_start_ns - capture_start_ns) / 1e9
    post_margin_s = (capture_end_ns - measure_end_ns) / 1e9

    clipped: list[tuple[int, int]] = []
    for start_ns, end_ns in intervals:
        clipped_start = max(start_ns, required_start)
        clipped_end = min(end_ns, required_end)
        if clipped_end > clipped_start:
            clipped.append((clipped_start, clipped_end))
    clipped.sort()
    merged: list[list[int]] = []
    for clipped_start, clipped_end in clipped:
        if not merged or clipped_start > merged[-1][1]:
            merged.append([clipped_start, clipped_end])
        else:
            merged[-1][1] = max(merged[-1][1], clipped_end)
    required_span_ns = required_end - required_start
    if merged:
        gaps_ns = [max(0, merged[0][0] - required_start)]
        for prev, current in itertools.pairwise(merged):
            gaps_ns.append(max(0, current[0] - prev[1]))
        gaps_ns.append(max(0, required_end - merged[-1][1]))
        covered_ns = sum(end_ns - start_ns for start_ns, end_ns in merged)
    else:
        gaps_ns = [required_span_ns]
        covered_ns = 0
    max_gap_s = max(gaps_ns) / 1e9
    required_coverage_fraction = covered_ns / required_span_ns if required_span_ns > 0 else 0.0
    no_gaps_ok = max_gap_s <= gap_tolerance_s + 1e-9
    spans_ok = capture_start_ns <= required_start and capture_end_ns >= required_end
    coverage_ok = spans_ok and no_gaps_ok
    if not no_gaps_ok:
        reasons.append(f"max chunk gap {max_gap_s:.3f}s > {gap_tolerance_s:g}s")

    weighted_attempts = 0.0
    weighted_successes = 0.0
    weighted_errors = 0.0
    covered_window_ns = 0
    for (start_ns, end_ns), sample_count, error_count in zip(
        intervals, samples, errors, strict=True
    ):
        overlap_ns = max(0, min(end_ns, measure_end_ns) - max(start_ns, measure_start_ns))
        if overlap_ns <= 0:
            continue
        covered_window_ns += overlap_ns
        fraction = overlap_ns / (end_ns - start_ns)
        weighted_successes += sample_count * fraction
        weighted_errors += error_count * fraction
        weighted_attempts += (sample_count + error_count) * fraction

    window_covered_fraction = covered_window_ns / (measure_end_ns - measure_start_ns)
    achieved_hz = weighted_attempts / window_s
    successful_hz = weighted_successes / window_s
    error_rate_pct = (
        weighted_errors / weighted_attempts * 100.0 if weighted_attempts > 0 else 100.0
    )
    required_hz = rate_hz * min_rate_fraction
    achieved_ok = achieved_hz + 1e-9 >= required_hz
    if not achieved_ok:
        reasons.append(f"achieved {achieved_hz:.2f} Hz < required {required_hz:.2f} Hz")
    if not spans_ok:
        reasons.append(
            f"capture margins pre={pre_margin_s:.3f}s post={post_margin_s:.3f}s "
            f"do not cover the measured window with {coverage_margin_s:g}s margin"
        )

    return {
        "chunk_count": len(intervals),
        "achieved_hz": round(achieved_hz, 3),
        "successful_hz": round(successful_hz, 3),
        "required_hz": round(required_hz, 3),
        "error_rate_pct": round(error_rate_pct, 4),
        "pre_margin_s": round(pre_margin_s, 3),
        "post_margin_s": round(post_margin_s, 3),
        "max_gap_s": round(max_gap_s, 4),
        "window_covered_fraction": round(window_covered_fraction, 6),
        "required_span_covered_fraction": round(required_coverage_fraction, 6),
        "seq_ok": seq_ok,
        "coverage_ok": coverage_ok,
        "no_gaps_ok": no_gaps_ok,
        "achieved_ok": achieved_ok,
        "rate_meta_ok": rate_meta_ok,
        "clock_ok": clock_ok,
        "ok": (
            clock_ok
            and rate_meta_ok
            and seq_ok
            and coverage_ok
            and no_gaps_ok
            and achieved_ok
        ),
        "reasons": reasons,
    }


def clean_probe_verdict(probe: dict | None, *, expected_pid: int) -> tuple[bool, list[str]]:
    """Check that the target has no persistent TachyonPulse agent thread/tool."""
    reasons: list[str] = []
    if not isinstance(probe, dict):
        return False, ["clean probe did not return a result"]
    if not probe.get("ok"):
        reasons.append(f"clean probe failed: {probe.get('error')}")
        return False, reasons
    if probe.get("pid") != expected_pid:
        reasons.append(
            f"clean probe PID mismatch: expected {expected_pid}, got {probe.get('pid')!r}"
        )
    threads = {str(name) for name in probe.get("threads", [])}
    for forbidden in ("pulse-agent", "pulse-watchdog"):
        if forbidden in threads:
            reasons.append(f"forbidden thread present: {forbidden}")
    tool_names: list[str] = []
    for tool in probe.get("tools", []):
        if isinstance(tool, (list, tuple)) and len(tool) == 2:
            tool_names.append(str(tool[1]))
        else:
            tool_names.append(str(tool))
    if "tachyonpulse-monitor" in tool_names:
        reasons.append("forbidden sys.monitoring tool present: tachyonpulse-monitor")
    return not reasons, reasons


PROBE_SOURCE_TEMPLATE = """\
import json, os, sys, threading

MARKER = __MARKER__
payload = {
    "pid": os.getpid(),
    "threads": [thread.name for thread in threading.enumerate()],
    "tools": [],
}
try:
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is not None:
        for tool_id in range(6):
            try:
                name = monitoring.get_tool(tool_id)
            except Exception:
                name = None
            if name is not None:
                payload["tools"].append([tool_id, str(name)])
except BaseException as exc:
    payload["error"] = "%s: %s" % (type(exc).__name__, exc)

try:
    with open(MARKER, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
except BaseException:
    pass
"""


def probe_target_clean(pid: int, *, timeout_s: float = 5.0) -> dict:
    """Ask the target for its thread names and sys.monitoring tools via remote_exec."""
    remote_exec = getattr(sys, "remote_exec", None)
    if remote_exec is None:
        return {"ok": False, "error": "sys.remote_exec is unavailable", "pid": pid}
    with tempfile.TemporaryDirectory(
        prefix="pulse-bench-probe-", ignore_cleanup_errors=True
    ) as temp_dir:
        script_path = Path(temp_dir) / "probe.py"
        marker_path = Path(temp_dir) / "marker.json"
        source = PROBE_SOURCE_TEMPLATE.replace("__MARKER__", repr(str(marker_path)))
        script_path.write_text(source, encoding="utf-8", newline="\n")
        started = time.perf_counter()
        try:
            remote_exec(pid, str(script_path))
        except Exception as exc:  # noqa: BLE001 - report probe failure to the gate
            return {
                "ok": False,
                "pid": pid,
                "error": f"sys.remote_exec failed: {exc}",
                "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
            }
        deadline = started + float(timeout_s)
        while time.perf_counter() < deadline:
            if marker_path.exists():
                try:
                    payload = json.loads(marker_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    payload = None
                if isinstance(payload, dict):
                    return {
                        "ok": True,
                        "pid": payload.get("pid"),
                        "threads": payload.get("threads", []),
                        "tools": payload.get("tools", []),
                        "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
                    }
            time.sleep(0.02)
        return {
            "ok": False,
            "pid": pid,
            "error": f"no probe reply within {timeout_s:g}s",
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_healthy(base_url: str, proc: subprocess.Popen, timeout_s: float = 20.0) -> None:
    deadline = time.perf_counter() + timeout_s
    last_error = ""
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"chaos app exited early with code {proc.returncode}")
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=0.5) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last_error = str(exc)
        time.sleep(0.05)
    raise RuntimeError(f"chaos app did not become healthy in {timeout_s:g}s: {last_error}")


def kill_tree(pid: int) -> None:
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    try:
        procs = proc.children(recursive=True) + [proc]
    except psutil.NoSuchProcess:
        return
    for item in procs:
        try:
            item.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=5)


def terminate_process(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def start_target(
    port: int, *, workers: bool, log_dir: Path, name: str = "target"
) -> subprocess.Popen:
    command = [PYTHON, str(CHAOS_RUN), "--port", str(port)]
    if not workers:
        command.append("--no-workers")
    out_path = log_dir / f"{name}.out"
    err_path = log_dir / f"{name}.err"
    with out_path.open("wb") as out_handle, err_path.open("wb") as err_handle:
        return subprocess.Popen(
            command,
            cwd=ROOT,
            stdout=out_handle,
            stderr=err_handle,
        )


def resolve_target_pid(port: int) -> int:
    from pulse.agent.pid_resolver import resolve

    return int(resolve(port=port).pid)


def pin_process(pid: int, cpu: int | None, *, high_priority: bool = False) -> None:
    """Pin a process to one logical CPU; optionally raise its Windows priority."""
    if cpu is None:
        return
    proc = psutil.Process(pid)
    if high_priority:
        proc.nice(psutil.HIGH_PRIORITY_CLASS)
    proc.cpu_affinity([int(cpu)])


def reset_blank_row() -> dict[str, object]:
    return {field: None for field in RAW_CSV_FIELDS}


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _compact(value: object) -> object:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        return round(value, 4)
    return value


def write_csv_header(path: Path, fields: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields))
        writer.writeheader()


def append_csv_row(path: Path, fields: Sequence[str], row: dict[str, object]) -> None:
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields))
        writer.writerow({field: _compact(row.get(field)) for field in fields})


def execute_run(
    spec: RunSpec,
    batch: BatchSpec,
    *,
    attempt: int,
    clients: int,
    warmup_s: float,
    measure_s: float,
    artifacts_root: Path,
    target_cpu: int | None = None,
    load_cpu: int | None = None,
    capture_cpu: int | None = None,
) -> dict[str, object]:
    """Run one fresh-target load experiment and return its validated CSV row."""
    row = reset_blank_row()
    flags = config_flags(spec.config)
    run_dir = artifacts_root / (
        f"{spec.order:03d}_{spec.batch}_b{spec.block:02d}_p{spec.position}_"
        f"{spec.config}_a{attempt}"
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    row.update(
        {
            "order": spec.order,
            "attempt": attempt,
            "batch": spec.batch,
            "block": spec.block,
            "position": spec.position,
            "config": spec.config,
            "rate_hz": batch.rate_hz,
            "mode": MODE,
            "workers": batch.workers,
            "clients": clients,
            "warmup_s": warmup_s,
            "measure_s": measure_s,
            "target_cpu": target_cpu,
            "load_cpu": load_cpu,
            "capture_cpu": capture_cpu,
            "run_dir": (
                run_dir.relative_to(ROOT).as_posix()
                if run_dir.is_relative_to(ROOT)
                else str(run_dir)
            ),
        }
    )
    reasons: list[str] = []
    target_proc: subprocess.Popen | None = None
    pulse_proc: subprocess.Popen | None = None
    load_proc: subprocess.Popen | None = None
    target_pid: int | None = None
    session_dir: Path | None = None
    load_json_path = run_dir / "load.json"
    clean_probe: dict | None = None

    try:
        port = free_port()
        base_url = f"http://127.0.0.1:{port}"
        target_proc = start_target(port, workers=batch.workers, log_dir=run_dir)
        wait_healthy(base_url, target_proc)
        target_pid = resolve_target_pid(port)
        row["target_pid"] = target_pid
        pin_process(target_pid, target_cpu, high_priority=True)

        capture_duration_s = max(5.0, warmup_s + measure_s + CAPTURE_TAIL_MARGIN_S)
        if not flags["is_control"]:
            capture_out = run_dir / "capture"
            capture_out.mkdir(parents=True, exist_ok=True)
            command = build_stream_command(
                config=spec.config,
                rate_hz=batch.rate_hz,
                pid=target_pid,
                duration_s=capture_duration_s,
                out_dir=capture_out,
            )
            with (run_dir / "pulse.out").open("wb") as out_handle, (
                run_dir / "pulse.err"
            ).open("wb") as err_handle:
                pulse_proc = subprocess.Popen(
                    command, cwd=ROOT, stdout=out_handle, stderr=err_handle
                )
            pin_process(pulse_proc.pid, capture_cpu)
            deadline = time.monotonic() + max(20.0, capture_duration_s)
            while time.monotonic() < deadline:
                if pulse_proc.poll() is not None:
                    break
                candidates = sorted(capture_out.glob("s_*"))
                if candidates:
                    first_chunk = candidates[0] / "chunks" / "000001.json"
                    if first_chunk.exists():
                        session_dir = candidates[0]
                        break
                time.sleep(0.05)
            if session_dir is None:
                reasons.append(
                    "capture did not produce chunks/000001.json before load start"
                )
            else:
                row["session_id"] = session_dir.name

        with (run_dir / "load.out").open("wb") as out_handle, (run_dir / "load.err").open(
            "wb"
        ) as err_handle:
            load_proc = subprocess.Popen(
                [
                    PYTHON,
                    str(LOAD_SCRIPT),
                    "--base-url",
                    base_url,
                    "--path",
                    PATH,
                    "--clients",
                    str(clients),
                    "--warmup-s",
                    f"{warmup_s:g}",
                    "--measure-s",
                    f"{measure_s:g}",
                    "--timeout-s",
                    "5",
                    "--server-pid",
                    str(target_pid),
                    "--json-out",
                    str(load_json_path),
                ],
                cwd=ROOT,
                stdout=out_handle,
                stderr=err_handle,
            )
            pin_process(load_proc.pid, load_cpu)

        if flags["async_aware"] or spec.config == "sampler_only":
            # During warmup (outside the measured window) prove no agent is attached.
            delay_s = min(2.0, max(0.2, warmup_s * 0.2))
            time.sleep(delay_s)
            probe_timeout_s = max(0.5, min(5.0, warmup_s - delay_s - 0.5))
            clean_probe = probe_target_clean(target_pid, timeout_s=probe_timeout_s)
            clean_ok, clean_reasons = clean_probe_verdict(
                clean_probe, expected_pid=target_pid
            )
            row["clean_probe_ok"] = clean_ok
            row["clean_probe_latency_ms"] = clean_probe.get("latency_ms")
            row["clean_probe_threads"] = "|".join(
                str(item) for item in clean_probe.get("threads", [])
            )
            row["clean_probe_tools"] = "|".join(
                f"{item[0]}:{item[1]}"
                if isinstance(item, (list, tuple)) and len(item) == 2
                else str(item)
                for item in clean_probe.get("tools", [])
            )
            if not clean_ok:
                reasons.extend(clean_reasons)
        elif flags["is_control"]:
            row["clean_probe_ok"] = "not_applicable"

        try:
            load_returncode = load_proc.wait(timeout=warmup_s + measure_s + 30.0)
        except subprocess.TimeoutExpired:
            reasons.append("load generator timed out")
            load_returncode = load_proc.poll()
        row["load_returncode"] = load_returncode
        if load_returncode != 0:
            reasons.append(f"load generator exited with code {load_returncode}")

        load_result: dict = {}
        if load_json_path.exists():
            try:
                loaded = json.loads(load_json_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    load_result = loaded
            except (OSError, json.JSONDecodeError) as exc:
                reasons.append(f"load result unreadable: {exc}")
        else:
            reasons.append("load result JSON missing")

        if load_result:
            row["throughput_rps"] = load_result.get("throughput_rps")
            row["requests"] = load_result.get("requests")
            row["errors"] = load_result.get("errors")
            row["p50_ms"] = load_result.get("p50_ms")
            row["p99_ms"] = load_result.get("p99_ms")
            row["avg_ms"] = load_result.get("avg_ms")
            row["max_ms"] = load_result.get("max_ms")
            row["generator_cpu_pct"] = load_result.get("generator_cpu_pct")
            row["server_cpu_pct"] = load_result.get("server_cpu_pct")
            row["elapsed_s"] = load_result.get("elapsed_s")
            row["measure_start_ns"] = load_result.get("measure_start_ns")
            row["measure_end_ns"] = load_result.get("measure_end_ns")
            if int(load_result.get("errors") or 0) != 0:
                reasons.append(f"client errors: {load_result.get('errors')}")
            if int(load_result.get("requests") or 0) <= 0:
                reasons.append("no measured requests")
            server_cpu = load_result.get("server_cpu_pct")
            if server_cpu is None or float(server_cpu) < MIN_SERVER_CPU_PCT:
                reasons.append(
                    f"server CPU {server_cpu}% < {MIN_SERVER_CPU_PCT:g}% (not saturated)"
                )
            generator_cpu = load_result.get("generator_cpu_pct")
            if generator_cpu is None or float(generator_cpu) > MAX_GENERATOR_CPU_PCT:
                reasons.append(
                    f"generator CPU {generator_cpu}% > {MAX_GENERATOR_CPU_PCT:g}% "
                    "(generator bottleneck risk)"
                )
        else:
            reasons.append("no usable load measurements")

        target_alive = target_proc.poll() is None
        row["target_alive"] = target_alive
        if not target_alive:
            reasons.append(f"target exited during run with code {target_proc.returncode}")

        if not flags["is_control"]:
            try:
                pulse_returncode = pulse_proc.wait(timeout=capture_duration_s + 30.0)
            except subprocess.TimeoutExpired:
                reasons.append("pulse stream did not exit after its duration")
                pulse_returncode = pulse_proc.poll()
            row["pulse_returncode"] = pulse_returncode
            if pulse_returncode != 0:
                reasons.append(f"pulse stream exited with code {pulse_returncode}")
            stdout_text = _read_text(run_dir / "pulse.out")
            stderr_text = _read_text(run_dir / "pulse.err")
            has_blocker_line = "blocker  on" in stdout_text or "blocker  on" in stderr_text
            row["pulse_stdout_has_blocker"] = has_blocker_line
            if flags["blocker"] and not has_blocker_line:
                reasons.append("blocker CLI line missing (agent may not have injected)")
            if not flags["blocker"] and has_blocker_line:
                reasons.append("unexpected blocker CLI line in non-blocker run")

            blockers_path = (
                session_dir / "blockers.jsonl" if session_dir is not None else None
            )
            blocker_bytes: int | None = None
            if blockers_path is not None and blockers_path.exists():
                blocker_bytes = blockers_path.stat().st_size
            row["blocker_file_bytes"] = blocker_bytes
            if flags["blocker"]:
                if blocker_bytes is None:
                    reasons.append("blockers.jsonl missing for blocker run")
            else:
                if blocker_bytes not in (0,):
                    reasons.append(f"blockers.jsonl size={blocker_bytes!r}, expected 0")
                if (
                    ("blocker" in stdout_text.lower() or "blocker" in stderr_text.lower())
                    and (blockers_path is None or blocker_bytes != 0)
                ):
                    # A warning or an 'on' line both mean the blocker path ran.
                    reasons.append("blocker mention in non-blocker CLI output")

            if session_dir is None:
                reasons.append("no capture session directory")
            else:
                manifest_path = session_dir / "session.json"
                manifest: dict = {}
                if manifest_path.exists():
                    try:
                        loaded_manifest = json.loads(
                            manifest_path.read_text(encoding="utf-8")
                        )
                        if isinstance(loaded_manifest, dict):
                            manifest = loaded_manifest
                    except (OSError, json.JSONDecodeError) as exc:
                        reasons.append(f"manifest unreadable: {exc}")
                else:
                    reasons.append("session.json missing")
                if manifest:
                    row["manifest_status"] = manifest.get("status")
                    row["manifest_async_aware"] = manifest.get("async_aware")
                    row["manifest_async_mode"] = manifest.get("async_mode")
                    row["manifest_fallback"] = manifest.get("fallback")
                    row["manifest_blocker"] = manifest.get("blocker")
                    row["manifest_blocker_threshold_ms"] = manifest.get(
                        "blocker_threshold_ms"
                    )
                    row["manifest_total_samples"] = manifest.get("total_samples")
                    reasons.extend(
                        validate_manifest(
                            manifest,
                            config=spec.config,
                            rate_hz=batch.rate_hz,
                            expected_pid=target_pid,
                        )
                    )

                chunks = load_chunk_records(session_dir)
                row["chunk_count"] = len(chunks)
                for chunk in chunks:
                    if chunk.get("async_aware") is not flags["async_aware"]:
                        reasons.append(
                            f"chunk seq {chunk.get('seq')} async_aware="
                            f"{chunk.get('async_aware')!r}, expected {flags['async_aware']}"
                        )
                        break
                    if chunk.get("fallback") is not False:
                        reasons.append(
                            f"chunk seq {chunk.get('seq')} fallback={chunk.get('fallback')!r}"
                        )
                        break
                if manifest and chunks:
                    chunk_samples = sum(int(item.get("samples", 0)) for item in chunks)
                    if manifest.get("total_samples") != chunk_samples:
                        reasons.append(
                            f"manifest total_samples={manifest.get('total_samples')!r} "
                            f"!= sum(chunk samples) {chunk_samples}"
                        )
                if (
                    isinstance(row.get("measure_start_ns"), int)
                    and isinstance(row.get("measure_end_ns"), int)
                    and chunks
                ):
                    analysis = analyze_chunks(
                        chunks,
                        measure_start_ns=int(row["measure_start_ns"]),
                        measure_end_ns=int(row["measure_end_ns"]),
                        rate_hz=batch.rate_hz,
                    )
                    row["chunk_count"] = analysis["chunk_count"]
                    row["achieved_hz"] = analysis["achieved_hz"]
                    row["successful_hz"] = analysis["successful_hz"]
                    row["capture_error_rate_pct"] = analysis["error_rate_pct"]
                    row["pre_margin_s"] = analysis["pre_margin_s"]
                    row["post_margin_s"] = analysis["post_margin_s"]
                    row["max_gap_s"] = analysis["max_gap_s"]
                    row["coverage_ok"] = analysis["coverage_ok"]
                    row["achieved_ok"] = analysis["achieved_ok"]
                    if not analysis["ok"]:
                        analysis_reasons = analysis.get("reasons") or []
                        reasons.extend(str(item) for item in analysis_reasons)
                        if not analysis_reasons:
                            reasons.append("capture analysis failed")
                elif chunks:
                    reasons.append("cannot analyze chunks without measured window timestamps")
                else:
                    reasons.append("no chunks captured")
        else:
            row["pulse_stdout_has_blocker"] = "not_applicable"
            row["blocker_file_bytes"] = "not_applicable"

    except Exception as exc:  # noqa: BLE001 - one failed run must become an invalid row
        reasons.append(f"run error: {type(exc).__name__}: {exc}")
    finally:
        terminate_process(load_proc)
        terminate_process(pulse_proc)
        if target_proc is not None:
            kill_tree(target_proc.pid)
        # Empty stderr is not required (uvicorn may log), but keep any fatal detail visible.
        if reasons:
            tail = _read_text(run_dir / "pulse.err")[-300:]
            if tail.strip():
                reasons.append(f"pulse stderr tail: {tail.strip()}")

    row["valid"] = not reasons
    row["invalid_reasons"] = "; ".join(reasons)
    return row


def summarize_batch(
    rows: Sequence[dict[str, object]],
    batch: BatchSpec,
    *,
    runs: int,
    overhead_limit_pct: float = OVERHEAD_LIMIT_PCT,
    control_drift_limit_pct: float = CONTROL_DRIFT_LIMIT_PCT,
) -> dict[str, object]:
    """Summarize one batch, applying validity and the >2% control-drift inconclusive rule."""
    valid_by_config: dict[str, list[dict[str, object]]] = {name: [] for name in batch.configs}
    invalid_attempts = 0
    for row in rows:
        if row.get("batch") != batch.key:
            continue
        config = str(row.get("config"))
        if config not in valid_by_config:
            continue
        if row.get("valid") is True or row.get("valid") == "true":
            valid_by_config[config].append(row)
        else:
            invalid_attempts += 1
    for values in valid_by_config.values():
        values.sort(key=lambda item: int(item.get("order") or 0))

    missing = {
        name: runs - len(items)
        for name, items in valid_by_config.items()
        if len(items) != runs
    }
    if missing or len(valid_by_config.get("control", [])) < 2:
        incomplete_reasons: list[str] = []
        if missing:
            incomplete_reasons.append(f"missing/invalid valid runs: {missing}")
        if len(valid_by_config.get("control", [])) < 2:
            incomplete_reasons.append("fewer than 2 control runs; drift needs first/last halves")
        return {
            "batch": batch.key,
            "title": batch.title,
            "workers": batch.workers,
            "rate_hz": batch.rate_hz,
            "configs": list(batch.configs),
            "valid_runs": {name: len(items) for name, items in valid_by_config.items()},
            "invalid_attempts": invalid_attempts,
            "status": "incomplete",
            "conclusive": False,
            "reasons": incomplete_reasons,
            "control": None,
            "metrics": {},
            "verdicts": {name: "incomplete" for name in batch.configs},
        }

    metrics: dict[str, dict[str, object]] = {}
    for name, items in valid_by_config.items():
        throughputs = [float(item["throughput_rps"]) for item in items]
        p50s = [float(item["p50_ms"]) for item in items]
        p99s = [float(item["p99_ms"]) for item in items]
        metrics[name] = {
            "display": CONFIG_DISPLAY.get(name, name),
            "n": len(items),
            "throughput_median": round(statistics.median(throughputs), 3),
            "throughput_min": round(min(throughputs), 3),
            "throughput_max": round(max(throughputs), 3),
            "throughput_cv_pct": round(cv_pct(throughputs), 4),
            "p50_median": round(statistics.median(p50s), 4),
            "p50_min": round(min(p50s), 4),
            "p50_max": round(max(p50s), 4),
            "p99_median": round(statistics.median(p99s), 4),
            "p99_min": round(min(p99s), 4),
            "p99_max": round(max(p99s), 4),
            "mean_server_cpu_pct": round(
                statistics.fmean(
                    [float(item["server_cpu_pct"]) for item in items if item.get("server_cpu_pct") is not None]
                ),
                3,
            ),
            "mean_generator_cpu_pct": round(
                statistics.fmean(
                    [
                        float(item["generator_cpu_pct"])
                        for item in items
                        if item.get("generator_cpu_pct") is not None
                    ]
                ),
                3,
            ),
        }
        if name != "control":
            captured = [
                float(item["achieved_hz"])
                for item in items
                if item.get("achieved_hz") is not None
            ]
            if captured:
                metrics[name]["achieved_hz_median"] = round(
                    statistics.median(captured), 3
                )
                metrics[name]["achieved_hz_min"] = round(min(captured), 3)
                metrics[name]["pre_margin_s_min"] = round(
                    min(float(item["pre_margin_s"]) for item in items), 3
                )
                metrics[name]["post_margin_s_min"] = round(
                    min(float(item["post_margin_s"]) for item in items), 3
                )
                metrics[name]["successful_hz_median"] = round(
                    statistics.median(
                        float(item["successful_hz"])
                        for item in items
                        if item.get("successful_hz") is not None
                    ),
                    3,
                )
                metrics[name]["capture_error_rate_pct_max"] = round(
                    max(float(item["capture_error_rate_pct"]) for item in items), 4
                )

    controls = [float(item["throughput_rps"]) for item in valid_by_config["control"]]
    control_median = float(metrics["control"]["throughput_median"])
    drift = control_drift_pct(controls)
    conclusive = drift <= control_drift_limit_pct
    reasons: list[str] = []
    if not conclusive:
        reasons.append(
            f"control drift {drift:.3f}% > {control_drift_limit_pct:g}%: INCONCLUSIVE"
        )

    verdicts: dict[str, str] = {"control": "baseline"}
    for name in batch.configs:
        if name == "control":
            continue
        median_tp = float(metrics[name]["throughput_median"])
        degradation = (control_median - median_tp) / control_median * 100.0
        change = (median_tp - control_median) / control_median * 100.0
        metrics[name]["throughput_degradation_pct"] = round(degradation, 4)
        metrics[name]["throughput_change_pct"] = round(change, 4)
        p50_median = float(metrics[name]["p50_median"])
        p99_median = float(metrics[name]["p99_median"])
        control_p50 = float(metrics["control"]["p50_median"])
        control_p99 = float(metrics["control"]["p99_median"])
        metrics[name]["p50_change_pct"] = round(
            (p50_median - control_p50) / control_p50 * 100.0, 4
        )
        metrics[name]["p99_change_pct"] = round(
            (p99_median - control_p99) / control_p99 * 100.0, 4
        )
        if not conclusive:
            verdicts[name] = "inconclusive"
        else:
            verdicts[name] = "pass" if degradation < overhead_limit_pct else "fail"

    sampler_median = float(metrics.get("sampler_only", {}).get("throughput_median", 0.0))
    blocker_median = float(metrics.get("sampler_blocker", {}).get("throughput_median", 0.0))
    if sampler_median > 0 and "sampler_blocker" in metrics:
        cost = (sampler_median - blocker_median) / sampler_median * 100.0
        exact_change = (blocker_median - sampler_median) / sampler_median * 100.0
        metrics["sampler_blocker"]["incremental_cost_pct"] = round(cost, 4)
        metrics["sampler_blocker"]["incremental_change_vs_sampler_pct"] = round(
            exact_change, 4
        )
        metrics["sampler_blocker"]["cost_over_limit"] = cost > overhead_limit_pct
    if "async_aware" in metrics:
        async_median = float(metrics["async_aware"]["throughput_median"])
        cost = (control_median - async_median) / control_median * 100.0
        metrics["async_aware"]["incremental_cost_vs_control_pct"] = round(cost, 4)
        metrics["async_aware"]["cost_over_limit"] = cost > overhead_limit_pct

    return {
        "batch": batch.key,
        "title": batch.title,
        "workers": batch.workers,
        "rate_hz": batch.rate_hz,
        "configs": list(batch.configs),
        "valid_runs": {name: len(items) for name, items in valid_by_config.items()},
        "invalid_attempts": invalid_attempts,
        "status": "conclusive" if conclusive else "inconclusive",
        "conclusive": conclusive,
        "reasons": reasons,
        "control": {
            "median": round(control_median, 3),
            "min": round(min(controls), 3),
            "max": round(max(controls), 3),
            "cv_pct": round(cv_pct(controls), 4),
            "drift_pct": round(drift, 4),
            "drift_limit_pct": control_drift_limit_pct,
        },
        "metrics": metrics,
        "verdicts": verdicts,
    }


def summarize_run(
    rows: Sequence[dict[str, object]],
    *,
    runs: int,
    clients: int,
    seed: int,
    warmup_s: float,
    measure_s: float,
    target_cpu: int | None = None,
    load_cpu: int | None = None,
    capture_cpu: int | None = None,
) -> dict[str, object]:
    batch_summaries = [
        summarize_batch(rows, batch, runs=runs)
        for batch in BATCHES
        if any(row.get("batch") == batch.key for row in rows)
    ]
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "host": socket.gethostname(),
        "python": sys.version.split()[0],
        "clients": clients,
        "seed": seed,
        "runs_per_config": runs,
        "warmup_s": warmup_s,
        "measure_s": measure_s,
        "target_cpu": target_cpu,
        "load_cpu": load_cpu,
        "capture_cpu": capture_cpu,
        "path": PATH,
        "profiling_mode": MODE,
        "overhead_limit_pct": OVERHEAD_LIMIT_PCT,
        "control_drift_limit_pct": CONTROL_DRIFT_LIMIT_PCT,
        "total_attempts": len(rows),
        "valid_attempts": sum(1 for row in rows if row.get("valid") is True),
        "invalid_attempts": sum(1 for row in rows if row.get("valid") is not True),
        "batches": batch_summaries,
    }


def run_calibration(args: argparse.Namespace) -> int:
    clients_list = [int(item) for item in str(args.calibration_clients).split(",") if item.strip()]
    if not clients_list or any(value < 1 for value in clients_list):
        print("bench/overhead.py: --calibration-clients needs positive integers", file=sys.stderr)
        return 2
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    artifacts_root = Path(args.artifacts_root) / f"calibration_{stamp}_{os.getpid()}"
    artifacts_root.mkdir(parents=True, exist_ok=True)
    out_csv = Path(args.calibration_out)
    write_csv_header(out_csv, CALIBRATION_FIELDS)
    rows: list[dict[str, object]] = []
    target_proc: subprocess.Popen | None = None
    target_pid: int | None = None
    port: int | None = None
    try:
        port = free_port()
        base_url = f"http://127.0.0.1:{port}"
        target_proc = start_target(port, workers=False, log_dir=artifacts_root)
        wait_healthy(base_url, target_proc)
        target_pid = resolve_target_pid(port)
        pin_process(target_pid, getattr(args, "target_cpu", None), high_priority=True)
        for clients in clients_list:
            run_dir = artifacts_root / f"clients_{clients}"
            run_dir.mkdir(parents=True, exist_ok=True)
            load_json_path = run_dir / "load.json"
            with (run_dir / "load.out").open("wb") as out_handle, (
                run_dir / "load.err"
            ).open("wb") as err_handle:
                proc = subprocess.Popen(
                    [
                        PYTHON,
                        str(LOAD_SCRIPT),
                        "--base-url",
                        base_url,
                        "--path",
                        PATH,
                        "--clients",
                        str(clients),
                        "--warmup-s",
                        f"{args.warmup_s:g}",
                        "--measure-s",
                        f"{args.measure_s:g}",
                        "--timeout-s",
                        "5",
                        "--server-pid",
                        str(target_pid),
                        "--json-out",
                        str(load_json_path),
                    ],
                    cwd=ROOT,
                    stdout=out_handle,
                    stderr=err_handle,
                )
                pin_process(proc.pid, getattr(args, "load_cpu", None))
                try:
                    returncode = proc.wait(timeout=args.warmup_s + args.measure_s + 30.0)
                except subprocess.TimeoutExpired:
                    terminate_process(proc)
                    returncode = proc.poll()
            data: dict = {}
            if load_json_path.exists():
                try:
                    loaded = json.loads(load_json_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except (OSError, json.JSONDecodeError):
                    data = {}
            valid = (
                returncode == 0
                and int(data.get("errors") or 0) == 0
                and data.get("server_cpu_pct") is not None
                and float(data.get("server_cpu_pct")) >= MIN_SERVER_CPU_PCT
                and data.get("generator_cpu_pct") is not None
                and float(data.get("generator_cpu_pct")) <= MAX_GENERATOR_CPU_PCT
            )
            row = {
                "clients": clients,
                "warmup_s": args.warmup_s,
                "measure_s": args.measure_s,
                "throughput_rps": data.get("throughput_rps"),
                "p50_ms": data.get("p50_ms"),
                "p99_ms": data.get("p99_ms"),
                "errors": data.get("errors"),
                "generator_cpu_pct": data.get("generator_cpu_pct"),
                "server_cpu_pct": data.get("server_cpu_pct"),
                "target_cpu": getattr(args, "target_cpu", None),
                "load_cpu": getattr(args, "load_cpu", None),
                "valid": valid,
            }
            rows.append(row)
            append_csv_row(out_csv, CALIBRATION_FIELDS, row)
            print(
                f"clients={clients:4d} rps={row['throughput_rps']} "
                f"p50={row['p50_ms']}ms p99={row['p99_ms']}ms "
                f"gen={row['generator_cpu_pct']}% srv={row['server_cpu_pct']}% "
                f"valid={valid}",
                flush=True,
            )
    finally:
        if target_proc is not None:
            kill_tree(target_proc.pid)
    print(f"calibration CSV: {out_csv}", flush=True)
    return 0 if rows and all(bool(row["valid"]) for row in rows) else 1


def print_summary(summary: dict[str, object]) -> None:
    for batch in summary["batches"]:
        print(f"\n== {batch['title']} [{batch['status']}] ==")
        if batch.get("reasons"):
            for reason in batch["reasons"]:
                print(f"  ! {reason}")
        control = batch.get("control")
        if control:
            print(
                f"  control median={control['median']} rps min={control['min']} "
                f"max={control['max']} cv={control['cv_pct']}% "
                f"drift={control['drift_pct']}% (limit {control['drift_limit_pct']}%)"
            )
        for name, metric in batch["metrics"].items():
            parts = [
                f"{metric['display']}: median={metric['throughput_median']} rps",
                f"min={metric['throughput_min']}",
                f"max={metric['throughput_max']}",
                f"p50={metric['p50_median']}ms",
                f"p99={metric['p99_median']}ms",
            ]
            if "throughput_degradation_pct" in metric:
                parts.append(
                    f"degradation={metric['throughput_degradation_pct']:+.2f}% "
                    f"verdict={batch['verdicts'][name]}"
                )
            if "incremental_cost_pct" in metric:
                parts.append(
                    f"blocker_cost={metric['incremental_cost_pct']:+.2f}%"
                )
            if "incremental_cost_vs_control_pct" in metric:
                parts.append(f"async_cost={metric['incremental_cost_vs_control_pct']:+.2f}%")
            print("  " + " ".join(parts))


def run_matrix(args: argparse.Namespace) -> int:
    selected = args.batches.split(",") if args.batches else None
    batches = tuple(batch for batch in BATCHES if selected is None or batch.key in selected)
    if not batches:
        print("bench/overhead.py: no matching batches selected", file=sys.stderr)
        return 2
    schedule = build_schedule(batches, runs=args.runs, seed=args.seed)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    artifacts_root = Path(args.artifacts_root) / f"t26_{stamp}_{os.getpid()}"
    artifacts_root.mkdir(parents=True, exist_ok=True)
    raw_csv = Path(args.raw_csv)
    summary_path = Path(args.summary_json)
    write_csv_header(raw_csv, RAW_CSV_FIELDS)

    rows: list[dict[str, object]] = []
    print(
        f"T2.6 overhead matrix: {len(schedule)} scheduled runs, clients={args.clients}, "
        f"warmup={args.warmup_s:g}s measure={args.measure_s:g}s seed={args.seed} "
        f"target_cpu={args.target_cpu} load_cpu={args.load_cpu} "
        f"capture_cpu={args.capture_cpu}",
        flush=True,
    )
    print(f"artifacts: {artifacts_root}", flush=True)
    try:
        for slot, spec in enumerate(schedule, start=1):
            batch = BATCH_BY_KEY[spec.batch]
            attempt = 1
            while True:
                row_started = time.perf_counter()
                row = execute_run(
                    spec,
                    batch,
                    attempt=attempt,
                    clients=args.clients,
                    warmup_s=args.warmup_s,
                    measure_s=args.measure_s,
                    artifacts_root=artifacts_root,
                    target_cpu=args.target_cpu,
                    load_cpu=args.load_cpu,
                    capture_cpu=args.capture_cpu,
                )
                rows.append(row)
                append_csv_row(raw_csv, RAW_CSV_FIELDS, row)
                elapsed = time.perf_counter() - row_started
                status = "VALID" if row["valid"] else "INVALID"
                print(
                    f"[{slot:3d}/{len(schedule)}] "
                    f"b{batch.key} blk{spec.block} {spec.config} a{attempt} "
                    f"{status} {row.get('throughput_rps') or '-'} rps "
                    f"p99={row.get('p99_ms') or '-'}ms "
                    f"srv={row.get('server_cpu_pct') or '-'}% "
                    f"gen={row.get('generator_cpu_pct') or '-'}% "
                    f"({elapsed:.1f}s)",
                    flush=True,
                )
                if row["valid"]:
                    break
                print(f"    reasons: {row['invalid_reasons']}", flush=True)
                if attempt >= args.max_attempts:
                    print("    giving up on this slot after max attempts", flush=True)
                    break
                attempt += 1
                time.sleep(1.0)
    except KeyboardInterrupt:
        print("\ninterrupted; writing summary for completed runs", flush=True)

    summary = summarize_run(
        rows,
        runs=args.runs,
        clients=args.clients,
        seed=args.seed,
        warmup_s=args.warmup_s,
        measure_s=args.measure_s,
        target_cpu=args.target_cpu,
        load_cpu=args.load_cpu,
        capture_cpu=args.capture_cpu,
    )
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print_summary(summary)
    print(f"\nraw CSV: {raw_csv}", flush=True)
    print(f"summary JSON: {summary_path}", flush=True)
    return 0 if all(batch.get("conclusive") for batch in summary["batches"]) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TachyonPulse T2.6 overhead audit")
    parser.add_argument("--calibrate", action="store_true", help="run the concurrency pilot")
    parser.add_argument(
        "--calibration-clients", default="4,8,16,32,64,128", help="comma-separated clients"
    )
    parser.add_argument(
        "--calibration-out", default=str(ROOT / "bench" / "results" / "t26_calibration.csv")
    )
    parser.add_argument("--clients", type=int, default=DEFAULT_CLIENTS)
    parser.add_argument(
        "--target-cpu",
        type=int,
        default=None,
        help="pin the chaos target to this logical CPU (records target_cpu)",
    )
    parser.add_argument(
        "--load-cpu",
        type=int,
        default=None,
        help="pin the load generator to this logical CPU (records load_cpu)",
    )
    parser.add_argument(
        "--capture-cpu",
        type=int,
        default=None,
        help="pin pulse stream to this logical CPU (records capture_cpu)",
    )
    parser.add_argument("--warmup-s", type=float, default=DEFAULT_WARMUP_S)
    parser.add_argument("--measure-s", type=float, default=DEFAULT_MEASURE_S)
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument("--batches", default=None, help="comma-separated batch keys (debug)")
    parser.add_argument("--artifacts-root", default=str(ROOT / "runs" / "bench"))
    parser.add_argument(
        "--raw-csv", default=str(ROOT / "bench" / "results" / "t26_overhead_raw.csv")
    )
    parser.add_argument(
        "--summary-json",
        default=str(ROOT / "bench" / "results" / "t26_overhead_summary.json"),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.clients < 1:
        print("bench/overhead.py: --clients must be >= 1", file=sys.stderr)
        return 2
    cpu_count = psutil.cpu_count() or 0
    for option in ("target_cpu", "load_cpu", "capture_cpu"):
        value = getattr(args, option)
        if value is not None and (value < 0 or value >= cpu_count):
            print(
                f"bench/overhead.py: --{option.replace('_', '-')} must be in "
                f"0..{cpu_count - 1}, got {value}",
                file=sys.stderr,
            )
            return 2
    if args.warmup_s < 0 or args.measure_s <= 0:
        print("bench/overhead.py: invalid warmup/measure window", file=sys.stderr)
        return 2
    if args.runs < 1 or args.max_attempts < 1:
        print("bench/overhead.py: --runs and --max-attempts must be >= 1", file=sys.stderr)
        return 2
    if args.calibrate:
        return run_calibration(args)
    return run_matrix(args)


if __name__ == "__main__":
    raise SystemExit(main())
