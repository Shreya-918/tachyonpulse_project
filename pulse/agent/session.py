"""One profiling session and its ``runs/<id>/`` directory.

Implements the producer side of contracts C1 (layout) and C5 (manifest). The manifest is
written once when the session is created; ``save()`` exists so a later stage can refresh
``status``/``total_samples`` after the capture without inventing a second file.

Layer: ``pulse.agent`` (C0). Writes files, reads nothing but its own manifest.
"""
from __future__ import annotations

import json
import math
import os
import platform
import re
import socket
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

MODES = ("wall", "cpu", "gil", "exception")
ASYNC_MODES = ("running", "all")
LABELS = (None, "A", "B")
SESSION_ID_RE = re.compile(r"^s_\d{8}T\d{6}_\d+$")

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class SessionError(RuntimeError):
    """A session directory cannot be created (already exists, not writable, ...)."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _git_sha() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _display_path(path: Path) -> str:
    """Prefer a cwd-relative POSIX path for the manifest, fall back to absolute."""
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except (ValueError, OSError):
        return path.resolve().as_posix()


@dataclass
class Session:
    """A run directory plus the metadata every later layer reads from ``session.json``."""

    id: str
    pid: int
    rate_hz: int
    mode: str
    async_aware: bool
    async_mode: str | None
    duration_s: float
    label: str | None
    captured_at: str
    root: Path
    host: str = field(default_factory=socket.gethostname)
    git_sha: str = field(default_factory=_git_sha)
    python_version: str = field(default_factory=platform.python_version)
    status: str = "created"
    total_samples: int = 0
    fallback: bool = False
    blocker: bool = False
    blocker_threshold_ms: float | None = None
    load_label: str | None = None

    # ---- paths (C1) -------------------------------------------------------
    @property
    def manifest_path(self) -> Path:
        return self.root / "session.json"

    @property
    def chunk_dir(self) -> Path:
        return self.root / "chunks"

    @property
    def binary_path(self) -> Path:
        return self.root / "samples.bin"

    @property
    def blockers_path(self) -> Path:
        return self.root / "blockers.jsonl"

    def folded_path(self, seq: int = 1) -> Path:
        return self.chunk_dir / f"{seq:06d}.folded"

    def chunk_meta_path(self, seq: int = 1) -> Path:
        return self.chunk_dir / f"{seq:06d}.json"

    # ---- creation ---------------------------------------------------------
    @classmethod
    def create(
        cls,
        pid: int,
        *,
        rate_hz: int = 1000,
        mode: str = "wall",
        duration_s: float = 10.0,
        async_aware: bool = False,
        async_mode: str | None = "running",
        label: str | None = None,
        out_root: str | Path | None = None,
        now: datetime | None = None,
        blocker: bool = False,
        blocker_threshold_ms: float | None = None,
        load: str | None = None,
    ) -> Session:
        """Create ``<out_root>/s_<utc>_<pid>/`` and write the C5 manifest."""
        if pid <= 0:
            raise ValueError("pid must be positive")
        if rate_hz <= 0:
            raise ValueError("rate_hz must be positive")
        if duration_s < 0:
            raise ValueError("duration_s must be >= 0")
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
        if label not in LABELS:
            raise ValueError("label must be None, 'A' or 'B'")
        if not isinstance(blocker, bool):
            # Keep the manifest API consistent: every bad argument raises ValueError.
            raise ValueError("blocker must be a boolean")  # noqa: TRY004
        if blocker:
            if isinstance(blocker_threshold_ms, bool) or not isinstance(
                blocker_threshold_ms, (int, float)
            ):
                raise ValueError("blocker_threshold_ms must be a positive number")
            threshold = float(blocker_threshold_ms)
            if not math.isfinite(threshold) or threshold <= 0:
                raise ValueError("blocker_threshold_ms must be a positive finite number")
            blocker_threshold_ms = threshold
        else:
            # Blocker detection is opt-in; without it there is no threshold to record.
            blocker_threshold_ms = None
        if load is not None and (not isinstance(load, str) or not load.strip()):
            raise ValueError("load must be None or a non-empty string")
        if async_aware:
            if async_mode not in ASYNC_MODES:
                raise ValueError(f"async_mode must be one of {ASYNC_MODES}")
        else:
            # F4: a non-async session has no async mode; never store a misleading string.
            async_mode = None

        moment = now or _utc_now()
        session_id = f"s_{moment:%Y%m%dT%H%M%S}_{pid}"
        root = Path(out_root) / session_id if out_root is not None else Path("runs") / session_id
        if root.exists():
            raise SessionError(
                f"session directory already exists: {root} (one session per second per pid)"
            )

        try:
            (root / "chunks").mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise SessionError(f"cannot create session directory {root}: {exc}") from exc

        session = cls(
            id=session_id,
            pid=pid,
            rate_hz=rate_hz,
            mode=mode,
            async_aware=async_aware,
            async_mode=async_mode,
            duration_s=duration_s,
            label=label,
            captured_at=moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
            root=root,
            blocker=blocker,
            blocker_threshold_ms=blocker_threshold_ms,
            load_label=load,
        )
        # C1: blockers.jsonl always exists (empty until an event is appended), so the
        # server can tail it safely from offset 0 for every session.
        try:
            with session.blockers_path.open("w", encoding="utf-8", newline="\n"):
                pass
        except OSError as exc:
            raise SessionError(
                f"cannot create {session.blockers_path}: {exc}"
            ) from exc
        session.save()
        return session

    # ---- manifest (C5) ----------------------------------------------------
    def manifest(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "pid": self.pid,
            "captured_at": self.captured_at,
            "duration_s": self.duration_s,
            "rate_hz": self.rate_hz,
            "mode": self.mode,
            "async_aware": self.async_aware,
            "async_mode": self.async_mode,
            "fallback": self.fallback,
            "blocker": self.blocker,
            "blocker_threshold_ms": self.blocker_threshold_ms,
            "load": self.load_label,
            "total_samples": self.total_samples,
            "folded": _display_path(self.folded_path(1)),
            "binary": _display_path(self.binary_path),
            "git_sha": self.git_sha,
            "host": self.host,
            "python_version": self.python_version,
            # Additive field: consumers must ignore unknown keys (contract versioning).
            "status": self.status,
        }

    def save(self) -> None:
        """Atomically (re)write ``session.json``."""
        payload = json.dumps(self.manifest(), indent=2) + "\n"
        temporary = self.manifest_path.with_suffix(".json.tmp")
        try:
            temporary.write_text(payload, encoding="utf-8", newline="\n")
            os.replace(temporary, self.manifest_path)
        except OSError as exc:
            raise SessionError(f"cannot write {self.manifest_path}: {exc}") from exc

    @classmethod
    def load(cls, run_dir: str | Path) -> Session:
        root = Path(run_dir)
        try:
            data = json.loads((root / "session.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionError(f"cannot read session manifest in {root}: {exc}") from exc

        return cls(
            id=data["id"],
            pid=data["pid"],
            rate_hz=data["rate_hz"],
            mode=data["mode"],
            async_aware=data["async_aware"],
            async_mode=data.get("async_mode"),
            duration_s=data["duration_s"],
            label=data.get("label"),
            captured_at=data["captured_at"],
            root=root,
            host=data.get("host", socket.gethostname()),
            git_sha=data.get("git_sha", ""),
            python_version=data.get("python_version", platform.python_version()),
            status=data.get("status", "created"),
            total_samples=data.get("total_samples", 0),
            fallback=bool(data.get("fallback", False)),
            blocker=bool(data.get("blocker", False)),
            blocker_threshold_ms=data.get("blocker_threshold_ms"),
            load_label=data.get("load"),
        )

    def finish(
        self,
        total_samples: int,
        status: str = "complete",
        *,
        async_aware: bool | None = None,
        async_mode: str | None = None,
        fallback: bool | None = None,
    ) -> None:
        """Record the capture result and refresh the manifest (C7 stays authoritative).

        Passing the sampler's effective async fields records an auto-fallback truthfully:
        ``async_aware`` becomes false, ``async_mode`` null and ``fallback`` true.
        """
        self.total_samples = int(total_samples)
        self.status = status
        if async_aware is not None:
            if async_aware:
                if fallback:
                    raise ValueError("fallback=True requires async_aware=False")
                if async_mode not in ASYNC_MODES:
                    raise ValueError(f"async_mode must be one of {ASYNC_MODES}")
                self.async_aware = True
                self.async_mode = async_mode
                self.fallback = False
            else:
                self.async_aware = False
                self.async_mode = None
                self.fallback = bool(fallback)
        elif fallback is not None:
            self.fallback = bool(fallback)
        self.save()
