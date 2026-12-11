"""Backend package (FastAPI REST + WebSocket).

Owner: Friend. Contains the HTTP API, the streaming hub, the health-check watcher,
the snapshot store and the static report endpoints.

This package must not import ``pulse.agent`` (see docs/contracts.md C0).
"""
