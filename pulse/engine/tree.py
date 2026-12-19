"""Build and merge C3 flamegraph trees from parsed folded stacks.

A C3 tree is a prefix tree of stacks. Inserting ``frames, count`` adds ``count`` to the
root and to every node along the path, so ``value`` means "samples that include this
node" (self + descendants). Children are sorted by value descending, then name ascending;
that tie-break keeps the Python output identical to the Rust sidecar (T0.7).

Layer: ``pulse.engine`` (C0). Consumes :mod:`pulse.engine.folded`, never the agent.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TypedDict

from pulse.engine.folded import Frame, ParsedStack


class TreeNode(TypedDict):
    """One C3 node. Field order is the wire format: name, value, children."""

    name: str
    value: int
    children: list[TreeNode]


@dataclass(slots=True)
class _Node:
    value: int = 0
    children: dict[str, _Node] = field(default_factory=dict)

    def insert(self, frames: Iterable[Frame], count: int) -> None:
        self.value += count
        node = self
        for frame in frames:
            child = node.children.get(frame.name)
            if child is None:
                child = _Node()
                node.children[frame.name] = child
            child.value += count
            node = child


def _to_tree(name: str, node: _Node) -> TreeNode:
    children = [_to_tree(child_name, child) for child_name, child in node.children.items()]
    children.sort(key=lambda child: (-child["value"], child["name"]))
    return {"name": name, "value": node.value, "children": children}


def _validate_stack(frames: list[Frame], count: int) -> None:
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        raise ValueError(f"stack count must be a positive integer, got {count!r}")
    if not frames:
        raise ValueError("stack has no frames")


def build_tree(stacks: Iterable[ParsedStack]) -> TreeNode:
    """Fold parsed stacks into one C3 tree rooted at ``"root"``."""
    root = _Node()
    for frames, count in stacks:
        _validate_stack(frames, count)
        root.insert(frames, count)
    return _to_tree("root", root)


def _merge_group(name: str, nodes: list[TreeNode]) -> TreeNode:
    value = sum(node["value"] for node in nodes)
    groups: dict[str, list[TreeNode]] = {}
    for node in nodes:
        for child in node["children"]:
            groups.setdefault(child["name"], []).append(child)

    children = [_merge_group(child_name, group) for child_name, group in groups.items()]
    children.sort(key=lambda child: (-child["value"], child["name"]))
    return {"name": name, "value": value, "children": children}


def merge_trees(*trees: TreeNode) -> TreeNode:
    """Path-wise sum of C3 trees. Inputs are never mutated."""
    if not trees:
        return {"name": "root", "value": 0, "children": []}
    return _merge_group(trees[0]["name"], list(trees))
