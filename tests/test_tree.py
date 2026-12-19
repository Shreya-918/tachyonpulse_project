"""T1.6 guards: C3 tree shape, sorting, totals and path-wise merge."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"
EXPECTED_TREE = ROOT / "fixtures" / "contracts" / "tree.json"

sys.path.insert(0, str(ROOT))
from pulse.engine.folded import parse_file, parse_line
from pulse.engine.tree import TreeNode, build_tree, merge_trees


def stacks(*lines: str) -> list:
    return [parse_line(line) for line in lines]


def check_c3(node: TreeNode) -> None:
    assert list(node) == ["name", "value", "children"]
    assert isinstance(node["name"], str) and node["name"]
    assert isinstance(node["value"], int) and node["value"] >= 0
    values = [child["value"] for child in node["children"]]
    assert values == sorted(values, reverse=True)
    for child in node["children"]:
        check_c3(child)


def test_build_tree_matches_the_frozen_c3_fixture() -> None:
    tree = build_tree(parse_file(FIXTURE))
    expected = json.loads(EXPECTED_TREE.read_text(encoding="utf-8"))

    assert tree == expected
    assert tree["name"] == "root"
    assert tree["value"] == 4063
    check_c3(tree)


def test_root_value_is_the_sum_of_stack_counts() -> None:
    tree = build_tree(
        stacks(
            "tid:1;app.py:a:1;app.py:b:2 3",
            "tid:1;app.py:a:1;app.py:c:3 4",
            "tid:2;app.py:d:4 5",
        )
    )
    assert tree["value"] == 3 + 4 + 5 == 12
    check_c3(tree)


def test_empty_input_is_an_empty_root() -> None:
    assert build_tree([]) == {"name": "root", "value": 0, "children": []}


def test_children_sort_by_value_desc_then_name() -> None:
    tree = build_tree(stacks("tid:2 1", "tid:1 1", "tid:3 5"))
    assert [(child["name"], child["value"]) for child in tree["children"]] == [
        ("tid:3", 5),
        ("tid:1", 1),
        ("tid:2", 1),
    ]


def test_marker_names_are_preserved_as_nodes() -> None:
    tree = build_tree(stacks("tid:9;<task>:Task-1:0;<GC>;app.py:block:18 7"))
    path = []
    node = tree
    while node["children"]:
        node = node["children"][0]
        path.append((node["name"], node["value"]))
    assert path == [
        ("tid:9", 7),
        ("<task>:Task-1:0", 7),
        ("<GC>", 7),
        ("app.py:block:18", 7),
    ]


def test_build_tree_rejects_bad_stacks() -> None:
    with pytest.raises(ValueError, match="positive integer"):
        build_tree([([], 0)])
    with pytest.raises(ValueError, match="no frames"):
        build_tree([([], 1)])


def test_merge_trees_adds_shared_paths_and_keeps_unique_ones() -> None:
    a = build_tree(
        stacks(
            "tid:1;app.py:handle:10;app.py:a:1 3",
            "tid:1;app.py:handle:10;app.py:c:3 1",
        )
    )
    b = build_tree(
        stacks(
            "tid:1;app.py:handle:10;app.py:a:1 5",
            "tid:2;other.py:work:4 2",
        )
    )
    before_a = copy.deepcopy(a)
    before_b = copy.deepcopy(b)

    merged = merge_trees(a, b)

    assert merged["name"] == "root"
    assert merged["value"] == 11
    assert a == before_a
    assert b == before_b
    check_c3(merged)

    by_name = {child["name"]: child for child in merged["children"]}
    assert set(by_name) == {"tid:1", "tid:2"}
    assert by_name["tid:1"]["value"] == 9
    assert by_name["tid:2"]["value"] == 2

    handle = by_name["tid:1"]["children"][0]
    assert handle["name"] == "app.py:handle:10"
    assert handle["value"] == 9
    assert [(child["name"], child["value"]) for child in handle["children"]] == [
        ("app.py:a:1", 8),
        ("app.py:c:3", 1),
    ]


def test_merge_trees_with_zero_or_one_input() -> None:
    empty = merge_trees()
    assert empty == {"name": "root", "value": 0, "children": []}

    tree = build_tree(stacks("tid:1;app.py:f:1 4"))
    single = merge_trees(tree)
    assert single == tree
    assert single is not tree
