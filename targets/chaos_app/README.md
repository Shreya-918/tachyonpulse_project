# Chaos target app

A FastAPI service that is **deliberately unhealthy**, used to prove the
profiler finds real problems. It must run on Python 3.15.2 like the profiler.

Endpoints (all live, verified by `tests/test_chaos_app.py`):

| Route | Behaviour | What it demonstrates |
|---|---|---|
| `GET /health` | fast JSON | liveness for the hung-process watcher |
| `GET /fast` | tiny CPU work | baseline throughput |
| `GET /block` | `time.sleep(0.05)` inside `async def` | event-loop blocker (50 ms) |
| `GET /wait` | `await asyncio.sleep(0.05)` | the non-blocking contrast |
| `GET /cpu` | nested pure-Python burn (sync `def` → threadpool) | deep flamegraph |
| `GET /leak` | grows a list forever | memory growth |

`--variant slow` (a deliberate regression for the differential view) is still planned for
T3.x. Never make the fault configurable at runtime in a way that requires editing the
target — the point is "no code changes to the target".

Reference source line for the blocker demo: `app.py:block:18`. `tests/test_chaos_app.py`
fails if that line moves, because `docs/contracts.md` quotes it.
