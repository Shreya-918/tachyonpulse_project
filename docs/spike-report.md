# Spike report — verified Python 3.15.2 behaviour

Machine: Shreya's Windows PC (AMD64) · Python **3.15.2** · profiler run from the project venv
· mode `wall` · everything below was executed, not assumed.

Reproduce any row with the commands shown.

---

## Week 0 gate — complete ✅

Machine: Windows AMD64 · Python **3.15.2** · rustc / cargo **1.100.1**
(`stable-x86_64-pc-windows-msvc`) · FastAPI 0.167.0 · uvicorn 0.56.0 · pytest 9.2.0

| Spike | Question it answered | Status |
|---|---|---|
| T0.2 | Can we attach to a live PID and get real stacks? | ✅ |
| T0.3 | Does async-aware profiling work on a real FastAPI app? | ✅ |
| T0.4 | Can `sys.monitoring` time a blocker without false positives? | ✅ |
| T0.5 | Can injected code run inside the target? | ✅ |
| T0.6 | What does the diff engine need as a baseline? | ✅ |
| T0.7 | Can Rust build here and be called from Python? | ✅ |
| T0.8 | Are contracts, ADRs and this report consistent? | ✅ |

Gate checks: `pytest` **25 passed** · `ruff check` clean · `cargo test` 4/4 ·
`cargo clippy -- -D warnings` clean · `rustfmt --check` clean.

Reproduce the whole week:

```powershell
.\.venv\Scripts\python.exe spikes\spike_attach.py --duration 3
.\.venv\Scripts\python.exe spikes\spike_async.py --duration 5
.\.venv\Scripts\python.exe spikes\spike_monitoring.py
.\.venv\Scripts\python.exe spikes\spike_remote_exec.py --show-gotcha
.\.venv\Scripts\python.exe spikes\spike_diff.py --duration 3
cargo build --release --manifest-path rust/pulse_fold/Cargo.toml
.\.venv\Scripts\python.exe spikes\spike_rust.py
```

Frozen at this point: contracts **C0–C7 v1.0**, ADRs **001–008**, and the fixture shapes
in `fixtures/contracts/`. Everything after Week 0 is product code written against these
seams.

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

## T0.3 — Async-aware attach to a real FastAPI app ✅

**Script:** `spikes/spike_async.py` · **Target:** `targets/chaos_app/app.py` (uvicorn,
serving PID resolved from the listening port) · **New:** `tests/test_chaos_app.py`

```powershell
.\.venv\Scripts\python.exe spikes\spike_async.py --duration 5
.\.venv\Scripts\python.exe spikes\spike_async.py --fallback-demo --duration 3
```

The spike spawns uvicorn on a free port, sends traffic to `/block`, `/cpu` and `/fast`
while sampling, then validates the folded file.

| Measurement | Async target (FastAPI) | Non-async target (`_target_busy.py`) |
|---|---|---|
| Duration | 5.00 s | 3.00 s |
| Sampling rate requested | 1000 Hz | 1000 Hz |
| Interval attempts | 4,999 (~999.8/s) | 2,999 (999.88/s) |
| **Error rate** | **0.60%** | **100.00%** |
| Unique stacks | 149 | 0 |
| **Recorded samples** | **2,911** | **0** |
| `<task>:Task-N` frames | yes | n/a |
| `app.py:block:18` frame | yes | n/a |
| Requests served during sample | 215 (0 errors) | — |

Hottest stack (truncated in the middle to keep the root and the leaf visible):

```
tid:15868;<task>:Task-158:0;...;routing.py:run_endpoint_function:388;app.py:block:18 52
tid:15868;<task>:Task-200:0;...;routing.py:run_endpoint_function:388;app.py:block:18 52
```

### What this proves

1. A FastAPI service can be profiled **without changing its code**, and the folded file
   attributes samples to individual **asyncio tasks** (`<task>:Task-158:0`).
2. The blocking call is pinpointed to the **exact line**: `app.py:block:18`.
3. Baseline error stays **below 1%** at 1 kHz (0.60% here, 0.94% on an earlier run), so
   later error spikes are real, not noise.

### Findings that affect the product (important)

**F4 — `async_aware` must be the string `"running"` or `"all"`, not `True`.**
`SampleProfiler.sample(..., async_aware=...)` forwards the value to
`_get_stack_trace`, which only branches on `"running"` / `"all"`. Passing `True`
falls through to **plain thread sampling without any error**. Also, async-aware
requires `all_threads=False` and `mode=wall` (the CLI enforces both).
*Consequence:* `pulse/agent/sampler.py` must pass the string and reject the illegal
combination itself, not rely on the CLI.

**F5 — Async-aware drops idle intervals: recorded rows < interval attempts.**
4,999 attempts, 0.60% errors (≈30 failed), but only **2,911** samples were written
(2,218 in a 4 s run, same ratio). `collector._iter_stacks` yields nothing when no task
is *running* (the loop is parked in `epoll`), and that is not counted as an error.
*Consequence:* in async mode the folded total is **not** the wall-clock budget. Derive
duration from the interval count in C7 metadata, and let the UI show "samples", never
"milliseconds". (This refines F1 rather than replacing it.)

**F6 — Resolve the PID from the listening socket, not the launcher.**
`psutil.net_connections(kind="inet")` → the PID with `status=LISTEN` on the target
port is the process that accepts the attach. Killing the launcher alone can leave the
server alive.
*Consequence:* this is the algorithm for `pulse/agent/pid_resolver.py` (T1.2), and it
also handles uvicorn's supervisor/child split.

**F7 — A file existing is not success.**
On the non-async target the sampler still writes `fallback.folded` — with **0 rows**.
*Consequence:* the fallback detector must check row count (or error rate ≥ 99%), never
"file exists". Never report an empty profile as a valid capture (ADR-006).

---

## T0.4 — `sys.monitoring` blocker timing ✅

**Script:** `spikes/spike_monitoring.py` · **Target:** `spikes/_target_blocking.py` ·
**Guard:** `tests/test_monitoring.py`

```powershell
.\.venv\Scripts\python.exe spikes\spike_monitoring.py
.\.venv\Scripts\python.exe spikes\spike_monitoring.py --threshold 20 --runs 3
```

Events are enabled **per code object** (`set_local_events`), not process-wide.
A segment opens on `PY_START`/`PY_RESUME` and closes on `PY_YIELD`/`PY_RETURN`/
`PY_UNWIND`; a long segment means the event loop could not run.

| Function | Segments | Total | Max segment | Verdict |
|---|---|---|---|---|
| `block` — `time.sleep(0.05)` inside `async def` | 2 | 101.3 ms | **50.6 ms** | flagged ≥ 20 ms |
| `wait` — `await asyncio.sleep(0.05)` | 2 | 0.2 ms | **0.1 ms** | not flagged |
| `burn` — ordinary CPU work | 1 | 4.0 ms | 4.0 ms | below threshold |

### What this proves

1. Blocking duration is measurable in-process at ~0.1 ms resolution: a 50 ms sleep is
   reported as **50.6 ms**.
2. Same wall time, opposite diagnosis: `wait` also takes 50 ms end-to-end, but its
   segments are **0.1 ms** because `await` yields the loop.
3. Per-code events keep the cost local — only the watched functions are instrumented.

### Findings that affect the product (important)

**F8 — Measure segments, not START→RETURN.**
A naive `PY_START` → `PY_RETURN` timer reports `wait` as 50 ms and produces a **false
blocker alert**. `await` emits `PY_YIELD`, so the only correct measure is the longest
**uninterrupted** segment. `tests/test_monitoring.py` fails if `PY_YIELD` is removed
from the event set — that is the regression to fear.

**F9 — Callback signatures differ per event, and a raising callback gets disabled.**
`PY_START`/`PY_RESUME` take `(code, offset)`; `PY_YIELD`/`PY_RETURN`/`PY_UNWIND` take a
third argument. A `TypeError` inside a callback makes CPython disable that event for the
rest of the program — silently (observed while building this spike). Callbacks must be
total: no lookups that can raise, no logging that can block.

**F10 — Monitoring says *when*, the sampler says *where*.**
Monitoring gives duration but only a bytecode offset, not the blocking call site.
The product alert (C6) is therefore a join: monitor detects `block >= 20 ms`, then a
targeted stack dump from the sampler supplies `app.py:block:18`.
*Consequence:* `pulse/agent/monitor.py` and `pulse/agent/sampler.py` are separate
modules that must share the PID, not one module doing both.

**F11 — Timing state must be per (code, thread) and re-entrant.**
Recursion re-enters the same code object, so keep a **stack** of start times per
`(code, thread_id)` and pop on close. A single dict slot silently mismeasures
recursive or multi-threaded handlers.

---

## T0.5 — Inject code into a running process with `sys.remote_exec` ✅

**Script:** `spikes/spike_remote_exec.py` · **Payload:** `spikes/_inject_marker.py`
(baked with an absolute path) · **Guard:** `tests/test_remote_exec_template.py`

```powershell
.\.venv\Scripts\python.exe spikes\spike_remote_exec.py --show-gotcha
.\.venv\Scripts\python.exe spikes\spike_remote_exec.py --pid <PID>
```

| Measurement | CPU-bound target (`_target_busy.py`) | Idle service (uvicorn, `/health`) |
|---|---|---|
| Marker written | yes | yes |
| **Injection latency** | **2.2 – 2.6 s** | **66 ms** |
| Thread that ran the payload | `MainThread` | `MainThread` |
| Python in the target | 3.15.2 (same venv) | 3.15.2 (same venv) |
| `has_monitoring` inside target | true | true |

Marker written by the injected code:

```json
{ "pid": 11888, "thread": "MainThread", "python": "3.15.2",
  "executable": "...\\.venv\\Scripts\\python.exe",
  "has_monitoring": true, "timestamp": "2026-12-14T06:36:05Z" }
```

Gotcha demo (`--show-gotcha`) on the same target:

```
[gotcha] started marker written: yes
[gotcha] finished marker written: NO
[gotcha] PASS - it ran, then died silently at __file__
```

### What this proves

1. Code executes **inside** a live, unmodified process; the target neither restarts nor
   imports anything. `pulse/agent/inject.py` can install the blocker monitor this way.
2. The payload runs on the **target's main thread**, so `sys.monitoring` registration
   happens in the right thread.
3. The same interpreter is in both processes (`3.15.2`, same venv) — the hard
   prerequisite for attach was satisfied.

### Findings that affect the product (important)

**F12 — Injected scripts have no `__file__`, and the failure is silent.**
The bad script wrote its `started` marker, then died at `path = __file__` with
`NameError`; the caller never learns. Absolute paths must be **baked in** (string
replacement) before injection. `tests/test_remote_exec_template.py` blocks a regression.

**F13 — There is no completion callback.**
`sys.remote_exec` returns immediately. The only handshake is a side effect: a marker
file, a JSONL append or a socket. Every injection needs a **timeout**; “no marker yet”
is not the same as “failed”.

**F14 — Injection latency depends on the target reaching a safe point.**
2.2–2.6 s against a tight CPU loop, **66 ms** against an idle event-loop service.
*Consequence:* `pulse agent attach` should surface "injecting…" state and retry with a
timeout (≥ 10 s), not block forever. A busy target is slow, not broken.

**F15 — Same user + same 3.15.x is enforced by the OS/interpreter.**
The marker records PID, interpreter and executable, so the profiler can *prove* the
match instead of assuming it. A different Python minor version or user must be rejected
before attempting injection.

---

## T0.6 — Differential flamegraph needs a **binary** baseline ✅

**Script:** `spikes/spike_diff.py` · **Target:** `spikes/_target_diff.py` (`--heavy alpha`
spends its time in `alpha`, `--heavy beta` in `beta`) · **Guard:** `tests/test_diff_report.py`

```powershell
.\.venv\Scripts\python.exe spikes\spike_diff.py --duration 3
```

The spike records `alpha` with `--binary`, then diffs a live `beta` capture against that
file. Only the hot function changes between the two variants, so the diff has a known
answer: `alpha` must get **cooler** and `beta` **hotter**.

| Measurement | Result |
|---|---|
| Binary baseline | `baseline.bin`, **55,103 bytes** |
| Diff report | `diff.html`, **632,421 bytes** |
| `alpha` nodes with a delta | **2**, total `-1,763` samples (**cooler**) |
| `beta` nodes with a delta | **2**, total `+1,767` samples (**hotter**) |
| Right direction | ✅ `alpha` `2126 → 632` (−70.3%), `beta` `401 → 1800` (+348.9%) |
| Folded baseline as input | **rejected**, exit code 1, no HTML |

Folded-baseline failure (this is the useful part):

```
ValueError: Invalid magic number: 0x3a646974
```

`0x3a646974` is ASCII `"tid:"` — the diff reader checks the binary header before parsing
anything, so a text profile never reaches the tree builder.

### What this proves

1. `attach --binary` produces a baseline that can be reused by a later `--diff-flamegraph`.
2. The diff is real, not cosmetic: the two functions move in opposite directions by
   hundreds of percent, which is exactly the regression/improvement signal the dashboard
   has to render.
3. The signal lives in the report's `EMBEDDED_DATA` JSON (`diff`, `diff_pct`,
   `baseline`), so `pulse/engine/diff.py` can read numbers instead of scraping HTML.

### Findings that affect the product (important)

**F16 — Keep `samples.bin`, not just folded text.**
A diff baseline must be **binary**; a folded profile fails the magic check and the diff
exits with `ValueError` and writes no HTML. *Consequence:* this confirms ADR-004 — every
session records `samples.bin` alongside the folded chunks, and the UI can only offer
"compare to baseline" when that file exists. A session with folded output alone is
**not** diffable.

**F17 — Diff values are absolute deltas, and the sign is the meaning.**
Each node carries `baseline`, `value`, `diff` (`value - baseline`) and `diff_pct`.
Positive = more samples than the baseline (hotter/red); negative = fewer (cooler/blue).
Because of F1/F5 the numbers are **samples**, never milliseconds. *Consequence:*
`pulse/engine/diff.py` returns `(function, file, line, diff, diff_pct)` and the dashboard
labels the axis "samples", with the capture's interval count as context.

---

## T0.7 — Rust sidecar builds and speaks C2 → C3 ✅

**Crate:** `rust/pulse_fold` · **Script:** `spikes/spike_rust.py` ·
**Python reference:** `spikes/_fold_reference.py` · **Guard:** `tests/test_rust_fold.py`

```powershell
cargo build --release --manifest-path rust/pulse_fold/Cargo.toml
.\.venv\Scripts\python.exe spikes\spike_rust.py
```

A standalone binary, not a PyO3 extension (ADR-005). Python runs
`pulse_fold tree` with folded lines on **bytes** stdin and parses one JSON document from
stdout. The spike compares the result with an independent Python implementation of the
same contract.

| Measurement | Result |
|---|---|
| Toolchain | `rustc` / `cargo` **1.100.1**, host `x86_64-pc-windows-msvc` |
| Release build | **21 s**, 11 crates (serde, serde_json), LTO on |
| Binary | `pulse_fold.exe`, **153,088 bytes** |
| Cargo unit tests | **4/4** (sort order, CRLF/blank lines, bad count, empty frame) |
| Fixture (`tiny_uvicorn.folded`) | root `4063`, 3 children, **byte-identical** to Python |
| Empty input | valid empty tree (`value: 0`), exit 0 |
| Bad count | exit **2**, stdout **empty**, `line 1: count is not a positive integer: "nope"` |
| Large input | 200,000 rows · **5,000,000 samples** · 12.4 MB |
| Rust fold | **1.1 – 1.3 s** → **4.0 – 4.5 M samples/s** |
| Python reference | 7.5 – 7.8 s → **5.8 – 7.1× slower** |
| Parity on 5 M samples | **identical tree** (bytes) |

### What this proves

1. The Rust toolchain and the MSVC linker work on this machine; a clean `cargo build
   --release` is the whole setup.
2. Python can call the accelerator through `subprocess` with no ABI coupling, which is
   exactly the T3.4/T3.5 integration path.
3. The Rust tree equals the Python tree **byte for byte** on the real fixture and on a
   5 M-sample input — including child sort order and leaf `children: []`.
4. Failure is loud: exit 2, empty stdout, one stderr line naming the input line.

### Findings that affect the product (important)

**F18 — Byte-identity needs four decisions, not "just JSON".**
Both sides must (a) keep field order `name`, `value`, `children`; (b) use compact
separators; (c) not ASCII-escape non-ASCII file names (`ensure_ascii=False`); and (d) pass
**bytes**, not `text=True`. On Windows, text mode decodes with the locale codec (cp1252)
and silently mangles a non-ASCII path. *Consequence:* `pulse/engine/diff.py` and the Rust
adapter call the binary with `input=<bytes>` and compare bytes, and the guard test fails
if the shape drifts.

**F19 — Serialize the tree only after the whole input parses.**
Writing as we go would leave a half-written JSON document after a bad line, and the
dashboard would try to render it. `run_tree` builds the full tree, then writes once.
*Consequence:* exit codes are meaningful — `0` success, `2` bad input (with a line number
on stderr), and the Python caller treats non-zero as "no tree", never as "partial tree".

**Note on the speed number.** The 1.1 s includes process start, 12.4 MB of stdin and JSON
encoding, so it is an upper bound, not a fold-only figure. T3.5 must report fold-only
time and the 5 M-sample gate on the same machine before quoting a speedup; this spike
only establishes that the path is worth building.

---

## Status

| Spike | Status | Evidence |
|---|---|---|
| T0.2 attach | ✅ | this file, `runs/spike_attach/busy.folded` |
| T0.3 async-aware + FastAPI | ✅ | this file, `runs/spike_async/app.folded`, `runs/spike_async/fallback.folded` |
| T0.4 `sys.monitoring` timing | ✅ | this file, `spikes/spike_monitoring.py` output (50.6 ms) |
| T0.5 `sys.remote_exec` | ✅ | this file, marker JSON + `--show-gotcha` output |
| T0.6 binary baseline for diff | ✅ | this file, `runs/spike_diff/diff.html` (+1,767 / −1,763 deltas) |
| T0.7 Rust toolchain | ✅ | this file, `rust/pulse_fold` + `spikes/spike_rust.py` (5 M samples, 7× faster, byte-identical) |
| T0.8 contracts + ADRs + report | ✅ | `docs/contracts.md` v1.0 · `docs/decisions.md` ADR-001–008 · `fixtures/contracts/` + 5 new guards |

`runs/` is gitignored; the numbers above are the record.
