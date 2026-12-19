# TachyonPulse

Zero-overhead production profiler for **live** Python 3.15 services.

Attach to a running process by PID — no code changes, no restart — and see where time
goes across OS threads and asyncio tasks. Detects event-loop blockers, diffs two
sessions, and streams a live flamegraph to a React dashboard.

> Status: **Week 0 complete** — all 7 verification spikes green, contracts frozen at v1.0.
> Week 1 (walking skeleton) starts at T1.1. See `docs/spike-report.md` for the measured
> evidence and `docs/contracts.md` before writing any code.

---

## What it does

| Capability | Where |
|---|---|
| Attach to a live PID and sample Python stacks (~1 kHz) | `pulse/agent/` |
| Async-aware coroutine stack reconstruction | `pulse/agent/` |
| Event-loop blocker detection via `sys.monitoring` (>20 ms) | `pulse/agent/monitor.py` |
| Folded stacks, trees, snapshots, diff engine | `pulse/engine/` |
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
- Node.js 20+ (dashboard)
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

The `pulse` CLI arrives with T1.3; until then run the spikes in `spikes/`.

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
