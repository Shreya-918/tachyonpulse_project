# Architecture Decisions (ADR log)

One line each. Cite these in the viva when asked "why".

---

**ADR-001 — Wrap the stdlib sampler, don't build one.**
Decision: use Python 3.15's `profiling.sampling` (Tachyon) as the engine.
Why: it already implements PID attach, async-aware unwinding, folded/binary output and
measured low overhead. Rebuilding it would consume the whole month and be worse.

**ADR-002 — Statistical sampling over deterministic tracing.**
Decision: statistical (≈1 kHz) profiling rather than `cProfile`/`sys.settrace`.
Why: tracing instruments every call/return and commonly costs 50%+ throughput;
sampling observes at fixed intervals and stays within our <2% target.

**ADR-003 — Files on disk as the module contract, not imports.**
Decision: producer writes `runs/<id>/`; consumer reads it. No cross-imports between
`pulse.agent` and `pulse.engine`.
Why: producer and consumer are separate layers. File contracts keep them decoupled,
survive crashes and restarts, and let either side be tested or replaced on its own.

**ADR-004 — Binary snapshot is the diff source.**
Decision: always record `samples.bin` alongside folded text.
Why: the stdlib `--diff-flamegraph BASELINE` accepts a binary baseline only; a folded
baseline fails the header check (`ValueError: Invalid magic number`) and writes no report.
Verified on 2026-12-10 and re-confirmed in T0.6 (2026-12-14).

**ADR-005 - Rust as a sidecar binary, not a PyO3 extension.**
Decision: `rust/pulse_fold` reads stdin and writes JSON to stdout; Python calls it with
`subprocess`. `PULSE_RUST=0` forces the Python path.
Why: no ABI/MSVC coupling, trivially debuggable, and the demo cannot die if the build
breaks. Still satisfies the "Python + Rust" requirement.
Verified (T0.7, 2026-12-15): 153 KB release binary, byte-identical C3 output vs Python,
4.0-4.5 M samples/s on 5 M samples (5.8-7.1x the Python reference, subprocess included).

**ADR-006 — Auto-fallback when async-aware profiling fails.**
Decision: detect whether the target has a running event loop; if not, sample threads
and set `fallback: true` in C7.
Why: verified failure mode — `--async-aware` against a non-async target yields a 100%
sample error rate and an empty profile. An empty graph is a product bug, not a result.
Implementation (T2.1, 2026-12-24): `pulse/agent/probe.py` injects a tiny script with
`sys.remote_exec` that reports `running_loop` and `asyncio.all_tasks(loop)` via a
private marker file; it only consults `sys.modules["asyncio"]` so a busy target never
blocks importing asyncio inside injected code. The probe runs before `SampleProfiler`
starts, because probing inside the sampler would already be too late for an empty
capture. Fallback clears `async_aware` before enabling `all_threads` (never combines
the two) and writes `fallback: true` into C5/C7; the server propagates it into C4
`meta.fallback` and the dashboard shows "thread mode (no event loop found)".

**ADR-007 — Blocker alerts over a file, not a socket.**
Decision: the injected agent appends JSONL to `blockers.jsonl`; the server tails it.
Why: no IPC lifecycle to manage across process boundaries, replayable after a crash,
and ≤300 ms latency is enough for a 20 ms threshold alert.

**ADR-008 — d3-flame-graph's tree shape is canonical (C3).**
Decision: emit exactly `{name, value, children}` and nothing required beyond it.
Why: lets the UI use the library directly and keeps the Rust/Python engines comparable
byte-for-byte in tests.

**ADR-009 — Normalize task markers at the presentation boundary, not in C2/C3.**
Decision: keep `<task>:Task-N:0` raw in folded files and `build_tree`, then map it to a
`[task N]` band in `pulse.engine.tasks.normalize_task_tree` before the server returns
C3 trees over HTTP/WS.
Why: folded stacks and the frozen C3 fixture stay byte-identical across Python, Rust
and stdlib baselines, while the dashboard gets readable task bands under their OS
thread without changing `value` semantics. `async_only_tree` prunes non-task branches
and recomputes ancestor totals only for the optional view; the default tree always
keeps the full sample count.
