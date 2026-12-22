# Scripts

| Script | Purpose |
|---|---|
| `smoke.py` | start chaos app -> `pulse attach --port` -> folded chunks -> C3 tree -> static HTML report |

## Smoke test

```powershell
.\.venv\Scripts\python.exe scripts\smoke.py            # run and open report.html
.\.venv\Scripts\python.exe scripts\smoke.py --no-open  # headless / CI
```

Or through `make`:

```sh
make demo    # run smoke and open the report
make smoke   # run smoke without opening a browser
```

The script starts `targets/chaos_app/run.py` on a free port, resolves the listener PID
through the real `pulse attach --port` CLI, drives `/block`, `/cpu` and `/fast` traffic,
and asserts:

- one new session exists and its manifest status is `complete`;
- at least one `chunks/*.folded` file exists and contains samples;
- the C3 tree root value equals the folded total and is positive;
- the tree contains the deliberate `app.py:block:18` blocker frame;
- `runs/<session>/report.html` exists and embeds `FLAMEGRAPH_DATA`.

Run it from a fresh clone before every milestone. "Done" means the script passes from a
fresh clone, not that it passed once on this machine. To prove the smoke test really
tests, break the chaos app's `/block` sleep and confirm the script fails.
