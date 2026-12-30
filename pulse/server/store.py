"""SQLite-backed snapshot index for the server (T3.1).

The files on disk remain the source of truth: every snapshot lives at
``<runs_root>/<session_id>/`` and contains ``manifest.json``, ``folded.txt`` and
``samples.bin``. This module keeps a simple SQLite index (one explicit column per
queryable field, not a JSON blob) so listing, label filtering and retention do not
need to parse every manifest; the index is rebuilt from disk whenever it is missing
or out of sync.

Layer: ``pulse.server`` (C0). Uses only ``pulse.engine.snapshot`` and stdlib; never
imports ``pulse.agent``.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Any

from pulse.engine.snapshot import (
    LABELS,
    SESSION_ID_RE,
    ManifestError,
    Snapshot,
    SnapshotError,
    load_snapshot,
    save_snapshot,
    update_snapshot_label,
    validate_c5_manifest,
)

DEFAULT_MAX_SNAPSHOTS = 50
INDEX_NAME = "snapshots.sqlite3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id TEXT PRIMARY KEY,
    label TEXT,
    captured_at TEXT NOT NULL,
    saved_at TEXT NOT NULL,
    pid INTEGER NOT NULL,
    rate_hz INTEGER NOT NULL,
    duration_s REAL NOT NULL,
    mode TEXT NOT NULL,
    async_aware INTEGER NOT NULL,
    async_mode TEXT,
    fallback INTEGER NOT NULL,
    blocker INTEGER NOT NULL,
    blocker_threshold_ms REAL,
    total_samples INTEGER NOT NULL,
    status TEXT NOT NULL,
    source_session TEXT NOT NULL,
    snapshot_dir TEXT NOT NULL,
    folded_bytes INTEGER NOT NULL,
    binary_bytes INTEGER NOT NULL,
    folded_sha256 TEXT,
    binary_sha256 TEXT
);
CREATE INDEX IF NOT EXISTS idx_snapshots_label ON snapshots(label);
CREATE INDEX IF NOT EXISTS idx_snapshots_captured_at ON snapshots(captured_at);
"""

_COLUMNS = (
    "id",
    "label",
    "captured_at",
    "saved_at",
    "pid",
    "rate_hz",
    "duration_s",
    "mode",
    "async_aware",
    "async_mode",
    "fallback",
    "blocker",
    "blocker_threshold_ms",
    "total_samples",
    "status",
    "source_session",
    "snapshot_dir",
    "folded_bytes",
    "binary_bytes",
    "folded_sha256",
    "binary_sha256",
)


class SnapshotNotFound(LookupError):
    """No snapshot with that id exists under the store root."""


class SnapshotStoreError(SnapshotError):
    """The snapshot index could not be opened or updated."""


def _record_from_snapshot(snapshot: Snapshot) -> dict[str, Any]:
    manifest = snapshot.manifest
    return {
        "id": manifest["id"],
        "label": manifest.get("label"),
        "captured_at": manifest["captured_at"],
        "saved_at": manifest.get("saved_at", manifest["captured_at"]),
        "pid": manifest["pid"],
        "rate_hz": manifest["rate_hz"],
        "duration_s": manifest["duration_s"],
        "mode": manifest["mode"],
        "async_aware": int(bool(manifest["async_aware"])),
        "async_mode": manifest.get("async_mode"),
        "fallback": int(bool(manifest.get("fallback", False))),
        "blocker": int(bool(manifest.get("blocker", False))),
        "blocker_threshold_ms": manifest.get("blocker_threshold_ms"),
        "total_samples": manifest["total_samples"],
        "status": manifest.get("status", "complete"),
        "source_session": manifest.get("source_session", manifest["id"]),
        "snapshot_dir": str(snapshot.root),
        "folded_bytes": manifest.get("folded_bytes", 0),
        "binary_bytes": manifest.get("binary_bytes", 0),
        "folded_sha256": manifest.get("folded_sha256"),
        "binary_sha256": manifest.get("binary_sha256"),
    }


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["async_aware"] = bool(data["async_aware"])
    data["fallback"] = bool(data["fallback"])
    data["blocker"] = bool(data["blocker"])
    return data


class SnapshotStore:
    """Snapshot persistence: save/list/label/load plus SQLite index and retention."""

    def __init__(
        self,
        root: str | Path,
        *,
        max_snapshots: int | None = DEFAULT_MAX_SNAPSHOTS,
        index_name: str = INDEX_NAME,
    ) -> None:
        if max_snapshots is not None and (
            isinstance(max_snapshots, bool)
            or not isinstance(max_snapshots, int)
            or max_snapshots <= 0
        ):
            raise ValueError("max_snapshots must be a positive integer or None")
        if not index_name or Path(index_name).name != index_name:
            raise ValueError("index_name must be a plain file name")
        self.root = Path(root)
        self.max_snapshots = max_snapshots
        self.db_path = self.root / index_name
        self._lock = threading.RLock()

    # ---- paths and index helpers -----------------------------------------
    def _snapshot_dir(self, snapshot_id: str) -> Path:
        if not isinstance(snapshot_id, str) or not SESSION_ID_RE.fullmatch(snapshot_id):
            raise SnapshotNotFound(snapshot_id)
        root = self.root.resolve()
        candidate = (root / snapshot_id).resolve()
        if candidate.parent != root:
            raise SnapshotNotFound(snapshot_id)
        return candidate

    def _connect(self) -> sqlite3.Connection:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.db_path, timeout=30.0)
        except (OSError, sqlite3.Error) as exc:
            raise SnapshotStoreError(f"cannot open snapshot index {self.db_path}: {exc}") from exc
        connection.row_factory = sqlite3.Row
        try:
            connection.executescript(_SCHEMA)
        except sqlite3.Error as exc:
            connection.close()
            raise SnapshotStoreError(f"cannot initialize snapshot index: {exc}") from exc
        return connection

    @staticmethod
    def _upsert(connection: sqlite3.Connection, record: dict[str, Any]) -> None:
        placeholders = ", ".join("?" for _ in _COLUMNS)
        updates = ", ".join(f"{column}=excluded.{column}" for column in _COLUMNS if column != "id")
        sql = (
            f"INSERT INTO snapshots ({', '.join(_COLUMNS)}) VALUES ({placeholders}) "
            f"ON CONFLICT(id) DO UPDATE SET {updates}"
        )
        try:
            connection.execute(sql, tuple(record[column] for column in _COLUMNS))
        except sqlite3.Error as exc:
            raise SnapshotStoreError(f"cannot update snapshot index: {exc}") from exc

    def _index_snapshot(self, snapshot: Snapshot) -> None:
        with self._lock:
            connection = self._connect()
            try:
                self._upsert(connection, _record_from_snapshot(snapshot))
                connection.commit()
            finally:
                connection.close()

    def _scan_disk(self) -> list[Snapshot]:
        if not self.root.is_dir():
            return []
        snapshots: list[Snapshot] = []
        try:
            entries = sorted(self.root.iterdir(), key=lambda entry: entry.name)
        except OSError:
            return []
        for entry in entries:
            if not entry.is_dir() or not SESSION_ID_RE.fullmatch(entry.name):
                continue
            if not (entry / "manifest.json").is_file():
                continue
            try:
                snapshot = load_snapshot(entry)
            except SnapshotError:
                continue
            if snapshot.id != entry.name:
                continue
            snapshots.append(snapshot)
        return snapshots

    def _sync_index(self) -> None:
        """Bring the SQLite rows in line with valid snapshot manifests on disk."""
        with self._lock:
            snapshots = self._scan_disk()
            if not snapshots and not self.db_path.is_file():
                return
            connection = self._connect()
            try:
                existing = {
                    row["id"] for row in connection.execute("SELECT id FROM snapshots").fetchall()
                }
                seen: set[str] = set()
                for snapshot in snapshots:
                    self._upsert(connection, _record_from_snapshot(snapshot))
                    seen.add(snapshot.id)
                stale = existing - seen
                for snapshot_id in stale:
                    connection.execute("DELETE FROM snapshots WHERE id = ?", (snapshot_id,))
                connection.commit()
            finally:
                connection.close()

    # ---- public API -------------------------------------------------------
    def save(
        self,
        session: str | Path,
        *,
        label: str | None | object = ...,
    ) -> Snapshot:
        """Save a session as a snapshot and index it.

        ``session`` may be a session id under this store's root or a path to a session
        directory. An external session directory is copied into ``<root>/<id>/`` so
        every indexed snapshot lives under the store root.
        """
        with self._lock:
            if isinstance(session, str) and SESSION_ID_RE.fullmatch(session):
                source = self._snapshot_dir(session)
            else:
                source = Path(session)
            if not (source / "session.json").is_file():
                raise SnapshotNotFound(str(session))
            if source.resolve().parent == self.root.resolve():
                destination = source
            else:
                try:
                    raw = json.loads((source / "session.json").read_text(encoding="utf-8"))
                    manifest = validate_c5_manifest(raw)
                except (OSError, json.JSONDecodeError, ManifestError) as exc:
                    raise SnapshotError(f"invalid session manifest in {source}: {exc}") from exc
                destination = self.root / manifest["id"]
            snapshot = save_snapshot(source, out_dir=destination, label=label)
            if snapshot.root.name != snapshot.id:
                raise SnapshotStoreError(
                    f"snapshot directory {snapshot.root.name!r} does not match id {snapshot.id!r}"
                )
            self._index_snapshot(snapshot)
            self.prune()
            return snapshot

    def load(self, snapshot_id: str) -> Snapshot:
        with self._lock:
            snapshot_dir = self._snapshot_dir(snapshot_id)
            if not snapshot_dir.is_dir():
                raise SnapshotNotFound(snapshot_id)
            snapshot = load_snapshot(snapshot_dir)
            if snapshot.id != snapshot_id:
                raise SnapshotStoreError(
                    f"snapshot manifest id {snapshot.id!r} does not match {snapshot_id!r}"
                )
            self._index_snapshot(snapshot)
            return snapshot

    def list_snapshots(self, *, label: str | None = None) -> list[dict[str, Any]]:
        if label not in LABELS:
            raise ValueError("label must be null, 'A' or 'B'")
        with self._lock:
            self._sync_index()
            if not self.db_path.is_file():
                return []
            connection = self._connect()
            try:
                if label is None:
                    rows = connection.execute(
                        "SELECT * FROM snapshots ORDER BY captured_at DESC, id DESC"
                    ).fetchall()
                else:
                    rows = connection.execute(
                        "SELECT * FROM snapshots WHERE label = ? "
                        "ORDER BY captured_at DESC, id DESC",
                        (label,),
                    ).fetchall()
            except sqlite3.Error as exc:
                raise SnapshotStoreError(f"cannot query snapshot index: {exc}") from exc
            finally:
                connection.close()
            return [_row_to_dict(row) for row in rows]

    def label(self, snapshot_id: str, label: str | None) -> Snapshot:
        if label not in LABELS:
            raise ValueError("label must be null, 'A' or 'B'")
        with self._lock:
            snapshot_dir = self._snapshot_dir(snapshot_id)
            if not (snapshot_dir / "manifest.json").is_file():
                raise SnapshotNotFound(snapshot_id)
            snapshot = update_snapshot_label(snapshot_dir, label)
            if snapshot.id != snapshot_id:
                raise SnapshotStoreError(
                    f"snapshot manifest id {snapshot.id!r} does not match {snapshot_id!r}"
                )
            self._index_snapshot(snapshot)
            return snapshot

    def delete(self, snapshot_id: str, *, missing_ok: bool = False) -> None:
        with self._lock:
            snapshot_dir = self._snapshot_dir(snapshot_id)
            existed = snapshot_dir.exists()
            if existed:
                try:
                    shutil.rmtree(snapshot_dir)
                except OSError as exc:
                    raise SnapshotStoreError(
                        f"cannot remove snapshot directory {snapshot_dir}: {exc}"
                    ) from exc
            had_row = False
            if self.db_path.is_file():
                connection = self._connect()
                try:
                    cursor = connection.execute(
                        "DELETE FROM snapshots WHERE id = ?", (snapshot_id,)
                    )
                    had_row = cursor.rowcount > 0
                    connection.commit()
                except sqlite3.Error as exc:
                    raise SnapshotStoreError(f"cannot update snapshot index: {exc}") from exc
                finally:
                    connection.close()
            if not existed and not had_row and not missing_ok:
                raise SnapshotNotFound(snapshot_id)

    def forget(self, snapshot_id: str) -> None:
        """Remove an index row without touching files (used when a session is deleted)."""
        with self._lock:
            if not self.db_path.is_file():
                return
            connection = self._connect()
            try:
                connection.execute("DELETE FROM snapshots WHERE id = ?", (snapshot_id,))
                connection.commit()
            except sqlite3.Error as exc:
                raise SnapshotStoreError(f"cannot update snapshot index: {exc}") from exc
            finally:
                connection.close()

    def prune(self, keep_n: int | None = None) -> list[str]:
        """Delete the oldest snapshots beyond ``keep_n`` (default: store limit)."""
        limit = self.max_snapshots if keep_n is None else keep_n
        if limit is None:
            return []
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("keep_n must be a positive integer or None")
        with self._lock:
            self._sync_index()
            if not self.db_path.is_file():
                return []
            connection = self._connect()
            try:
                rows = connection.execute(
                    "SELECT id FROM snapshots ORDER BY captured_at DESC, id DESC"
                ).fetchall()
            except sqlite3.Error as exc:
                raise SnapshotStoreError(f"cannot query snapshot index: {exc}") from exc
            finally:
                connection.close()
            removed: list[str] = []
            for row in rows[limit:]:
                snapshot_id = row["id"]
                self.delete(snapshot_id, missing_ok=True)
                removed.append(snapshot_id)
            return removed

    def rebuild_index(self) -> int:
        """Drop and rebuild all index rows from manifests on disk; return count."""
        with self._lock:
            if not self.root.is_dir():
                return 0
            snapshots = self._scan_disk()
            connection = self._connect()
            try:
                connection.execute("DELETE FROM snapshots")
                for snapshot in snapshots:
                    self._upsert(connection, _record_from_snapshot(snapshot))
                connection.commit()
            except sqlite3.Error as exc:
                raise SnapshotStoreError(f"cannot rebuild snapshot index: {exc}") from exc
            finally:
                connection.close()
            return len(snapshots)
