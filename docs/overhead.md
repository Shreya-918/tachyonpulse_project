# T2.6 overhead audit

Recorded **2026-12-30 / 2026-12-31** on `LAPTOP-83JALTNB` (Windows 11 Home
10.0.26300, Intel Core i5-1335U, 12 logical / 10 physical CPUs, Python 3.15.2,
Balanced power plan). The recorded runs were on battery power; the machine stayed
awake via `SetThreadExecutionState`.

Artifacts:

- [`bench/results/t26_calibration.csv`](../bench/results/t26_calibration.csv) — pinned
  concurrency pilot (4/8/16/32/64/128 persistent clients)
- [`bench/results/t26_overhead_raw.csv`](../bench/results/t26_overhead_raw.csv) — all 110
  valid final attempts
- [`bench/results/t26_overhead_summary.json`](../bench/results/t26_overhead_summary.json)
  — medians, control drift, validity gates and verdicts

## Verdict summary

| Batch | Config | Median rps | Degradation vs control | Verdict |
|---|---|---:|---:|---|
| No workers (`--no-workers`), 100 Hz `wall` | control | 1893.049 | — | baseline |
| No workers (`--no-workers`), 100 Hz `wall` | sampler only | 1835.794 | +3.02% | **inconclusive** (batch drift 2.286% > 2%) |
| No workers (`--no-workers`), 100 Hz `wall` | sampler + blocker | 612.340 | +67.65% | **inconclusive** (batch drift 2.286% > 2%) |
| No workers (`--no-workers`), 1 kHz `wall` | control | 1905.593 | — | baseline |
| No workers (`--no-workers`), 1 kHz `wall` | sampler only | 1857.108 | **+2.54%** | **fail** (≥ 2%) |
| No workers (`--no-workers`), 1 kHz `wall` | sampler + blocker | 621.957 | **+67.36%** | **fail** (≥ 2%) |
| No workers (`--no-workers`), 1 kHz `wall` | async-aware (`running`) | 1895.226 | **+0.54%** | **pass** (< 2%) |
| Workers on, 1 kHz `wall` | control | 1318.751 | — | baseline |
| Workers on, 1 kHz `wall` | sampler only | 1296.782 | **+1.67%** | **pass** (< 2%) |
| Workers on, 1 kHz `wall` | sampler + blocker | 429.437 | **+67.44%** | **fail** (≥ 2%) |
| Workers on, 1 kHz `wall` | async-aware (`running`) | 1300.574 | **+1.38%** | **pass** (< 2%) |

**Blocker incremental cost, reported separately** (`sampler_only` → `sampler_blocker`,
not folded into the sampler-only number):

| Batch | Incremental blocker cost | Over 2%? |
|---|---:|---|
| No workers, 100 Hz | **+66.64%** | yes |
| No workers, 1 kHz | **+66.51%** | yes |
| Workers on, 1 kHz | **+66.88%** | yes |

`async_aware` is compared directly against control (not against sampler-only):
+0.54% no-workers and +1.38% workers-on. `gil` mode was not used as a fallback or
as a replacement for `wall`: it records different samples and is not comparable.
Had 1 kHz `wall` failed its achieved-rate gate, a lower `wall` rate would have been
the fair fallback.

The 100 Hz batch is **inconclusive**, not a pass or fail: its control drift
(first five vs last five chronological controls) was 2.286% > 2.0%. Its observed
sampler-only and blocker numbers are shown for transparency but cannot be used to
claim a verdict.

## Protocol actually run

- Real capture path: a fresh chaos target with `--no-workers` for the main batches
  (and with its two worker threads for the separate workers-on batch), `pulse stream
  --interval 1 --mode wall`, and a separate-process HTTP/1.1 keep-alive generator
  (`bench/load.py`) against `/fast`. No mocks or synthetic profiler output.
- 10 blocks per batch, each block a seeded random permutation of that batch's
  configs (seed `20261229`), giving 10 runs per config (30, 40 and 40 runs).
- Fixed concurrency 64 clients, 10 s warmup, 15 s measured window, 8 s capture tail
  (`CAPTURE_TAIL_MARGIN_S = 8.0`), default blocker threshold 20 ms.
- CPU pinning for this host: target CPU 8 (high priority), generator CPU 10,
  capture CPU 0. Explicit pins are recorded on every raw row and in the summary.
  Unpinned runs migrated between P-threads (CPUs 0–3) and E-cores (CPUs 4–11) and
  produced 20–100% control swings. Pins keep target/generator on separate quiet
  E-cores and capture on a P-thread so the 1 kHz ticker keeps its cadence.

Commands:

```powershell
python bench/overhead.py --calibrate --target-cpu 8 --load-cpu 10
python bench/overhead.py --clients 64 --target-cpu 8 --load-cpu 10 --capture-cpu 0
```

### Power-source interruption and batch rerun

During the first full matrix attempt, the laptop switched from AC to battery at
22:43 local while the 100 Hz batch was running: blocks 1–3 were measured at
~4.4–4.6k rps and later runs at ~1.8–2.0k rps. That batch was superseded as a
whole (archived under `runs/bench/superseded_first_attempt_*`, not in the final
raw CSV). The 1 kHz and workers-on batches in that session started after the power
switch and were entirely on stable battery power; their rows (orders 31–110) are
unchanged in the final raw CSV. The 30-run 100 Hz batch was then rerun separately
on stable battery power with:

```powershell
python bench/overhead.py --batches no_workers_100hz --clients 64 \
  --target-cpu 8 --load-cpu 10 --capture-cpu 0 \
  --raw-csv runs/bench/_rerun100/raw.csv --summary-json runs/bench/_rerun100/summary.json
```

Its 30 rows replaced orders 1–30 in the final raw CSV and the summary was recomputed
from the merged 110 rows. On the rerun, control drift was still just over the strict
2% limit (2.286%), so that whole batch remains inconclusive per the rule below.

### Calibration

Pinned target CPU 8 / load CPU 10, no capture, 10 s warmup + 15 s measure:

| Clients | Throughput (rps) | p50 (ms) | p99 (ms) | Generator CPU | Server CPU | Valid |
|---:|---:|---:|---:|---:|---:|---|
| 4 | 1809.57 | 2.2187 | 2.8314 | 65.94% | 98.23% | yes |
| 8 | 1928.89 | 4.1469 | 5.3412 | 66.04% | 98.23% | yes |
| 16 | 2014.90 | 7.9817 | 9.9472 | 62.60% | 98.33% | yes |
| 32 | 1942.86 | 16.3550 | 18.8555 | 56.34% | 99.25% | yes |
| 64 | 1904.42 | 33.0081 | 43.7733 | 55.31% | 98.85% | yes |
| 128 | 1876.44 | 67.3907 | 78.1957 | 54.08% | 98.55% | yes |

All calibration runs had zero client errors and server CPU ≥ 98%. Concurrency 64
was chosen and frozen: the server is near saturation (~99% of a core) while the
generator still has substantial CPU headroom (~55%, below the 70% gate).

## Per-batch detail

`n = 10` for every config. Range is min–max; p50/p99 are medians across runs.

### No workers (`--no-workers`), 100 Hz `wall` — INCONCLUSIVE

Control drift **2.286%** (limit 2.0%): median 1893.049 rps, range
1839.047–1928.963, CV 1.7236%.

| Config | rps median (min–max) | CV | p50 (ms) | p99 (ms) | Achieved Hz (min / median) | Successful Hz median | Capture error % (median / max) |
|---|---:|---:|---:|---:|---:|---:|---:|
| control | 1893.049 (1839.047–1928.963) | 1.72% | 33.27 | 39.92 | — | — | — |
| sampler only | 1835.794 (1780.054–1869.992) | 1.45% | 33.92 | 41.88 | 99.766 / 99.989 | 33.304 | 66.656 / 67.999 |
| sampler + blocker | 612.340 (582.432–623.965) | 2.23% | 103.09 | 113.39 | 99.718 / 100.017 | 41.300 | 58.701 / 61.062 |

Observed degradation: sampler-only 3.02%; sampler+blocker 67.65% vs control and
66.64% incremental over sampler-only. **No pass/fail claim** because the batch is
inconclusive.

### No workers (`--no-workers`), 1 kHz `wall` — CONCLUSIVE

Control drift **0.7894%** (limit 2.0%): median 1905.593 rps, range
1863.958–1995.347, CV 2.3348%.

| Config | rps median (min–max) | CV | p50 (ms) | p99 (ms) | Achieved Hz (min / median) | Successful Hz median | Capture error % (median / max) |
|---|---:|---:|---:|---:|---:|---:|---:|
| control | 1905.593 (1863.958–1995.347) | 2.33% | 33.18 | 39.53 | — | — | — |
| sampler only | 1857.108 (1782.562–1919.547) | 2.51% | 33.85 | 41.27 | 997.285 / 1000.445 | 453.974 | 54.656 / 56.944 |
| sampler + blocker | 621.957 (614.166–629.178) | 0.73% | 101.88 | 112.42 | 995.689 / 1000.751 | 474.783 | 52.611 / 54.932 |
| async-aware | 1895.226 (1869.813–1929.978) | 0.86% | 33.16 | 40.20 | 997.051 / 1000.342 | 858.566 | 14.275 / 15.963 |

Verdicts: sampler-only **fail** (+2.54%); async-aware **pass** (+0.54%);
sampler+blocker **fail** (+67.36%), with incremental blocker cost **+66.51%**
reported separately.

### Workers on, 1 kHz `wall` — CONCLUSIVE (separate from the main table)

These runs include the chaos target's two background CPU-burn worker threads,
unlike the `--no-workers` main table above.

Control drift **0.0321%** (limit 2.0%): median 1318.751 rps, range
1190.030–1377.842, CV 4.0659%.

| Config | rps median (min–max) | CV | p50 (ms) | p99 (ms) | Achieved Hz (min / median) | Successful Hz median | Capture error % (median / max) |
|---|---:|---:|---:|---:|---:|---:|---:|
| control | 1318.751 (1190.030–1377.842) | 4.07% | 48.25 | 59.40 | — | — | — |
| sampler only | 1296.782 (1257.974–1319.031) | 1.66% | 49.23 | 61.47 | 996.818 / 1000.128 | 608.890 | 39.086 / 41.473 |
| sampler + blocker | 429.437 (408.107–437.858) | 2.31% | 146.72 | 166.06 | 996.742 / 1000.572 | 604.217 | 39.471 / 41.731 |
| async-aware | 1300.574 (1248.471–1328.714) | 1.81% | 49.07 | 61.12 | 999.821 / 1001.172 | 882.981 | 11.940 / 12.823 |

Verdicts: sampler-only **pass** (+1.67%); async-aware **pass** (+1.38%);
sampler+blocker **fail** (+67.44%), with incremental blocker cost **+66.88%**
reported separately.

## Validity evidence

- **Final attempts:** 110 rows, 110 valid, 0 invalid/retried in the final raw CSV
  (30 runs × 100 Hz, 40 × no-workers 1 kHz, 40 × workers 1 kHz). Every batch has
  10 valid runs per config.
- **Load validity:** zero client errors in every run; target alive through every
  measured window; server CPU minimum 95.515% (gate ≥ 85%); generator CPU maximum
  60.52% (gate ≤ 70%).
- **Capture validity:** every non-control manifest is `status=complete` with
  matching PID/rate/mode/flags and `total_samples` equal to the sum of C7 chunks.
  Chunks span the measurement window with minimum pre-margin 11.771 s and minimum
  post-margin 5.431 s (gate ≥ 0.5 s each side); maximum internal chunk gap 0.0265 s
  (gate ≤ 0.5 s). 31–32 chunk files per capture.
- **Rate validity:** `achieved_hz` counts attempt cadence (`samples + errors`).
  At 1 kHz the minimum achieved across all attached runs was 995.689 Hz (gate
  ≥ 900 Hz, ≥ 90%); at 100 Hz the minimum was 99.718 Hz (gate ≥ 90 Hz).
  `successful_hz` counts successful stacks only and is reported separately instead
  of being hidden in the rate gate. Python 3.15's Windows unwinder failed a large
  fraction of attempts under load; median `successful_hz` was 33.3 at 100 Hz and
  454/no-workers, 609/workers at 1 kHz, with capture error rates up to 68.0%.
  Async-aware `running` mode was substantially more successful (859–883 Hz,
  11.9–14.3% errors) and had lower overhead on this host.
- **Async-aware flags:** all 20 async-aware runs report `async_aware=true`,
  `async_mode=running`, `fallback=false` in the manifest and C7 chunks.
- **Agent-free checks:** all 30 sampler-only and all 20 async-aware runs have
  `clean_probe_ok=true`, no `pulse-agent`/`pulse-watchdog` threads in the warmup
  `sys.remote_exec` probe (only `MainThread` and, in the workers-on batch,
  `chaos-worker-0|chaos-worker-1`), no `tachyonpulse-monitor` monitoring tool,
  manifest `blocker=false` / threshold null, no `blocker  on` CLI line, and a
  0-byte `blockers.jsonl`. Sampler+blocker runs have `blocker=true` / threshold
  20 ms and `blocker  on` output. Three sampler+blocker runs recorded a real
  >20 ms alert in `blockers.jsonl` (one event each under load).

## Gate definitions and retry rule

- **Inconclusive:** per batch, first 5 vs last 5 chronological control runs:
  `control_drift% = |median(first5) - median(last5)| / ((median(first5) + median(last5)) / 2) * 100`.
  Drift > 2.0% makes the whole batch `INCONCLUSIVE`; no config verdict is claimed.
- **Pass/fail:** `degradation% = (median_control - median_config) / median_control * 100`;
  `< 2.0%` pass, `>= 2.0%` fail. Blocker incremental cost is
  `(median_sampler_only - median_sampler_blocker) / median_sampler_only * 100`,
  reported separately.
- **Retry rule:** `bench/overhead.py` defaults to `--max-attempts 2`. An invalid
  attempt is retried immediately in the same scheduled slot with a fresh target
  and incrementing `attempt` index; every attempt is appended to the raw CSV and
  kept in artifacts. Only valid attempts count; fewer than 10 valid runs leaves the
  batch `incomplete` rather than using a partial sample. No retries were needed in
  the final matrix.
- **Hardening found by the audit:** folded and binary frame text now share the
  sanitizer for garbage unwinder strings (lone surrogates previously broke the
  binary writer and killed a worker-thread capture), folded writes are atomic,
  rotation failures are retried before dropping a poisoned window, and chunked
  captures disable the stdlib RLE batching that misattributed timestamps to the
  currently open chunk.
