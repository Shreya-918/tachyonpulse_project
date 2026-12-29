"""C6 blocker event -> C4 alert builder (T2.5).

Severity boundaries (pinned by tests): ``blocked_ms < 50`` is ``low``,
``50 <= blocked_ms < 200`` is ``medium`` and ``blocked_ms >= 200`` is ``high``.
Malformed events are ignored rather than inventing an alert.

Layer: ``pulse.server`` (C0). Pure functions; no ``pulse.agent`` imports.
"""
from __future__ import annotations

import math
from typing import Any

ALERT_HISTORY_LIMIT = 200
ALERT_KIND = "event_loop_block"
SEVERITIES = ("low", "medium", "high")


def _is_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def severity_for_ms(blocked_ms: float) -> str:
    """Map a blocked duration in milliseconds to the C4 severity label."""
    if not _is_number(blocked_ms) or blocked_ms < 0:
        raise ValueError(f"blocked_ms must be a non-negative finite number, got {blocked_ms!r}")
    if blocked_ms < 50:
        return "low"
    if blocked_ms < 200:
        return "medium"
    return "high"


def _string_list(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    if not all(isinstance(item, str) for item in value):
        return None
    return list(value)


def alert_from_event(event: object, session_id: str) -> dict[str, Any] | None:
    """Build the C4 ``alert`` message for one C6 event, or ``None`` if invalid."""
    if not isinstance(event, dict) or not isinstance(session_id, str) or not session_id:
        return None
    event_id = event.get("id")
    coro = event.get("coro")
    qualname = event.get("co_qualname")
    file = event.get("file")
    line = event.get("line")
    thread_id = event.get("thread_id")
    ts = event.get("ts")
    task = event.get("task")
    blocked_ms = event.get("blocked_ms")
    threshold_ms = event.get("threshold_ms")
    await_chain = _string_list(event.get("await_chain"))
    await_chain_qualnames = _string_list(event.get("await_chain_qualnames"))
    await_chain_files = _string_list(event.get("await_chain_files"))

    if not isinstance(event_id, str) or not event_id:
        return None
    for text in (coro, qualname, file, ts):
        if not isinstance(text, str) or not text:
            return None
    if isinstance(line, bool) or not isinstance(line, int) or line <= 0:
        return None
    if isinstance(thread_id, bool) or not isinstance(thread_id, int) or thread_id <= 0:
        return None
    if task is not None and not isinstance(task, str):
        return None
    if not _is_number(blocked_ms) or blocked_ms < 0:
        return None
    if not _is_number(threshold_ms) or threshold_ms <= 0:
        return None
    if not await_chain or await_chain_qualnames is None or await_chain_files is None:
        return None
    if not (
        len(await_chain) == len(await_chain_qualnames) == len(await_chain_files)
    ):
        return None

    return {
        "type": "alert",
        "id": event_id,
        "session": session_id,
        "kind": ALERT_KIND,
        "severity": severity_for_ms(float(blocked_ms)),
        "evidence": {
            "file": file,
            "line": line,
            "blocked_ms": blocked_ms,
            "coro": coro,
            "co_qualname": qualname,
            "threshold_ms": threshold_ms,
            "thread_id": thread_id,
            "task": task,
            "await_chain": await_chain,
            "await_chain_qualnames": await_chain_qualnames,
            "await_chain_files": await_chain_files,
            "ts": ts,
        },
    }
