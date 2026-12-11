# Dashboard / Engine — task list

Owner: **Friend**. Branch: `<friend-branch>`.
Paths: `pulse/engine/**`, `pulse/server/**`, `pulse/ui/**`, `tests/test_engine_*.py`,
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
handoff message, commit pushed to the friend branch, no files outside ownership touched.

## What to be able to explain (viva)

folded stacks · self vs total time · tree aggregation · noise floor in a diff ·
why binary baselines are required · WebSocket backpressure · why we aggregate on the
server every 2 s instead of streaming raw samples.
