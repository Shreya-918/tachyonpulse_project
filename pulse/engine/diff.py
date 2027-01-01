"""Differential profiling engine for two snapshots (T3.2).

The diff reads the **binary** profile of each snapshot through the stdlib
``profiling.sampling.binary_reader.BinaryReader``. That is deliberate:

* collapsed/folded output stores only ``os.path.basename(file)`` and line numbers;
* the binary reader keeps the full source path and function qualname;
* matching on full file + function means a blank line or moved source line cannot
  invent a regression, and thread ids/task markers never split a function.

Each thread's leaf frame is one *self* sample. Functions are compared by their share
of all self samples (``self / total_self``) so a longer capture does not look like a
regression just because it has more raw samples.

The noise floor is an absolute self-share delta. It can be calibrated from separate
A/A captures of the same build and load (:func:`calibrate_noise_floor`), supplied
explicitly, or left at :data:`DEFAULT_NOISE_FLOOR` (measured from real separate A/A
captures; see ``docs/decisions.md`` ADR-015). Self-diffing one capture is only an
arithmetic check (every delta must be zero); it cannot measure sampling noise.

Only thread captures are supported for now. Async-aware captures are rejected with a
clear error: our wrapped async binaries carry async task markers rather than
thread-only stacks. (T3.1 does save ``samples.bin`` for async sessions because the
sampler wraps async stacks for the binary writer, so the manifest flag and the binary
markers are both checked here.)

Layer: ``pulse.engine`` (C0). Imports only engine modules and the Python 3.15
stdlib profiling reader; never imports ``pulse.agent`` or ``pulse.server``.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from profiling.sampling.binary_reader import BinaryReader
from profiling.sampling.constants import PROFILING_MODE_NAMES
from typing import Any

from pulse.engine.snapshot import Snapshot, SnapshotError, load_snapshot

# Conservative default: the largest absolute per-function self-share delta measured
# between separate real A/A captures of the same build and load (see ADR-015).
# Calibrate a value for another environment with --aa-baseline/--aa-current (or
# override with --noise-floor).
DEFAULT_NOISE_FLOOR = 0.03339601475923533
DEFAULT_NOISE_FLOOR_SOURCE = "measured A/A default (ADR-015)"

# Mirror the stdlib collapsed collector: internal profiler helper frames are hidden.
_INTERNAL_FRAME_SUFFIXES = ("_sync_coordinator.py",)


class DiffError(RuntimeError):
    """A diff or noise-floor calibration could not be computed."""


class UnsupportedCaptureError(DiffError):
    """The capture kind is not supported by the differential engine yet."""


class IncompatibleCaptureError(DiffError):
    """The two captures cannot be compared (settings or load differ)."""


@dataclass(frozen=True, slots=True)
class FrameKey:
    """Function identity used for matching: full source path + function only."""

    file: str
    function: str

    @property
    def label(self) -> str:
        return f"{self.file}:{self.function}"


@dataclass(slots=True)
class _BinaryProfile:
    info: dict[str, Any]
    total_self: int
    self_samples: dict[FrameKey, int]
    line_samples: dict[FrameKey, dict[int, int]]
    stacks: dict[tuple[FrameKey, ...], int]


def _as_text(value: object) -> str:
    return value if isinstance(value, str) else str(value)


def _frame_line(frame: Any) -> int | None:
    location = getattr(frame, "location", None)
    if isinstance(location, (tuple, list)) and location:
        value = location[0]
    elif isinstance(location, int) and not isinstance(location, bool):
        value = location
    else:
        value = getattr(location, "lineno", None)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _is_internal_frame(frame: Any) -> bool:
    filename = getattr(frame, "filename", "")
    return isinstance(filename, str) and filename.endswith(_INTERNAL_FRAME_SUFFIXES)


def _has_async_marker(frames: list[Any]) -> bool:
    for frame in frames:
        if _as_text(getattr(frame, "filename", "")) == "<task>":
            return True
    return False


class _ProfileCollector:
    """Replay collector that keeps full paths and counts thread-leaf self samples."""

    def __init__(self) -> None:
        self.total_self = 0
        self.self_samples: dict[FrameKey, int] = defaultdict(int)
        self.line_samples: dict[FrameKey, dict[int, int]] = defaultdict(
            lambda: defaultdict(int)
        )
        self.stacks: dict[tuple[FrameKey, ...], int] = defaultdict(int)

    def collect(self, stack_frames: Any, timestamps_us: Any = None) -> None:
        if stack_frames and hasattr(stack_frames[0], "awaited_by"):
            raise UnsupportedCaptureError(
                "async-aware captures are not supported by diff yet "
                "(thread captures only)"
            )
        weight = len(timestamps_us) if timestamps_us else 1
        if weight <= 0:
            return

        for interpreter in stack_frames:
            for thread in getattr(interpreter, "threads", ()):
                raw_frames = list(thread.frame_info)
                if _has_async_marker(raw_frames):
                    raise UnsupportedCaptureError(
                        "async-aware captures are not supported by diff yet "
                        "(thread captures only): binary contains async task markers"
                    )
                frames = [frame for frame in raw_frames if not _is_internal_frame(frame)]
                if not frames:
                    continue
                # Binary FrameInfo lists are leaf -> root (unwinder order); reverse
                # them for the root -> leaf C3 tree path, keeping the leaf for self.
                leaf = frames[0]
                key = FrameKey(
                    _as_text(getattr(leaf, "filename", "")),
                    _as_text(getattr(leaf, "funcname", "")),
                )
                stack = tuple(
                    FrameKey(
                        _as_text(getattr(frame, "filename", "")),
                        _as_text(getattr(frame, "funcname", "")),
                    )
                    for frame in reversed(frames)
                )
                self.self_samples[key] += weight
                line = _frame_line(leaf)
                if line is not None:
                    self.line_samples[key][line] += weight
                self.stacks[stack] += weight
                self.total_self += weight

    def collect_failed_sample(self) -> None:
        return None


def _read_binary_profile(path: Path) -> _BinaryProfile:
    collector = _ProfileCollector()
    try:
        with BinaryReader(str(path)) as reader:
            info = reader.get_info()
            replayed = reader.replay_samples(collector)
    except UnsupportedCaptureError:
        raise
    except Exception as exc:
        raise DiffError(f"cannot read binary profile {path}: {exc}") from exc

    if not isinstance(info, dict):
        raise DiffError(f"binary profile {path} returned invalid metadata")
    if isinstance(replayed, bool) or not isinstance(replayed, int):
        raise DiffError(f"binary profile {path} returned invalid replay count {replayed!r}")
    sample_count = info.get("sample_count")
    if sample_count is not None and (
        isinstance(sample_count, bool)
        or not isinstance(sample_count, int)
        or sample_count != replayed
    ):
        raise DiffError(
            f"binary profile {path} is inconsistent: header has {sample_count!r} "
            f"samples but replay produced {replayed}"
        )
    if (
        collector.total_self <= 0
        or sum(collector.self_samples.values()) != collector.total_self
        or sum(collector.stacks.values()) != collector.total_self
    ):
        raise DiffError(f"binary profile {path} contains no usable self samples")
    return _BinaryProfile(
        info=info,
        total_self=collector.total_self,
        self_samples=dict(collector.self_samples),
        line_samples={
            key: dict(lines) for key, lines in collector.line_samples.items()
        },
        stacks=dict(collector.stacks),
    )


def _open_snapshot(path: str | Path) -> Snapshot:
    root = Path(path)
    if not (root / "manifest.json").is_file():
        raise DiffError(
            f"{root} is not a snapshot directory (manifest.json is missing); "
            "capture with pulse attach/stream or save a T3.1 snapshot first"
        )
    try:
        return load_snapshot(root)
    except SnapshotError as exc:
        raise DiffError(str(exc)) from exc


def _reject_async(snapshot: Snapshot, role: str) -> None:
    manifest = snapshot.manifest
    if manifest.get("async_aware") or manifest.get("async_mode") is not None:
        raise UnsupportedCaptureError(
            "async-aware captures are not supported by diff yet (thread captures only): "
            f"{role} {snapshot.id} has async_aware=true/async_mode="
            f"{manifest.get('async_mode')!r}"
        )


def _comparability_differences(
    baseline: dict[str, Any], current: dict[str, Any]
) -> list[str]:
    differences: list[str] = []
    checks = (
        ("mode", baseline.get("mode"), current.get("mode")),
        ("rate_hz", baseline.get("rate_hz"), current.get("rate_hz")),
        ("async_aware", baseline.get("async_aware"), current.get("async_aware")),
        ("async_mode", baseline.get("async_mode"), current.get("async_mode")),
        ("fallback", bool(baseline.get("fallback")), bool(current.get("fallback"))),
        (
            "python_version",
            baseline.get("python_version"),
            current.get("python_version"),
        ),
        ("load", baseline.get("load"), current.get("load")),
        ("blocker", bool(baseline.get("blocker")), bool(current.get("blocker"))),
        (
            "blocker_threshold_ms",
            baseline.get("blocker_threshold_ms"),
            current.get("blocker_threshold_ms"),
        ),
    )
    for name, left, right in checks:
        if left != right:
            differences.append(
                f"{name} differs (baseline={left!r}, current={right!r})"
            )
    return differences


def _check_comparable(baseline: Snapshot, current: Snapshot) -> None:
    differences = _comparability_differences(baseline.manifest, current.manifest)
    if differences:
        raise IncompatibleCaptureError(
            "captures are not comparable: " + "; ".join(differences)
        )


def _python_version_text(info: dict[str, Any]) -> str | None:
    version = info.get("python_version")
    if isinstance(version, (tuple, list)) and version:
        return ".".join(str(part) for part in version)
    if isinstance(version, str) and version:
        return version
    return None


def _binary_mode_name(info: dict[str, Any]) -> str | None:
    mode = info.get("mode")
    if mode is None or isinstance(mode, bool):
        return None
    try:
        return PROFILING_MODE_NAMES.get(int(mode))
    except (TypeError, ValueError):
        return None


def _check_binary_comparability(
    baseline: Snapshot,
    current: Snapshot,
    baseline_profile: _BinaryProfile,
    current_profile: _BinaryProfile,
) -> None:
    differences: list[str] = []
    base_info = baseline_profile.info
    cur_info = current_profile.info
    for name, left, right in (
        ("binary mode", base_info.get("mode"), cur_info.get("mode")),
        (
            "sample_interval_us",
            base_info.get("sample_interval_us"),
            cur_info.get("sample_interval_us"),
        ),
        (
            "capture_config",
            base_info.get("capture_config"),
            cur_info.get("capture_config"),
        ),
    ):
        if left != right:
            differences.append(f"{name} differs (baseline={left!r}, current={right!r})")

    for role, snapshot, profile in (
        ("baseline", baseline, baseline_profile),
        ("current", current, current_profile),
    ):
        binary_mode = _binary_mode_name(profile.info)
        if binary_mode is not None and binary_mode != snapshot.manifest.get("mode"):
            differences.append(
                f"{role} binary mode {binary_mode!r} does not match manifest mode "
                f"{snapshot.manifest.get('mode')!r}"
            )
        binary_python = _python_version_text(profile.info)
        if binary_python is not None and binary_python != snapshot.manifest.get(
            "python_version"
        ):
            differences.append(
                f"{role} binary python_version {binary_python!r} does not match "
                f"manifest {snapshot.manifest.get('python_version')!r}"
            )
    if differences:
        raise IncompatibleCaptureError(
            "captures are not comparable: " + "; ".join(differences)
        )


def _representative_line(line_counts: dict[int, int] | None) -> int | None:
    if not line_counts:
        return None
    # Most frequent line; ties pick the smallest line number deterministically.
    return min(line_counts.items(), key=lambda item: (-item[1], item[0]))[0]


@dataclass(frozen=True, slots=True)
class FunctionDelta:
    """One function row in the diff table. Shares are fractions in [0, 1]."""

    file: str
    function: str
    line: int | None
    baseline_line: int | None
    current_line: int | None
    baseline_samples: int
    current_samples: int
    baseline_share: float
    current_share: float
    delta_share: float
    significant: bool
    kind: str
    presence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "function": self.function,
            "line": self.line,
            "baseline_line": self.baseline_line,
            "current_line": self.current_line,
            "baseline_samples": self.baseline_samples,
            "current_samples": self.current_samples,
            "baseline_share": self.baseline_share,
            "current_share": self.current_share,
            "delta_share": self.delta_share,
            "significant": self.significant,
            "kind": self.kind,
            "presence": self.presence,
        }


def _share_table(
    baseline_profile: _BinaryProfile,
    current_profile: _BinaryProfile,
    noise_floor: float,
) -> list[FunctionDelta]:
    base_total = baseline_profile.total_self
    cur_total = current_profile.total_self
    keys = set(baseline_profile.self_samples) | set(current_profile.self_samples)
    rows: list[FunctionDelta] = []
    for key in keys:
        base_count = baseline_profile.self_samples.get(key, 0)
        cur_count = current_profile.self_samples.get(key, 0)
        base_share = base_count / base_total
        cur_share = cur_count / cur_total
        delta_share = cur_share - base_share
        significant = abs(delta_share) > noise_floor
        if significant and delta_share > 0:
            kind = "regression"
        elif significant and delta_share < 0:
            kind = "improvement"
        else:
            kind = "unchanged"
        base_line = _representative_line(baseline_profile.line_samples.get(key))
        cur_line = _representative_line(current_profile.line_samples.get(key))
        if base_count == 0:
            presence = "added"
        elif cur_count == 0:
            presence = "removed"
        else:
            presence = "present"
        rows.append(
            FunctionDelta(
                file=key.file,
                function=key.function,
                line=cur_line if cur_line is not None else base_line,
                baseline_line=base_line,
                current_line=cur_line,
                baseline_samples=base_count,
                current_samples=cur_count,
                baseline_share=base_share,
                current_share=cur_share,
                delta_share=delta_share,
                significant=significant,
                kind=kind,
                presence=presence,
            )
        )
    rows.sort(
        key=lambda row: (
            -abs(row.delta_share),
            -row.delta_share,
            row.file,
            row.function,
        )
    )
    return rows


@dataclass(slots=True)
class _DiffNode:
    baseline_count: int = 0
    current_count: int = 0
    children: dict[FrameKey, _DiffNode] = field(default_factory=dict)


def _insert_stacks(
    root: _DiffNode,
    stacks: dict[tuple[FrameKey, ...], int],
    *,
    baseline: bool,
) -> None:
    for stack, count in stacks.items():
        node = root
        if baseline:
            node.baseline_count += count
        else:
            node.current_count += count
        for key in stack:
            child = node.children.get(key)
            if child is None:
                child = _DiffNode()
                node.children[key] = child
            if baseline:
                child.baseline_count += count
            else:
                child.current_count += count
            node = child


def _tree_children(
    node: _DiffNode,
    baseline_total: int,
    current_total: int,
    line_map: dict[FrameKey, int | None],
    function_map: dict[FrameKey, FunctionDelta],
) -> list[dict[str, Any]]:
    children: list[dict[str, Any]] = []
    for key, child in node.children.items():
        base_share = child.baseline_count / baseline_total
        cur_share = child.current_count / current_total
        row = function_map.get(key)
        # Inclusive shares drive node width; self shares drive colour/classification.
        self_baseline = row.baseline_share if row is not None else 0.0
        self_current = row.current_share if row is not None else 0.0
        item: dict[str, Any] = {
            "name": key.label,
            "value": child.current_count,
            "baseline": base_share,
            "current": cur_share,
            "delta": child.current_count - child.baseline_count,
            "delta_share": cur_share - base_share,
            "self_baseline": self_baseline,
            "self_current": self_current,
            "self_delta_share": self_current - self_baseline,
            "kind": row.kind if row is not None else "unchanged",
            "line": line_map.get(key),
            "children": _tree_children(
                child,
                baseline_total,
                current_total,
                line_map,
                function_map,
            ),
        }
        children.append(item)
    children.sort(key=lambda item: (-int(item["value"]), str(item["name"])))
    return children


def _line_map(
    baseline_profile: _BinaryProfile,
    current_profile: _BinaryProfile,
) -> dict[FrameKey, int | None]:
    keys = set(baseline_profile.line_samples) | set(current_profile.line_samples)
    lines: dict[FrameKey, int | None] = {}
    for key in keys:
        current_line = _representative_line(current_profile.line_samples.get(key))
        lines[key] = (
            current_line
            if current_line is not None
            else _representative_line(baseline_profile.line_samples.get(key))
        )
    return lines


def _build_diff_tree(
    baseline_profile: _BinaryProfile,
    current_profile: _BinaryProfile,
    function_map: dict[FrameKey, FunctionDelta],
) -> dict[str, Any]:
    root = _DiffNode()
    _insert_stacks(root, baseline_profile.stacks, baseline=True)
    _insert_stacks(root, current_profile.stacks, baseline=False)
    if root.baseline_count != baseline_profile.total_self:
        raise DiffError(
            "baseline stack total does not match self-sample total: "
            f"{root.baseline_count} != {baseline_profile.total_self}"
        )
    if root.current_count != current_profile.total_self:
        raise DiffError(
            "current stack total does not match self-sample total: "
            f"{root.current_count} != {current_profile.total_self}"
        )
    lines = _line_map(baseline_profile, current_profile)
    return {
        "name": "root",
        "value": root.current_count,
        "baseline": 1.0,
        "current": 1.0,
        "delta": root.current_count - root.baseline_count,
        "delta_share": 0.0,
        "self_baseline": 1.0,
        "self_current": 1.0,
        "self_delta_share": 0.0,
        "kind": "unchanged",
        "children": _tree_children(
            root,
            baseline_profile.total_self,
            current_profile.total_self,
            lines,
            function_map,
        ),
    }


@dataclass(frozen=True, slots=True)
class NoiseFloor:
    """Result of calibrating a share threshold from separate A/A captures."""

    threshold: float
    baseline_id: str
    current_id: str
    functions_compared: int
    nonzero_changes: int
    max_function: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "threshold": self.threshold,
            "baseline_id": self.baseline_id,
            "current_id": self.current_id,
            "functions_compared": self.functions_compared,
            "nonzero_changes": self.nonzero_changes,
            "max_function": self.max_function,
        }


@dataclass(frozen=True, slots=True)
class DiffResult:
    """Complete differential result: function table, ranking and C3 diff tree."""

    baseline: dict[str, Any]
    current: dict[str, Any]
    total_self_samples: dict[str, int]
    noise_floor: float
    noise_floor_source: str
    functions: list[FunctionDelta]
    regressions: list[FunctionDelta]
    improvements: list[FunctionDelta]
    unchanged: list[FunctionDelta]
    tree: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline": self.baseline,
            "current": self.current,
            "total_self_samples": self.total_self_samples,
            "noise_floor": self.noise_floor,
            "noise_floor_source": self.noise_floor_source,
            "functions": [row.to_dict() for row in self.functions],
            "regressions": [row.to_dict() for row in self.regressions],
            "improvements": [row.to_dict() for row in self.improvements],
            "unchanged": [row.to_dict() for row in self.unchanged],
            "tree": self.tree,
        }


def _validate_noise_floor(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DiffError(
            f"noise floor must be a finite non-negative number, got {value!r}"
        )
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise DiffError(
            f"noise floor must be a finite non-negative number, got {value!r}"
        )
    return number


def _capture_summary(snapshot: Snapshot, total_self: int) -> dict[str, Any]:
    manifest = snapshot.manifest
    return {
        "id": snapshot.id,
        "label": manifest.get("label"),
        "mode": manifest.get("mode"),
        "rate_hz": manifest.get("rate_hz"),
        "duration_s": manifest.get("duration_s"),
        "python_version": manifest.get("python_version"),
        "load": manifest.get("load"),
        "git_sha": manifest.get("git_sha"),
        "async_aware": manifest.get("async_aware"),
        "async_mode": manifest.get("async_mode"),
        "fallback": bool(manifest.get("fallback")),
        "blocker": bool(manifest.get("blocker")),
        "blocker_threshold_ms": manifest.get("blocker_threshold_ms"),
        "total_samples": manifest.get("total_samples"),
        "self_samples": total_self,
    }


def _open_comparable_pair(
    baseline: str | Path, current: str | Path
) -> tuple[Snapshot, Snapshot]:
    baseline_snapshot = _open_snapshot(baseline)
    current_snapshot = _open_snapshot(current)
    _reject_async(baseline_snapshot, "baseline")
    _reject_async(current_snapshot, "current")
    _check_comparable(baseline_snapshot, current_snapshot)
    return baseline_snapshot, current_snapshot


def _read_pair_profiles(
    baseline_snapshot: Snapshot, current_snapshot: Snapshot
) -> tuple[_BinaryProfile, _BinaryProfile]:
    baseline_profile = _read_binary_profile(baseline_snapshot.binary_path)
    current_profile = _read_binary_profile(current_snapshot.binary_path)
    _check_binary_comparability(
        baseline_snapshot,
        current_snapshot,
        baseline_profile,
        current_profile,
    )
    return baseline_profile, current_profile


def calibrate_noise_floor(
    aa_baseline: str | Path,
    aa_current: str | Path,
    *,
    reference: tuple[str | Path, str | Path] | None = None,
) -> NoiseFloor:
    """Measure a share threshold from two separate A/A captures.

    The captures must be comparable (same mode, rate, async setting, Python version
    and load) and come from the same build (equal, non-empty ``git_sha``). The
    threshold is the largest absolute per-function self-share difference observed
    between them. Passing the same snapshot twice is rejected: self-diff only checks
    arithmetic and cannot measure sampling noise.

    ``reference`` optionally names the baseline/current pair that will be diffed;
    when given, the A/A captures must also be comparable to that pair so a threshold
    measured under a different load or sampling configuration is rejected.
    """
    baseline, current = _open_comparable_pair(aa_baseline, aa_current)
    if (
        baseline.id == current.id
        or baseline.root.resolve() == current.root.resolve()
        or baseline.binary_path.resolve() == current.binary_path.resolve()
    ):
        raise DiffError(
            "A/A noise calibration requires two separate captures of the same build "
            f"and load (got {baseline.id!r} twice); self-diff only proves arithmetic"
        )
    base_hash = baseline.manifest.get("binary_sha256")
    cur_hash = current.manifest.get("binary_sha256")
    if isinstance(base_hash, str) and isinstance(cur_hash, str) and base_hash == cur_hash:
        raise DiffError(
            "A/A noise calibration requires two separate captures of the same build "
            "and load (both snapshots contain the same binary profile); "
            "self-diff only proves arithmetic"
        )
    base_sha = baseline.manifest.get("git_sha")
    cur_sha = current.manifest.get("git_sha")
    if not isinstance(base_sha, str) or not base_sha or base_sha != cur_sha:
        raise IncompatibleCaptureError(
            "A/A noise calibration requires the same build: git_sha differs or is "
            f"empty (baseline={base_sha!r}, current={cur_sha!r})"
        )
    if reference is not None:
        if not isinstance(reference, tuple) or len(reference) != 2:
            raise DiffError("reference must be a (baseline, current) pair")
        reference_baseline, reference_current = _open_comparable_pair(
            reference[0], reference[1]
        )
        for label, snapshot in (
            ("reference baseline", reference_baseline),
            ("reference current", reference_current),
        ):
            differences = _comparability_differences(baseline.manifest, snapshot.manifest)
            if differences:
                raise IncompatibleCaptureError(
                    f"A/A captures are not comparable to the {label}: "
                    + "; ".join(differences)
                )

    baseline_profile, current_profile = _read_pair_profiles(baseline, current)
    base_total = baseline_profile.total_self
    cur_total = current_profile.total_self
    keys = set(baseline_profile.self_samples) | set(current_profile.self_samples)
    max_delta = 0.0
    max_function: str | None = None
    nonzero = 0
    for key in keys:
        base_share = baseline_profile.self_samples.get(key, 0) / base_total
        cur_share = current_profile.self_samples.get(key, 0) / cur_total
        delta = abs(cur_share - base_share)
        if delta > 0:
            nonzero += 1
        if delta > max_delta:
            max_delta = delta
            max_function = key.label
    return NoiseFloor(
        threshold=max_delta,
        baseline_id=baseline.id,
        current_id=current.id,
        functions_compared=len(keys),
        nonzero_changes=nonzero,
        max_function=max_function,
    )


def diff_snapshots(
    baseline: str | Path,
    current: str | Path,
    *,
    noise_floor: float | None = None,
    noise_floor_source: str | None = None,
) -> DiffResult:
    """Diff two thread-mode snapshots by self-sample share and full path+function."""
    if noise_floor is None:
        floor = DEFAULT_NOISE_FLOOR
        source = noise_floor_source or DEFAULT_NOISE_FLOOR_SOURCE
    else:
        floor = _validate_noise_floor(noise_floor)
        source = noise_floor_source or "explicit"

    baseline_snapshot, current_snapshot = _open_comparable_pair(baseline, current)
    baseline_profile, current_profile = _read_pair_profiles(
        baseline_snapshot, current_snapshot
    )
    functions = _share_table(baseline_profile, current_profile, floor)
    regressions = sorted(
        (row for row in functions if row.kind == "regression"),
        key=lambda row: (-row.delta_share, row.file, row.function),
    )
    improvements = sorted(
        (row for row in functions if row.kind == "improvement"),
        key=lambda row: (row.delta_share, row.file, row.function),
    )
    unchanged = sorted(
        (row for row in functions if row.kind == "unchanged"),
        key=lambda row: (-abs(row.delta_share), row.file, row.function),
    )
    function_map = {FrameKey(row.file, row.function): row for row in functions}
    tree = _build_diff_tree(baseline_profile, current_profile, function_map)
    return DiffResult(
        baseline=_capture_summary(baseline_snapshot, baseline_profile.total_self),
        current=_capture_summary(current_snapshot, current_profile.total_self),
        total_self_samples={
            "baseline": baseline_profile.total_self,
            "current": current_profile.total_self,
        },
        noise_floor=floor,
        noise_floor_source=source,
        functions=functions,
        regressions=regressions,
        improvements=improvements,
        unchanged=unchanged,
        tree=tree,
    )
