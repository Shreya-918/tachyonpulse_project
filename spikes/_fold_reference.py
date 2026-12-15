"""Reference C2 -> C3 fold in Python, used to check the Rust sidecar.

This is spike/harness code, not the product engine (that is T1.5/T1.6). Its only job is
to be an independent, deliberately simple implementation of the same contract, so
``spikes/spike_rust.py`` and ``tests/test_rust_fold.py`` can compare bytes.
"""
from __future__ import annotations

import json
from collections.abc import Iterable


class FoldError(ValueError):
    """A folded line violates C2."""


def parse_line(line: str, lineno: int) -> tuple[list[str], int]:
    text = line.rstrip("\r\n")
    if not text.strip():
        return [], 0

    if " " not in text:
        raise FoldError(f"line {lineno}: missing count, expected '<stack> <count>'")
    stack, count_text = text.rsplit(" ", 1)
    if not (count_text.isascii() and count_text.isdigit() and int(count_text) > 0):
        raise FoldError(f"line {lineno}: count is not a positive integer: {count_text!r}")

    frames = stack.split(";")
    if any(not frame for frame in frames):
        raise FoldError(f"line {lineno}: empty frame in {stack!r}")
    return frames, int(count_text)


def fold_lines(lines: Iterable[str]) -> dict:
    # Internal tree: value + name -> child, so insertion is O(depth).
    root: dict = {"value": 0, "children": {}}

    for lineno, line in enumerate(lines, 1):
        frames, count = parse_line(line, lineno)
        if not frames:
            continue
        node = root
        node["value"] += count
        for frame in frames:
            node = node["children"].setdefault(frame, {"value": 0, "children": {}})
            node["value"] += count

    return _to_node("root", root)


def _to_node(name: str, node: dict) -> dict:
    children = [_to_node(child_name, child) for child_name, child in node["children"].items()]
    children.sort(key=lambda child: (-child["value"], child["name"]))
    return {"name": name, "value": node["value"], "children": children}


def dumps(tree: dict) -> str:
    """Compact JSON in C3 field order, matching what serde_json emits."""
    return json.dumps(tree, ensure_ascii=False, separators=(",", ":"))
