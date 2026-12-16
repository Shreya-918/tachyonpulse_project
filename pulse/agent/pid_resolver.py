"""Resolve *which* PID should be attached to.

Attaching to the launcher is the classic failure: uvicorn's reloader/supervisor is a
different process from the server that owns the socket, and `sys.remote_exec` against the
supervisor does nothing useful. Verified in T0.3/T0.5.

Rules, in order:

1. **Port given** -> the process holding the LISTEN socket is the target.
2. **PID given** -> walk the PID and its descendants and prefer the one that owns a
   LISTEN socket. If none does, the PID itself is used (a CPU-bound script with no
   socket is a valid profiling target).
3. The chosen process must be Python, and its interpreter must be 3.15.x. The version
   is proven from the profiler's own interpreter installation, the venv's
   ``pyvenv.cfg`` (via the argv[0] path), the Windows runtime DLL next to the exe
   (``python315.dll``), or the command line. When it cannot be proven, ``strict=True``
   refuses with an actionable error instead of attaching blindly.

Layer: ``pulse.agent`` (C0). This module only **reads** process metadata; it writes
nothing and imports no other layer.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import psutil

PYTHON_MINOR = f"{sys.version_info.major}.{sys.version_info.minor}"  # e.g. "3.15"

_CMDLINE_VERSION = re.compile(r"(?:python|py)\s*-?(\d+\.\d+)", re.IGNORECASE)
_RUNTIME_DLL = re.compile(r"^python(\d)(\d+)\.dll$", re.IGNORECASE)


class PidResolverError(RuntimeError):
    """Base class for every resolver failure."""


class TargetNotFound(PidResolverError):
    """The PID or port does not identify a running process."""


class UnsupportedTarget(PidResolverError):
    """The process is not a Python 3.15 process (or that cannot be proven)."""


class AmbiguousTarget(PidResolverError):
    """More than one process matches; ask for a port or a more specific PID."""


@dataclass(frozen=True)
class Listener:
    pid: int
    port: int
    address: str


@dataclass(frozen=True)
class ResolvedTarget:
    """The process the agent should attach to, plus how it was found."""

    pid: int
    exe: str
    cmdline: tuple[str, ...]
    port: int | None
    python_version: str | None
    same_executable: bool
    via: str  # "port" | "listener" | "child-listener" | "pid"

    def summary(self) -> str:
        where = f"listening on port {self.port}" if self.port is not None else "no listener"
        version = f"Python {self.python_version}" if self.python_version else "Python version unknown"
        same = "same interpreter" if self.same_executable else "different executable"
        return f"pid {self.pid} · {version} ({same}) · {where} · via {self.via}"


def listeners() -> list[Listener]:
    """Every TCP LISTEN socket on the machine, with its owning PID."""
    try:
        connections = psutil.net_connections(kind="inet")
    except psutil.AccessDenied as exc:  # pragma: no cover - needs a locked-down host
        raise PidResolverError(
            "cannot read the socket table; run TachyonPulse as the target's user"
        ) from exc

    rows: list[Listener] = []
    for conn in connections:
        if conn.status != psutil.CONN_LISTEN or conn.pid is None or conn.laddr is None:
            continue
        rows.append(Listener(pid=conn.pid, port=conn.laddr.port, address=conn.laddr.ip))
    return rows


def listener_for_port(port: int) -> Listener:
    matches = [row for row in listeners() if row.port == port]
    if not matches:
        raise TargetNotFound(f"nothing is listening on port {port}")
    owners = {row.pid for row in matches}
    if len(owners) > 1:
        raise AmbiguousTarget(
            f"port {port} is owned by several processes: {sorted(owners)}"
        )
    return matches[0]


def _process(pid: int) -> psutil.Process:
    try:
        return psutil.Process(pid)
    except psutil.NoSuchProcess:
        raise TargetNotFound(f"pid {pid} is not running") from None


def _tree(proc: psutil.Process) -> list[psutil.Process]:
    try:
        return [proc, *proc.children(recursive=True)]
    except psutil.NoSuchProcess:
        return [proc]


def _safe_exe(proc: psutil.Process) -> str:
    try:
        return proc.exe() or ""
    except (psutil.AccessDenied, psutil.NoSuchProcess):
        return ""


def _safe_cmdline(proc: psutil.Process) -> list[str]:
    try:
        return list(proc.cmdline())
    except (psutil.AccessDenied, psutil.NoSuchProcess):
        return []


def _is_python(proc: psutil.Process) -> bool:
    exe = _safe_exe(proc)
    name = Path(exe).stem.lower() if exe else ""
    if not name:
        try:
            name = proc.name().lower().removesuffix(".exe")
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            return False
    return name.startswith("python")


def _version_from_pyvenv(exe: Path) -> str | None:
    """Read ``version``/``version_info`` from a venv's ``pyvenv.cfg`` next to the exe."""
    for candidate in (exe.parent / "pyvenv.cfg", exe.parent.parent / "pyvenv.cfg"):
        if not candidate.is_file():
            continue
        try:
            lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            key, _, value = line.partition("=")
            if key.strip() not in ("version", "version_info"):
                continue
            parts = value.strip().split(".")
            if len(parts) >= 2 and all(part.isdigit() for part in parts[:2]):
                if len(parts) >= 3 and parts[2].isdigit():
                    return ".".join(parts[:3])
                return ".".join(parts[:2])
    return None


def _version_from_cmdline(cmdline: list[str]) -> str | None:
    match = _CMDLINE_VERSION.search(" ".join(cmdline))
    return match.group(1) if match else None


def _norm(path: str) -> str:
    try:
        return os.path.normcase(os.path.realpath(path))
    except OSError:
        return os.path.normcase(path)


def _same_install(exe: str) -> bool:
    """True when ``exe`` is our own interpreter or the base binary behind our venv."""
    if not exe:
        return False
    target = _norm(exe)
    candidates = {sys.executable, getattr(sys, "_base_executable", "")}
    return any(candidate and _norm(candidate) == target for candidate in candidates)


def _version_from_runtime_dll(exe: Path) -> str | None:
    """Windows: CPython installs ship ``python315.dll`` next to ``python.exe``."""
    try:
        siblings = list(exe.parent.glob("python*.dll"))
    except OSError:
        return None
    for path in siblings:
        match = _RUNTIME_DLL.match(path.name)
        if match:
            return f"{match.group(1)}.{match.group(2)}"
    return None


def _interpreter(proc: psutil.Process) -> tuple[str | None, bool]:
    """Return ``(version, same_installation)``; version is None when unprovable."""
    exe = _safe_exe(proc)
    cmdline = _safe_cmdline(proc)

    if _same_install(exe):
        info = sys.version_info
        return f"{info.major}.{info.minor}.{info.micro}", True

    # On Windows a venv's python.exe execs the base interpreter, so proc.exe() points at
    # the base install while argv[0] still names the venv: read the venv's own cfg.
    if cmdline:
        version = _version_from_pyvenv(Path(cmdline[0]))
        if version:
            return version, False
    if exe:
        version = _version_from_pyvenv(Path(exe))
        if version:
            return version, False
        version = _version_from_runtime_dll(Path(exe))
        if version:
            return version, False
    return _version_from_cmdline(cmdline), False


def _ensure_compatible(pid: int, exe: str, version: str | None, strict: bool) -> None:
    if version is not None:
        if ".".join(version.split(".")[:2]) != PYTHON_MINOR:
            raise UnsupportedTarget(
                f"pid {pid} runs Python {version}; TachyonPulse needs {PYTHON_MINOR}.x "
                "(same minor version as the profiler)"
            )
        return
    if strict:
        raise UnsupportedTarget(
            f"cannot prove pid {pid} runs Python {PYTHON_MINOR}.x (exe: {exe or 'unknown'}). "
            f"Start the target with {sys.executable}, or pass strict=False to try anyway."
        )


def _owner_in_tree(
    procs: list[psutil.Process], port: int | None
) -> tuple[psutil.Process, Listener] | None:
    pids = {proc.pid for proc in procs}
    rows = [
        row
        for row in listeners()
        if row.pid in pids and (port is None or row.port == port)
    ]
    if not rows:
        return None
    owners = {row.pid for row in rows}
    if len(owners) > 1:
        raise AmbiguousTarget(
            "several processes in this tree are listening "
            f"({sorted(owners)}); pass the port to choose one"
        )
    return psutil.Process(rows[0].pid), rows[0]


def _build(proc: psutil.Process, listener: Listener | None, via: str) -> ResolvedTarget:
    exe = _safe_exe(proc)
    if not _is_python(proc):
        raise UnsupportedTarget(
            f"pid {proc.pid} is not a Python process (exe: {exe or 'unknown'})"
        )
    version, same = _interpreter(proc)
    return ResolvedTarget(
        pid=proc.pid,
        exe=exe,
        cmdline=tuple(_safe_cmdline(proc)),
        port=listener.port if listener else None,
        python_version=version,
        same_executable=same,
        via=via,
    )


def resolve_pid(pid: int, *, port: int | None = None, strict: bool = True) -> ResolvedTarget:
    """Resolve a launcher PID to the attachable process in its tree."""
    root = _process(pid)
    owner = _owner_in_tree(_tree(root), port)
    if owner is None:
        if port is not None:
            raise TargetNotFound(f"pid {pid} and its children do not listen on port {port}")
        target, listener, via = root, None, "pid"
    else:
        target, listener = owner
        via = "port" if port is not None else (
            "child-listener" if target.pid != pid else "listener"
        )

    resolved = _build(target, listener, via)
    _ensure_compatible(resolved.pid, resolved.exe, resolved.python_version, strict)
    return resolved


def resolve_port(port: int, *, strict: bool = True) -> ResolvedTarget:
    """Resolve a TCP port to the Python process that owns it."""
    listener = listener_for_port(port)
    proc = _process(listener.pid)
    resolved = _build(proc, listener, "port")
    _ensure_compatible(resolved.pid, resolved.exe, resolved.python_version, strict)
    return resolved


def resolve(
    pid: int | None = None, port: int | None = None, *, strict: bool = True
) -> ResolvedTarget:
    """Resolve either a PID (optionally constrained to a port) or a port."""
    if pid is None and port is None:
        raise ValueError("pass a pid, a port, or both")
    if pid is None:
        assert port is not None
        return resolve_port(port, strict=strict)
    return resolve_pid(pid, port=port, strict=strict)
