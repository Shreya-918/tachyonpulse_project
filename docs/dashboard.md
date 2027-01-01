# Dashboard / Engine — task list

Scope: `pulse/engine/**`, `pulse/server/**`, `pulse/ui/**`, `tests/test_engine_*.py`,
`tests/test_server_*.py`, `docs/dashboard.md`.

## Invariant

This half **reads files** produced by the agent half (`docs/contracts.md` C1–C3, C5–C7)
and never imports `pulse.agent`. WebSocket and HTTP shapes are owned here (C4).

## Day-by-day (one task per day, ~2.5 h)

| Day | Task | Deliverable |
|---|---|---|
| 1 | F1 folded parser | `pulse/engine/folded.py` + tests + fixture use |
| 2 | F2 tree builder | `pulse/engine/tree.py` + golden tree test |
| 3 | F3 static HTML flamegraph | `pulse/engine/report.py` (offline file) |
| 4 | F4 React scaffold on a fixture tree | `pulse/ui/` renders d3 flamegraph |
| 5 | F5 FastAPI session API | `pulse/server/app.py` |
| 6 | F6 WebSocket hub (tails `chunks/`) | live frames every 2 s |
| 7 | F7 blocker alert panel (tails `blockers.jsonl`) | alerts in UI |
| 8 | F8 snapshot store + diff (Python) | `pulse/engine/diff.py` |
| 9 | F9 diff UI | red/blue flamegraph + regression table |
| 10 | F10 hung viewer + search + HTML export | Week 4 features |

## Definition of done for every task

`python -m pytest` green, `python -m ruff check` clean, real output pasted in the
handoff message, commit pushed to `main`, no files outside the layer boundaries touched.

## What to be able to explain (viva)

folded stacks · self vs total time · tree aggregation · noise floor in a diff ·
why binary baselines are required · WebSocket backpressure · why we aggregate on the
server every 2 s instead of streaming raw samples.

## T2.5 verification (2026-12-28/29)

- Server tails `runs/<id>/blockers.jsonl` through `SessionManager.read_blockers` in
  binary mode from a byte offset, consuming complete newline-terminated lines only
  (`\n`, so Windows CRLF translation cannot shift offsets). Malformed or truncated
  lines are skipped and an invalid offset resets the tail.
- `StreamHub` polls blockers independently of the frame interval (default 0.25 s) and
  maps valid C6 events to C4 `alert` messages (unique `id`, subscribed `session`,
  severity, evidence including `co_qualname` and parallel await-chain arrays). Alerts
  use a dedicated queue and history, separate from the drop-oldest frame queue; the
  sender emits alerts first, late subscribers replay the latest 200 alerts per
  session, and shutdown clears all state.
- Dashboard (`pulse/ui`): `lib/alerts.js` validates/filters by session, dedupes by
  `id`, caps at 200, computes severity and matches frames by file + function/qualname
  (ignoring line). `AlertToast` + `AlertTimeline` surface live alerts and history;
  clicking a timeline entry highlights matching `g.frame` nodes. `StatsBar` shows
  "blocker detection on" when the manifest has `blocker: true`.
- Tests: Python suites cover separate alert queue under slow-client frame overflow,
  alert delivery with a 60 s frame interval, dedupe/replay/cap/session filter, partial
  and malformed file lines, CRLF-safe byte offsets, severity boundaries, and a real
  chaos `/block` -> `pulse stream --blocker` -> WebSocket alert under 1 s. UI tests
  cover helpers, hook alert state, badge, toast/timeline and frame highlighting;
  `npm run build` passes.
- Live check (2026-12-28): three `/block` alerts arrived 166/192/237 ms after the end
  of the blocking call with `app.py:18`, `co_qualname: block`, medium severity; a late
  subscriber replayed all three ids.

## T3.1 verification (2026-12-30)

- `pulse/engine/snapshot.py`: `save_snapshot` validates the producer `session.json`
  against C5, parses/merges every `chunks/*.folded` C2 line, rejects folded-total
  mismatch or missing `samples.bin`, writes `folded.txt` (sorted, LF-only),
  `samples.bin` and C5-compatible `manifest.json` atomically, records SHA-256 and byte
  sizes, and rejects path escape/size/checksum tampering on load. `load_snapshot`,
  `update_snapshot_label` and `validate_c5_manifest` are the shared engine API.
- `pulse/server/store.py`: `SnapshotStore` owns `runs/snapshots.sqlite3` with explicit
  columns and label/captured_at indexes; `save/list_snapshots/label/load/delete/forget/
  prune/rebuild_index` are synchronized and safe across restarts; saving an external
  session copies it into the store root; retention keeps the newest N (default 50).
  The index is derived: it syncs from manifests on list and rebuilds if deleted.
- Integration: `pulse attach`/`pulse stream` save a snapshot after every successful
  capture (`manifest.json`, `folded.txt`, existing `samples.bin`) without touching
  `session.json`/`chunks/`. FastAPI adds `GET /api/snapshots` (optional `label`),
  `GET /api/snapshots/{id}`, `POST /api/snapshots/{id}/label`,
  `GET /api/snapshots/{id}/tree` (normalized `[task N]` bands) and
  `POST /api/sessions/{id}/snapshot`.
- Tests (`tests/test_snapshot.py`, 22 tests): two labelled snapshots survive a new
  store/restart and reload with identical totals; duplicate-stack merge and standalone
  export; C5 validation matrix; mismatched total/missing binary/tampering/path escape;
  retention pruning and index rebuild; external copy/delete/forget; HTTP list/filter/
  label/get/tree/404 and snapshot creation; live chaos `pulse attach` saves verifiable
  snapshot artifacts.

## T3.2 verification (2026-12-31)

- `pulse/engine/diff.py`: `diff_snapshots` replays both `samples.bin` files through the
  stdlib `BinaryReader` (weighting batched timestamps), matches frames by full path +
  function only, and compares `self / total_self` shares. `calibrate_noise_floor`
  requires two distinct real captures with equal non-empty `git_sha` and comparable
  settings/load (and rejects copies with identical binary bytes); diffing one snapshot
  against itself only proves zero arithmetic deltas. Default floor is the real measured
  A/A value `0.03339601475923533` (see ADR-015), overridable with `--noise-floor` or
  `--aa-baseline`/`--aa-current`.
- Comparability rejects differing mode, rate, async/fallback setting, Python version,
  load label or blocker settings, and also checks the binary header against the
  manifest; async-aware captures are rejected (manifest flag plus `<task>`/awaited
  stacks in the binary). C3 diff trees add optional `baseline`/`current`/`delta`/
  `delta_share`/`line` per node; C5 adds optional `load`, propagated through
  `attach`/`stream --load`, session/snapshot manifests and server create-session.
- Live tests: two real normal chaos captures calibrate the A/A floor and yield zero
  regressions at that threshold; a real normal vs `--variant slow` pair ranks
  `targets/chaos_app/app.py:_slow_hotspot` first in both `functions` and `regressions`
  (delta share > 0.5, line reported); inserting a blank line into a live hot-loop target
  shifts its line number (6 -> 7) and produces zero regression/share delta. Other tests
  cover share arithmetic, test tree shape/fixture, CLI JSON/table output, bad
  calibration flags, invalid noise floors and missing snapshots.

## T3.3 verification (2027-01-01)

- Backend: `GET /api/diff?a=..&b=..` wraps `diff_snapshots`; C3 diff nodes add
  backend-computed `self_baseline`/`self_current`/`self_delta_share`/`kind` alongside
  inclusive `baseline`/`current`/`delta`/`delta_share`/`line`. `FunctionDelta` adds
  `presence` (`present`/`removed`/`added`) and the diff payload adds `unchanged`. Removed
  functions stay in the table (including when within the noise floor) and tree with
  width 0. Error mapping is consistent: missing/invalid snapshot **404**, non-comparable
  or async captures **422**, store failure 500, missing params 422.
- UI (`pulse/ui`): Live/Diff tabs with hash state `#diff?a=..&b=..&focus=<file:function>`
  (URL-encoded) that reproduces baseline, target and the highlighted function on paste;
  baseline/target selectors reload both flamegraph and table; copy-URL button writes the
  shareable link. Diff flamegraph colours only from backend `kind`/self-share delta with
  the backend noise floor (strictly outside floor red/blue, within floor neutral grey)
  and labels inclusive width separately from self-share delta in tooltips/legend/table.
  Table sections: regressions sorted by largest self-share increase, improvements by
  largest self-share decrease, unchanged/within-floor rows kept (removed rows badged and
  present). Clicking a row highlights every exact matching frame across all call paths
  (not a single path); a removed/no-current-node row shows a clear "Not present in
  current capture" state instead of highlighting a zero-width ghost. Switching snapshots
  clears stale focus and guards against stale request races with a request sequence and
  `AbortController`. Table click multi-path highlight intentionally supersedes the
  master-plan single-path zoom wording per the T3.3 requirement refinement.
- Tests: `tests/test_diff.py` covers endpoint success, self-diff zero deltas/neutral/no
  regressions, 404 missing id, 422 non-comparable/async, removed functions including
  within-floor unchanged; contract fixture `diff_tree.json` includes the additive node
  fields. UI `DiffApp.test.jsx` covers selectors/sorting/noise neutrality/removed rows,
  multi-path highlight, 404 state from a pasted URL, stale-request race, self-diff, URL
  restore and share copy; helper tests pin formatting/partitioning/URL encoding.
