# Dashboard (React + d3-flame-graph)

Owner: Friend. Scaffolded in task F4, once the static flamegraph (F3) works.

Planned structure:

```
src/
  main.jsx
  App.jsx
  api/client.js          # REST + WS client
  hooks/useStream.js     # subscribe/reconnect logic
  components/FlameGraph.jsx
  components/DiffView.jsx
  components/Alerts.jsx
  components/SessionPicker.jsx
  components/SearchBar.jsx
```

Rules:

- The UI never reads files directly; it talks to the FastAPI backend over HTTP/WS.
- Render only what the backend sends (C3 tree, C4 messages). No mock data in `main`.
- Fixture data is allowed during development, but it must be served by the backend and
  clearly labelled — never hard-coded into components that also run in the demo.
