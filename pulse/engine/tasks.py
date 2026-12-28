"""Normalize asyncio task markers into display bands (T2.2).

Canonical folded files (C2) and :func:`pulse.engine.tree.build_tree` keep the raw
``<task>:Task-N:0`` marker names so trees stay byte-identical to the Rust sidecar and
to the frozen C3 fixture. Presentation consumers call :func:`normalize_task_tree` to
turn those synthetic frames into ``[task N]`` bands while preserving exact sample
totals. :func:`async_only_tree` keeps only branches containing a task band for the
dashboard's optional "Async only" view; pruning ancestors have their ``value``
recomputed as the sum of their kept children.

Layer: ``pulse.engine`` (C0). Consumes C3 trees, never imports the agent.
"""
from __future__ import annotations

import re

from pulse.engine.tree import TreeNode

_TASK_PREFIX = "<task>:"
_TASK_LABEL_RE = re.compile(r"^Task-(\d+)(?:\s*\((\d+)\s+parents?\))?$")
_TASK_BAND_RE = re.compile(r"^\[task\s+([^\]]+)\]$")
_TASK_PARENT_SUFFIX_RE = re.compile(r"\s*\(\d+\s+parents?\)$")


def is_task_frame_name(name: str) -> bool:
    """True for a C2 synthetic task marker or its normalized ``[task ...]`` band."""
    if name.startswith(_TASK_PREFIX) or name == "[task]":
        return True
    return bool(_TASK_BAND_RE.match(name))


def normalize_task_name(name: str) -> str:
    """Convert ``<task>:Task-30:0`` into ``[task 30]``; other names pass through.

    The trailing ``:<offset>`` is optional (C2 allows a task marker without it).
    Custom task names become ``[task <name>]`` and the unwinder's multi-parent
    annotation is kept as ``[task 30 (2 parents)]``.
    """
    if not name.startswith(_TASK_PREFIX):
        return name

    rest = name[len(_TASK_PREFIX) :]
    head, sep, tail = rest.rpartition(":")
    label = head if sep and tail.isascii() and tail.isdigit() else rest
    label = label.strip()
    if not label:
        return "[task]"

    match = _TASK_LABEL_RE.match(label)
    if match:
        task_id, parents = match.groups()
        if parents:
            return f"[task {task_id} ({parents} parents)]"
        return f"[task {task_id}]"
    return f"[task {label}]"


def task_id_from_name(name: str) -> str | None:
    """Return the task id (``"30"`` for ``[task 30]`` or ``<task>:Task-30:0``)."""
    normalized = normalize_task_name(name)
    if normalized == "[task]":
        return None
    match = _TASK_BAND_RE.match(normalized)
    if match is None:
        return None
    label = _TASK_PARENT_SUFFIX_RE.sub("", match.group(1)).strip()
    return label or None


def _sort_children(children: list[TreeNode]) -> list[TreeNode]:
    children.sort(key=lambda child: (-child["value"], child["name"]))
    return children


def _merge_same_name(left: TreeNode, right: TreeNode) -> TreeNode:
    merged = dict(left)
    merged["value"] = left["value"] + right["value"]
    merged["children"] = _merge_children([*left["children"], *right["children"]])
    return merged


def _merge_children(children: list[TreeNode]) -> list[TreeNode]:
    groups: dict[str, TreeNode] = {}
    for child in children:
        existing = groups.get(child["name"])
        if existing is None:
            groups[child["name"]] = dict(child)
        else:
            groups[child["name"]] = _merge_same_name(existing, child)
    return _sort_children(list(groups.values()))


def _normalize_node(node: TreeNode) -> TreeNode:
    normalized = dict(node)
    normalized["name"] = normalize_task_name(node["name"])
    normalized["children"] = _merge_children(
        [_normalize_node(child) for child in node["children"]]
    )
    return normalized


def normalize_task_tree(tree: TreeNode) -> TreeNode:
    """Return a copy with every raw task marker renamed to a ``[task N]`` band.

    Values are untouched, so the root total still equals the full sample count.
    Sibling branches whose normalized names collide are merged path-wise. Inputs are
    never mutated.
    """
    return _normalize_node(tree)


def _has_task_band(node: TreeNode) -> bool:
    if is_task_frame_name(node["name"]):
        return True
    return any(_has_task_band(child) for child in node["children"])


def _prune_async(node: TreeNode, *, inside_task: bool) -> TreeNode | None:
    is_band = is_task_frame_name(node["name"])
    if inside_task or is_band:
        kept_children: list[TreeNode] = []
        for child in node["children"]:
            pruned = _prune_async(child, inside_task=True)
            if pruned is not None:
                kept_children.append(pruned)
        out = dict(node)
        out["children"] = kept_children
        return out

    kept: list[TreeNode] = []
    for child in node["children"]:
        if not _has_task_band(child):
            continue
        pruned = _prune_async(child, inside_task=False)
        if pruned is not None:
            kept.append(pruned)
    if node["name"] != "root" and not kept:
        return None

    out = dict(node)
    out["value"] = sum(child["value"] for child in kept)
    out["children"] = _sort_children(kept)
    return out


def async_only_tree(tree: TreeNode) -> TreeNode:
    """Keep only branches containing a task band, grouped under their OS threads.

    Task bands and everything below them are preserved (including nested parent
    task bands in an await chain). Ancestors on the path from ``root`` down to a
    task band get their ``value`` recomputed from kept children, so an async-only
    root total is the number of async samples rather than the full capture count.
    """
    normalized = normalize_task_tree(tree)
    pruned = _prune_async(normalized, inside_task=False)
    assert pruned is not None
    return pruned
