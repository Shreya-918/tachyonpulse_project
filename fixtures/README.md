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
