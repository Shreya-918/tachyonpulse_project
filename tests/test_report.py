"""T1.7 guards: self-contained static HTML flamegraph report."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"
VENDOR = ROOT / "pulse" / "engine" / "vendor"
DATA_RE = re.compile(r"const FLAMEGRAPH_DATA = (.*?);\n\nconst data =", re.DOTALL)

sys.path.insert(0, str(ROOT))
from pulse.engine.folded import parse_file
from pulse.engine.report import render_static
from pulse.engine.tree import build_tree


def fixture_tree() -> dict:
    return build_tree(parse_file(FIXTURE))


def embedded_tree(html: str) -> object:
    match = DATA_RE.search(html)
    assert match is not None, "FLAMEGRAPH_DATA payload was not embedded"
    return json.loads(match.group(1))


def test_render_static_is_offline_self_contained_and_matches_c3(tmp_path: Path) -> None:
    tree = fixture_tree()
    out = tmp_path / "runs" / "s_test" / "report.html"
    html = render_static(
        tree,
        title="Chaos <demo>",
        session_id="s_test",
        pid=20968,
        rate_hz=1000,
        captured_at="2026-12-11T10:15:00Z",
        output=out,
    )

    assert out.read_text(encoding="utf-8") == html
    assert html.startswith("<!doctype html>")
    assert "<title>Chaos &lt;demo&gt;</title>" in html
    assert "<h1>Chaos &lt;demo&gt;</h1>" in html
    for text in ("20968", "1000 Hz", "2026-12-11T10:15:00Z", "s_test", "4,063"):
        assert text in html
    assert embedded_tree(html) == tree

    # The three vendored assets are inlined verbatim.
    for name in ("d3.min.js", "d3-flamegraph.min.js", "d3-flamegraph.css"):
        assert (VENDOR / name).read_text(encoding="utf-8") in html

    # No external resources or network calls are required to view the report.
    assert "const data = FLAMEGRAPH_DATA;" in html
    assert "flamegraph()" in html
    assert "tooltip.show" in html
    assert "resetZoom()" in html
    for forbidden in (
        "<script src=",
        "<link ",
        "<img ",
        "@import",
        "url(http",
        "url(//",
    ):
        assert forbidden not in html


def test_tree_and_metadata_are_escaped_for_html_and_script_contexts() -> None:
    evil = '</script><script>alert("x")</script>&\u2028\u2029'
    tree = {
        "name": "root",
        "value": 7,
        "children": [{"name": evil, "value": 7, "children": []}],
    }
    html = render_static(
        tree,
        title="</title><script>alert(1)</script>",
        session_id="<i>id</i>",
        pid=42,
        rate_hz=1000.0,
        captured_at="<b>now</b>",
    )

    assert "</script><script>alert" not in html
    assert "\\u003c/script\\u003e" in html
    assert embedded_tree(html) == tree
    assert "<title>&lt;/title&gt;&lt;script&gt;alert(1)&lt;/script&gt;</title>" in html
    assert "<b>now</b>" not in html
    assert "&lt;b&gt;now&lt;/b&gt;" in html
    assert "<i>id</i>" not in html
    assert "&lt;i&gt;id&lt;/i&gt;" in html
    assert "1000 Hz" in html
    assert "1000.0" not in html


def test_empty_tree_renders_zero_samples() -> None:
    tree = {"name": "root", "value": 0, "children": []}
    html = render_static(tree)
    assert embedded_tree(html) == tree
    assert '<span class="chip-label">Samples</span><span class="chip-value">0</span>' in html


@pytest.mark.parametrize(
    ("tree", "error", "message"),
    [
        ({"name": "other", "value": 1, "children": []}, ValueError, "root name"),
        ({"name": "root", "value": -1, "children": []}, ValueError, "non-negative"),
        ({"name": "root", "value": True, "children": []}, TypeError, "'value'"),
        ({"name": "root", "value": 1.5, "children": []}, TypeError, "'value'"),
        ({"name": "root", "value": 1, "children": {}}, TypeError, "'children'"),
        (
            {"name": "root", "value": 1, "children": [{"name": "", "value": 1, "children": []}]},
            ValueError,
            "must not be empty",
        ),
        ({"name": "root", "value": 1, "children": [{"name": 5, "value": 1, "children": []}]}, TypeError, "'name'"),
        ({"name": "root", "value": 1, "children": [{"name": "x", "value": 1}]}, TypeError, "'children'"),
        ({"name": "root", "value": 1, "children": ["x"]}, TypeError, "expected an object"),
    ],
)
def test_rejects_invalid_c3_input(tree: object, error: type[Exception], message: str) -> None:
    with pytest.raises(error, match=message):
        render_static(tree)  # type: ignore[arg-type]
