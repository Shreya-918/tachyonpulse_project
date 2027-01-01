# TachyonPulse

Zero-overhead production profiler for **live** Python 3.15 services.

Attach to a running process by PID — no code changes, no restart — and see where time
goes across OS threads and asyncio tasks. Detects event-loop blockers, diffs two
sessions, and streams a live flamegraph to a React dashboard.

> Status: **Week 2 complete; Week 3 in progress** — Week 1 walking skeleton (T1.1–T1.11) complete;
> T2.1 async-aware mode with pre-flight event-loop probe and automatic thread-mode
> fallback complete (CLI, C5/C7 metadata, C4 WebSocket meta, dashboard badge);
> T2.2 task tree rendering complete (`[task N]` bands grouped by OS thread, optional
> async-only view, full await chain and task id on node click);
> T2.3 in-target monitoring agent injection complete (`sys.remote_exec` bootstrap,
> token-checked loopback JSONL handshake, `sys.monitoring` tool reserve/cleanup);
> T2.4 event-loop blocker detector complete (coroutine timing over `sys.monitoring`,
> blocking-line watchdog, nested duplicate suppression, live `/block` alerts and `/fast`
> no-false-positive check);
> T2.5 blocker event pipeline complete (opt-in `--blocker`, controller-persisted C6
> `blockers.jsonl`, server binary tailing, separate alert queue/history, C4 alerts,
> dashboard toast/timeline and file+function flamegraph highlighting; live `/block`
> -> WebSocket alert in 166-237 ms);
> T2.6 overhead audit complete (`bench/overhead.py`, `bench/load.py`,
> `docs/overhead.md`: real chaos target + `pulse stream` + separate load process,
> pinned CPU isolation, 10-block randomized matrix, validity/retry/drift gates;
> 1 kHz no-workers async-aware +0.54% pass, sampler-only +2.54% fail, blocker
> incremental cost +66.5% reported separately; 100 Hz batch inconclusive on 2.286%
> control drift; sampler/chunk hardening for surrogate frames and chunk rotation);
> T3.1 snapshot store complete (durable `manifest.json` / `folded.txt` / `samples.bin`
> per session, C5 manifest validation, rebuildable SQLite index, A/B labels, retention,
> snapshot list/label/load/tree API; saved automatically after every completed
> attach/stream);
> T3.2 Python diff engine complete (`pulse diff`: share-based self-sample comparison on
> full path + function, line shown for information only, A/A noise-floor calibration
> with measured default, comparability/async rejection, C3 diff-tree fields and C5
> optional `load` label; blank-line shift is not a regression, `--variant slow` ranks
> `_slow_hotspot` first);
> T3.3 diff UI complete (Live/Diff tabs, baseline/target selectors, backend-classified
> red/blue differential flamegraph, sorted regression/improvement/unchanged table,
> multi-path function highlight, removed-function state, shareable `#diff` URL with
> copy button; `GET /api/diff` maps missing snapshots to 404 and non-comparable/async to
> 422). See `docs/spike-report.md`, `docs/contracts.md`, `docs/overhead.md`,
> `docs/dashboard.md` and `docs/decisions.md` for the evidence and frozen contracts.

---

## What it does

| Capability | Where |
|---|---|
| Attach to a live PID and sample Python stacks (~1 kHz) | `pulse/agent/` |
| Async-aware coroutine stack reconstruction | `pulse/agent/sampler.py` |
| Task tree rendering: `[task N]` bands, await chain, async-only view | `pulse/engine/tasks.py`, `pulse/ui/` |
| Event-loop pre-flight probe with automatic thread-mode fallback | `pulse/agent/probe.py` |
| In-target monitoring agent injection (`sys.remote_exec`, loopback JSONL, cleanup) | `pulse/agent/inject.py`, `pulse/agent/monitor.py` |
| Event-loop blocker detection via `sys.monitoring` (>20 ms) | `pulse/agent/monitor.py` (T2.4) |
| Blocker C6 pipeline, C4 WebSocket alerts, dashboard toast/timeline + frame highlight | `pulse/agent/blockers.py`, `pulse/server/alerts.py`, `pulse/ui/` (T2.5) |
| Folded stacks, trees, snapshots, diff engine | `pulse/engine/` |
| Durable snapshot store, SQLite index, A/B labels, retention | `pulse/engine/snapshot.py`, `pulse/server/store.py` (T3.1) |
| Share-based diff on full paths with A/A noise floor, comparability checks | `pulse/engine/diff.py`, `pulse diff` (T3.2) |
| Diff UI: baseline/target selectors, red/blue flamegraph, sorted table, shareable URL | `pulse/ui/src/components/DiffView.jsx`, `GET /api/diff` (T3.3) |
| Rust accelerator for fold/tree/diff | `rust/pulse_fold/` |
| FastAPI + WebSocket backend, hung-process watcher | `pulse/server/` |
| React + d3-flame-graph dashboard | `pulse/ui/` |
| Deliberately broken demo service | `targets/chaos_app/` |

Data flow:

```
target PID -> sampler -> async walking -> blocker detector
                                   |
                                   v
                 runs/<session>/chunks/*.folded  (file contract)
                                   |
                                   v
              folded -> tree -> diff -> FastAPI/WS -> React flamegraph
```

The layers never import each other. See `docs/contracts.md`.

---

## Requirements

- **Python 3.15.2** (the sampler is 3.15-only; 3.14 and below will not work)
- Node.js 20.19+ or 22.12+ (dashboard)
- Rust 1.85+ with the MSVC toolchain (optional: only `rust/pulse_fold`; `PULSE_RUST=0`
  forces the Python path)
- Windows, Linux or macOS

## Quickstart

```powershell
py -3.15 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

python -m pytest
cargo build --release --manifest-path rust/pulse_fold/Cargo.toml   # optional
```

Run the end-to-end Week 1 demo (chaos app -> attach -> folded -> tree -> HTML report):

```powershell
python scripts/smoke.py --no-open        # or: make smoke
python scripts/smoke.py                  # opens runs/<session>/report.html
make demo                                # same as above
```

Live dashboard with opt-in blocker alerts:

```powershell
python -m pulse serve --port 8050        # terminal 1
cd pulse/ui; npm install; npm run dev    # terminal 2 -> http://127.0.0.1:5173
python -m pulse stream --port 8000 --blocker --blocker-threshold-ms 20  # terminal 3
```

Diff two thread-mode snapshots (same build/load for A/A calibration; use equal `--load`
labels for comparable captures):

```powershell
python -m pulse attach --port 8000 --label A --load fast -d 5
python -m pulse diff --baseline runs/<A-session> --current runs/<B-session>
python -m pulse diff --baseline runs/<A-session> --current runs/<B-session> `
  --aa-baseline runs/<AA-1> --aa-current runs/<AA-2> --json
```

Diff UI: start the server and dashboard as above, then open the **Diff** tab, pick
baseline/target snapshots, click a function row or frame to highlight every matching
call path, and use **Copy diff link** to share the exact view. The hash URL
`#diff?a=<baseline>&b=<target>&focus=<file:function>` restores the same selection.

CI (`.github/workflows/ci.yml`) runs ruff, pytest, the smoke test, dashboard tests/build,
and Rust fmt/clippy/tests.

## Repository layout

```
pulse/agent/      sampler engine, PID resolver, injection, blocker detector
pulse/engine/     folded parser, tree, snapshots, diff, report
pulse/server/     FastAPI REST + WebSocket, health watcher
pulse/ui/         React + d3-flame-graph dashboard
rust/pulse_fold/  fold/tree/diff accelerator
targets/chaos_app/ demo service with deliberate faults
spikes/           verified API experiments
bench/            overhead and Rust benchmarks
fixtures/         golden test data
docs/             contracts, decisions, architecture, viva notes
```

## Working practice

Single developer. All commits land directly on `main`; no feature branches, no pull
requests.

Rules: `python -m pytest` and `python -m ruff check` must be green before every commit;
keep commits small (one task = one commit) so any point in history is demo-ready; respect
the layer boundaries in `docs/contracts.md` (C0).

## Documentation

- `docs/contracts.md` — the frozen data formats (read this first)
- `docs/decisions.md` — architecture decision log (cite in the viva)
- `docs/spike-report.md` — Week 0 evidence: every measured number and finding
- `docs/overhead.md` — T2.6 overhead audit: protocol, calibration, results, caveats
- `docs/agent.md` — sampler engine task list
- `docs/dashboard.md` — dashboard task list
- `docs/third-party.md` — licenses for vendored report assets

## Known platform limits

- The target process must run the **same Python minor version** (3.15.x) and the same
  user as the profiler.
- If the GIL is held inside a C extension, Python frames cannot be sampled; the tool
  reports the last known stacks and says so explicitly.
- `--async-aware` cannot be combined with all-thread sampling, and falls back to thread
  sampling when the target has no event loop.
