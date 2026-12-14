"""T0.5 guard: injected code must be self-contained.

Remote-exec scripts have no ``__file__`` and no argv, so every absolute path has to be
baked in before injection. If someone reintroduces ``Path(__file__)`` in the template,
the injection fails silently inside the target — this test catches it before that.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "spikes" / "_inject_marker.py"


def test_template_never_reads_dunder_file() -> None:
    tree = ast.parse(TEMPLATE.read_text(encoding="utf-8"))
    used = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == "__file__"]
    assert not used, "injected scripts have no __file__; bake absolute paths"


def test_template_bakes_the_output_path() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert '"__OUTPUT__"' in text, "keep the placeholder for the real marker path"
    generated = text.replace('"__OUTPUT__"', repr("C:/tmp/marker.json"))
    compile(generated, "injected", "exec")
