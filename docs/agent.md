# Agent / Sampler Engine — task list

Scope: `pulse/agent/**`, `pulse/cli.py`, `rust/**`, `targets/**`, `spikes/**`, `bench/**`.

## Invariant

This package writes data. It never imports `pulse.engine` or `pulse.server`.
It produces exactly the layout in `docs/contracts.md` C1.

## Week 0 — verification spikes (before product code)

| ID | Spike | Done when |
|---|---|---|
| T0.2 | attach to a live PID | folded file with >0 lines |
| T0.3 | async-aware attach to FastAPI | `<task>` frames + `app.py:block:18` |
| T0.4 | `sys.monitoring` timing | prints ~50 ms for a 50 ms sleep |
| T0.5 | `sys.remote_exec` handshake | injected script writes marker with target PID |
| T0.6 | binary baseline for diff | stdlib diff produces an HTML file |
| T0.7 | Rust toolchain + JSON binary | `cargo build --release` works, Python calls it |

Record each result in `docs/spike-report.md`.

## Week 1 — walking skeleton (producer side)

| ID | Task | Output |
|---|---|---|
| T1.1 | chaos target app | `targets/chaos_app/` |
| T1.2 | PID resolver (uvicorn spawns a child!) | `pulse/agent/pid_resolver.py` |
| T1.3 | session model + CLI wiring | `pulse/agent/session.py` |
| T1.4 | sampler wrapper (folded + binary) | `pulse/agent/sampler.py` |
| T1.4b | `pulse stream` chunk writer (C7) | `runs/<id>/chunks/` |

## Week 2 — async-aware mode, blocker detection, overhead

| ID | Task | Output |
|---|---|---|
| T2.1 | async-aware + auto-fallback | `pulse/agent/probe.py`, `Sampler._preflight_async`, C5/C7/C4 fallback metadata, dashboard badge |
| T2.2 | task tree rendering | `pulse/engine/tasks.py` + `pulse/ui/src/lib/taskTree.js`: `[task N]` bands under `tid:` threads, async-only view, await chain on click |
| T2.3 | injection agent | `pulse/agent/inject.py` + `pulse/agent/monitor.py`: temp bootstrap via `sys.remote_exec`, token-checked loopback JSONL `hello`/`bye`, daemon control thread, `sys.monitoring` tool reserve + detach cleanup |
| T2.4 | blocker detector | `pulse/agent/monitor.py`: `BlockerDetector` times only coroutine/async-generator segments (`PY_START`/`PY_RESUME`/`PY_THROW` -> `PY_YIELD`/`PY_RETURN`/`PY_UNWIND`), `DISABLE` for non-async code on start/resume/yield/return, watchdog captures blocking line via `sys._current_frames()`, innermost-only alert per nested block, `restart_events()` on install, threshold in bootstrap; events sent over T2.3 loopback JSONL |
| T2.5 | blocker events (C6) | `pulse/agent/blockers.py` (`BlockerPump` normalizes socket events and persists C6 with LF newlines, unique ids, dedupe, additive `co_qualname`/`await_chain_qualnames`/`await_chain_files`), `--blocker` opt-in pipeline, empty `blockers.jsonl` per session, server alert tailing + UI toast/timeline/highlight |
| T2.6 | overhead audit | planned |

## Week 3

T3.4 Rust `pulse_fold` · T3.5 benchmark + Python fallback · `pulse dump`

## Week 4

Hung-process dump command · hardening · viva notes

## Verified environment facts (2026-12-10)

- `profiling.sampling` attach works: 999.91 samples/s, 0.16% error on uvicorn.
- `--async-aware` and `--all-threads` are mutually exclusive.
- `--async-aware` on a non-async target: 100% error, empty output → must auto-fallback.
- `sys.remote_exec` scripts have **no `__file__`**.
- `sys.remote_exec` scripts execute on the target main thread at its next safe point;
  a main thread blocked in `time.sleep` delays payload execution until the sleep ends.
- `sys.monitoring` exposes tool ids 0–5 (`DEBUGGER_ID=0`, `COVERAGE_ID=1`,
  `PROFILER_ID=2`, `OPTIMIZER_ID=5`); `get_tool`, `use_tool_id`, `set_events`,
  `register_callback`, `clear_tool_id` and `free_tool_id` were verified on 3.15.2.
- `--diff-flamegraph` requires a **binary** baseline, not folded.
- uvicorn may spawn a child; only the serving PID accepts attach.

## T2.4 verification (2026-12-28)

- PEP 669 order for a coroutine: `PY_START`; nested `PY_START`; `PY_YIELD` unwinds
  outward; resume opens `PY_RESUME` outward -> inward; `PY_RETURN` closes inward ->
  outward. Cancellation throws into the suspended frame with `PY_THROW` (not
  `PY_RESUME`) and closes with `PY_UNWIND`, so `PY_THROW` must open timing state.
- `code.co_positions()` at `PY_RETURN` points at the return instruction, not the
  blocking call. The `pulse-watchdog` thread samples `sys._current_frames()` while the
  coroutine is running past half the threshold and records the live frame's file/line
  (`app.py:18` for the 50 ms `/block` sleep).
- Returning `sys.monitoring.DISABLE` from `PY_START`/`PY_RESUME`/`PY_YIELD`/`PY_RETURN`
  keeps non-async code out; never return it from `PY_UNWIND` or `PY_THROW`. Disabled
  locations survive `free_tool_id`/`use_tool_id` reuse, so install calls
  `sys.monitoring.restart_events()` before enabling events.
- `await asyncio.sleep` closes the coroutine segment at `PY_YIELD`, so waiting does not
  count as blocking. Nested parent segments are suppressed after the innermost emits,
  giving one alert per block.
- Live check: three `/block` requests produced three events at `app.py:block:18`
  (50.5-57.6 ms, threshold 20 ms); `/wait` and 320 concurrent `/fast` requests with the
  chaos worker threads enabled produced zero events; a second attach with threshold
  10 ms detected `/block` again and detach left `get_tool(tool) is None`,
  `get_events(tool) == 0` and no `pulse-agent` thread.

## T2.5 verification (2026-12-28/29)

- Blocker injection is opt-in: `pulse attach`/`pulse stream` default to
  `blocker=false`, `blocker_threshold_ms=null` and an empty `blockers.jsonl`;
  `--blocker` enables the pipeline and `--blocker-threshold-ms` validates a positive
  finite threshold. Injection failure logs a warning, clears the manifest flags and
  still completes the capture.
- The controller owns `blockers.jsonl`: `BlockerPump` drains the injected agent's
  loopback JSONL socket on a daemon thread, normalizes events to C6 (stripping the
  transport-only `type`), drops duplicates by `id`, skips malformed lines and opens
  the log with `newline="\n"`. Detach stops the pump, then drains buffered in-flight
  events before closing the log.
- Events now carry `id`, `co_qualname`, and parallel `await_chain_qualnames` /
  `await_chain_files` so the dashboard can match flamegraph frames by file + function
  (ignoring the sampled line). The C4/C5/C6 additions are documented and fixtures are
  updated; border severity is pinned at `<50` low, `50..<200` medium, `>=200` high.
- Server: `SessionManager.read_blockers` tails the file in binary from a byte offset,
  consuming only complete LF-terminated lines (malformed/truncated lines skipped/reset).
  `StreamHub` polls blockers independently of the frame interval, keeps a separate
  bounded alert queue and a 200-alert replay history per session, and prioritizes
  alerts over frames in the sender. A slow client that loses frames still receives
  every alert; clients dedupe by `id` and ignore alerts for another session.
- Dashboard: alert toast + timeline (cap 200, dedupe by id, session filter), click
  highlights matching `g.frame` nodes by file + function/qualname, and a
  "blocker detection on" badge when the manifest opted in.
- Live check: `pulse stream --port <chaos> --async-aware --async-mode running --blocker
  --blocker-threshold-ms 20 -d 9` plus a real `pulse serve` WebSocket subscriber and
  three `/block` requests produced three alerts at `app.py:block:18`
  (50.4/50.7/50.6 ms, severity medium). Latency from the end of the blocking call to
  alert arrival over WebSocket was 166/192/237 ms (all < 1 s). `blockers.jsonl` had LF
  newlines only and no transport `type`; a late subscriber replayed all three alert
  ids; detach/cleanup succeeded and the server stayed healthy.
