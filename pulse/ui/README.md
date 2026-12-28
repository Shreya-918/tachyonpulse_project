# TachyonPulse Dashboard (React + d3-flame-graph)

Vite + React 19 dashboard for live captures served by `pulse serve`.

## Run locally

```powershell
# terminal 1: backend on http://127.0.0.1:8050
python -m pulse serve --port 8050

# terminal 2: Vite dev server on http://127.0.0.1:5173
cd pulse/ui
npm install
npm run dev
```

The dev server proxies `/api`, `/health`, and `/ws` to `http://127.0.0.1:8050`
(override with `PULSE_BACKEND_URL`). Point the built bundle at another backend with
`VITE_API_BASE` and `VITE_WS_BASE`.

```powershell
npm test         # vitest + testing-library (23 tests)
npm run build    # production bundle in pulse/ui/dist/
```

## Structure

```
src/
  main.jsx
  App.jsx
  styles.css
  api/client.js                     # REST + WS URL helpers
  hooks/useFlamegraphSocket.js      # C4 subscribe/reconnect/heartbeat hook
  components/SessionPicker.jsx      # session dropdown + manifest facts
  components/StatsBar.jsx           # seq, samples, rate, errors, badges
  components/FlameGraph.jsx         # d3-flame-graph wrapper
  lib/taskTree.js                   # task-band helpers + async-only pruning
```

## Behaviour

- Talks only to the FastAPI backend over HTTP and `WS /ws/stream`; it never reads run
  files directly.
- Renders only C3 trees and C4 messages from the backend. Tests use a fake socket and
  `fetch`, never mock data in the running app.
- The WebSocket hook subscribes to the selected session, reconnects with capped
  exponential backoff, and re-subscribes when the session changes.
- The stats bar shows stream state, sequence, samples, rate, errors, capture time,
  heartbeat, the async-aware badge, and the C7 fallback badge when present.
- Loading, empty (no sessions / no samples yet), and stream-error states are explicit;
  a later stream error keeps the last flamegraph visible.
- Clicking a frame shows its name, sample count, the nearest task band id, and the full
  stack / await chain from the thread root down to the clicked frame.
- T2.2 task tree rendering: synthetic `<task>:Task-N:0` frames arrive from the backend
  as `[task N]` bands under their OS thread. The "Async only" toggle keeps only task
  branches (and is disabled when the capture has no task bands); root and thread totals
  are recomputed from the kept children.

Future tasks add diff view, alerts, search/filter UI, hung-process viewer, and export.
