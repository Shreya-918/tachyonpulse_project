# Scripts

| Script | Purpose |
|---|---|
| `smoke_core.py` | start chaos app -> attach -> chunks exist -> tree builds |
| `smoke_ui.py` | start server -> open WS -> receive 2 frames -> close cleanly |

Both are run from a fresh clone before every milestone. "Done" means the script passes
from a fresh clone, not that it passed once on this machine.
