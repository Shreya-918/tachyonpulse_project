# Chaos target app

A FastAPI service that is **deliberately unhealthy**, used to prove the
profiler finds real problems. It must run on Python 3.15.2 like the profiler.

## Routes (all verified by `tests/test_chaos_app.py`)

| Route | Behaviour | What it demonstrates |
|---|---|---|
| `GET /health` | `{"ok": true, "status": "ok"}` | liveness for the hung-process watcher |
| `GET /fast` | tiny CPU work | baseline throughput; **regresses** with `--variant slow` |
| `GET /block` | `time.sleep(0.05)` inside `async def` | event-loop blocker (50 ms) |
| `GET /wait` | `await asyncio.sleep(0.05)` | the non-blocking contrast |
| `GET /cpu` | nested pure-Python burn (sync `def` → threadpool) | deep flamegraph |
| `GET /leak` | grows a list forever | memory growth |

## Run

```powershell
.\targets\chaos_app\run.ps1                    # port 8011, normal, 2 workers
.\targets\chaos_app\run.ps1 -Variant slow      # /fast calls _slow_hotspot
.\targets\chaos_app\run.ps1 -Port 8011 -NoWorkers
```

Or without PowerShell:

```powershell
.\.venv\Scripts\python.exe targets\chaos_app\run.py --port 8011 --variant slow
```

## Load

```powershell
.\.venv\Scripts\python.exe targets\chaos_app\load.py --paths /fast,/block --clients 2 --duration 5
```

`load.py --duration 0` sends one pass (smoke check). The client is `httpx`-based and
runs `--clients` concurrent loops.

## Faults and knobs

| Knob | Effect |
|---|---|
| `--variant slow` / `CHAOS_VARIANT=slow` | `/fast` also calls `_slow_hotspot()` — the deliberate regression for the A/B diff (T3.3) |
| 2 background threads | daemon threads `chaos-worker-0` / `chaos-worker-1` started by the FastAPI lifespan; they burn CPU for ~1 ms then sleep 20 ms, so they appear in all-thread profiles |
| `--no-workers` / `CHAOS_WORKERS=0` | disables the worker threads (use for overhead benchmarks, T2.6) |

The faults are never edited at runtime and the target never imports profiler code.
`tests/test_chaos_app_latency.py` proves the blocker over real HTTP: with two concurrent
`/block` clients, `/fast` latency rises from a few milliseconds to ~90 ms.

Reference source line for the blocker demo: `app.py:block:18`. `tests/test_chaos_app.py`
fails if that line moves, because `docs/contracts.md` quotes it — so all new code in
`app.py` lives **below** `/block`.
