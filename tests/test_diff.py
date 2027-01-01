"""T3.2 guards: share-based differential engine, A/A noise floor, comparability."""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import psutil
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
CHAOS_RUN = ROOT / "targets" / "chaos_app" / "run.py"

sys.path.insert(0, str(ROOT))
from pulse.cli import main
from pulse.engine.diff import (
    DEFAULT_NOISE_FLOOR,
    DiffError,
    IncompatibleCaptureError,
    UnsupportedCaptureError,
    calibrate_noise_floor,
    diff_snapshots,
)
from pulse.engine.snapshot import load_snapshot
from pulse.server.app import create_app


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_healthy(base: str, proc: subprocess.Popen) -> None:
    deadline = time.perf_counter() + 15.0
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"server exited early with code {proc.returncode}")
        try:
            if httpx.get(f"{base}/health", timeout=0.5).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise AssertionError("chaos app did not become healthy in 15 s")


def kill_tree(pid: int) -> None:
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    procs = proc.children(recursive=True) + [proc]
    for item in procs:
        try:
            item.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=5)


class Traffic:
    """Real HTTP load against /fast from this process while the sampler captures."""

    def __init__(self, base: str, workers: int = 4) -> None:
        self.base = base
        self._stop = threading.Event()
        self._threads = [
            threading.Thread(target=self._run, daemon=True) for _ in range(workers)
        ]
        for thread in self._threads:
            thread.start()

    def _run(self) -> None:
        with httpx.Client(timeout=5) as client:
            while not self._stop.is_set():
                try:
                    client.get(self.base + "/fast")
                except httpx.HTTPError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=5)


def capture_chaos(
    runs_root: Path,
    *,
    variant: str,
    label: str,
    load: str = "fast",
    duration: float = 2.0,
) -> Path:
    port = free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            str(CHAOS_RUN),
            "--port",
            str(port),
            "--no-workers",
            "--variant",
            variant,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    traffic = None
    try:
        base = f"http://127.0.0.1:{port}"
        wait_healthy(base, proc)
        traffic = Traffic(base)
        time.sleep(0.25)
        before = {entry.name for entry in runs_root.iterdir()} if runs_root.is_dir() else set()
        code = main(
            [
                "attach",
                "--port",
                str(port),
                "-d",
                str(duration),
                "--rate",
                "500",
                "--mode",
                "wall",
                "--load",
                load,
                "--label",
                label,
                "--out",
                str(runs_root),
            ]
        )
        assert code == 0
        created = [entry for entry in runs_root.iterdir() if entry.name not in before]
        assert len(created) == 1
        assert (created[0] / "manifest.json").is_file()
        return created[0]
    finally:
        if traffic is not None:
            traffic.stop()
        kill_tree(proc.pid)


@pytest.fixture(scope="module")
def live_captures(tmp_path_factory):
    runs_root = tmp_path_factory.mktemp("diff_live")
    normal_a = capture_chaos(runs_root, variant="normal", label="A")
    normal_b = capture_chaos(
    runs_root,
    variant="normal",
    label="A",
    duration=3.0,
)
    slow = capture_chaos(runs_root, variant="slow", label="B")
    return {"a": normal_a, "b": normal_b, "slow": slow}


def copy_snapshot(source: Path, destination: Path, **changes) -> Path:
    shutil.copytree(source, destination)
    manifest_path = destination / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.update(changes)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return destination


def assert_diff_tree(node: dict, *, root: bool = False) -> None:
    required = {
        "name",
        "value",
        "children",
        "baseline",
        "current",
        "delta",
        "delta_share",
        "self_baseline",
        "self_current",
        "self_delta_share",
        "kind",
    }
    assert required <= set(node)
    assert set(node) <= required | {"line"}
    assert isinstance(node["name"], str) and node["name"]
    assert isinstance(node["value"], int) and not isinstance(node["value"], bool)
    assert isinstance(node["delta"], int) and not isinstance(node["delta"], bool)
    assert isinstance(node["children"], list)
    assert 0.0 <= node["baseline"] <= 1.0
    assert 0.0 <= node["current"] <= 1.0
    assert node["delta_share"] == pytest.approx(node["current"] - node["baseline"])
    assert 0.0 <= node["self_baseline"] <= 1.0
    assert 0.0 <= node["self_current"] <= 1.0
    assert node["self_delta_share"] == pytest.approx(
        node["self_current"] - node["self_baseline"]
    )
    assert node["kind"] in ("regression", "improvement", "unchanged")
    if "line" in node:
        assert node["line"] is None or (
            isinstance(node["line"], int)
            and not isinstance(node["line"], bool)
            and node["line"] > 0
        )
    if root:
        assert "line" not in node
        assert node["baseline"] == 1.0
        assert node["current"] == 1.0
        assert node["delta_share"] == 0.0
        assert node["self_baseline"] == 1.0
        assert node["self_current"] == 1.0
        assert node["self_delta_share"] == 0.0
        assert node["kind"] == "unchanged"
    values = [child["value"] for child in node["children"]]
    assert values == sorted(values, reverse=True)
    for child in node["children"]:
        assert_diff_tree(child)


def walk_tree(node: dict):
    yield node
    for child in node["children"]:
        yield from walk_tree(child)


def test_live_aa_calibration_sets_noise_floor_without_false_regressions(live_captures) -> None:
    a = live_captures["a"]
    b = live_captures["b"]
    calibration = calibrate_noise_floor(a, b)
    assert calibration.baseline_id == load_snapshot(a).id
    assert calibration.current_id == load_snapshot(b).id
    assert calibration.threshold > 0.0
    assert calibration.functions_compared > 0
    assert calibration.nonzero_changes > 0
    assert calibration.max_function

    raw = diff_snapshots(a, b, noise_floor=0.0)
    max_delta = max(abs(row.delta_share) for row in raw.functions)
    assert calibration.threshold == pytest.approx(max_delta)
    assert calibration.functions_compared == len(raw.functions)

    calibrated = diff_snapshots(a, b, noise_floor=calibration.threshold)
    assert calibrated.regressions == []
    assert calibrated.improvements == []

    # Self-diff only proves arithmetic: zero deltas, and it is refused as A/A evidence.
    self_diff = diff_snapshots(a, a, noise_floor=0.0)
    assert all(row.delta_share == 0.0 for row in self_diff.functions)
    assert all(row.kind == "unchanged" for row in self_diff.functions)
    with pytest.raises(DiffError, match="separate captures"):
        calibrate_noise_floor(a, a)


def test_calibration_requires_separate_captures_of_same_build_and_load(
    live_captures, tmp_path
) -> None:
    a = live_captures["a"]
    b = live_captures["b"]

    # A copied snapshot has the same id and/or the same binary bytes as the original.
    same_id = copy_snapshot(a, tmp_path / "same-id")
    with pytest.raises(DiffError, match="separate captures"):
        calibrate_noise_floor(a, same_id)
    same_binary = copy_snapshot(
        a, tmp_path / "same-binary", id="s_20261231T235959_9999"
    )
    with pytest.raises(DiffError, match="separate captures"):
        calibrate_noise_floor(a, same_binary)

    other_build = copy_snapshot(b, tmp_path / "other-build", git_sha="deadbee")
    with pytest.raises(IncompatibleCaptureError, match="same build"):
        calibrate_noise_floor(a, other_build)

    other_load = copy_snapshot(b, tmp_path / "other-load", load="slow-load")
    with pytest.raises(IncompatibleCaptureError, match="load differs"):
        calibrate_noise_floor(a, other_load)


def test_shares_are_self_samples_over_total_not_raw_counts(live_captures) -> None:
    result = diff_snapshots(live_captures["a"], live_captures["b"], noise_floor=0.0)
    base_total = result.total_self_samples["baseline"]
    cur_total = result.total_self_samples["current"]
    assert base_total > 0 and cur_total > 0
    assert base_total != cur_total  # different capture lengths must not be raw counts
    assert sum(row.baseline_samples for row in result.functions) == base_total
    assert sum(row.current_samples for row in result.functions) == cur_total
    assert sum(row.baseline_share for row in result.functions) == pytest.approx(1.0)
    assert sum(row.current_share for row in result.functions) == pytest.approx(1.0)
    for row in result.functions:
        assert row.baseline_share == pytest.approx(row.baseline_samples / base_total)
        assert row.current_share == pytest.approx(row.current_samples / cur_total)
        assert row.delta_share == pytest.approx(row.current_share - row.baseline_share)


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"mode": "cpu"}, "mode differs"),
        ({"rate_hz": 250}, "rate_hz differs"),
        ({"python_version": "3.14.0"}, "python_version differs"),
        ({"load": "other"}, "load differs"),
    ],
)
def test_rejects_non_comparable_captures(
    live_captures, tmp_path, changes, message
) -> None:
    mutated = copy_snapshot(live_captures["a"], tmp_path / "mutated", **changes)
    with pytest.raises(IncompatibleCaptureError, match=message):
        diff_snapshots(mutated, live_captures["b"])


def test_rejects_async_mode_manifest_capture(live_captures, tmp_path) -> None:
    mutated = copy_snapshot(
        live_captures["a"],
        tmp_path / "async",
        async_aware=True,
        async_mode="running",
    )
    with pytest.raises(UnsupportedCaptureError, match="thread captures only"):
        diff_snapshots(mutated, live_captures["b"])


def test_rejects_binary_that_disagrees_with_manifest(live_captures, tmp_path) -> None:
    mutated = copy_snapshot(live_captures["a"], tmp_path / "binary-a", mode="cpu")
    mutated_other = copy_snapshot(live_captures["b"], tmp_path / "binary-b", mode="cpu")
    with pytest.raises(IncompatibleCaptureError, match="binary mode"):
        diff_snapshots(mutated, mutated_other)


def test_live_slow_variant_ranks_slow_hotspot_first(live_captures, capsys) -> None:
    a = live_captures["a"]
    slow = live_captures["slow"]

    code = main(
        [
            "diff",
            "--baseline",
            str(a),
            "--current",
            str(slow),
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["noise_floor"] == DEFAULT_NOISE_FLOOR
    assert payload["functions"][0]["function"] == "_slow_hotspot"
    assert payload["regressions"][0]["function"] == "_slow_hotspot"
    top = payload["regressions"][0]
    assert top["file"].replace("/", "\\").endswith(
        "targets\\chaos_app\\app.py"
    )
    assert isinstance(top["line"], int) and top["line"] > 0
    assert top["delta_share"] > 0.5

    tree = payload["tree"]
    assert_diff_tree(tree, root=True)
    assert tree["value"] == payload["current"]["self_samples"]
    assert tree["delta"] == tree["value"] - payload["baseline"]["self_samples"]
    node = next(
        item for item in walk_tree(tree) if item["name"].endswith("app.py:_slow_hotspot")
    )
    assert node["current"] > node["baseline"]
    assert node["line"] == top["line"]
    # Node colour/classification comes from backend self-share delta + kind, while
    # .current/.delta_share remain the inclusive width provenance.
    assert node["self_baseline"] == pytest.approx(top["baseline_share"])
    assert node["self_current"] == pytest.approx(top["current_share"])
    assert node["self_delta_share"] == pytest.approx(top["delta_share"])
    assert node["kind"] == "regression"
    assert top["presence"] == "added"

    code = main(["diff", "--baseline", str(a), "--current", str(slow)])
    assert code == 0
    table = capsys.readouterr().out
    assert "Regressions" in table
    row_line = next(line for line in table.splitlines() if "_slow_hotspot" in line)
    tokens = row_line.split()
    assert str(top["line"]) in tokens


def test_diff_endpoint_returns_backend_classified_tree_and_rows(live_captures) -> None:
    app = create_app(live_captures["a"].parent)
    with TestClient(app) as client:
        response = client.get(
            "/api/diff",
            params={"a": live_captures["a"].name, "b": live_captures["slow"].name},
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["regressions"][0]["function"] == "_slow_hotspot"
    assert payload["regressions"][0]["kind"] == "regression"
    assert payload["regressions"][0]["presence"] == "added"
    tree = payload["tree"]
    assert_diff_tree(tree, root=True)
    node = next(
        item for item in walk_tree(tree) if item["name"].endswith("app.py:_slow_hotspot")
    )
    assert node["kind"] == "regression"
    assert node["self_delta_share"] == pytest.approx(
        payload["regressions"][0]["delta_share"]
    )
    assert node["value"] > 0


def test_diff_endpoint_self_comparison_is_neutral(live_captures) -> None:
    snapshot_id = live_captures["a"].name
    app = create_app(live_captures["a"].parent)
    with TestClient(app) as client:
        response = client.get("/api/diff", params={"a": snapshot_id, "b": snapshot_id})
    assert response.status_code == 200
    payload = response.json()
    assert payload["regressions"] == []
    assert payload["improvements"] == []
    assert payload["functions"]
    assert all(row["kind"] == "unchanged" for row in payload["functions"])
    assert all(row["delta_share"] == 0.0 for row in payload["functions"])
    assert all(row["presence"] == "present" for row in payload["functions"])
    assert all(node["kind"] == "unchanged" for node in walk_tree(payload["tree"]))


def test_diff_endpoint_missing_snapshot_is_404_and_bad_compare_is_422(
    live_captures, tmp_path
) -> None:
    app = create_app(live_captures["a"].parent)
    with TestClient(app) as client:
        missing = client.get(
            "/api/diff",
            params={"a": live_captures["a"].name, "b": "s_20990101T000000_99999"},
        )
        invalid = client.get(
            "/api/diff",
            params={"a": "not-a-snapshot", "b": live_captures["b"].name},
        )
        absent_params = client.get("/api/diff")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "snapshot not found"
    assert invalid.status_code == 404
    assert absent_params.status_code == 422

    # Same build/load settings but different mode: rejected as non-comparable.
    base = copy_snapshot(live_captures["a"], tmp_path / live_captures["a"].name)
    other = copy_snapshot(
        live_captures["b"], tmp_path / live_captures["b"].name, mode="cpu"
    )
    assert base.is_dir() and other.is_dir()
    bad_app = create_app(tmp_path)
    with TestClient(bad_app) as client:
        response = client.get(
            "/api/diff",
            params={"a": live_captures["a"].name, "b": live_captures["b"].name},
        )
    assert response.status_code == 422
    assert "not comparable" in response.json()["detail"]
    assert "mode differs" in response.json()["detail"]

    # Async-aware captures are an unsupported capture kind -> 422 as well.
    async_dir = copy_snapshot(
        live_captures["a"],
        tmp_path / "s_20261231T235958_9999",
        id="s_20261231T235958_9999",
        async_aware=True,
        async_mode="running",
    )
    assert async_dir.is_dir()
    with TestClient(create_app(tmp_path)) as client:
        response = client.get(
            "/api/diff",
            params={"a": "s_20261231T235958_9999", "b": live_captures["b"].name},
        )
    assert response.status_code == 422
    assert "thread captures only" in response.json()["detail"]


def test_cli_aa_calibration_and_explicit_noise_floor(live_captures, capsys) -> None:
    a = live_captures["a"]
    b = live_captures["b"]
    slow = live_captures["slow"]
    calibration = calibrate_noise_floor(a, b)

    code = main(
        [
            "diff",
            "--baseline",
            str(a),
            "--current",
            str(slow),
            "--aa-baseline",
            str(a),
            "--aa-current",
            str(b),
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["noise_floor"] == pytest.approx(calibration.threshold)
    assert calibration.baseline_id in payload["noise_floor_source"]
    assert calibration.current_id in payload["noise_floor_source"]
    assert payload["regressions"][0]["function"] == "_slow_hotspot"

    code = main(
        [
            "diff",
            "--baseline",
            str(a),
            "--current",
            str(b),
            "--noise-floor",
            "0.25",
            "--json",
        ]
    )
    assert code == 0
    explicit = json.loads(capsys.readouterr().out)
    assert explicit["noise_floor"] == 0.25
    assert explicit["noise_floor_source"] == "explicit"
    assert explicit["regressions"] == []


def test_cli_diff_rejects_bad_calibration_flags(live_captures, capsys) -> None:
    a = live_captures["a"]
    b = live_captures["b"]
    slow = live_captures["slow"]

    code = main(["diff", "--baseline", str(a), "--current", str(slow), "--aa-baseline", str(a)])
    assert code == 1
    assert "--aa-baseline and --aa-current" in capsys.readouterr().err

    code = main(
        [
            "diff",
            "--baseline",
            str(a),
            "--current",
            str(slow),
            "--noise-floor",
            "0.1",
            "--aa-baseline",
            str(a),
            "--aa-current",
            str(b),
        ]
    )
    assert code == 1
    assert "either --noise-floor" in capsys.readouterr().err

    code = main(
        [
            "diff",
            "--baseline",
            str(a),
            "--current",
            str(slow),
            "--aa-baseline",
            str(a),
            "--aa-current",
            str(a),
        ]
    )
    assert code == 1
    assert "separate captures" in capsys.readouterr().err


@pytest.mark.parametrize("value", [-0.01, float("nan"), float("inf")])
def test_rejects_invalid_noise_floor(live_captures, value) -> None:
    with pytest.raises(DiffError, match="noise floor"):
        diff_snapshots(
            live_captures["a"], live_captures["b"], noise_floor=value
        )


def test_missing_snapshot_directory_is_clear_error(tmp_path) -> None:
    with pytest.raises(DiffError, match="not a snapshot directory"):
        diff_snapshots(tmp_path / "missing-a", tmp_path / "missing-b")


BLANK_LINE_SCRIPT = """def hot() -> int:
    total = 0
    for i in range(2_000_000):
        total += (i * 7) % 13
    return total


print("READY", flush=True)
while True:
    hot()
"""


def capture_script(output_root: Path, script: Path) -> Path:
    proc = subprocess.Popen(
        [sys.executable, "-u", str(script.resolve())],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        assert ready == "READY", proc.stderr.read() if proc.stderr is not None else ""
        before = set(output_root.iterdir()) if output_root.is_dir() else set()
        code = main(
            [
                "attach",
                "--pid",
                str(proc.pid),
                "-d",
                "1.2",
                "--rate",
                "500",
                "--mode",
                "wall",
                "--load",
                "blank-line",
                "--out",
                str(output_root),
            ]
        )
        assert code == 0
        created = [entry for entry in output_root.iterdir() if entry.name not in before]
        assert len(created) == 1
        return created[0]
    finally:
        kill_tree(proc.pid)


def test_inserting_a_blank_line_produces_no_regression(tmp_path) -> None:
    script = tmp_path / "target.py"
    script.write_text(BLANK_LINE_SCRIPT, encoding="utf-8")
    baseline = capture_script(tmp_path / "baseline_runs", script)

    script.write_text("\n" + BLANK_LINE_SCRIPT, encoding="utf-8")
    current = capture_script(tmp_path / "current_runs", script)

    result = diff_snapshots(baseline, current)
    rows = [row for row in result.functions if row.function == "hot"]
    assert len(rows) == 1
    row = rows[0]
    assert row.file == str(script.resolve())
    assert row.baseline_line is not None and row.current_line is not None
    assert row.baseline_line != row.current_line
    assert row.baseline_samples > 0 and row.current_samples > 0
    assert not row.significant
    assert row.kind == "unchanged"
    assert abs(row.delta_share) < DEFAULT_NOISE_FLOOR
    assert all(item.function != "hot" for item in result.regressions)
    assert result.regressions == []


REMOVED_FUNCTION_BASELINE = """def gone() -> int:
    total = 0
    for i in range(1_200_000):
        total += (i * 5) % 17
    return total


def stay() -> int:
    total = 0
    for i in range(1_200_000):
        total += (i * 7) % 13
    return total


print("READY", flush=True)
while True:
    gone()
    stay()
"""


REMOVED_FUNCTION_CURRENT = """def stay() -> int:
    total = 0
    for i in range(1_200_000):
        total += (i * 7) % 13
    return total


print("READY", flush=True)
while True:
    stay()
"""


def test_removed_function_is_classified_and_kept_in_rows(tmp_path) -> None:
    script = tmp_path / "target.py"
    script.write_text(REMOVED_FUNCTION_BASELINE, encoding="utf-8")
    baseline = capture_script(tmp_path / "baseline_runs", script)
    script.write_text(REMOVED_FUNCTION_CURRENT, encoding="utf-8")
    current = capture_script(tmp_path / "current_runs", script)

    result = diff_snapshots(baseline, current)
    removed_rows = [row for row in result.functions if row.function == "gone"]
    assert len(removed_rows) == 1
    gone = removed_rows[0]
    assert gone.file == str(script.resolve())
    assert gone.presence == "removed"
    assert gone.baseline_samples > 0
    assert gone.current_samples == 0
    assert gone.current_share == 0.0
    # A large decrease is an improvement, not a regression; it stays in the rows.
    assert gone.kind == "improvement"
    assert gone in result.improvements
    assert all(row.function != "gone" for row in result.regressions)

    node = next(
        item for item in walk_tree(result.tree) if item["name"] == gone.file + ":gone"
    )
    assert node["value"] == 0
    assert node["self_current"] == 0.0
    assert node["kind"] == "improvement"

    # A removed function whose self-share drop is inside the noise floor stays in the
    # table as a neutral/unchanged row marked removed (current width zero).
    within_floor = diff_snapshots(baseline, current, noise_floor=1.0)
    neutral_gone = next(row for row in within_floor.functions if row.function == "gone")
    assert neutral_gone.presence == "removed"
    assert neutral_gone.current_samples == 0
    assert neutral_gone.current_share == 0.0
    assert neutral_gone.kind == "unchanged"
    assert neutral_gone in within_floor.unchanged
    assert all(row.function != "gone" for row in within_floor.regressions)
    assert all(row.function != "gone" for row in within_floor.improvements)
    neutral_node = next(
        item
        for item in walk_tree(within_floor.tree)
        if item["name"] == neutral_gone.file + ":gone"
    )
    assert neutral_node["value"] == 0
    assert neutral_node["kind"] == "unchanged"
    assert neutral_node["self_current"] == 0.0
