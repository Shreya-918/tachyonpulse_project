"""Target-side monitoring agent installed with ``sys.remote_exec`` (T2.3).

The controller writes a tiny bootstrap script, injects it into a live target with
``sys.remote_exec``, and waits for the agent to connect back over a loopback TCP socket.
This module is loaded inside the target, so it uses only the standard library and never
imports ``pulse.engine`` or ``pulse.server`` (contract C0).

The injected payload must return immediately: it starts a daemon control thread that owns
the socket and a reserved ``sys.monitoring`` tool id. T2.3 only installs and tears down
the tool (callbacks registered, no events enabled); T2.4 fills the callbacks with the
blocker timer.

Cleanup is local to the target: on a ``detach`` command or when the controller socket
closes, the thread disables events, clears its callbacks, clears and frees the tool id,
then closes the socket.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import threading

AGENT_NAME = "tachyonpulse-monitor"
PROTOCOL_VERSION = 1
THREAD_NAME = "pulse-agent"
HOOK_EVENTS = ("PY_START", "PY_RESUME", "PY_YIELD", "PY_RETURN")
# Prefer ids not conventionally claimed by debuggers/coverage/profilers/optimizers.
_TOOL_ORDER = (4, 3, 5, 2, 1, 0)
_SOCKET_POLL_S = 0.2
_CONNECT_TIMEOUT_S = 5.0


def pick_tool_id() -> int | None:
    """Return a free ``sys.monitoring`` tool id, or ``None`` when none is free."""
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is None:
        return None
    for tool_id in _TOOL_ORDER:
        try:
            if monitoring.get_tool(tool_id) is None:
                return tool_id
        except ValueError:
            continue
    return None


class MonitorAgent:
    """Process-local agent that owns one monitoring tool id and one socket."""

    def __init__(
        self,
        port: int,
        token: str,
        *,
        host: str = "127.0.0.1",
        injected_thread: str | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.token = token
        self.injected_thread = injected_thread or threading.current_thread().name
        self.tool_id: int | None = None
        self._registered_events: list[int] = []
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()

    def start(self) -> None:
        """Start the daemon control thread and return immediately."""
        threading.Thread(target=self._run, name=THREAD_NAME, daemon=True).start()

    # ---- monitoring lifecycle ---------------------------------------------
    def _install_monitoring(self) -> int | None:
        monitoring = getattr(sys, "monitoring", None)
        if monitoring is None:
            return None
        for tool_id in _TOOL_ORDER:
            try:
                if monitoring.get_tool(tool_id) is not None:
                    continue
                monitoring.use_tool_id(tool_id, AGENT_NAME)
            except ValueError:
                continue
            self.tool_id = tool_id
            registered: list[int] = []
            for name in HOOK_EVENTS:
                event = getattr(monitoring.events, name, None)
                if event is None:
                    continue
                try:
                    monitoring.register_callback(tool_id, event, self._on_monitoring_event)
                except ValueError:
                    continue
                registered.append(event)
            self._registered_events = registered
            # T2.4 enables the events and replaces the callback with the blocker timer.
            # Keeping events at zero proves install/cleanup with no runtime overhead.
            monitoring.set_events(tool_id, 0)
            return tool_id
        return None

    @staticmethod
    def _on_monitoring_event(*_args: object) -> None:
        """Placeholder callback registered for T2.4; events are disabled in T2.3."""
        return

    def _remove_monitoring(self) -> str | None:
        """Disable, clear and free the monitoring tool; return an error string if any."""
        tool_id = self.tool_id
        if tool_id is None:
            return None
        events = self._registered_events
        self.tool_id = None
        self._registered_events = []
        monitoring = getattr(sys, "monitoring", None)
        if monitoring is None:
            return None
        errors: list[str] = []
        try:
            monitoring.set_events(tool_id, 0)
        except Exception as exc:  # noqa: BLE001 - cleanup must never raise in the target
            errors.append(f"set_events: {exc}")
        for event in events:
            try:
                monitoring.register_callback(tool_id, event, None)
            except Exception as exc:  # noqa: BLE001 - cleanup must never raise in the target
                errors.append(f"register_callback: {exc}")
        clear = getattr(monitoring, "clear_tool_id", None)
        if clear is not None:
            try:
                clear(tool_id)
            except Exception as exc:  # noqa: BLE001 - cleanup must never raise in the target
                errors.append(f"clear_tool_id: {exc}")
        try:
            monitoring.free_tool_id(tool_id)
        except Exception as exc:  # noqa: BLE001 - cleanup must never raise in the target
            errors.append(f"free_tool_id: {exc}")
        return "; ".join(errors) if errors else None

    # ---- transport ---------------------------------------------------------
    def _send(self, payload: dict) -> None:
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._send_lock:
            sock = self._sock
            if sock is None:
                raise OSError("agent socket is closed")
            sock.sendall(data)

    def send_event(self, payload: dict) -> bool:
        """Send one JSON object to the controller; used by the T2.4 blocker detector."""
        try:
            self._send(payload)
        except OSError:
            return False
        return True

    def _hello_message(self, tool_id: int) -> dict:
        return {
            "type": "hello",
            "agent": AGENT_NAME,
            "version": PROTOCOL_VERSION,
            "pid": os.getpid(),
            "thread": self.injected_thread,
            "python": (
                f"{sys.version_info.major}.{sys.version_info.minor}."
                f"{sys.version_info.micro}"
            ),
            "tool_id": tool_id,
            "token": self.token,
        }

    def _handle_command(self, message: dict) -> bool:
        """Handle one command; return True when the control loop should stop."""
        kind = message.get("type")
        if kind == "detach":
            tool_id = self.tool_id
            cleanup_error = self._remove_monitoring()
            try:
                self._send(
                    {
                        "type": "bye",
                        "ok": cleanup_error is None,
                        "pid": os.getpid(),
                        "thread": self.injected_thread,
                        "tool_id": tool_id,
                        "error": cleanup_error,
                    }
                )
            except OSError:
                pass
            return True
        try:
            self._send({"type": "error", "error": f"unknown command: {kind!r}"})
        except OSError:
            return True
        return False

    def _run(self) -> None:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=_CONNECT_TIMEOUT_S)
            sock.settimeout(_SOCKET_POLL_S)
            self._sock = sock
            tool_id = self._install_monitoring()
            if tool_id is None:
                self._send(
                    {
                        "type": "error",
                        "pid": os.getpid(),
                        "error": "sys.monitoring is unavailable or has no free tool id",
                    }
                )
                return
            self._send(self._hello_message(tool_id))
            buffer = b""
            while True:
                try:
                    chunk = sock.recv(4096)
                except TimeoutError:
                    continue
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    raw, buffer = buffer.split(b"\n", 1)
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        message = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send({"type": "error", "error": "invalid JSON command"})
                        continue
                    if not isinstance(message, dict):
                        self._send({"type": "error", "error": "command must be a JSON object"})
                        continue
                    if self._handle_command(message):
                        return
        except BaseException as exc:  # noqa: BLE001 - report any failure before closing
            error = f"{type(exc).__name__}: {exc}"
            if self._sock is not None:
                with contextlib.suppress(OSError):
                    self._send(
                        {
                            "type": "error",
                            "pid": os.getpid(),
                            "error": error,
                        }
                    )
        finally:
            self._remove_monitoring()
            sock = self._sock
            self._sock = None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def start_agent(port: int, token: str, *, host: str = "127.0.0.1") -> MonitorAgent:
    """Entry point called by the injected bootstrap script on the target main thread."""
    agent = MonitorAgent(port, token, host=host, injected_thread=threading.current_thread().name)
    agent.start()
    return agent
