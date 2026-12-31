"""Durable snapshots for differential profiling (T3.1).

A snapshot is a self-contained directory under ``runs/<id>/`` with:

* ``manifest.json`` - a C5-compatible manifest describing the capture (with the
  additive snapshot fields written by this module);
* ``folded.txt`` - the session's C2 folded chunks merged into one canonical file;
* ``samples.bin`` - the binary profile required by the stdlib diff (ADR-004).

The original producer files (``session.json``, ``chunks/``, ``samples.bin``) stay
untouched. ``save_snapshot`` validates the producer's C5 ``session.json``, validates
every C2 folded line while merging chunks, computes checksums, and writes the snapshot
files atomically. ``load_snapshot`` validates the snapshot manifest against the same
C5 rules and returns a read-only handle for the diff engine and replay history.

Layer: ``pulse.engine`` (C0). Imports only other engine modules, never the agent.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pulse.engine.folded import FoldedParseError, parse_file, parse_line
from pulse.engine.tree import TreeNode, build_tree

SESSION_ID_RE = re.compile(r"^s_\d{8}T\d{6}_\d+$")
MODES = ("wall", "cpu", "gil", "exception")
ASYNC_MODES = ("running", "all")
LABELS = (None, "A", "B")

SNAPSHOT_VERSION = 1
MANIFEST_NAME = "manifest.json"
FOLDED_NAME = "folded.txt"
BINARY_NAME = "samples.bin"

_REQUIRED_C5_FIELDS = (
    "id",
    "pid",
    "captured_at",
    "duration_s",
    "rate_hz",
    "mode",
    "async_aware",
    "async_mode",
    "total_samples",
    "folded",
    "binary",
    "git_sha",
    "host",
    "python_version",
)


class SnapshotError(RuntimeError):
    """A snapshot cannot be saved, loaded, or validated."""


class ManifestError(SnapshotError):
    """A C5 manifest violates the frozen contract."""


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_c5_manifest(raw: object) -> dict[str, Any]:
    """Validate a C5 manifest and return a normalized copy.

    Additive fields (``fallback``, ``blocker``, ``blocker_threshold_ms``, ``load``,
    ``status``) may be absent and default to their documented values. Unknown keys are
    preserved so consumers keep honouring the contract's additive-fields rule.
    """
    if not isinstance(raw, dict):
        raise ManifestError("manifest must be a JSON object")
    missing = [field for field in _REQUIRED_C5_FIELDS if field not in raw]
    if missing:
        raise ManifestError(f"manifest is missing C5 field(s): {', '.join(missing)}")

    data = dict(raw)
    data.setdefault("label", None)
    data.setdefault("fallback", False)
    data.setdefault("blocker", False)
    data.setdefault("blocker_threshold_ms", None)
    data.setdefault("load", None)
    data.setdefault("status", "created")

    session_id = data["id"]
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise ManifestError(f"invalid session id: {session_id!r}")

    if data["label"] not in LABELS:
        raise ManifestError("label must be null, 'A' or 'B'")

    if not _is_int(data["pid"]) or data["pid"] <= 0:
        raise ManifestError("pid must be a positive integer")

    captured_at = data["captured_at"]
    if not isinstance(captured_at, str) or not captured_at.strip():
        raise ManifestError("captured_at must be a non-empty string")

    if not _is_number(data["duration_s"]) or not math.isfinite(data["duration_s"]):
        raise ManifestError("duration_s must be a finite number")
    if data["duration_s"] < 0:
        raise ManifestError("duration_s must be >= 0")

    if not _is_int(data["rate_hz"]) or data["rate_hz"] <= 0:
        raise ManifestError("rate_hz must be a positive integer")

    if data["mode"] not in MODES:
        raise ManifestError(f"mode must be one of {MODES}")

    if not isinstance(data["async_aware"], bool):
        raise ManifestError("async_aware must be a boolean")
    async_mode = data["async_mode"]
    if async_mode is not None and async_mode not in ASYNC_MODES:
        raise ManifestError(f"async_mode must be one of {ASYNC_MODES} or null")
    if data["async_aware"] and async_mode is None:
        raise ManifestError("async_mode cannot be null when async_aware is true")
    if not data["async_aware"] and async_mode is not None:
        raise ManifestError("async_mode must be null when async_aware is false")

    if not isinstance(data["fallback"], bool):
        raise ManifestError("fallback must be a boolean")
    if data["fallback"] and data["async_aware"]:
        raise ManifestError("fallback=true requires async_aware=false")

    if not isinstance(data["blocker"], bool):
        raise ManifestError("blocker must be a boolean")
    threshold = data["blocker_threshold_ms"]
    if data["blocker"]:
        if not _is_number(threshold) or not math.isfinite(threshold) or threshold <= 0:
            raise ManifestError("blocker_threshold_ms must be a positive finite number")
    elif threshold is not None:
        raise ManifestError("blocker_threshold_ms must be null when blocker is false")

    load = data["load"]
    if load is not None and (
        not isinstance(load, str) or not load.strip()
    ):
        raise ManifestError("load must be null or a non-empty string")

    if not _is_int(data["total_samples"]) or data["total_samples"] < 0:
        raise ManifestError("total_samples must be a non-negative integer")

    for field in ("folded", "binary"):
        if not isinstance(data[field], str) or not data[field]:
            raise ManifestError(f"{field} must be a non-empty string")

    for field in ("git_sha", "host", "python_version"):
        if not isinstance(data[field], str):
            raise ManifestError(f"{field} must be a string")
    if not isinstance(data["status"], str) or not data["status"]:
        raise ManifestError("status must be a non-empty string")

    folded_total = data.get("folded_total")
    if folded_total is not None and (
        not _is_int(folded_total) or folded_total < 0
    ):
        raise ManifestError("folded_total must be a non-negative integer")

    version = data.get("snapshot_version")
    if version is not None and version != SNAPSHOT_VERSION:
        raise ManifestError(f"unsupported snapshot_version: {version!r}")

    return data


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    text = json.dumps(payload, indent=2) + "\n"
    try:
        temporary.write_text(text, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise SnapshotError(f"cannot write {path}: {exc}") from exc


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise SnapshotError(f"cannot hash {path}: {exc}") from exc
    return digest.hexdigest()


def _safe_child(root: Path, name: object) -> Path:
    if not isinstance(name, str) or not name:
        raise SnapshotError("snapshot path must be a non-empty string")
    candidate = Path(name)
    if candidate.is_absolute() or candidate.name != name or name in (".", ".."):
        raise SnapshotError(f"snapshot path must stay inside the snapshot directory: {name!r}")
    path = (root / candidate).resolve()
    if path.parent != root.resolve():
        raise SnapshotError(f"snapshot path escapes the snapshot directory: {name!r}")
    return path


def _aggregate_chunks(chunk_paths: Iterable[Path]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in chunk_paths:
        try:
            for frames, count in parse_file(path):
                stack = ";".join(frame.name for frame in frames)
                counts[stack] = counts.get(stack, 0) + count
        except FoldedParseError as exc:
            raise SnapshotError(f"invalid folded chunk: {exc}") from exc
        except OSError as exc:
            raise SnapshotError(f"cannot read folded chunk {path}: {exc}") from exc
    return counts


def _write_folded(path: Path, counts: dict[str, int]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("wb") as handle:
            for stack, count in sorted(counts.items(), key=lambda row: (-row[1], row[0])):
                line = f"{stack} {count}\n".encode("utf-8", errors="surrogatepass")
                handle.write(line)
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise SnapshotError(f"cannot write {path}: {exc}") from exc


def _copy_binary(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise SnapshotError(f"binary profile is missing: {source}")
    if source.resolve() == destination.resolve():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    try:
        shutil.copyfile(source, temporary)
        os.replace(temporary, destination)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise SnapshotError(f"cannot copy binary profile to {destination}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Read-only handle for one saved snapshot directory."""

    root: Path
    manifest: dict[str, Any]

    @property
    def id(self) -> str:
        return str(self.manifest["id"])

    @property
    def label(self) -> str | None:
        return self.manifest.get("label")

    @property
    def total_samples(self) -> int:
        return int(self.manifest["total_samples"])

    @property
    def folded_path(self) -> Path:
        return _safe_child(self.root, self.manifest["folded"])

    @property
    def binary_path(self) -> Path:
        return _safe_child(self.root, self.manifest["binary"])

    @property
    def manifest_path(self) -> Path:
        return self.root / MANIFEST_NAME

    def tree(self) -> TreeNode:
        """Fold the stored ``folded.txt`` into a raw C3 tree (tasks untouched)."""
        try:
            return build_tree(parse_file(self.folded_path))
        except FoldedParseError as exc:
            raise SnapshotError(f"invalid snapshot folded file: {exc}") from exc

    def folded_total(self) -> int:
        """Sum counts directly from ``folded.txt`` (a cheap integrity check)."""
        total = 0
        try:
            with self.folded_path.open("r", encoding="utf-8", errors="surrogatepass") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        _frames, count = parse_line(line)
                    except FoldedParseError as exc:
                        raise SnapshotError(f"invalid snapshot folded line: {exc}") from exc
                    total += count
        except OSError as exc:
            raise SnapshotError(f"cannot read {self.folded_path}: {exc}") from exc
        return total


def _session_chunks(session_dir: Path) -> list[Path]:
    chunk_dir = session_dir / "chunks"
    if not chunk_dir.is_dir():
        return []
    return sorted(chunk_dir.glob("*.folded"))


def _read_existing_label(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict) and payload.get("label") in ("A", "B"):
        return payload["label"]
    return None


def save_snapshot(
    session_dir: str | Path,
    *,
    out_dir: str | Path | None = None,
    label: str | None | object = ...,
) -> Snapshot:
    """Materialize a snapshot from a producer session directory.

    ``out_dir`` defaults to ``session_dir`` (the normal ``runs/<id>/`` layout), so the
    snapshot files live next to the C1 producer files. A different ``out_dir`` copies
    the binary too, which also lets tests or exports build standalone snapshots.
    """
    source_dir = Path(session_dir)
    destination = Path(out_dir) if out_dir is not None else source_dir
    manifest_path = source_dir / "session.json"
    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"cannot read session manifest {manifest_path}: {exc}") from exc
    source = validate_c5_manifest(raw_manifest)

    existing_label = _read_existing_label(destination / MANIFEST_NAME)
    if label is ...:
        effective_label = existing_label if existing_label is not None else source["label"]
    else:
        if label not in LABELS:
            raise SnapshotError("label must be null, 'A' or 'B'")
        effective_label = label

    counts = _aggregate_chunks(_session_chunks(source_dir))
    folded_total = sum(counts.values())
    # A single sampling interval can contain several stacks (one per active thread
    # or async task), so folded counts are >= the C5 `total_samples` interval count.
    # Keep `total_samples` as the producer's value and record the stack total separately.
    if source["total_samples"] == 0 and folded_total > 0:
        raise SnapshotError(
            "session manifest total_samples=0 but folded chunks contain stacks: "
            f"folded={folded_total}"
        )

    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SnapshotError(f"cannot create snapshot directory {destination}: {exc}") from exc

    folded_path = destination / FOLDED_NAME
    binary_path = destination / BINARY_NAME
    _write_folded(folded_path, counts)
    _copy_binary(source_dir / "samples.bin", binary_path)

    try:
        folded_bytes = folded_path.stat().st_size
        binary_bytes = binary_path.stat().st_size
    except OSError as exc:
        raise SnapshotError(f"cannot stat snapshot files in {destination}: {exc}") from exc

    manifest = dict(source)
    manifest.update(
        {
            "label": effective_label,
            "folded": FOLDED_NAME,
            "binary": BINARY_NAME,
            "total_samples": source["total_samples"],
            "folded_total": folded_total,
            "snapshot_version": SNAPSHOT_VERSION,
            "source_session": source["id"],
            "saved_at": _utc_now(),
            "folded_sha256": _sha256(folded_path),
            "binary_sha256": _sha256(binary_path),
            "folded_bytes": folded_bytes,
            "binary_bytes": binary_bytes,
            "folded_lines": len(counts),
        }
    )
    # Validate what we are about to write so a bad source field never lands on disk.
    manifest = validate_c5_manifest(manifest)
    _atomic_write_json(destination / MANIFEST_NAME, manifest)
    return Snapshot(root=destination, manifest=manifest)


def load_snapshot(snapshot_dir: str | Path, *, verify: bool = False) -> Snapshot:
    """Load and validate a snapshot directory.

    Checks manifest shape (C5), file presence and recorded sizes. With ``verify=True``
    it also re-hashes both artifacts and checks that the folded total matches the
    manifest; normal loads intentionally avoid re-reading a multi-million-line folded
    file.
    """
    root = Path(snapshot_dir)
    manifest_path = root / MANIFEST_NAME
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"cannot read snapshot manifest {manifest_path}: {exc}") from exc
    manifest = validate_c5_manifest(raw)

    folded_path = _safe_child(root, manifest["folded"])
    binary_path = _safe_child(root, manifest["binary"])
    if not folded_path.is_file():
        raise SnapshotError(f"snapshot folded file is missing: {folded_path}")
    if not binary_path.is_file():
        raise SnapshotError(f"snapshot binary file is missing: {binary_path}")

    for field, path in (("folded_bytes", folded_path), ("binary_bytes", binary_path)):
        recorded = manifest.get(field)
        if recorded is not None:
            if not _is_int(recorded) or recorded < 0:
                raise SnapshotError(f"{field} must be a non-negative integer")
            try:
                actual = path.stat().st_size
            except OSError as exc:
                raise SnapshotError(f"cannot stat {path}: {exc}") from exc
            if actual != recorded:
                raise SnapshotError(
                    f"{path.name} size mismatch: manifest={recorded}, actual={actual}"
                )

    snapshot = Snapshot(root=root, manifest=manifest)
    if verify:
        for field, path in (
            ("folded_sha256", folded_path),
            ("binary_sha256", binary_path),
        ):
            recorded_hash = manifest.get(field)
            if recorded_hash is not None and _sha256(path) != recorded_hash:
                raise SnapshotError(f"{path.name} checksum mismatch")
        actual_total = snapshot.folded_total()
        recorded_total = manifest.get("folded_total", snapshot.total_samples)
        if actual_total != recorded_total:
            raise SnapshotError(
                "folded total does not match manifest folded_total: "
                f"folded={actual_total}, manifest={recorded_total}"
            )
    return snapshot


def update_snapshot_label(snapshot_dir: str | Path, label: str | None) -> Snapshot:
    """Persist a new A/B label into ``manifest.json`` and return the reloaded snapshot."""
    if label not in LABELS:
        raise SnapshotError("label must be null, 'A' or 'B'")
    snapshot = load_snapshot(snapshot_dir)
    manifest = dict(snapshot.manifest)
    manifest["label"] = label
    manifest = validate_c5_manifest(manifest)
    _atomic_write_json(snapshot.root / MANIFEST_NAME, manifest)
    return load_snapshot(snapshot.root)
