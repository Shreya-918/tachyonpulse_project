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
  blockers.jsonl        # C6 events, one JSON object per line, appended live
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
{"type": "alert", "kind": "event_loop_block", "severity": "high",
 "evidence": {"file": "app.py", "line": 18, "blocked_ms": 51.2, "coro": "block"}}
{"type": "dump", "snapshot": "hung-20261211T101900"}
{"type": "error", "message": "target exited"}
{"type": "heartbeat"}
```

`severity`: `low` (20–50 ms) · `medium` (50–200 ms) · `high` (>200 ms).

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
  "total_samples": 10000,
  "folded": "runs/s_20261211T101500_20968/chunks/000001.folded",
  "binary": "runs/s_20261211T101500_20968/samples.bin",
  "git_sha": "abc1234",
  "host": "shreya-win",
  "python_version": "3.15.2"
}
```

`label` is `"A"`, `"B"`, or `null` — used by the differential view.

`fallback: true` records that async-aware sampling was requested but the target had no
running event loop, so the capture ran in thread sampling mode (`async_aware` is false,
`async_mode` is `null`). The field is additive; consumers treat a missing value as false.

---

## C6 — Blocker event (`blockers.jsonl`)

One compact JSON object per line:

```json
{"coro":"block","await_chain":["main","handle_request","block"],"blocked_ms":50.6,
 "threshold_ms":20,"file":"app.py","line":18,"ts":"2026-12-11T10:15:03Z",
 "thread_id":3636,"task":"Task-30"}
```

Rules: appended in time order, flushed immediately, never rewritten. A consumer may
read the file from the start each time; it is small (rate-limited to one event per
coroutine per threshold breach). Events in flight on the agent socket carry the optional
additive field `"type":"blocker"`; the fields above are unchanged and unknown fields are
ignored per the Versioning rule.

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

## Versioning

- Additive changes (new optional fields) → version stays, consumers must ignore unknown fields.
- Breaking changes (rename, remove, change meaning) → bump to v2 and update producer and
  consumers in the same commit.
