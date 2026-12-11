# Spike report — verified Python 3.15.2 behaviour

Machine: Shreya's Windows PC (AMD64) · Python **3.15.2** · profiler run from the project venv
· mode `wall` · everything below was executed, not assumed.

Reproduce any row with the commands shown.

---

## T0.2 — Attach to a live process and capture stacks ✅

**Script:** `spikes/spike_attach.py` · **Target:** `spikes/_target_busy.py`

```powershell
.\.venv\Scripts\python.exe spikes\spike_attach.py --duration 3
.\.venv\Scripts\python.exe spikes\spike_attach.py --duration 2 --no-all-threads `
    --out runs\spike_attach\busy_single.folded
```

| Measurement | All threads | Main thread only |
|---|---|---|
| Duration | 3.00 s | 2.00 s |
| Sampling rate requested | 1000 Hz | 1000 Hz |
| Profiler intervals captured | 3,000 (999.79/s) | 1,999 (~1,000/s) |
| Error rate | **0.00%** | **0.00%** |
| Unique stacks | 4 | 3 |
| Folded total | **6,000** | **2,000** |
| Threads observed | 2 | 1 |

Hottest stacks (all-threads run):

```
2817  tid:20768;_target_busy.py:<module>:51;_target_busy.py:main:47;_target_busy.py:spike_hot_main:26
2687  ...;threading.py:Thread.run:1161;_target_busy.py:_thread_loop:40;_target_busy.py:spike_hot_thread:34
 313  ...;threading.py:Thread.run:1161;_target_busy.py:_thread_loop:40;_target_busy.py:spike_hot_thread:33
 183  tid:20768;_target_busy.py:<module>:51;_target_busy.py:main:47;_target_busy.py:spike_hot_main:25
```

### What this proves

1. Attaching to a **live, unmodified** process works on this machine.
2. The 1 kHz timer is accurate (999.79 measured) and loses 0 samples in 3 seconds.
3. Both the **main thread** and a **worker thread** appear with distinct stacks.
4. The line number is the **executing line** (`spike_hot_main:26`), not the `def` line —
   which is exactly what we need to point at a blocking call later.
5. The target needed **no code changes**; it only prints `READY <pid>` so the spike knows
   when to attach.

### Findings that affect the product (important)

**F1 — Folded totals are per-thread, not wall-clock.**
With `all_threads=True`, one timer interval produces one sample **per active thread**.
So `folded_total = intervals × threads` (6,000 = 3,000 × 2). With one thread it is 1:1
(2,000 for 2 s).
*Consequence:* the UI must not label the root as "milliseconds". Show per-thread subtrees,
and derive duration from the interval count in `chunks/*.json`, not from the folded sum.
Contract C2 stays correct; this is a documentation note, not a format change.

**F2 — `CollapsedStackCollector` writes file **basenames** only.**
`_target_busy.py:spike_hot_main:26` — not `E:\...\_target_busy.py`.
*Consequence:* the folded parser must accept both a bare basename and a full Windows path
(`C:\work\app.py:burn:7`), because the Rust path may emit either. Our C2 wording already
allows this; the parser tests must cover both.

**F3 — Zero-error baseline exists.**
A CPU-bound Python target gives 0.00% error, so any error we see later (e.g. the
async-aware-on-a-sync-target case) is a genuine mode problem, not noise.

---

## Status

| Spike | Status | Evidence |
|---|---|---|
| T0.2 attach | ✅ | this file, `runs/spike_attach/busy.folded` |
| T0.3 async-aware + FastAPI | ⬜ | |
| T0.4 `sys.monitoring` timing | ⬜ | earlier ad-hoc check measured 50.6 ms; script pending |
| T0.5 `sys.remote_exec` | ⬜ | earlier ad-hoc check injected successfully; script pending |
| T0.6 binary baseline for diff | ⬜ | |
| T0.7 Rust toolchain | ⬜ | |

`runs/` is gitignored; the numbers above are the record.
