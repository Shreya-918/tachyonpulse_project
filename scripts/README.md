# Scripts

| Script | Owner | Purpose |
|---|---|---|
| `smoke_core.py` | Shreya | start chaos app -> attach -> chunks exist -> tree builds |
| `smoke_ui.py` | Friend | start server -> open WS -> receive 2 frames -> close cleanly |

Both are run by CI and before every Friday merge. "Done" means the script passes from a
fresh clone, not that it passed once on someone's machine.
