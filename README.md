# TachyonPulse

Zero-overhead production profiler for **live** Python 3.15 services.

Attach to a running process by PID — no code changes, no restart — and see where time
goes across OS threads and asyncio tasks. Detects event-loop blockers, diffs two
sessions, and streams a live flamegraph to a React dashboard.

> Status: **Week 0/1 bootstrap**. Contracts are frozen; modules are being implemented in
> parallel on `shreya` and the dashboard branch. See `docs/contracts.md` before writing
> any code.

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

The two halves never import each other. See `docs/contracts.md`.

---

## Requirements

- **Python 3.15.2** (the sampler is 3.15-only; 3.14 and below will not work)
- Node.js 20+ (dashboard)
- Rust toolchain (only for `rust/pulse_fold`)
- Windows, Linux or macOS

## Quickstart

```powershell
py -3.15 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

python -m pytest
python -m pulse --help
```

## Repository layout

```
pulse/agent/      sampler engine, PID resolver, injection, blocker detector   (Shreya)
pulse/engine/     folded parser, tree, snapshots, diff, report                (Friend)
pulse/server/     FastAPI REST + WebSocket, health watcher                    (Friend)
pulse/ui/         React + d3-flame-graph dashboard                            (Friend)
rust/pulse_fold/  fold/tree/diff accelerator                                  (Shreya)
targets/chaos_app/ demo service with deliberate faults                        (Shreya)
spikes/           verified API experiments                                    (Shreya)
bench/            overhead and Rust benchmarks                                (Shreya)
fixtures/         golden test data
docs/             contracts, decisions, architecture, viva notes
```

## Branches

- `main` — stable, always runnable, protected
- `shreya` — sampler engine, async walking, blocker detection, Rust
- `<friend>` — engine, backend, dashboard

Rules: never commit unfinished work to `main`; merge by pull request after tests pass;
never edit files outside your ownership (`docs/contracts.md`, C0).

## Documentation

- `docs/contracts.md` — the frozen data formats (read this first)
- `docs/decisions.md` — architecture decision log (cite in the viva)
- `docs/agent.md` — sampler engine task list
- `docs/dashboard.md` — dashboard task list

## Known platform limits

- The target process must run the **same Python minor version** (3.15.x) and the same
  user as the profiler.
- If the GIL is held inside a C extension, Python frames cannot be sampled; the tool
  reports the last known stacks and says so explicitly.
- `--async-aware` cannot be combined with all-thread sampling, and falls back to thread
  sampling when the target has no event loop.
