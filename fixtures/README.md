# Test fixtures

## `folded/tiny_uvicorn.folded`

Three folded stacks captured from a **real** FastAPI/uvicorn process on **Python 3.15.2**
on 2026-12-10, using the interpreter's built-in sampler
(`python -m profiling.sampling attach <pid> -d 5 --collapsed --async-aware`).

- Line 1: a thread executing module-level code.
- Line 2: a background thread burning CPU through `threading.Thread.run`.
- Line 3: an asyncio task inside uvicorn handling a request whose route calls
  `time.sleep(0.05)`; the sample lands on `app.py:block:18`, which is the blocking line.

**Do not edit these files.** They are golden data used by contract tests and by the
folded parser tests. If new fixtures are needed, add a new file and describe it here.

Total samples in this fixture: **4063** (2000 + 2000 + 63).

## `contracts/`

Executable examples of the frozen formats in `docs/contracts.md`. These are **shapes**,
not profiler output — every layer must accept them. Guarded by
`tests/test_contract_fixtures.py`.

| File | Contract | Notes |
|---|---|---|
| `session.json` | C5 manifest | valid run id, `async_aware` is a bool, `async_mode` is a string, optional `load` label |
| `chunk.json` | C7 chunk metadata | `seq` matches a `000001.folded` chunk, `fallback` is a bool |
| `blockers.jsonl` | C6 events | two events; the last `await_chain` entry equals `coro` |
| `tree.json` | C3 tree | **generated** from `folded/tiny_uvicorn.folded`, root = 4063 |
| `diff_tree.json` | C3 diff tree | shape example with the additive T3.2 `baseline`/`current`/`delta_share`/`line` fields and T3.3 backend `self_baseline`/`self_current`/`self_delta_share`/`kind` fields |

Do not hand-edit `tree.json`: the contract test re-derives it from the folded fixture
with `spikes/_fold_reference.py` and compares bytes.
