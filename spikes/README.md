# API verification spikes

Owner: Shreya. Each file is a **small experiment** that proves a Python 3.15 API works on
this machine before any product code depends on it.

| File | Proves |
|---|---|
| `spike_attach.py` | attach to a live PID and capture folded stacks |
| `spike_async.py` | async-aware attach to a FastAPI/uvicorn target |
| `spike_monitoring.py` | `sys.monitoring` measures coroutine blocking duration |
| `spike_remote_exec.py` | `sys.remote_exec` injects code into a running process |
| `spike_diff.py` | `--diff-flamegraph` works with a **binary** baseline |

Results go into `docs/spike-report.md` with numbers and the date. Never delete a spike;
they are evidence for the viva.

Note: the spikes are standalone scripts, not part of the product. `pytest` does not
collect them (`pyproject.toml` only collects `tests/`).
