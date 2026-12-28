"""Controller side of the in-target monitoring agent (T2.3).

``inject_agent`` writes a self-contained bootstrap script, starts a loopback TCP server,
injects the script with ``sys.remote_exec`` and waits for the target's ``hello`` line.
Remote-exec scripts have no ``__file__``, argv or completion callback, so every path,
port and token is baked into the generated script and the handshake is a JSONL message
over the accepted socket.

Protocol (newline-delimited JSON, UTF-8, token checked in ``hello``):

* target -> controller: ``hello`` with pid, thread, python, tool_id and token; later
  events (T2.4 blocker events) and ``bye`` after detach cleanup.
* controller -> target: ``{"type": "detach"}``.

Layer: ``pulse.agent`` (C0). Imports only the standard library and ``psutil``.
"""
from __future__ import annotations

import json
import math
import secrets
import shutil
import socket
import sys
import tempfile
import time
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Self

import psutil

MONITOR_PATH = Path(__file__).resolve().with_name("monitor.py")
INJECT_TIMEOUT_S = 8.0
DETACH_TIMEOUT_S = 3.0
DEFAULT_BLOCK_THRESHOLD_MS = 20.0
_ACCEPT_POLL_S = 0.05
_SOCKET_POLL_S = 0.05

# Remote-exec scripts have no __file__, argv or __name__. Keep every absolute path
# baked in as a repr literal; tests assert this template never mentions __file__.
BOOTSTRAP_TEMPLATE = """\
import importlib.util

MONITOR_PATH = __MONITOR_PATH__
PORT = __PORT__
TOKEN = __TOKEN__
HOST = __HOST__
THRESHOLD_MS = __THRESHOLD_MS__

spec = importlib.util.spec_from_file_location("_tachyonpulse_monitor", MONITOR_PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.start_agent(PORT, TOKEN, host=HOST, block_threshold_ms=THRESHOLD_MS)
"""


class InjectionError(RuntimeError):
    """The agent could not be injected, handshaken, or cleanly detached."""


@dataclass(frozen=True)
class AgentHello:
    """What the injected agent reported when it connected back."""

    pid: int
    thread: str | None
    python: str | None
    tool_id: int
    agent: str | None
    version: int | None
    latency_ms: float


def _validate_threshold(block_threshold_ms: float) -> float:
    if isinstance(block_threshold_ms, bool) or not isinstance(
        block_threshold_ms, (int, float)
    ):
        raise TypeError(
            f"block_threshold_ms must be a positive number, got {block_threshold_ms!r}"
        )
    value = float(block_threshold_ms)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"block_threshold_ms must be > 0, got {block_threshold_ms!r}")
    return value


def build_bootstrap_source(
    port: int,
    token: str,
    *,
    host: str = "127.0.0.1",
    monitor_path: str | Path = MONITOR_PATH,
    block_threshold_ms: float = DEFAULT_BLOCK_THRESHOLD_MS,
) -> str:
    """Return the self-contained script handed to ``sys.remote_exec``."""
    threshold = _validate_threshold(block_threshold_ms)
    return (
        BOOTSTRAP_TEMPLATE.replace("__MONITOR_PATH__", repr(str(monitor_path)))
        .replace("__PORT__", repr(int(port)))
        .replace("__TOKEN__", repr(token))
        .replace("__HOST__", repr(host))
        .replace("__THRESHOLD_MS__", repr(threshold))
    )


def _parse_hello(
    payload: dict,
    *,
    expected_pid: int,
    token: str,
    latency_ms: float,
) -> AgentHello:
    kind = payload.get("type")
    if kind == "error":
        detail = payload.get("error") or "unknown error"
        raise InjectionError(f"agent failed inside target: {detail}")
    if kind != "hello":
        raise InjectionError(f"unexpected agent message before hello: {kind!r}")

    reported_pid = payload.get("pid")
    if reported_pid != expected_pid or isinstance(reported_pid, bool):
        raise InjectionError(
            f"agent PID mismatch: expected {expected_pid}, got {reported_pid!r}"
        )

    sent_token = payload.get("token")
    if not isinstance(sent_token, str) or not secrets.compare_digest(
        sent_token.encode("utf-8", "replace"), token.encode("utf-8")
    ):
        raise InjectionError("agent token mismatch")

    tool_id = payload.get("tool_id")
    if isinstance(tool_id, bool) or not isinstance(tool_id, int) or not 0 <= tool_id < 6:
        raise InjectionError(f"agent reported an invalid tool_id: {tool_id!r}")

    thread = payload.get("thread")
    python = payload.get("python")
    agent = payload.get("agent")
    version = payload.get("version")
    return AgentHello(
        pid=reported_pid,
        thread=thread if isinstance(thread, str) else None,
        python=python if isinstance(python, str) else None,
        tool_id=tool_id,
        agent=agent if isinstance(agent, str) else None,
        version=version if isinstance(version, int) and not isinstance(version, bool) else None,
        latency_ms=latency_ms,
    )


def _read_hello(
    conn: socket.socket,
    *,
    started: float,
    timeout_s: float,
    expected_pid: int,
    token: str,
) -> tuple[AgentHello, bytes]:
    deadline = started + float(timeout_s)
    buffer = bytearray()
    while True:
        newline = buffer.find(b"\n")
        if newline >= 0:
            line = bytes(buffer[:newline])
            leftover = bytes(buffer[newline + 1 :])
            try:
                payload = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise InjectionError(f"invalid agent hello JSON: {exc}") from exc
            if not isinstance(payload, dict):
                raise InjectionError("agent hello must be a JSON object")
            latency_ms = (time.perf_counter() - started) * 1000.0
            hello = _parse_hello(
                payload,
                expected_pid=expected_pid,
                token=token,
                latency_ms=latency_ms,
            )
            return hello, leftover

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise InjectionError(f"agent sent no hello within {timeout_s:g}s")
        conn.settimeout(min(_SOCKET_POLL_S, remaining))
        try:
            chunk = conn.recv(65536)
        except TimeoutError:
            continue
        except OSError as exc:
            raise InjectionError(f"agent connection failed before hello: {exc}") from exc
        if not chunk:
            raise InjectionError("agent disconnected before sending hello")
        buffer.extend(chunk)


class InjectedAgent:
    """A live connection to the monitoring agent running inside one target process."""

    def __init__(
        self,
        *,
        pid: int,
        hello: AgentHello,
        sock: socket.socket,
        temp_dir: Path,
        leftover: bytes = b"",
    ) -> None:
        self.pid = pid
        self.hello = hello
        self.temp_dir = temp_dir
        self.last_bye: dict | None = None
        self._sock: socket.socket | None = sock
        self._buffer = bytearray(leftover)
        self._pending: deque[dict] = deque()
        self._eof = False
        self._detached = False

    # ---- state -------------------------------------------------------------
    @property
    def latency_ms(self) -> float:
        return self.hello.latency_ms

    @property
    def closed(self) -> bool:
        return self._detached or self._eof or self._sock is None

    def _mark_eof(self) -> None:
        self._eof = True
        self._close_socket()

    def _close_socket(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _cleanup_temp(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    # ---- transport ---------------------------------------------------------
    def _send(self, payload: dict) -> None:
        sock = self._sock
        if sock is None:
            raise OSError("agent socket is closed")
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        sock.sendall(data)

    def _extract_line(self) -> bytes | None:
        newline = self._buffer.find(b"\n")
        if newline < 0:
            return None
        line = bytes(self._buffer[:newline])
        del self._buffer[: newline + 1]
        return line

    def _next_message(self, deadline: float | None) -> tuple[str, dict | None]:
        if self._pending:
            return "message", self._pending.popleft()
        return self._next_wire_message(deadline)

    def _next_wire_message(self, deadline: float | None) -> tuple[str, dict | None]:
        while True:
            line = self._extract_line()
            if line is not None:
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise InjectionError(f"invalid JSON from agent: {exc}") from exc
                if not isinstance(payload, dict):
                    raise InjectionError("agent message must be a JSON object")
                return "message", payload
            sock = self._sock
            if self._eof or sock is None:
                return "eof", None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "timeout", None
                wait = min(_SOCKET_POLL_S, remaining)
            else:
                wait = _SOCKET_POLL_S
            try:
                sock.settimeout(wait)
                chunk = sock.recv(65536)
            except TimeoutError:
                continue
            except OSError:
                self._mark_eof()
                return "eof", None
            if not chunk:
                self._mark_eof()
                return "eof", None
            self._buffer.extend(chunk)

    # ---- public API --------------------------------------------------------
    def next_event(self, timeout_s: float | None = 1.0) -> dict | None:
        """Return the next agent message, or ``None`` on timeout / closed socket."""
        if timeout_s is not None:
            if isinstance(timeout_s, bool) or timeout_s < 0:
                raise ValueError(f"timeout_s must be >= 0, got {timeout_s!r}")
            deadline: float | None = time.monotonic() + float(timeout_s)
        else:
            deadline = None
        status, payload = self._next_message(deadline)
        if status == "message":
            return payload
        return None

    def iter_events(self, idle_timeout_s: float = 0.5) -> Iterator[dict]:
        """Yield messages until the socket closes or is detached."""
        while not self.closed:
            event = self.next_event(timeout_s=idle_timeout_s)
            if event is not None:
                yield event

    def wait_closed(self, timeout_s: float = 2.0) -> bool:
        """Block until the target socket reaches EOF; return True when it closed."""
        if timeout_s < 0:
            raise ValueError(f"timeout_s must be >= 0, got {timeout_s!r}")
        deadline = time.monotonic() + float(timeout_s)
        while not self.closed:
            status, payload = self._next_wire_message(deadline)
            if status == "eof":
                return True
            if status == "timeout":
                return self.closed
            if status == "message" and payload is not None:
                self._pending.append(payload)
        return self.closed

    def detach(self, timeout_s: float = DETACH_TIMEOUT_S) -> None:
        """Ask the target agent to unregister monitoring, then clean up locally."""
        if self._detached:
            return
        self._detached = True
        try:
            sent = False
            if self._sock is not None and not self._eof:
                try:
                    self._send({"type": "detach"})
                    sent = True
                except OSError:
                    sent = False
            if sent:
                deadline = time.monotonic() + max(0.0, float(timeout_s))
                got_bye = False
                while not self._eof and self._sock is not None:
                    status, payload = self._next_message(deadline)
                    if status in ("timeout", "eof"):
                        break
                    if status == "message" and payload is not None:
                        if payload.get("type") == "bye":
                            self.last_bye = payload
                            got_bye = True
                            break
                        self._pending.append(payload)
                if not got_bye and not self._eof and self._sock is not None:
                    raise InjectionError(
                        f"agent did not acknowledge detach within {timeout_s:g}s"
                    )
        finally:
            self._close_socket()
            self._cleanup_temp()

    def close(self, timeout_s: float = DETACH_TIMEOUT_S) -> None:
        """Alias for :meth:`detach`."""
        self.detach(timeout_s=timeout_s)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.detach()


def inject_agent(
    pid: int,
    *,
    timeout_s: float = INJECT_TIMEOUT_S,
    host: str = "127.0.0.1",
    block_threshold_ms: float = DEFAULT_BLOCK_THRESHOLD_MS,
) -> InjectedAgent:
    """Inject the monitoring agent into ``pid`` and wait for its ``hello`` handshake."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError(f"pid must be a positive integer, got {pid!r}")
    if isinstance(timeout_s, bool) or timeout_s <= 0:
        raise ValueError(f"timeout_s must be > 0, got {timeout_s!r}")
    threshold_ms = _validate_threshold(block_threshold_ms)
    remote_exec = getattr(sys, "remote_exec", None)
    if remote_exec is None:
        raise InjectionError("sys.remote_exec is unavailable in this Python interpreter")
    if not MONITOR_PATH.is_file():
        raise InjectionError(f"monitor module is missing: {MONITOR_PATH}")
    if not psutil.pid_exists(pid):
        raise InjectionError(f"target process {pid} is not running")

    temp_dir = Path(tempfile.mkdtemp(prefix="pulse-agent-"))
    server: socket.socket | None = None
    conn: socket.socket | None = None
    try:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind((host, 0))
        server.listen(1)
        server.settimeout(_ACCEPT_POLL_S)
        port = int(server.getsockname()[1])
        token = secrets.token_urlsafe(24)
        script_path = temp_dir / "bootstrap.py"
        script_path.write_text(
            build_bootstrap_source(
                port,
                token,
                host=host,
                block_threshold_ms=threshold_ms,
            ),
            encoding="utf-8",
            newline="\n",
        )

        started = time.perf_counter()
        try:
            remote_exec(pid, str(script_path))
        except Exception as exc:
            raise InjectionError(f"sys.remote_exec failed: {exc}") from exc

        deadline = started + float(timeout_s)
        while time.perf_counter() < deadline:
            try:
                conn, _addr = server.accept()
                break
            except TimeoutError:
                if not psutil.pid_exists(pid):
                    raise InjectionError(
                        f"target process {pid} exited before the agent connected"
                    ) from None
            except OSError as exc:
                raise InjectionError(f"failed to accept agent connection: {exc}") from exc
        if conn is None:
            if not psutil.pid_exists(pid):
                raise InjectionError(f"target process {pid} exited before the agent connected")
            raise InjectionError(f"no agent connected within {timeout_s:g}s")

        server.close()
        server = None
        hello, leftover = _read_hello(
            conn,
            started=started,
            timeout_s=timeout_s,
            expected_pid=pid,
            token=token,
        )
        agent = InjectedAgent(
            pid=pid,
            hello=hello,
            sock=conn,
            temp_dir=temp_dir,
            leftover=leftover,
        )
        conn = None  # ownership moved to the agent
        return agent
    except BaseException:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
