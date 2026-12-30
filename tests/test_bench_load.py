"""Unit tests for the T2.6 benchmark harness (no long benchmarks run here)."""
from __future__ import annotations

import math
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bench import load as bench_load
from bench import overhead


# ---- bench/load.py ---------------------------------------------------------
def test_parse_target_normalizes_path_and_rejects_non_http() -> None:
    target = bench_load.parse_target("http://127.0.0.1:8011", "/fast")
    assert (target.host, target.port, target.path) == ("127.0.0.1", 8011, "/fast")
    assert target.host_header == "127.0.0.1:8011"
    assert bench_load.parse_target("http://localhost", "fast").path == "/fast"
    assert bench_load.parse_target("http://localhost", " /fast").path == "/fast"
    with pytest.raises(ValueError):
        bench_load.parse_target("https://127.0.0.1:8011", "/fast")
    with pytest.raises(ValueError):
        bench_load.parse_target("http://:8011", "/fast")


def test_percentile_nearest_rank_and_summary() -> None:
    values = [float(i) for i in range(1, 11)]
    assert bench_load.percentile(values, 50.0) == 5.0
    assert bench_load.percentile(values, 90.0) == 9.0
    assert bench_load.percentile(values, 99.0) == 10.0
    assert bench_load.percentile(values, 100.0) == 10.0
    assert bench_load.percentile(values, 0.0) == 1.0
    with pytest.raises(ValueError):
        bench_load.percentile(values, 101.0)
    with pytest.raises(ValueError):
        bench_load.percentile([], 50.0)
    # Nearest-rank percentiles: p50 picks the 2nd of 4 sorted values.
    summary = bench_load.summarize_latencies([1.0, 2.0, 3.0, 4.0])
    assert summary == {
        "count": 4,
        "p50_ms": 2.0,
        "p99_ms": 4.0,
        "avg_ms": 2.5,
        "max_ms": 4.0,
    }
    assert bench_load.summarize_latencies([]) == {
        "count": 0,
        "p50_ms": None,
        "p99_ms": None,
        "avg_ms": None,
        "max_ms": None,
    }


def test_cpu_pct_uses_one_core_scale_and_rejects_bad_elapsed() -> None:
    start = SimpleNamespace(user=10.0, system=1.0)
    end = SimpleNamespace(user=12.0, system=1.5)
    assert bench_load.cpu_pct(start, end, 2.0) == 125.0
    assert bench_load.cpu_pct(end, start, 2.0) == 0.0
    with pytest.raises(ValueError):
        bench_load.cpu_pct(start, end, 0.0)


# ---- schedule / commands / drift ------------------------------------------
def test_control_drift_formula_and_cv() -> None:
    assert overhead.control_drift_pct([100.0] * 10) == 0.0
    drift = overhead.control_drift_pct([100, 100, 100, 100, 100, 98, 98, 98, 98, 98])
    assert drift == pytest.approx(2.0 / 99.0 * 100.0)
    assert drift > 2.0
    assert overhead.control_drift_pct([100, 100, 100, 100, 100, 99.5, 99.5, 99.5, 99.5, 99.5]) < 2.0
    assert overhead.control_drift_pct([0.0, 0.0]) == 0.0
    assert overhead.control_drift_pct([0.0, 0.0, 1.0, 1.0]) == 200.0
    assert math.isinf(overhead.control_drift_pct([-1.0, -1.0, 1.0, 1.0]))
    with pytest.raises(ValueError):
        overhead.control_drift_pct([100.0])
    assert overhead.cv_pct([10.0]) == 0.0
    assert overhead.cv_pct([10.0, 10.0, 10.0]) == 0.0
    assert overhead.cv_pct([10.0, 12.0]) > 0.0


def test_schedule_is_block_randomized_and_deterministic() -> None:
    schedule = overhead.build_schedule(runs=10, seed=123)
    assert len(schedule) == 110
    assert [item.order for item in schedule] == list(range(1, 111))
    by_batch_block: dict[tuple[str, int], list[overhead.RunSpec]] = {}
    for item in schedule:
        by_batch_block.setdefault((item.batch, item.block), []).append(item)
    assert len(by_batch_block) == 30  # 10 blocks x 3 batches
    for batch in overhead.BATCHES:
        for block in range(1, 11):
            items = by_batch_block[(batch.key, block)]
            assert [entry.position for entry in items] == list(
                range(1, len(batch.configs) + 1)
            )
            assert sorted(entry.config for entry in items) == sorted(batch.configs)
        for config in batch.configs:
            assert (
                sum(
                    1
                    for entry in schedule
                    if entry.batch == batch.key and entry.config == config
                )
                == 10
            )
    assert schedule == overhead.build_schedule(runs=10, seed=123)
    assert schedule != overhead.build_schedule(runs=10, seed=124)
    with pytest.raises(ValueError):
        overhead.build_schedule(runs=0)


def test_stream_command_flags_per_config() -> None:
    base = overhead.build_stream_command(
        config="sampler_only",
        rate_hz=1000,
        pid=4321,
        duration_s=29.0,
        out_dir=Path("runs/out"),
    )
    assert base[:4] == [overhead.PYTHON, "-u", "-m", "pulse"]
    assert base[4] == "stream"
    assert base[base.index("--pid") + 1] == "4321"
    assert base[base.index("--rate") + 1] == "1000"
    assert base[base.index("--mode") + 1] == "wall"
    assert base[base.index("--interval") + 1] == "1"
    assert base[base.index("-d") + 1] == "29"
    assert "--blocker" not in base
    assert "--async-aware" not in base

    blocker = overhead.build_stream_command(
        config="sampler_blocker", rate_hz=100, pid=7, duration_s=9.5, out_dir=Path("x")
    )
    assert blocker.count("--blocker") == 1
    assert "--async-aware" not in blocker
    assert blocker[blocker.index("--rate") + 1] == "100"

    async_cmd = overhead.build_stream_command(
        config="async_aware", rate_hz=1000, pid=7, duration_s=9.5, out_dir=Path("x")
    )
    assert "--async-aware" in async_cmd
    assert async_cmd[async_cmd.index("--async-mode") + 1] == "running"
    assert "--blocker" not in async_cmd

    with pytest.raises(ValueError):
        overhead.build_stream_command(
            config="control", rate_hz=1000, pid=7, duration_s=9.5, out_dir=Path("x")
        )


# ---- manifest / chunks / clean-probe validation ---------------------------
def _manifest(config: str, rate_hz: int, pid: int = 555) -> dict:
    return {
        "id": "s_1",
        "pid": pid,
        "rate_hz": rate_hz,
        "mode": "wall",
        "status": "complete",
        "total_samples": 1234,
        "async_aware": config == "async_aware",
        "async_mode": "running" if config == "async_aware" else None,
        "fallback": False,
        "blocker": config == "sampler_blocker",
        "blocker_threshold_ms": 20.0 if config == "sampler_blocker" else None,
    }


@pytest.mark.parametrize("config", ["sampler_only", "sampler_blocker", "async_aware"])
def test_validate_manifest_accepts_each_production_config(config: str) -> None:
    assert overhead.validate_manifest(
        _manifest(config, 1000), config=config, rate_hz=1000, expected_pid=555
    ) == []


def test_validate_manifest_rejects_fallback_wrong_flags_and_pid() -> None:
    manifest = _manifest("async_aware", 1000)
    manifest["fallback"] = True
    reasons = overhead.validate_manifest(
        manifest, config="async_aware", rate_hz=1000, expected_pid=555
    )
    assert any("fallback" in item for item in reasons)

    wrong_async = _manifest("sampler_only", 1000)
    wrong_async["async_mode"] = "running"
    assert overhead.validate_manifest(
        wrong_async, config="sampler_only", rate_hz=1000, expected_pid=555
    )

    wrong_blocker = _manifest("sampler_blocker", 1000)
    wrong_blocker["blocker_threshold_ms"] = 5.0
    assert any(
        "blocker_threshold_ms" in item
        for item in overhead.validate_manifest(
            wrong_blocker, config="sampler_blocker", rate_hz=1000, expected_pid=555
        )
    )

    bad_pid = _manifest("sampler_only", 1000)
    bad_pid["status"] = "failed"
    reasons = overhead.validate_manifest(
        bad_pid, config="sampler_only", rate_hz=1000, expected_pid=999
    )
    assert any("status" in item for item in reasons)
    assert any("pid" in item for item in reasons)
    assert any(
        "rate_hz" in item
        for item in overhead.validate_manifest(
            _manifest("sampler_only", 100), config="sampler_only", rate_hz=1000, expected_pid=555
        )
    )


def _chunks(
    starts_s: list[float],
    *,
    duration_s: float | None = None,
    samples: int = 950,
    errors: int = 50,
    rate_hz: int = 1000,
) -> list[dict]:
    if duration_s is not None:
        ends_s = [start + duration_s for start in starts_s]
    else:
        ends_s = [
            starts_s[index + 1] if index + 1 < len(starts_s) else starts_s[index] + 1.0
            for index in range(len(starts_s))
        ]
    return [
        {
            "seq": index + 1,
            "ts_ns": round(start * 1e9),
            "close_ns": round(end * 1e9),
            "samples": samples,
            "errors": errors,
            "rate_hz": rate_hz,
            "async_aware": False,
            "fallback": False,
        }
        for index, (start, end) in enumerate(zip(starts_s, ends_s, strict=True))
    ]


def test_analyze_chunks_good_coverage_rate_and_error_separation() -> None:
    chunks = _chunks([0, 1, 2, 3, 4, 5, 6, 7, 8, 9])
    result = overhead.analyze_chunks(
        chunks,
        measure_start_ns=3_200_000_000,
        measure_end_ns=8_200_000_000,
        rate_hz=1000,
    )
    assert result["ok"] is True
    assert result["coverage_ok"] is True
    assert result["no_gaps_ok"] is True
    assert result["achieved_ok"] is True
    assert result["seq_ok"] is True
    assert result["achieved_hz"] == pytest.approx(1000.0, abs=0.01)
    assert result["successful_hz"] == pytest.approx(950.0, abs=0.01)
    assert result["error_rate_pct"] == pytest.approx(5.0, abs=0.001)
    assert result["pre_margin_s"] == pytest.approx(3.2, abs=0.001)
    assert result["post_margin_s"] == pytest.approx(1.8, abs=0.001)
    assert result["max_gap_s"] == pytest.approx(0.0, abs=1e-6)
    assert result["window_covered_fraction"] == pytest.approx(1.0, abs=1e-6)


def test_analyze_chunks_detects_gap_short_margin_and_low_rate() -> None:
    gap_chunks = _chunks([0, 1, 2, 4, 5, 6, 7, 8, 9], duration_s=1.0)
    gap = overhead.analyze_chunks(
        gap_chunks,
        measure_start_ns=2_200_000_000,
        measure_end_ns=5_200_000_000,
        rate_hz=1000,
    )
    assert gap["no_gaps_ok"] is False
    assert gap["coverage_ok"] is False
    assert gap["ok"] is False
    assert gap["max_gap_s"] >= 0.9

    short = overhead.analyze_chunks(
        _chunks([0, 1, 2, 3, 4, 5, 6, 7]),
        measure_start_ns=2_200_000_000,
        measure_end_ns=7_800_000_000,
        rate_hz=1000,
    )
    assert short["coverage_ok"] is False
    assert short["post_margin_s"] < 0.5
    assert short["ok"] is False

    low = overhead.analyze_chunks(
        _chunks([0, 1, 2, 3, 4, 5, 6, 7, 8, 9], samples=800, errors=0),
        measure_start_ns=3_200_000_000,
        measure_end_ns=8_200_000_000,
        rate_hz=1000,
    )
    assert low["achieved_hz"] == pytest.approx(800.0, abs=0.01)
    assert low["achieved_ok"] is False
    assert low["ok"] is False
    assert any("required 900" in reason for reason in low["reasons"])

    small_rate = overhead.analyze_chunks(
        _chunks(
            [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
            samples=90,
            errors=10,
            rate_hz=100,
        ),
        measure_start_ns=3_200_000_000,
        measure_end_ns=8_200_000_000,
        rate_hz=100,
    )
    assert small_rate["required_hz"] == 90.0
    assert small_rate["achieved_ok"] is True
    assert overhead.analyze_chunks(
        [], measure_start_ns=0, measure_end_ns=1_000_000_000, rate_hz=1000
    )["ok"] is False
    with pytest.raises(ValueError):
        overhead.analyze_chunks(
            _chunks([0]), measure_start_ns=1, measure_end_ns=1, rate_hz=1000
        )


def test_analyze_chunks_ignores_idle_tail_gap_outside_required_margin() -> None:
    chunks = _chunks([0, 1, 2, 4, 5], duration_s=1.0)
    # Gap 3s..4s occurs after the required window end (2.4 + 0.5 = 2.9s).
    chunks[2]["close_ns"] = 3_000_000_000
    chunks[3]["ts_ns"] = 4_000_000_000
    result = overhead.analyze_chunks(
        chunks,
        measure_start_ns=1_000_000_000,
        measure_end_ns=2_400_000_000,
        rate_hz=1000,
    )
    assert result["coverage_ok"] is True
    assert result["no_gaps_ok"] is True
    assert result["achieved_hz"] == pytest.approx(1000.0, abs=0.01)
    assert result["ok"] is True


def test_clean_probe_verdict_accepts_clean_and_rejects_agent_leaks() -> None:
    clean = {
        "ok": True,
        "pid": 42,
        "threads": ["MainThread", "asyncio_0"],
        "tools": [[4, "coverage"]],
    }
    assert overhead.clean_probe_verdict(clean, expected_pid=42) == (True, [])

    for thread in ("pulse-agent", "pulse-watchdog"):
        leak = {**clean, "threads": [*clean["threads"], thread]}
        ok, reasons = overhead.clean_probe_verdict(leak, expected_pid=42)
        assert ok is False
        assert any(thread in reason for reason in reasons)

    tool_leak = {**clean, "tools": [[4, "tachyonpulse-monitor"]]}
    ok, reasons = overhead.clean_probe_verdict(tool_leak, expected_pid=42)
    assert ok is False
    assert any("tachyonpulse-monitor" in reason for reason in reasons)

    assert overhead.clean_probe_verdict(clean, expected_pid=43)[0] is False
    assert overhead.clean_probe_verdict({"ok": False, "error": "x"}, expected_pid=42)[0] is False
    assert overhead.clean_probe_verdict(None, expected_pid=42)[0] is False


def test_summarize_run_records_pins_and_protocol_metadata() -> None:
    summary = overhead.summarize_run(
        [],
        runs=10,
        clients=64,
        seed=20261229,
        warmup_s=10.0,
        measure_s=15.0,
        target_cpu=8,
        load_cpu=10,
        capture_cpu=0,
    )
    assert summary["target_cpu"] == 8
    assert summary["load_cpu"] == 10
    assert summary["capture_cpu"] == 0
    assert summary["clients"] == 64
    assert summary["seed"] == 20261229
    assert summary["warmup_s"] == 10.0
    assert summary["measure_s"] == 15.0
    assert summary["total_attempts"] == 0
    assert summary["batches"] == []


def test_parser_defaults_keep_two_attempts_and_unpinned_cpus() -> None:
    args = overhead.build_parser().parse_args([])
    assert args.runs == 10
    assert args.clients == 64
    assert args.seed == 20261229
    assert args.warmup_s == 10.0
    assert args.measure_s == 15.0
    assert args.max_attempts == 2
    assert args.target_cpu is None
    assert args.load_cpu is None
    assert args.capture_cpu is None


# ---- summary / inconclusive rule ------------------------------------------
def _row(
    *,
    order: int,
    batch: str,
    config: str,
    throughput: float,
    p50: float = 10.0,
    p99: float = 20.0,
    valid: bool = True,
    achieved_hz: float = 1000.0,
    successful_hz: float = 950.0,
    error_rate: float = 5.0,
) -> dict:
    return {
        "order": order,
        "batch": batch,
        "config": config,
        "valid": valid,
        "throughput_rps": throughput,
        "p50_ms": p50,
        "p99_ms": p99,
        "server_cpu_pct": 97.0,
        "generator_cpu_pct": 50.0,
        "achieved_hz": achieved_hz,
        "successful_hz": successful_hz,
        "capture_error_rate_pct": error_rate,
        "pre_margin_s": 4.0,
        "post_margin_s": 2.0,
        "errors": 0,
    }


def _batch_rows(
    batch: overhead.BatchSpec,
    *,
    control: list[float],
    configs: dict[str, list[float]],
    p50: float = 10.0,
) -> list[dict]:
    rows: list[dict] = []
    order = 0
    for block in range(len(control)):
        for config in batch.configs:
            order += 1
            if config == "control":
                throughput = control[block]
            else:
                throughput = configs[config][block]
            rows.append(
                _row(
                    order=order,
                    batch=batch.key,
                    config=config,
                    throughput=throughput,
                    p50=p50,
                )
            )
    return rows


def test_summary_conclusive_pass_fail_and_separate_blocker_cost() -> None:
    batch = overhead.BATCH_BY_KEY["no_workers_1khz"]
    rows = _batch_rows(
        batch,
        control=[4000.0] * 10,
        configs={
            "sampler_only": [3980.0] * 10,
            "sampler_blocker": [3900.0] * 10,
            "async_aware": [3970.0] * 10,
        },
    )
    summary = overhead.summarize_batch(rows, batch, runs=10)
    assert summary["status"] == "conclusive"
    assert summary["conclusive"] is True
    assert summary["verdicts"] == {
        "control": "baseline",
        "sampler_only": "pass",
        "sampler_blocker": "fail",
        "async_aware": "pass",
    }
    metrics = summary["metrics"]
    assert metrics["sampler_only"]["throughput_degradation_pct"] == pytest.approx(0.5, abs=1e-3)
    assert metrics["sampler_blocker"]["throughput_degradation_pct"] == pytest.approx(2.5, abs=1e-3)
    blocker_cost = (3980.0 - 3900.0) / 3980.0 * 100.0
    assert metrics["sampler_blocker"]["incremental_cost_pct"] == pytest.approx(
        blocker_cost, abs=1e-3
    )
    assert metrics["sampler_blocker"]["incremental_change_vs_sampler_pct"] == pytest.approx(
        -blocker_cost, abs=1e-3
    )
    assert metrics["sampler_blocker"]["cost_over_limit"] is True
    assert metrics["async_aware"]["incremental_cost_vs_control_pct"] == pytest.approx(
        0.75, abs=1e-3
    )
    assert metrics["sampler_only"]["achieved_hz_median"] == 1000.0
    assert metrics["sampler_only"]["successful_hz_median"] == 950.0
    assert summary["control"]["drift_pct"] == 0.0


def test_summary_marks_control_drift_over_two_percent_inconclusive() -> None:
    batch = overhead.BATCH_BY_KEY["no_workers_100hz"]
    rows = _batch_rows(
        batch,
        control=[4000.0] * 5 + [3800.0] * 5,
        configs={
            "sampler_only": [3900.0] * 10,
            "sampler_blocker": [3800.0] * 10,
        },
    )
    summary = overhead.summarize_batch(rows, batch, runs=10)
    assert summary["status"] == "inconclusive"
    assert summary["conclusive"] is False
    assert summary["control"]["drift_pct"] == pytest.approx(200.0 / 3900.0 * 100.0)
    assert summary["verdicts"] == {
        "control": "baseline",
        "sampler_only": "inconclusive",
        "sampler_blocker": "inconclusive",
    }
    assert any("INCONCLUSIVE" in reason for reason in summary["reasons"])
    assert "throughput_degradation_pct" in summary["metrics"]["sampler_only"]


def test_summary_incomplete_with_missing_runs_and_invalid_attempts_excluded() -> None:
    batch = overhead.BATCH_BY_KEY["no_workers_100hz"]
    rows = _batch_rows(
        batch,
        control=[4000.0] * 10,
        configs={"sampler_only": [4000.0] * 10, "sampler_blocker": [4000.0] * 10},
    )
    for row in rows:
        if row["config"] == "sampler_only":
            row["valid"] = False
            break
    summary = overhead.summarize_batch(rows, batch, runs=10)
    assert summary["status"] == "incomplete"
    assert summary["valid_runs"]["sampler_only"] == 9
    assert summary["invalid_attempts"] == 1
    assert summary["verdicts"]["sampler_only"] == "incomplete"

    missing = overhead.summarize_batch(rows[:-2], batch, runs=10)
    assert missing["status"] == "incomplete"
    assert missing["conclusive"] is False
    assert missing["verdicts"]["sampler_only"] == "incomplete"

    single_control = [
        row
        for row in rows
        if not (row["batch"] == batch.key and row["config"] == "control")
        or row["order"] == 1
    ]
    too_few = overhead.summarize_batch(single_control, batch, runs=10)
    assert too_few["status"] == "incomplete"


def test_summary_exposes_latency_deltas_and_control_variance() -> None:
    batch = overhead.BATCH_BY_KEY["no_workers_100hz"]
    rows = _batch_rows(
        batch,
        control=[4000.0] * 10,
        configs={
            "sampler_only": [3960.0] * 10,
            "sampler_blocker": [3900.0] * 10,
        },
    )
    for row in rows:
        if row["config"] == "sampler_only":
            row["p50_ms"] = 11.0
            row["p99_ms"] = 25.0
    summary = overhead.summarize_batch(rows, batch, runs=10)
    metric = summary["metrics"]["sampler_only"]
    assert metric["p50_change_pct"] == pytest.approx(10.0)
    assert metric["p99_change_pct"] == pytest.approx(25.0)
    assert metric["throughput_change_pct"] == pytest.approx(-1.0)
    assert summary["control"]["cv_pct"] == 0.0
