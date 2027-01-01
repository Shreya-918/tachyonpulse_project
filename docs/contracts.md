# TachyonPulse — Interface Contracts

**Version:** 1.0
**Frozen:** 2026-12-11
**Reviewed:** 2026-12-15 (T0.8) — no changes; Week 0 evidence is in `docs/spike-report.md`
**Status:** binding for all modules

This file is the seam between the producer (`pulse.agent`) and the consumers
(`pulse.engine`, `pulse.server`, `pulse.ui`). Layers never import each other's code; they
exchange **files on disk** and **WebSocket messages**. Changing any shape below requires a
matching update to `tests/test_contracts.py` in the same commit.

---

## C0 — Layer boundaries (enforced by `tests/test_contracts.py`)

| Layer | Path | Reads | Writes |
|---|---|---|---|
| Producer | `pulse/agent/**`, `pulse/cli.py` | target process | `runs/<id>/` (C1–C7) |
| Engine | `pulse/engine/**`, `rust/**` | `runs/<id>/` | trees, diffs, reports (C3) |
| Server | `pulse/server/**` | `runs/<id>/`, engine output | HTTP + WebSocket (C4) |
| UI | `pulse/ui/**` | HTTP + WebSocket (C4) | — |
| Harness | `tests/**`, `targets/**`, `spikes/**`, `bench/**`, `scripts/**` | any layer | test and benchmark artifacts |

**Import rule:** `pulse.engine` must never import `pulse.agent`, and `pulse.agent` must
never import `pulse.engine` or `pulse.server`. The only exception is `pulse/cli.py`, which
may call any layer. `tests/test_contracts.py` fails the build if this rule is broken.

---

## C1 — Session run directory (the handoff)

The producer (agent) creates this; the consumer (engine/server) reads it.

```
runs/<session_id>/
  session.json          # C5 manifest, written once at session start
  chunks/
    000001.folded       # C2 folded stacks for one time window
    000001.json         # C7 chunk metadata
    000002.folded
    000002.json
    ...
  samples.bin           # full binary profile (required by the stdlib diff)
  blockers.jsonl        # C6 events, one JSON object per line, appended live (created empty)
  meta/
    threads.txt         # optional human-readable thread dump
```

`<session_id>` = `s_<UTC yyyymmddTHHMMSS>_<pid>`, e.g. `s_20261211T101500_20968`.

---

## C2 — Folded stack line (canonical interchange format)

```
tid:3636;<task>:Task-34:0;app.py:cpu:22;app.py:burn:7 507
```

Rules:

1. Layout: `<frames joined by ";">` + **one space** + `<count>`.
2. Split the count off with the **last** space only (`rsplit(" ", 1)`).
3. `count` is a positive integer = number of samples that hit this exact stack.
4. Each frame is `<file>:<func>:<line>`, parsed **from the right**
   (`rsplit(":", 2)`) because Windows paths contain a colon:
   `C:\work\app.py:burn:7` → file `C:\work\app.py`, func `burn`, line `7`.
5. Marker frames:
   - `tid:<digits>` — OS thread marker (`kind="thread"`, `file=None`, `line=None`)
   - `<task>:Task-<n>:<offset>` — asyncio task marker (`kind="task"`, `file=None`)
   - `<native>`, `<GC>` — special markers (`kind="special"`)
   - anything else — `kind="python"`
6. If the last colon-part is not an integer, the frame has no line number
   (`line=None`); never raise for this case.
7. Files are UTF-8, one stack per line, `\n` or `\r\n`. Blank lines are ignored.
8. Append-only. A chunk file is written once and never rewritten.

---

## C3 — Flamegraph tree (d3-flame-graph input)

```json
{
  "name": "root",
  "value": 5000,
  "children": [
    {"name": "app.py:cpu:22", "value": 1400, "children": []}
  ]
}
```

Rules:

- `value` = number of samples that include this node (self + descendants).
- Children sorted by `value` descending.
- The root's `value` must equal the sum of all stack counts in the source data.
- Optional per-node field `delta` (integer, signed) is allowed **only** in diff trees.
- Diff trees (T3.2/T3.3, `pulse diff` and `GET /api/diff`) keep the same `name`,
  `value`, `children` shape and add these optional fields to every node: `baseline` and
  `current` (inclusive shares: fractions of that capture's total self samples whose stack
  includes the node), `delta` (integer sample count change, `current_value -
  baseline_value`), `delta_share` (`current - baseline` inclusive share), `line`
  (representative source line, integer or `null`; informational only and never part of
  node identity), plus the T3.3 backend self-share fields `self_baseline`, `self_current`,
  `self_delta_share` (`self_current - self_baseline`; the node's own self-sample share,
  not the inclusive width) and `kind` (`"regression"`, `"improvement"` or `"unchanged"`).
  `kind` is always computed by the backend from `abs(self_delta_share) > noise_floor`
  (strictly greater; equal-to-floor is `"unchanged"`). Consumers use `kind` and the
  backend `noise_floor` for colour/table grouping and must not reclassify from the
  inclusive `delta_share`; `delta_share` is only the inclusive-width provenance. The
  root `value` is the current capture's total self samples; its inclusive shares are
  both `1.0` with `delta_share` `0.0`, and its self shares are both `1.0` with
  `self_delta_share` `0.0` and `kind` `"unchanged"`. Node names in diff trees are
  `<full source path>:<function>` matched on full path + function only (ignoring line
  numbers, thread ids and task numbers). Normal flamegraph trees omit these diff-only
  fields; see `fixtures/contracts/diff_tree.json`.
- `GET /api/diff?a=<baseline>&b=<current>` returns the T3.2/T3.3 diff result
  (`baseline`, `current`, `total_self_samples`, `noise_floor`, `noise_floor_source`,
  `functions`, `regressions`, `improvements`, additive `unchanged`, `tree`). Each
  function row carries `presence` (`"present"`, `"removed"` or `"added"`): removed
  functions keep `current_samples == 0` and `current_share == 0.0`, stay in
  `functions`/`unchanged` and in the tree with width `0`, and are never dropped.
  Status codes are consistent: missing/invalid snapshot id **404**
  (`{"detail":"snapshot not found"}`); non-comparable captures or async-aware
  captures **422** (never 400); store corruption **500**; missing query parameters are
  FastAPI validation **422**.
- No other required fields; extra fields must be ignored by consumers.
- Presentation normalization (T2.2): `pulse.server` replaces synthetic
  `<task>:Task-N:<offset>` names with `[task N]` bands (multi-parent names keep their
  annotation as `[task N (P parents)]`) before returning a C3 tree over HTTP or C4
  WebSocket `frame`. Task bands remain children of their `tid:<id>` OS-thread root.
  Values are unchanged, so the root `value` still equals the sample count; the raw C2
  marker and the canonical `build_tree` output are untouched.

---

## C4 — WebSocket messages (server → UI)

Endpoint: `ws://127.0.0.1:8050/ws/stream`

Client → server:

```json
{"type": "subscribe", "session": "s_20261211T101500_20968", "interval_ms": 2000, "filter": ""}
{"type": "unsubscribe"}
```

Server → client:

```json
{"type": "frame", "seq": 41, "tree": {"name": "root", "value": 5000, "children": []},
 "meta": {"samples": 5000, "rate_hz": 1000, "errors": 7, "captured_at": "2026-12-11T10:15:02Z",
          "fallback": false}}
{"type": "alert", "id": "blk_8f2c1d9a4b7e4a10", "session": "s_20261211T101500_20968",
 "kind": "event_loop_block", "severity": "medium",
 "evidence": {"file": "app.py", "line": 18, "blocked_ms": 51.2, "coro": "block",
              "co_qualname": "block", "threshold_ms": 20, "thread_id": 3636,
              "task": "Task-30", "await_chain": ["main", "handle_request", "block"],
              "await_chain_qualnames": ["main", "handle_request", "block"],
              "await_chain_files": ["app.py", "app.py", "app.py"],
              "ts": "2026-12-11T10:15:03Z"}}
{"type": "dump", "snapshot": "hung-20261211T101900"}
{"type": "error", "message": "target exited"}
{"type": "heartbeat"}
```

`severity`: `low` (`blocked_ms < 50`) → `medium` (`50 <= blocked_ms < 200`) →
`high` (`blocked_ms >= 200`). Alerts are emitted from a separate alert queue, not the
drop-oldest frame queue: a slow client never loses alerts because its frame queue is
full. The hub keeps at most the latest 200 alerts per session (the alert history) and
replays them on subscribe; clients also cap their alert list at 200.

Every alert carries a unique `id` (the C6 event id) and the subscribed `session` id.
Clients must deduplicate by `id` and ignore alerts whose `session` does not match the
selected session. Clicking an alert highlights the flamegraph frames whose file and
function match the await chain (`co_qualname`), never the sampled line number alone.

`meta.fallback: true` tells the dashboard to show the "thread mode (no event loop found)"
badge; it is true when the session manifest or any current chunk (C7) reports fallback.

---

## C5 — Session manifest (`session.json`)

```json
{
  "id": "s_20261211T101500_20968",
  "label": null,
  "pid": 20968,
  "captured_at": "2026-12-11T10:15:00Z",
  "duration_s": 10.0,
  "rate_hz": 1000,
  "mode": "wall",
  "async_aware": true,
  "async_mode": "running",
  "fallback": false,
  "blocker": true,
  "blocker_threshold_ms": 20.0,
  "load": "fast",
  "total_samples": 10000,
  "folded": "runs/s_20261211T101500_20968/chunks/000001.folded",
  "binary": "runs/s_20261211T101500_20968/samples.bin",
  "git_sha": "abc1234",
  "host": "shreya-win",
  "python_version": "3.15.2"
}
```

`label` is `"A"`, `"B"`, or `null` – used by the differential view.

`fallback: true` records that async-aware sampling was requested but the target had no
running event loop, so the capture ran in thread sampling mode (`async_aware` is false,
`async_mode` is `null`). The field is additive; consumers treat a missing value as false.

`blocker` (boolean) and `blocker_threshold_ms` (number or `null`) are additive fields
recording whether blocker detection was injected for the capture and the threshold in
milliseconds. Consumers treat a missing `blocker` as false. The dashboard shows a
"blocker detection on" badge when it is true.

`load` (non-empty string or `null`) is an additive workload label recorded by
`pulse attach --load` / `pulse stream --load` (or the server create-session API).
Consumers treat a missing `load` as `null`. `pulse diff` requires both captures to have
the same `load` label, so captures taken under different workloads are rejected as
non-comparable; the snapshot manifest preserves it unchanged.

---

## C6 — Blocker event (`blockers.jsonl`)

One compact JSON object per line:

```json
{"id":"blk_8f2c1d9a4b7e4a10","coro":"block","co_qualname":"block",
 "await_chain":["main","handle_request","block"],
 "await_chain_qualnames":["main","handle_request","block"],
 "await_chain_files":["app.py","app.py","app.py"],"blocked_ms":50.6,
 "threshold_ms":20,"file":"app.py","line":18,"ts":"2026-12-11T10:15:03Z",
 "thread_id":3636,"task":"Task-30"}
```

Rules: appended in time order, flushed immediately, never rewritten. Lines are compact
UTF-8 JSON terminated by a single `\n` (`newline="\n"` on Windows too), so byte offsets
are stable for binary tailing. A consumer may read the file from the start each time;
it is small (rate-limited to one event per coroutine per threshold breach). Events in
flight on the agent socket carry the optional additive field `"type":"blocker"`; the
fields above are unchanged and unknown fields are ignored per the Versioning rule.

Additive fields (T2.5): `id` is a unique non-empty event id used for deduplication
between the pump, the server and the dashboard; `co_qualname` is the blocking
coroutine's `code.co_qualname` (so class methods such as `Worker.burn` match folded
frames); `await_chain_qualnames` and `await_chain_files` are parallel to `await_chain`
(which keeps the short `co_name` strings) and let consumers match flamegraph frames by
file + function along the await chain instead of the sampled line number. `await_chain_files`
entries are basenames; the last entry matches the sampled `file`.

---

## C7 — Chunk metadata (`<seq>.json`)

```json
{"seq": 1, "ts_ns": 1765440000000000, "samples": 2000, "errors": 7, "rate_hz": 1000,
 "async_aware": true, "fallback": false}
```

`fallback: true` means the sampler could not use async-aware mode on this target and
fell back to thread sampling. The dashboard must show a badge when this is true.
`seq` matches the zero-padded file name `000001`.

---

## C8 - Snapshot artifacts (additive, T3.1)

After a completed capture the controller materializes a durable snapshot next to the
C1 producer files in `runs/<session_id>/`:

```
runs/<session_id>/
  session.json          # C5 producer manifest, unchanged
  chunks/               # C1/C2/C7 producer chunks, unchanged
  samples.bin           # binary profile (same file as C1)
  manifest.json         # C5-compatible snapshot manifest, written atomically
  folded.txt            # canonical merged C2 folded stacks, LF-only UTF-8
```

`manifest.json` contains every C5 field and passes the same validation. Its `folded`
field is `"folded.txt"` and its `binary` field is `"samples.bin"`, both relative to the
snapshot directory. Additive snapshot fields are `snapshot_version` (`1`),
`source_session` (the producer session id), `saved_at`, `folded_bytes`,
`binary_bytes`, `folded_sha256`, `binary_sha256`, `folded_lines` and `folded_total`.
`folded.txt` merges duplicate stacks across chunks and is sorted by count descending
then stack ascending; its counts sum to `folded_total`. `total_samples` keeps its C5
meaning (successful sampling intervals); one interval may record stacks from several
active threads or async tasks, so `folded_total` is typically >= `total_samples`.
Unknown additive fields must be ignored as usual.

`pulse/server/store.py` keeps a rebuildable SQLite index (`runs/snapshots.sqlite3`)
with one explicit column per queryable manifest field (id, label, captured_at, pid,
rate_hz, mode, async flags, blocker flags, total_samples, status, hashes, paths).
Labels are `"A"`, `"B"` or `null`; retention keeps the newest N snapshots (default 50)
and deletes older snapshot directories/index rows. The on-disk manifest remains the
source of truth; deleting the database and listing/loading rebuilds the index.

---

## Versioning

- Additive changes (new optional fields) → version stays, consumers must ignore unknown fields.
- Breaking changes (rename, remove, change meaning) → bump to v2 and update producer and
  consumers in the same commit.
