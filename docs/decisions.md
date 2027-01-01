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

**ADR-010 — In-target agent handshake over loopback TCP + JSONL with token.**
Decision: `pulse/agent/inject.py` binds `127.0.0.1:0`, bakes the port, token and the
absolute path of `pulse/agent/monitor.py` into a temporary bootstrap script (no
`__file__`), injects it with `sys.remote_exec`, and waits for a token- and PID-checked
JSONL `hello` on the accepted socket. The bootstrap loads `monitor.py` and starts a
daemon `pulse-agent` thread so the target main thread returns immediately. That thread
reserves a free `sys.monitoring` tool id (preferring 4, 3, 5, 2, 1, 0; events stay at 0
in T2.3) and registers lifecycle callbacks for T2.4. On `detach` or controller EOF it
runs `set_events(tool, 0)`, clears callbacks, clears and frees the tool id, sends
`bye`, and closes the socket. The controller cleans its temp dir on failure, detach or
close and detects target exit before/after hello as a clear error/EOF.
Why: a loopback socket gives immediate event delivery and an explicit detach
acknowledgement that a one-shot marker file cannot; the token guards against stray
local connections; baking every path avoids remote-exec's missing `__file__`. Keeping
events at zero means T2.3 adds no timing overhead. C6 `blockers.jsonl` remains the
server-facing record (ADR-007); T2.4/T2.5 will emit detector events through this
channel and persist/alert them there.
Verified on 2026-12-28: injection into the live chaos app returns `hello` in ~0.1 s;
detach leaves `get_tool(tool) is None`, `get_events(tool) == 0`, and the id reacquirable
in a follow-up `sys.remote_exec` probe, with no `pulse-agent` thread left and the
target still serving `/health`. Injection during an active 500 Hz async-aware capture
also succeeded (`tool_id=4`, `hello` in 136 ms; capture finished 750 samples, 0 errors,
0.00% error rate). A target blocked in `time.sleep` delays payload execution (observed
4.07 s for a 4 s sleep), so handshakes time out rather than lie.

**ADR-011 - Event-loop blocker detector: coroutine timing + frame watchdog.**
Decision: `pulse/agent/monitor.py`'s `BlockerDetector` enables `PY_START`, `PY_RESUME`,
`PY_YIELD`, `PY_RETURN`, `PY_UNWIND` and `PY_THROW` on the reserved tool id and times
only coroutine/async-generator code (`CO_COROUTINE | CO_ASYNC_GENERATOR |
CO_ITERABLE_COROUTINE`). Non-async code returns `sys.monitoring.DISABLE` from the
start/resume/yield/return callbacks (never unwind/throw). `PY_START`/`PY_RESUME`/
`PY_THROW` open a monotonic segment; `PY_YIELD`/`PY_RETURN`/`PY_UNWIND` close it, so
`await asyncio.sleep` and event-loop `epoll`/`select` waits are not counted as blocking.
A daemon `pulse-watchdog` thread samples `sys._current_frames()` once a segment is
running past half the threshold and records the live frame's file/line; `co_positions()`
at return only identifies the return instruction, not the blocking call. Only the
innermost coroutine of a nested block emits, and its ancestors are suppressed so one
disruption produces one alert. A bounded queue of events is flushed by the existing
`pulse-agent` control thread over the T2.3 loopback JSONL socket. Install calls
`sys.monitoring.restart_events()` so locations disabled under a reused tool id become
active again; detach still clears callbacks and frees the tool. Threshold is validated as
a positive finite number and baked into the bootstrap (`inject_agent(...,
block_threshold_ms=20)`), default 20 ms.
Contract check: frozen C6 already defines `await_chain` and `threshold_ms` (as well as
`coro`, `blocked_ms`, `file`, `line`, `ts`, `thread_id`, `task`), and the fixture already
contains them; no schema change is needed. The in-flight socket event adds only the
optional `"type":"blocker"` field, allowed by the Versioning additive-fields rule.
Verified live (2026-12-28): three `/block` requests produced three events at
`app.py:block:18` (50.5-57.6 ms, threshold 20 ms); `/wait` and 320 concurrent `/fast`
requests with chaos worker threads enabled produced zero blocker events; a second attach
at threshold 10 ms worked and detach cleanup left tool/event/thread state clean. Unit
tests cover 50 ms block with blocking line, nested coroutines (one alert), `await
asyncio.sleep`, repeated blocks, cancellation via `PY_THROW`, quick cancellation state
cleanup, threshold filtering, `DISABLE` return contract, validation, re-attach with
`restart_events`, and attach/detach twice.

**ADR-012 - Persist C6 in the controller; fan alerts out on a separate queue.**
Decision: the injected monitor sends blocker events over the T2.3 loopback JSONL
socket; the controller's `BlockerPump` thread normalizes them to C6 (stripping the
transport-only `type`), dedupes by unique `id`, and appends to `runs/<id>/blockers.jsonl`
with `newline="\n"` so Windows never writes CRLF and byte offsets remain stable.
`SessionManager.read_blockers` tails that file in binary from a byte offset and returns
only complete LF-terminated lines; `StreamHub` polls it on its own ~0.25 s schedule
independently of the frame interval. Each subscription has a separate bounded alert
queue and the hub keeps the latest 200 alerts per session for replay; the sender emits
alerts before frames and `offer_latest` can only evict frames. The C6 event adds
`id`, `co_qualname`, and parallel `await_chain_qualnames`/`await_chain_files` (C5
adds `blocker`/`blocker_threshold_ms`), all additive per the contract versioning rule.
`--blocker` is opt-in so normal captures pay no injection cost; the dashboard shows
when it is on, dedupes/filters clientside, and highlights frames by file + function
(ignoring line) along the await chain.
Why: frames are disposable snapshots, whereas alerts are discrete events that must
survive slow-client backpressure; keeping the file as the server-facing record
preserves C0 (server never imports agent) and crash/restart replay, while the socket
in the controller keeps the injected payload tiny. Matching on `co_qualname` fixes
class methods and the line mismatch between the watchdog sample and the monitor.
Verified live (2026-12-28): three `/block` requests produced three alerts over a real
WebSocket in 166/192/237 ms from the end of the blocking call to alert arrival (<1 s
acceptance), each at `app.py:18` `block` (50.4-50.7 ms, medium); LF-only file, unique
ids, late-subscriber replay of all three, clean detach. Unit/UI tests pin severity
boundaries (49.9/50/199.9/200 ms), 200-alert cap, dedupe by id, session filtering,
partial/malformed lines, slow-client alert survival while the frame queue overflows,
and file+function flamegraph matching (including `Worker.burn`).

**ADR-013 - Snapshot files on disk with a rebuildable SQLite index.**
Decision: every completed capture is materialized by `pulse/engine/snapshot.py` into
`runs/<id>/manifest.json`, `folded.txt` (all C2 chunks merged, duplicate stacks summed,
sorted deterministically) and `samples.bin`, next to the untouched C1 producer files.
`manifest.json` is C5-compatible plus additive snapshot fields and checksums
(`total_samples` stays the producer's sampling-interval count; `folded_total` records
the sum of merged stack counts, which is >= intervals when one sample has several
active threads/tasks);
`pulse/server/store.py` keeps a simple SQLite index at `runs/snapshots.sqlite3` with one
explicit column per queryable field, supports save/list/label/load/delete/prune, and
rebuilds missing or stale rows from manifests on disk.
Why: diffing needs durable, comparable artifacts and the stdlib differential oracle
requires the binary baseline (ADR-004); folded text is the replay/UI source. SQLite is
a derived index, not the storage format: JSON manifests stay human-readable and survive
schema changes or a deleted database, while explicit columns make label/date queries
and retention cheap without a JSON-blob table. Retention is a hard cap of N newest
snapshots (default 50) so the runs directory cannot grow without bound.
Verified (T3.1): two A/B-labelled snapshots survive a fresh store instance/restart and
reload with identical totals (4063 and 12), labels filter correctly, checksum/total
tampering and path traversal are rejected, retention keeps the newest N and removes
old directories/rows, deleting the index rebuilds from disk, and CLI `pulse attach`
saves snapshot artifacts automatically on a completed live capture.

**ADR-014 - T2.6 overhead audit: pin cores, separate costs, gate on drift.**
Decision: `bench/overhead.py` runs the real chaos target, the real `pulse stream`
pipeline and the separate-process HTTP/1.1 generator in `bench/load.py`; it never mocks
capture or load. The matrix is 10 blocks of a seeded random permutation of configs
(seed `20261229`), 10 valid runs per config, 10 s warmup, 15 s measured window and an
8 s capture tail. Concurrency is fixed at 64 from the pinned calibration pilot.
For the recorded run the target is pinned to CPU 8 (high priority), the generator to
CPU 10 and capture to CPU 0; explicit pin flags are stored in every raw row and summary.
Why pinning: unpinned runs migrated across P-cores (0-3) and E-cores (4-11) and produced
20-100% control swings, which makes a 2% gate meaningless. Target/generator get quiet
E-cores so the server is saturated without competing with the capture or each other;
capture stays on a P-core so the 1 kHz ticker (especially with the blocker monitor's
`sys.monitoring` callbacks) does not miss its cadence. CLI defaults stay unpinned so the
tool is not host-specific; the exact flags live in `bench/README.md` and
`docs/overhead.md`.
Retry rule: `--max-attempts 2` is the default. An invalid attempt is retried immediately
in the same slot with a fresh target and incremented `attempt`; every attempt is stored
in the raw CSV and kept on disk, only valid attempts enter the summary, and fewer than
10 valid runs leaves the batch `incomplete`.
Validity separately checks zero client errors, target alive, server CPU >=85%,
generator CPU <=70%, C5 manifest flags/PID/rate/mode, C7 chunk coverage
(`[measure_start - 0.5 s, measure_end + 0.5 s]`, max gap <=0.5 s), achieved attempt
cadence >=90% of requested (successful stack rate and unwinder failure fraction are
reported separately, never hidden), async-aware flags without fallback, and an agent-free
warmup probe for sampler-only/async-aware (no `pulse-agent`/`pulse-watchdog` thread or
`tachyonpulse-monitor` tool, blocker flag off, empty `blockers.jsonl`). The blocker
incremental cost is computed against sampler-only and reported separately; async-aware
is compared against control; neither is folded into the sampler-only number.
Why: Windows Python 3.15 unwinding under load fails a large fraction of attempts and the
host scheduler/power state made unpinned medians unreliable; the audit must make every
decision reproducible and be honest about what was actually measured.
Hardening shipped with T2.6: chunk folded writes sanitize arbitrary/garbage frame strings
(catching even `SystemError`/hostile `str` subclasses) and replace files atomically;
rotation failures are counted and retried three times before dropping a poisoned window
without advancing the chunk sequence number; the chunked `_TeeCollector` disables the
stdlib RLE batching
so timestamps from earlier seconds are not attributed to the currently open chunk.

**ADR-015 - Diff by self-sample share on full paths, with an A/A noise floor.**
Decision: `pulse/engine/diff.py` replays both snapshots' `samples.bin` through the
stdlib `BinaryReader` (not folded text, whose keys use basenames) and matches frames by
`(full source path, function)` only; line numbers, thread ids and task ids are never
part of the key. A thread leaf frame contributes one self sample per timestamp weight
(RLE batches are weighted by `len(timestamps_us)`), and functions are compared by their
share of each capture's total self samples (`self / total_self`) so a longer capture
does not look like a regression. The table carries a representative line number for
information only; diff trees keep the C3 shape and add optional `baseline`/`current`
shares, `delta`, `delta_share` and `line` fields plus C5's optional `load` label.
The noise floor is an absolute share delta (fractions, not percent). `pulse diff`
accepts `--noise-floor` or `--aa-baseline`/`--aa-current`; the latter calibrates the
threshold from two separate captures of the same non-empty `git_sha` and the same
comparable settings/load (and comparable to the pair being diffed), rejecting the same
snapshot path, same id or identical binary bytes. Self-diffing one snapshot is only an
arithmetic check (all deltas zero); it is never accepted as noise calibration. The
default floor is the real measured value `0.03339601475923533`: two separate 3 s,
500 Hz `wall`, `--load fast`, `--no-workers` captures of the same build (`bb0a9d2`) on
this Windows/Python 3.15.2 host, 1096 vs 1181 total self samples, 52 functions, largest
share delta `C:\Python315\Lib\asyncio\windows_events.py:IocpProactor.send`. The
default is deliberately conservative and host/load-specific; recalibrate on another
environment with `--aa-*` or override with `--noise-floor`. Captures are rejected as
non-comparable when mode, rate, async setting (including fallback), Python version,
load label or blocker settings differ in the manifest or when binary metadata disagrees
with the manifest. Only thread captures are supported: async-aware manifests and
binaries containing `<task>` markers or async awaited stacks are rejected with a clear
`UnsupportedCaptureError`.
Why: raw sample counts reward longer captures; folded keys lose directory paths and
include lines/threads; sampling noise makes uncalibrated single-capture self-diffs
meaningless. Shares make sessions of different durations comparable, full paths stop
same-basename collisions, and an explicit A/A calibration separates sampling noise from
a real slowdown.
Verified (T3.2): live chaos normal A/A captures calibrate the floor and produce zero
regressions/improvements at that threshold; live normal vs `--variant slow` captures
rank `targets/chaos_app/app.py:_slow_hotspot` first (delta > 0.5); inserting a blank
line into a hot-loop target shifts the matched function's line (6 -> 7) with zero share
delta and no regression; non-comparable manifests/binary metadata, async captures and
self-diff calibration are rejected; tests pin share arithmetic, full-path matching, C3
diff-tree fields and the C5 `load` label.

**ADR-016 - Diff UI classifies from backend self-share fields, highlights all call paths, and keeps view state in the hash.**
Decision: `GET /api/diff?a=..&b=..` serves the engine diff result directly and maps
missing snapshots to 404 and non-comparable/async captures to 422 (no 400). Diff tree
nodes carry backend-computed inclusive width (`baseline`, `current`, `delta`,
`delta_share`) separately from self-share classification (`self_baseline`,
`self_current`, `self_delta_share`, `kind`, where `abs(self_delta_share) > noise_floor`
strictly). Function rows add `presence` (`present`/`removed`/`added`) and the payload
adds `unchanged`; removed functions stay in the table/tree with zero current width.
The React Diff view never reclassifies: colour and table sections come from backend
`kind`/self fields, with neutral grey for within-floor rows, and the reaction shows the
backend noise floor. Table sorting is presentation only (regressions largest self-share
increase first, improvements largest decrease first, removed/unchanged rows retained).
All diff view state lives in `#diff?a=<baseline>&b=<target>&focus=<file:function>`;
pasting the URL reproduces both snapshots and the highlighted function, and switching
snapshots clears focus. Row/frame clicks highlight every frame whose exact name matches
across all call paths (not one path); a removed row (or any frame with zero current
width) shows "Not present in current capture" rather than highlighting a ghost frame.
Diff fetches use a monotonically increasing request token plus `AbortController` so a
late older response can never overwrite a newer selection.
Why: colouring from inclusive node deltas would mark ancestor frames red/blue whenever a
child changed; using backend self-share classification keeps the diff honest. Highlighting
all paths answers "where else does this function appear?" — a single-path zoom hides the
other matches, so it is deliberately not used. Hash state keeps the view shareable
without a server-side session and survives reloads; stale-response guarding is required
because snapshot changes are rapid.
Verified (T3.3): engine/endpoint tests cover self-diff, 404/422, removed functions
(including within-floor unchanged rows), C3 fixture; UI tests cover regressions/improvements
sorting, noise neutrality, removed rows, multi-path highlight, pasted URL restore,
copy link, self-diff, 404 state and stale-request race.
