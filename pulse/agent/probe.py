"""Pre-flight event-loop probe for async-aware sampling (T2.1).

``profiling.sampling`` async-aware mode returns a 100% sample error rate and an
empty profile on a target with no running asyncio loop. The sampler therefore
must probe the target before choosing async-aware mode.

The probe uses ``sys.remote_exec`` to run a tiny self-contained script on the
target's main thread. It writes a JSON marker to a private temporary directory;
there is no completion callback, so this module waits for the marker with a
bounded timeout. The script only consults ``sys.modules["asyncio"]`` if the
target has already imported it, so a busy non-async target never stalls while
trying to import asyncio inside injected code.

Layer: ``pulse.agent`` (C0). Writes only inside its private temporary directory.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

PROBE_TIMEOUT_S = 8.0
_POLL_S = 0.02

# Remote-exec scripts have no __file__, argv or __name__. The marker path is baked
# in as a repr literal before injection. Keep this template self-contained.
PROBE_SOURCE_TEMPLATE = """\
import json, os, sys, threading

MARKER = __MARKER__

payload = {
    "pid": os.getpid(),
    "thread": None,
    "python": None,
    "running_loop": False,
    "tasks": 0,
    "loop_type": None,
    "error": None,
}
try:
    payload["thread"] = threading.current_thread().name
    payload["python"] = "%d.%d.%d" % sys.version_info[:3]
    asyncio = sys.modules.get("asyncio")
    loop = None
    if asyncio is not None:
        try:
            getter = getattr(asyncio, "get_running_loop", None)
            if getter is not None:
                loop = getter()
        except Exception:
            loop = None
    payload["running_loop"] = loop is not None
    if loop is not None:
        payload["loop_type"] = type(loop).__name__
        try:
            all_tasks = getattr(asyncio, "all_tasks", None)
            if all_tasks is not None:
                payload["tasks"] = len(all_tasks(loop))
        except Exception:
            payload["tasks"] = 0
except BaseException as exc:
    payload["error"] = "%s: %s" % (type(exc).__name__, exc)

try:
    with open(MARKER, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
except BaseException:
    # The requester may already have timed out and removed its temp dir; never
    # let a late probe reply raise inside the target process.
    pass
"""


@dataclass(frozen=True)
class EventLoopProbeResult:
    """What the injected probe reported about one target process."""

    pid: int
    running_loop: bool = False
    tasks: int = 0
    loop_type: str | None = None
    thread: str | None = None
    python_version: str | None = None
    latency_ms: float = 0.0
    error: str | None = None

    @property
    def usable(self) -> bool:
        """True only when async-aware sampling is safe to attempt."""
        return self.error is None and self.running_loop and self.tasks > 0

    def summary(self) -> str:
        if self.error is not None:
            return f"probe error: {self.error}"
        if self.running_loop:
            return (
                f"running {self.loop_type or 'event loop'} with {self.tasks} task(s) "
                f"on {self.thread or 'main thread'} ({self.latency_ms:.1f} ms)"
            )
        return f"no running asyncio loop on {self.thread or 'main thread'}"


def _read_marker(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _parse_payload(pid: int, payload: dict, latency_ms: float) -> EventLoopProbeResult:
    reported_pid = payload.get("pid")
    if reported_pid != pid:
        return EventLoopProbeResult(
            pid=pid,
            latency_ms=latency_ms,
            error=f"probe PID mismatch: expected {pid}, got {reported_pid!r}",
        )

    error = payload.get("error")
    if error:
        return EventLoopProbeResult(
            pid=pid,
            latency_ms=latency_ms,
            error=f"probe failed inside target: {error}",
        )

    tasks = payload.get("tasks")
    if isinstance(tasks, bool) or not isinstance(tasks, int) or tasks < 0:
        tasks = 0
    loop_type = payload.get("loop_type")
    thread = payload.get("thread")
    python_version = payload.get("python")
    return EventLoopProbeResult(
        pid=pid,
        running_loop=payload.get("running_loop") is True,
        tasks=tasks,
        loop_type=loop_type if isinstance(loop_type, str) else None,
        thread=thread if isinstance(thread, str) else None,
        python_version=python_version if isinstance(python_version, str) else None,
        latency_ms=latency_ms,
    )


def probe_event_loop(pid: int, *, timeout_s: float = PROBE_TIMEOUT_S) -> EventLoopProbeResult:
    """Ask ``pid`` whether its main thread has a running asyncio loop with tasks."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError(f"pid must be a positive integer, got {pid!r}")
    if timeout_s <= 0:
        raise ValueError(f"timeout_s must be > 0, got {timeout_s!r}")

    remote_exec = getattr(sys, "remote_exec", None)
    if remote_exec is None:
        return EventLoopProbeResult(
            pid=pid,
            error="sys.remote_exec is unavailable in this Python interpreter",
        )

    with tempfile.TemporaryDirectory(
        prefix="pulse-probe-", ignore_cleanup_errors=True
    ) as temp_dir:
        script_path = Path(temp_dir) / "probe.py"
        marker_path = Path(temp_dir) / "marker.json"
        source = PROBE_SOURCE_TEMPLATE.replace("__MARKER__", repr(str(marker_path)))
        script_path.write_text(source, encoding="utf-8", newline="\n")

        started = time.perf_counter()
        try:
            remote_exec(pid, str(script_path))
        except Exception as exc:  # noqa: BLE001 - probe failures fall back safely
            return EventLoopProbeResult(
                pid=pid,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                error=f"sys.remote_exec failed: {exc}",
            )

        deadline = started + float(timeout_s)
        while time.perf_counter() < deadline:
            if marker_path.exists():
                payload = _read_marker(marker_path)
                if payload is not None:
                    latency_ms = (time.perf_counter() - started) * 1000.0
                    return _parse_payload(pid, payload, latency_ms)
            time.sleep(_POLL_S)

        return EventLoopProbeResult(
            pid=pid,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            error=f"no probe reply within {timeout_s:g}s",
        )
