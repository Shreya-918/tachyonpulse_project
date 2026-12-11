# Chaos target app

Owner: Shreya. A FastAPI service that is **deliberately unhealthy**, used to prove the
profiler finds real problems. It must run on Python 3.15.2 like the profiler.

Planned endpoints:

| Route | Behaviour | What it demonstrates |
|---|---|---|
| `GET /health` | fast JSON | liveness for the hung-process watcher |
| `GET /fast` | tiny CPU work | baseline throughput |
| `GET /block` | `time.sleep(0.05)` inside `async def` | event-loop blocker (50 ms) |
| `GET /cpu` | nested pure-Python burn | deep flamegraph |
| `GET /leak` | grows a list forever | memory growth |

`--variant slow` adds an artificial regression so the differential view has something
real to find. Never make the fault configurable at runtime in a way that requires editing
the target — the point is "no code changes to the target".

Reference source line for the blocker demo: `app.py:block:18`.
