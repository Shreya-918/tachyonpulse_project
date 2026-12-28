"""T2.2 guards: asyncio task bands, thread grouping and async-only pruning."""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pulse.engine.folded import parse_line
from pulse.engine.tasks import (
    async_only_tree,
    is_task_frame_name,
    normalize_task_name,
    normalize_task_tree,
    task_id_from_name,
)
from pulse.engine.tree import TreeNode, build_tree


def stacks(*lines: str) -> list:
    return [parse_line(line) for line in lines]


def check_c3(node: TreeNode) -> None:
    assert list(node) == ["name", "value", "children"]
    assert isinstance(node["name"], str) and node["name"]
    assert isinstance(node["value"], int) and node["value"] >= 0
    values = [child["value"] for child in node["children"]]
    assert values == sorted(values, reverse=True)
    assert sum(values) <= node["value"]
    for child in node["children"]:
        check_c3(child)


def find_node(tree: TreeNode, name: str) -> TreeNode | None:
    stack = [tree]
    while stack:
        node = stack.pop()
        if node["name"] == name:
            return node
        stack.extend(node["children"])
    return None


def path_names(tree: TreeNode, target: str) -> list[str] | None:
    if tree["name"] == target:
        return [tree["name"]]
    for child in tree["children"]:
        below = path_names(child, target)
        if below is not None:
            return [tree["name"], *below]
    return None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<task>:Task-30:0", "[task 30]"),
        ("<task>:Task-7", "[task 7]"),
        ("<task>:Task-30 (2 parents):0", "[task 30 (2 parents)]"),
        ("<task>:warmup:0", "[task warmup]"),
        ("<task>:worker:1:0", "[task worker:1]"),
        ("<task>:", "[task]"),
        ("[task 30]", "[task 30]"),
        ("tid:3636", "tid:3636"),
        ("app.py:block:18", "app.py:block:18"),
        ("<GC>", "<GC>"),
    ],
)
def test_normalize_task_name(raw: str, expected: str) -> None:
    assert normalize_task_name(raw) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("<task>:Task-30:0", "30"),
        ("[task 30]", "30"),
        ("[task 30 (2 parents)]", "30"),
        ("<task>:warmup:0", "warmup"),
        ("[task]", None),
        ("tid:3636", None),
        ("app.py:block:18", None),
    ],
)
def test_task_id_from_name(name: str, expected: str | None) -> None:
    assert task_id_from_name(name) == expected


def test_is_task_frame_name() -> None:
    assert is_task_frame_name("<task>:Task-30:0")
    assert is_task_frame_name("[task 30]")
    assert is_task_frame_name("[task]")
    assert not is_task_frame_name("tid:3636")
    assert not is_task_frame_name("app.py:block:18")


def test_normalize_task_tree_groups_task_bands_under_os_threads() -> None:
    raw = build_tree(
        stacks(
            "tid:1;app.py:sync:1 5",
            "tid:1;<task>:Task-7:0;worker.py:run:1;app.py:block:18 10",
            "tid:2;app.py:sync:2 3",
        )
    )
    before = copy.deepcopy(raw)

    tree = normalize_task_tree(raw)

    assert raw == before
    check_c3(tree)
    assert tree["value"] == 18
    assert find_node(tree, "[task 7]") is not None
    assert find_node(tree, "<task>:Task-7:0") is None
    assert path_names(tree, "app.py:block:18") == [
        "root",
        "tid:1",
        "[task 7]",
        "worker.py:run:1",
        "app.py:block:18",
    ]
    # The async task view lives alongside non-task stacks on the same thread.
    tid1 = find_node(tree, "tid:1")
    assert tid1 is not None
    assert tid1["value"] == 15
    assert [(child["name"], child["value"]) for child in tid1["children"]] == [
        ("[task 7]", 10),
        ("app.py:sync:1", 5),
    ]
    assert find_node(tree, "tid:2")["value"] == 3


def test_normalize_merges_branches_that_collide_after_renaming() -> None:
    raw = build_tree(
        stacks(
            "tid:1;<task>:Task-9:0;app.py:a:1 2",
            "tid:1;<task>:Task-9:5;app.py:b:2 3",
        )
    )

    tree = normalize_task_tree(raw)

    check_c3(tree)
    band = find_node(tree, "[task 9]")
    assert band is not None
    assert band["value"] == 5
    assert [(child["name"], child["value"]) for child in band["children"]] == [
        ("app.py:b:2", 3),
        ("app.py:a:1", 2),
    ]
    assert tree["value"] == 5


def test_normalize_preserves_canonical_build_tree_and_fixture_totals() -> None:
    raw = build_tree(parse_line("tid:3636;<task>:Task-30:0;app.py:block:18 63"))
    assert [child["name"] for child in raw["children"]] == ["tid:3636"]

    normalized = normalize_task_tree(raw)

    assert path_names(normalized, "app.py:block:18") == [
        "root",
        "tid:3636",
        "[task 30]",
        "app.py:block:18",
    ]
    assert normalized["value"] == raw["value"] == 63


def test_async_only_keeps_task_branches_and_recomputes_ancestor_totals() -> None:
    raw = build_tree(
        stacks(
            "tid:1;app.py:sync:1 5",
            "tid:1;<task>:Task-7:0;worker.py:run:1;app.py:block:18 10",
            "tid:2;<task>:Task-8:0;worker.py:other:2 3",
            "tid:3;app.py:only_sync:3 4",
        )
    )
    before = copy.deepcopy(raw)

    tree = async_only_tree(raw)

    assert raw == before
    check_c3(tree)
    assert tree["value"] == 13
    assert find_node(tree, "app.py:sync:1") is None
    assert find_node(tree, "tid:3") is None
    assert [(child["name"], child["value"]) for child in tree["children"]] == [
        ("tid:1", 10),
        ("tid:2", 3),
    ]
    tid1 = find_node(tree, "tid:1")
    assert tid1 is not None
    assert [child["name"] for child in tid1["children"]] == ["[task 7]"]
    assert find_node(tree, "app.py:block:18")["value"] == 10


def test_async_only_keeps_nested_task_bands_in_await_chain() -> None:
    raw = build_tree(
        stacks(
            "tid:1;<task>:Task-1:0;outer.py:run:1;"
            "<task>:Task-2 (2 parents):0;inner.py:run:2;app.py:block:18 9"
        )
    )

    tree = async_only_tree(raw)

    check_c3(tree)
    assert tree["value"] == 9
    assert path_names(tree, "app.py:block:18") == [
        "root",
        "tid:1",
        "[task 1]",
        "outer.py:run:1",
        "[task 2 (2 parents)]",
        "inner.py:run:2",
        "app.py:block:18",
    ]
    assert task_id_from_name("[task 2 (2 parents)]") == "2"


def test_async_only_on_thread_only_tree_is_empty() -> None:
    raw = build_tree(stacks("tid:1;app.py:sync:1 5", "tid:2;app.py:sync:2 4"))

    tree = async_only_tree(raw)

    assert tree == {"name": "root", "value": 0, "children": []}
