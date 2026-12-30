# Benchmarks

Produces the overhead numbers required by T2.6 / the final reviews.

- `load.py` — separate-process fixed-concurrency HTTP/1.1 keep-alive generator for the
  chaos target's `/fast`; records throughput, p50/p99, generator CPU and target CPU over
  the measured window. It never profiles.
- `overhead.py` — the T2.6 matrix: control vs sampler-only vs sampler+blocker vs
  async-aware through the real `pulse stream` path.
- results recorded in `docs/overhead.md`:
  - `bench/results/t26_calibration.csv` — fixed-concurrency pilot
  - `bench/results/t26_overhead_raw.csv` — every attempt, valid or invalid
  - `bench/results/t26_overhead_summary.json` — medians, drift and verdicts

## T2.6 protocol

Commands used for the recorded run (from the repo root, with the venv Python):

```powershell
python bench/overhead.py --calibrate --target-cpu 8 --load-cpu 10
python bench/overhead.py --clients 64 --target-cpu 8 --load-cpu 10 --capture-cpu 0
```

1. **Real capture path.** Every non-control run starts a fresh chaos target with
   `--no-workers` (main batches) or with the two chaos workers (extra batch), attaches
   `pulse stream --interval 1 --mode wall` to its resolved PID, and generates load from
   a separate `bench/load.py` process. There is no mock capture and no mock load.
2. **Windows.** 10 s warmup then 15 s measured window on `/fast`; 8 s of capture tail
   margin (`CAPTURE_TAIL_MARGIN_S = 8.0`) keeps the measured window strictly inside the
   recorded chunks.
3. **CPU isolation (pinned run).** This host is an i5-1335U with logical CPUs 0-3 on
   P-core threads and 4-11 on E-cores. Unpinned runs migrated between P/E cores and
   produced 20-100% control swings. The recorded protocol pins the target to CPU 8
   (high priority), the load generator to CPU 10, and `pulse stream` to CPU 0. The
   capture stays on a P-core because the 1 kHz sampler+blocker runs need that headroom
   to keep the sampling ticker on schedule; the target and generator get separate quiet
   E-cores so they are saturated without competing with each other or the capture.
   Calibration pins only the target/load pair (8/10) because it runs no capture. All
   explicit CPU choices are recorded in every CSV/summary row (`target_cpu`, `load_cpu`,
   `capture_cpu`); the CLI flags default to unpinned for use on other machines.
4. **Ordering.** 10 blocks × one random permutation of the configs per block, fixed
   recorded seed `20261229` (block randomization, not alternating). At least 10 valid
   runs per configuration.
5. **Retry rule.** `bench/overhead.py` defaults to `--max-attempts 2`. An invalid attempt
   is retried immediately in the same scheduled slot with a fresh target and the next
   `attempt` index; every attempt (valid or invalid) is appended to the raw CSV and kept
   on disk. Only valid attempts are counted in the summary. If fewer than 10 valid
   attempts remain for a configuration after retries, the whole batch is `incomplete`
   rather than using a partial sample.
6. **Batches.**
   - `no_workers_100hz` — control, sampler-only, sampler+blocker at 100 Hz `wall`
   - `no_workers_1khz` — control, sampler-only, sampler+blocker, async-aware
     (`--async-aware --async-mode running`) at 1 kHz `wall`
   - `workers_1khz` — same four configs at 1 kHz with the target's worker threads on
     (reported separately; the headline table states `--no-workers`)
   - `gil` is deliberately never used as a fallback: it records different samples, so it
     is not comparable. If 1 kHz `wall` fails the gate, a lower `wall` rate is the only
     fair fallback.
7. **Load generator headroom.** The target process must burn ≥85 % of one core and the
   generator ≤70 % of one core over the measured window, with zero client errors. The
   pilot (`--calibrate`) selects a concurrency where the target is saturated and the
   generator still has headroom; `64` is the frozen choice for this machine.
8. **Capture validity.** A non-control run is valid only if:
   - the session manifest is `status=complete`, PID/rate/mode/flags match, and
     `total_samples` equals the sum of C7 chunk samples;
   - chunks cover `[measure_start - 0.5 s, measure_end + 0.5 s]` with no internal gap
     > 0.5 s;
   - the achieved sampling cadence is ≥90 % of requested (≥900 Hz at 1 kHz, ≥90 Hz at
     100 Hz). `achieved_hz` is attempt cadence (`samples + errors`);
     successful-stack rate (`successful_hz`) and failed-attempt fraction
     (`capture_error_rate_pct`) are reported separately because Python 3.15's Windows
     unwinder fails a large fraction of attempts under load. The failed fraction is not
     hidden in the rate gate;
   - async-aware runs really are async-aware (`async_aware=true`,
     `async_mode=running`, `fallback=false`);
   - sampler-only and async-aware runs never inject the blocker agent: manifest
     `blocker=false` / `blocker_threshold_ms=null`, empty `blockers.jsonl`, no
     `blocker  on` CLI line, and a warmup `sys.remote_exec` probe finds no
     `pulse-agent`/`pulse-watchdog` thread and no `tachyonpulse-monitor` monitoring tool;
   - a containing run has zero client errors and the target stays alive through the
     measured window.
9. **Gate.** For each batch, first-half vs second-half chronological control medians
   must differ by ≤2 %; otherwise the whole batch is `INCONCLUSIVE` and no config is
   called pass or fail. Otherwise degradation is
   `(median_control - median_config) / median_control * 100`, pass `< 2 %`, fail `≥ 2 %`.
   Blocker cost is reported separately as
   `(median_sampler - median_sampler_blocker) / median_sampler * 100` and called out
   when over 2 %; async-aware cost is compared separately against control.
10. Never benchmark while another profiling session, test suite, UI build, or other heavy
    work is running.

Recorded-run note: the first 100 Hz batch was superseded after an AC-to-battery power
switch mid-batch and rerun alone with stable power; the final 100 Hz rows are the rerun
(orders 1-30) and the 1 kHz / workers-on rows (orders 31-110) come from the same
post-switch session. The 100 Hz rerun still exceeded the strict 2% control-drift gate
(2.286%) and is reported **inconclusive**; see `docs/overhead.md` for the full disclosure
and artifacts. No retries were needed in the final raw CSV.
