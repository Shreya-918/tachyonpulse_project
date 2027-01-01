"""T0.8 guards: the frozen contract examples in `fixtures/contracts/` stay valid.

`docs/contracts.md` is the seam between layers, so its examples are executable data:
Session (C5), chunk metadata (C7), blocker events (C6) and the tree (C3). If a field is
renamed or dropped, these tests fail before any module silently disagrees.

`tree.json` is generated from the folded fixture, never hand-edited; the last test
re-derives it and compares bytes.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "fixtures" / "contracts"

sys.path.insert(0, str(ROOT / "spikes"))
import _fold_reference as reference

SESSION_ID_RE = re.compile(r"^s_\d{8}T\d{6}_\d+$")

C5_FIELDS = {
    "id",
    "label",
    "pid",
    "captured_at",
    "duration_s",
    "rate_hz",
    "mode",
    "async_aware",
    "async_mode",
    "fallback",
    "total_samples",
    "folded",
    "binary",
    "git_sha",
    "host",
    "python_version",
}
C6_FIELDS = {
    "id",
    "coro",
    "co_qualname",
    "await_chain",
    "await_chain_qualnames",
    "await_chain_files",
    "blocked_ms",
    "threshold_ms",
    "file",
    "line",
    "ts",
    "thread_id",
    "task",
}
C7_FIELDS = {"seq", "ts_ns", "samples", "errors", "rate_hz", "async_aware", "fallback"}


def load(name: str) -> dict:
    return json.loads((CONTRACTS / name).read_text(encoding="utf-8"))


def test_c5_session_manifest() -> None:
    manifest = load("session.json")
    assert C5_FIELDS <= set(manifest)

    assert SESSION_ID_RE.match(manifest["id"]), manifest["id"]
    assert manifest["label"] in (None, "A", "B")
    assert manifest["mode"] in ("wall", "cpu")
    # F4: a boolean flag plus a string mode, never `async_aware: "running"`.
    assert isinstance(manifest["async_aware"], bool)
    assert manifest["async_mode"] in ("running", "all", None)
    assert isinstance(manifest["fallback"], bool)
    assert manifest["rate_hz"] > 0
    assert manifest["duration_s"] > 0
    # Additive T2.5 fields: blocker opt-in state and threshold.
    assert isinstance(manifest["blocker"], bool)
    assert manifest["blocker_threshold_ms"] is None or (
        isinstance(manifest["blocker_threshold_ms"], (int, float))
        and manifest["blocker_threshold_ms"] > 0
    )
    assert manifest["load"] is None or (
        isinstance(manifest["load"], str) and manifest["load"].strip()
    )

    run_dir = f"runs/{manifest['id']}"
    assert manifest["folded"].startswith(f"{run_dir}/chunks/")
    assert manifest["binary"] == f"{run_dir}/samples.bin"


def test_c7_chunk_metadata() -> None:
    chunk = load("chunk.json")
    assert C7_FIELDS <= set(chunk)

    assert isinstance(chunk["seq"], int) and chunk["seq"] > 0
    assert isinstance(chunk["fallback"], bool)
    assert isinstance(chunk["async_aware"], bool)
    assert chunk["samples"] > 0
    assert chunk["errors"] >= 0


def test_c6_blocker_events() -> None:
    path = CONTRACTS / "blockers.jsonl"
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines, "blockers.jsonl must have at least one event"

    ids = set()
    for line in lines:
        event = json.loads(line)
        assert C6_FIELDS <= set(event)
        assert isinstance(event["id"], str) and event["id"]
        assert event["id"] not in ids
        ids.add(event["id"])
        assert isinstance(event["await_chain"], list) and event["await_chain"]
        assert event["await_chain"][-1] == event["coro"]
        assert event["await_chain_qualnames"][-1] == event["co_qualname"]
        assert len(event["await_chain_qualnames"]) == len(event["await_chain"])
        assert len(event["await_chain_files"]) == len(event["await_chain"])
        assert event["await_chain_files"][-1] == event["file"]
        assert event["blocked_ms"] >= event["threshold_ms"] > 0
        assert isinstance(event["line"], int) and event["line"] > 0


def check_c3_node(node: dict) -> None:
    assert set(node) == {"name", "value", "children"}
    assert isinstance(node["name"], str) and node["name"]
    assert isinstance(node["value"], int) and node["value"] >= 0
    assert isinstance(node["children"], list)

    values = [child["value"] for child in node["children"]]
    assert values == sorted(values, reverse=True), f"{node['name']} children not sorted"
    for child in node["children"]:
        check_c3_node(child)


def check_c3_diff_fields(node: dict) -> None:
    for field in (
        "baseline",
        "current",
        "delta_share",
        "self_baseline",
        "self_current",
        "self_delta_share",
    ):
        assert isinstance(node[field], (int, float)) and not isinstance(node[field], bool)
    for field in ("baseline", "current", "self_baseline", "self_current"):
        assert 0.0 <= node[field] <= 1.0
    assert isinstance(node["delta"], int) and not isinstance(node["delta"], bool)
    assert node["kind"] in ("regression", "improvement", "unchanged")
    if "line" in node:
        assert node["line"] is None or (
            isinstance(node["line"], int) and not isinstance(node["line"], bool) and node["line"] > 0
        )


def check_c3_diff_node(node: dict, *, root: bool = False) -> None:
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
    assert isinstance(node["value"], int) and node["value"] >= 0
    assert isinstance(node["children"], list)
    check_c3_diff_fields(node)
    if root:
        assert "line" not in node
        assert node["baseline"] == 1.0 and node["current"] == 1.0
        assert node["delta_share"] == 0.0
        assert node["self_baseline"] == 1.0 and node["self_current"] == 1.0
        assert node["self_delta_share"] == 0.0
        assert node["kind"] == "unchanged"
    values = [child["value"] for child in node["children"]]
    assert values == sorted(values, reverse=True), f"{node['name']} children not sorted"
    for child in node["children"]:
        check_c3_diff_node(child)


def test_c3_tree_fixture() -> None:
    tree = load("tree.json")
    check_c3_node(tree)
    assert tree["name"] == "root"
    assert tree["value"] == 4063


def test_c3_diff_tree_fixture() -> None:
    tree = load("diff_tree.json")
    check_c3_diff_node(tree, root=True)
    assert tree["value"] == 120
    assert tree["delta"] == 20
    assert tree["children"][0]["name"] == r"C:\work\app.py:hot"
    assert tree["children"][0]["line"] == 12
    assert tree["children"][0]["kind"] == "regression"
    assert tree["children"][0]["self_delta_share"] == 0.3
    assert tree["children"][1]["kind"] == "improvement"


def test_tree_fixture_is_rederivable_from_folded() -> None:
    folded = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"
    expected = (
        reference.dumps(
            reference.fold_lines(folded.read_text(encoding="utf-8").splitlines(keepends=True))
        )
        + "\n"
    )
    assert (CONTRACTS / "tree.json").read_text(encoding="utf-8") == expected
