"""FastAPI session backend (T1.8).

Endpoints:

* ``GET /health`` - liveness probe.
* ``POST /api/sessions`` - start a capture through the ``pulse stream`` CLI.
* ``GET /api/sessions`` - list manifests found under the runs directory.
* ``GET /api/sessions/{id}`` - return one C5 manifest.
* ``DELETE /api/sessions/{id}`` - stop an active capture and remove its run directory.
* ``GET /api/sessions/{id}/tree`` - fold the session's C1 chunks into a C3 tree.
* ``GET /api/snapshots`` and label/save helpers - T3.1 snapshot store.
* ``GET /api/diff?a=..&b=..`` - T3.2/T3.3 share-based diff of two snapshots.

Layer: ``pulse.server`` (C0). Reads ``runs/<id>/`` and engine output; to start and stop
captures it runs the CLI in a subprocess so this package never imports ``pulse.agent``.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal, Self

from fastapi import FastAPI, HTTPException, Response, WebSocket, status
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from pulse import __version__
from pulse.engine.diff import DiffError
from pulse.engine.diff import diff_snapshots as engine_diff_snapshots
from pulse.engine.folded import FoldedParseError, parse_file
from pulse.engine.snapshot import SnapshotError
from pulse.engine.tasks import normalize_task_tree
from pulse.engine.tree import TreeNode, build_tree
from pulse.server.store import SnapshotNotFound, SnapshotStore, SnapshotStoreError
from pulse.server.ws import DEFAULT_HEARTBEAT_S, StreamHub, StreamSnapshot

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SESSION_ID_RE = re.compile(r"^s_\d{8}T\d{6}_\d+$")
AGENT_START_TIMEOUT_S = 15.0

Mode = Literal["wall", "cpu", "gil", "exception"]
AsyncMode = Literal["running", "all"]
Label = Literal["A", "B"]


class SessionStartError(RuntimeError):
    """The agent subprocess could not create a session."""


class SessionStoreError(RuntimeError):
    """A session file or directory could not be read or removed."""


class SessionNotFound(LookupError):
    """The requested session id does not exist under the runs root."""


class SessionCreate(BaseModel):
    """Request body for ``POST /api/sessions``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    pid: int | None = Field(default=None, gt=0, strict=True)
    port: int | None = Field(default=None, ge=1, le=65535, strict=True)
    rate_hz: int = Field(
        default=1000,
        gt=0,
        le=1_000_000,
        strict=True,
        validation_alias=AliasChoices("rate_hz", "rate"),
    )
    duration_s: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    mode: Mode = "wall"
    async_aware: bool = False
    async_mode: AsyncMode = "running"
    label: Label | None = None
    blocker: bool = False
    blocker_threshold_ms: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    load: str | None = None

    @field_validator("load")
    @classmethod
    def _check_load_label(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("load must be null or a non-empty string")
        return value

    @model_validator(mode="after")
    def _check_target_and_mode(self) -> Self:
        if (self.pid is None) == (self.port is None):
            raise ValueError("provide exactly one of 'pid' or 'port'")
        if self.async_aware and self.mode != "wall":
            raise ValueError("async_aware only supports mode='wall'")
        if self.blocker_threshold_ms is not None and not self.blocker:
            raise ValueError("blocker_threshold_ms requires blocker=true")
        return self


class SnapshotLabelUpdate(BaseModel):
    """Request body for ``POST /api/snapshots/{id}/label``."""

    model_config = ConfigDict(extra="forbid")

    label: Label | None = None


class SessionManifest(BaseModel):
    """Response model mirroring C5, with the additive ``status`` field."""

    model_config = ConfigDict(extra="allow")

    id: str
    label: Label | None = None
    pid: int
    captured_at: str
    duration_s: float
    rate_hz: int
    mode: Mode
    async_aware: bool
    async_mode: AsyncMode | None = None
    fallback: bool = False
    blocker: bool = False
    blocker_threshold_ms: float | None = None
    total_samples: int = 0
    folded: str
    binary: str
    git_sha: str = ""
    host: str = ""
    python_version: str = ""
    status: str = "created"


class TreeNodeModel(BaseModel):
    """Response model mirroring C3. Unknown extra fields (e.g. diff ``delta``) pass."""

    model_config = ConfigDict(extra="allow")

    name: str
    value: int
    children: list[TreeNodeModel] = Field(default_factory=list)


TreeNodeModel.model_rebuild()


def _non_negative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


class SessionManager:
    """In-memory registry of active captures plus the on-disk run directories."""

    def __init__(
        self,
        runs_root: str | Path,
        *,
        python: str | None = None,
        start_timeout_s: float = AGENT_START_TIMEOUT_S,
    ) -> None:
        self.runs_root = Path(runs_root)
        self.python = python or sys.executable
        self.start_timeout_s = start_timeout_s
        self._lock = threading.RLock()
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self.snapshots = SnapshotStore(self.runs_root)

    # ---- helpers ----------------------------------------------------------
    def _check_id(self, session_id: str) -> None:
        if not SESSION_ID_RE.fullmatch(session_id):
            raise SessionNotFound(session_id)

    def _run_dir(self, session_id: str) -> Path:
        self._check_id(session_id)
        root = self.runs_root.resolve()
        candidate = (root / session_id).resolve()
        if candidate.parent != root:
            raise SessionNotFound(session_id)
        return candidate

    @staticmethod
    def _load_manifest(run_dir: Path) -> dict[str, Any]:
        path = run_dir / "session.json"
        if not path.is_file():
            raise SessionNotFound(run_dir.name)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionStoreError(f"cannot read {path}: {exc}") from exc
        try:
            return SessionManifest.model_validate(raw).model_dump(mode="json")
        except ValidationError as exc:
            raise SessionStoreError(f"invalid manifest {path}: {exc}") from exc

    def _try_load_manifest(self, run_dir: Path) -> dict[str, Any] | None:
        try:
            return self._load_manifest(run_dir)
        except (SessionNotFound, SessionStoreError):
            return None

    def _reap_finished(self) -> None:
        for session_id, proc in list(self._processes.items()):
            if proc.poll() is None:
                continue
            with suppress(OSError, subprocess.SubprocessError, ValueError):
                proc.communicate(timeout=1)
            self._processes.pop(session_id, None)

    @staticmethod
    def _terminate(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is None:
            with suppress(OSError):
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    proc.kill()
                with suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=5)
        with suppress(OSError, subprocess.SubprocessError, ValueError):
            proc.communicate(timeout=1)

    @staticmethod
    def _capture_error(proc: subprocess.Popen[str]) -> str:
        try:
            _out, err = proc.communicate(timeout=2)
        except (OSError, subprocess.SubprocessError, ValueError):
            err = ""
        lines = [line.strip() for line in (err or "").splitlines() if line.strip()]
        return lines[-1] if lines else f"agent exited with code {proc.returncode}"

    def _command_for(self, request: SessionCreate) -> list[str]:
        command = [self.python, "-u", "-m", "pulse", "stream"]
        if request.pid is not None:
            command += ["--pid", str(request.pid)]
        else:
            command += ["--port", str(request.port)]
        command += [
            "--rate",
            str(request.rate_hz),
            "--mode",
            request.mode,
            "-d",
            str(request.duration_s),
            "--out",
            str(self.runs_root),
        ]
        if request.async_aware:
            command += ["--async-aware", "--async-mode", request.async_mode]
        if request.label is not None:
            command += ["--label", request.label]
        if request.load is not None:
            command += ["--load", request.load]
        if request.blocker:
            command += ["--blocker"]
            if request.blocker_threshold_ms is not None:
                command += ["--blocker-threshold-ms", str(request.blocker_threshold_ms)]
        return command

    # ---- registry operations ---------------------------------------------
    def create_session(self, request: SessionCreate) -> dict[str, Any]:
        """Launch ``pulse stream`` and return the manifest it wrote."""
        with self._lock:
            self._reap_finished()
            existing: set[str] = set()
            if self.runs_root.is_dir():
                existing = {
                    entry.name
                    for entry in self.runs_root.iterdir()
                    if entry.is_dir() and SESSION_ID_RE.fullmatch(entry.name)
                }

            env = dict(os.environ)
            env.setdefault("PYTHONIOENCODING", "utf-8")
            try:
                proc = subprocess.Popen(
                    self._command_for(request),
                    cwd=PROJECT_ROOT,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                )
            except OSError as exc:
                raise SessionStartError(f"cannot start agent: {exc}") from exc

            deadline = time.monotonic() + self.start_timeout_s
            found: Path | None = None
            try:
                while time.monotonic() < deadline:
                    found = self._find_new_session(existing)
                    if found is not None:
                        break
                    if proc.poll() is not None:
                        # The directory may have appeared right before exit.
                        found = self._find_new_session(existing)
                        if found is None:
                            raise SessionStartError(self._capture_error(proc))
                        break
                    time.sleep(0.05)
                if found is None:
                    raise SessionStartError(
                        f"agent did not create a session within {self.start_timeout_s:g}s"
                    )
            except BaseException:
                if found is None:
                    self._terminate(proc)
                raise

            manifest = self._load_manifest(found)
            session_id = manifest["id"]
            if session_id != found.name:
                self._terminate(proc)
                raise SessionStartError(
                    f"manifest id {session_id!r} does not match directory {found.name!r}"
                )
            self._processes[session_id] = proc
            return manifest

    def _find_new_session(self, existing: set[str]) -> Path | None:
        if not self.runs_root.is_dir():
            return None
        for entry in self.runs_root.iterdir():
            if entry.name in existing or not SESSION_ID_RE.fullmatch(entry.name):
                continue
            if entry.is_dir() and (entry / "session.json").is_file():
                return entry
        return None

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            self._reap_finished()
            if not self.runs_root.is_dir():
                return []
            rows: list[dict[str, Any]] = []
            for entry in self.runs_root.iterdir():
                if not entry.is_dir() or not SESSION_ID_RE.fullmatch(entry.name):
                    continue
                manifest = self._try_load_manifest(entry)
                if manifest is not None:
                    rows.append(manifest)
            rows.sort(key=lambda row: (row["captured_at"], row["id"]), reverse=True)
            return rows

    def get_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            self._reap_finished()
            run_dir = self._run_dir(session_id)
            manifest = self._load_manifest(run_dir)
            if manifest["id"] != session_id:
                raise SessionStoreError(
                    f"manifest id {manifest['id']!r} does not match {session_id!r}"
                )
            return manifest

    def delete_session(self, session_id: str) -> None:
        with self._lock:
            run_dir = self._run_dir(session_id)
            proc = self._processes.pop(session_id, None)
            if proc is not None:
                self._terminate(proc)
            if not run_dir.exists():
                raise SessionNotFound(session_id)
            try:
                shutil.rmtree(run_dir)
            except OSError as exc:
                raise SessionStoreError(f"cannot remove {run_dir}: {exc}") from exc
            with suppress(OSError, RuntimeError):
                self.snapshots.forget(session_id)

    # ---- snapshots (T3.1) -------------------------------------------------
    def list_snapshots(self, *, label: str | None = None) -> list[dict[str, Any]]:
        return self.snapshots.list_snapshots(label=label)

    def load_snapshot(self, snapshot_id: str):
        return self.snapshots.load(snapshot_id)

    def label_snapshot(self, snapshot_id: str, label: str | None) -> dict[str, Any]:
        return self.snapshots.label(snapshot_id, label).manifest

    def snapshot_tree(self, snapshot_id: str) -> TreeNode:
        snapshot = self.snapshots.load(snapshot_id)
        return normalize_task_tree(snapshot.tree())

    def diff_snapshots(self, baseline_id: str, current_id: str) -> dict[str, Any]:
        """Diff two indexed snapshots by self-sample share (T3.2/T3.3)."""
        baseline = self.snapshots.load(baseline_id)
        current = self.snapshots.load(current_id)
        return engine_diff_snapshots(baseline.root, current.root).to_dict()

    def save_snapshot(self, session_id: str, *, label: str | None | object = ...):
        return self.snapshots.save(session_id, label=label)

    def tree(self, session_id: str) -> TreeNode:
        with self._lock:
            run_dir = self._run_dir(session_id)
            if not (run_dir / "session.json").is_file():
                raise SessionNotFound(session_id)
            chunk_dir = run_dir / "chunks"
            paths = sorted(chunk_dir.glob("*.folded")) if chunk_dir.is_dir() else []
        try:
            stacks = itertools.chain.from_iterable(parse_file(path) for path in paths)
            return normalize_task_tree(build_tree(stacks))
        except FoldedParseError as exc:
            raise SessionStoreError(f"cannot build tree for {session_id}: {exc}") from exc

    def read_blockers(
        self,
        session_id: str,
        byte_offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Read complete newline-terminated C6 events from ``blockers.jsonl``.

        Tailing is binary and offset-based: ``newline="\\n"`` on the writer plus binary
        reads make byte offsets immune to Windows CRLF translation. A trailing partial
        line is left unconsumed (the returned offset points just before it), malformed
        complete lines are skipped, and a truncated/replaced file restarts at byte 0.
        """
        run_dir = self._run_dir(session_id)
        path = run_dir / "blockers.jsonl"
        if not path.is_file():
            return [], 0
        try:
            with path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                start = (
                    byte_offset
                    if isinstance(byte_offset, int)
                    and not isinstance(byte_offset, bool)
                    and 0 <= byte_offset <= size
                    else 0
                )
                handle.seek(start)
                data = handle.read()
        except OSError:
            return [], 0

        last_newline = data.rfind(b"\n")
        if last_newline < 0:
            return [], start
        complete = data[: last_newline + 1]
        new_offset = start + len(complete)
        events: list[dict[str, Any]] = []
        for raw in complete.split(b"\n")[:-1]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                events.append(payload)
        return events, new_offset

    def stream_snapshot(self, session_id: str) -> StreamSnapshot:
        """Read one consistent-enough live snapshot for the WebSocket hub."""
        with self._lock:
            run_dir = self._run_dir(session_id)
            manifest = self._load_manifest(run_dir)
            chunk_dir = run_dir / "chunks"
            folded_paths = sorted(chunk_dir.glob("*.folded")) if chunk_dir.is_dir() else []
            meta_paths = sorted(chunk_dir.glob("*.json")) if chunk_dir.is_dir() else []

        try:
            stacks = itertools.chain.from_iterable(
                parse_file(path) for path in folded_paths
            )
            tree = normalize_task_tree(build_tree(stacks))
        except FoldedParseError as exc:
            raise SessionStoreError(f"cannot build tree for {session_id}: {exc}") from exc

        samples = 0
        errors = 0
        rate_hz = manifest["rate_hz"]
        fallback = bool(manifest.get("fallback", False))
        for path in meta_paths:
            try:
                chunk = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(chunk, dict):
                continue
            samples += _non_negative_int(chunk.get("samples"))
            errors += _non_negative_int(chunk.get("errors"))
            chunk_rate = _non_negative_int(chunk.get("rate_hz"))
            if chunk_rate:
                rate_hz = chunk_rate
            if chunk.get("fallback") is True:
                fallback = True

        if not samples:
            samples = tree["value"] or _non_negative_int(manifest.get("total_samples"))
        meta = {
            "samples": samples,
            "rate_hz": rate_hz,
            "errors": errors,
            "captured_at": manifest["captured_at"],
            "fallback": fallback,
        }
        return StreamSnapshot(
            tree=tree,
            meta=meta,
            pid=manifest["pid"],
            status=manifest["status"],
        )

    def shutdown(self) -> None:
        with self._lock:
            for proc in list(self._processes.values()):
                self._terminate(proc)
            self._processes.clear()


def create_app(
    runs_root: str | Path | None = None,
    *,
    manager: SessionManager | None = None,
    heartbeat_s: float = DEFAULT_HEARTBEAT_S,
) -> FastAPI:
    """Build the FastAPI application; tests can point it at a temporary runs root."""
    store = manager or SessionManager(
        Path(runs_root) if runs_root is not None else PROJECT_ROOT / "runs"
    )
    hub = StreamHub(store, heartbeat_s=heartbeat_s)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await application.state.stream.shutdown()
            application.state.sessions.shutdown()

    application = FastAPI(
        title="TachyonPulse API",
        version=__version__,
        lifespan=lifespan,
    )
    application.state.sessions = store
    application.state.stream = hub

    def sessions() -> SessionManager:
        return application.state.sessions

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.post(
        "/api/sessions",
        response_model=SessionManifest,
        status_code=status.HTTP_201_CREATED,
    )
    def create_session(request: SessionCreate) -> dict[str, Any]:
        try:
            return sessions().create_session(request)
        except SessionStartError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SessionStoreError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @application.get("/api/sessions", response_model=list[SessionManifest])
    def list_sessions() -> list[dict[str, Any]]:
        return sessions().list_sessions()

    @application.get("/api/sessions/{session_id}", response_model=SessionManifest)
    def get_session(session_id: str) -> dict[str, Any]:
        try:
            return sessions().get_session(session_id)
        except SessionNotFound as exc:
            raise HTTPException(status_code=404, detail="session not found") from exc
        except SessionStoreError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @application.delete(
        "/api/sessions/{session_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    def delete_session(session_id: str) -> Response:
        try:
            sessions().delete_session(session_id)
        except SessionNotFound as exc:
            raise HTTPException(status_code=404, detail="session not found") from exc
        except SessionStoreError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @application.get("/api/sessions/{session_id}/tree", response_model=TreeNodeModel)
    def session_tree(session_id: str) -> TreeNode:
        try:
            return sessions().tree(session_id)
        except SessionNotFound as exc:
            raise HTTPException(status_code=404, detail="session not found") from exc
        except SessionStoreError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @application.get("/api/snapshots")
    def list_snapshots(label: Label | None = None) -> list[dict[str, Any]]:
        return sessions().list_snapshots(label=label)

    @application.get("/api/diff")
    def diff_snapshots(a: str, b: str) -> dict[str, Any]:
        try:
            return sessions().diff_snapshots(a, b)
        except SnapshotNotFound as exc:
            raise HTTPException(status_code=404, detail="snapshot not found") from exc
        except SnapshotStoreError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except (SnapshotError, DiffError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.get("/api/snapshots/{snapshot_id}")
    def get_snapshot(snapshot_id: str) -> dict[str, Any]:
        try:
            return sessions().load_snapshot(snapshot_id).manifest
        except SnapshotNotFound as exc:
            raise HTTPException(status_code=404, detail="snapshot not found") from exc
        except SnapshotError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @application.post("/api/snapshots/{snapshot_id}/label")
    def label_snapshot(snapshot_id: str, request: SnapshotLabelUpdate) -> dict[str, Any]:
        try:
            return sessions().label_snapshot(snapshot_id, request.label)
        except SnapshotNotFound as exc:
            raise HTTPException(status_code=404, detail="snapshot not found") from exc
        except SnapshotError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @application.get("/api/snapshots/{snapshot_id}/tree", response_model=TreeNodeModel)
    def snapshot_tree(snapshot_id: str) -> TreeNode:
        try:
            return sessions().snapshot_tree(snapshot_id)
        except SnapshotNotFound as exc:
            raise HTTPException(status_code=404, detail="snapshot not found") from exc
        except SnapshotError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @application.post("/api/sessions/{session_id}/snapshot")
    def save_session_snapshot(session_id: str) -> dict[str, Any]:
        try:
            snapshot = sessions().save_snapshot(session_id)
            return snapshot.manifest
        except SnapshotNotFound as exc:
            raise HTTPException(status_code=404, detail="session not found") from exc
        except SnapshotError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SessionStoreError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @application.websocket("/ws/stream")
    async def stream(websocket: WebSocket) -> None:
        await application.state.stream.handle(websocket)

    return application


app = create_app()
