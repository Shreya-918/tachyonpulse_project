"""T0.6 guard: the diff report must expose per-function deltas.

The differential flamegraph embeds its tree (and string table) in
``const EMBEDDED_DATA = {...}``. ``pulse/engine/diff.py`` (T3.2) will read the same
payload, so the parser is pinned here: a renamed key or a changed shape fails the test
instead of silently producing an empty diff in the dashboard.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SPIKES = Path(__file__).resolve().parents[1] / "spikes"
sys.path.insert(0, str(SPIKES))

import spike_diff as spike


def build_html(strings: list[str], tree: dict) -> str:
    payload = json.dumps({"strings": strings, **tree})
    return f"<html><script>const EMBEDDED_DATA = {payload};</script></html>"


STRINGS = ["<module>", "alpha", "beta", "beta (app.py:29)"]
TREE = {
    "name": 0,
    "value": 3000,
    "children": [
        {"name": 3, "funcname": 2, "value": 1800, "diff": 1399.0},
        {"name": 1, "funcname": 1, "value": 632, "diff": -1494.0},
    ],
}


def test_embedded_data_round_trips() -> None:
    data = spike.embedded_data(build_html(STRINGS, TREE))
    assert data["value"] == 3000
    assert len(data["children"]) == 2


def test_deltas_are_grouped_per_function() -> None:
    data = spike.embedded_data(build_html(STRINGS, TREE))
    deltas = spike.deltas_by_function(data, {"alpha", "beta"})
    assert deltas["beta"] == [1399.0]
    assert deltas["alpha"] == [-1494.0]


def test_missing_embedded_data_is_an_error() -> None:
    with pytest.raises(SystemExit):
        spike.embedded_data("<html>no data here</html>")
