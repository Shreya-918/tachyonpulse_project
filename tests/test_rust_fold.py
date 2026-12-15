"""T0.7 guard: the Rust sidecar must speak the same C2 -> C3 contract as Python.

The test **skips** when the binary has not been built, because CI has no Rust
toolchain. The spike (`spikes/spike_rust.py`) is the evidence that the build itself
works; this test protects the wire format once the binary exists locally.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXE = (
    ROOT
    / "rust"
    / "pulse_fold"
    / "target"
    / "release"
    / f"pulse_fold{'.exe' if os.name == 'nt' else ''}"
)
FIXTURE = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"

sys.path.insert(0, str(ROOT / "spikes"))
import _fold_reference as reference

pytestmark = pytest.mark.skipif(
    not EXE.exists(),
    reason=f"pulse_fold not built ({EXE}); run: cargo build --release",
)


def run(stdin: bytes) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(EXE), "tree"], input=stdin, capture_output=True, check=False, timeout=60
    )


def test_fixture_matches_python_reference_byte_for_byte() -> None:
    raw = FIXTURE.read_bytes()
    expected = reference.dumps(
        reference.fold_lines(FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True))
    ).encode()
    result = run(raw)
    assert result.returncode == 0, result.stderr
    assert result.stdout.rstrip(b"\n") == expected


def test_tree_shape_is_c3_and_child_values_sorted() -> None:
    tree = json.loads(run(FIXTURE.read_bytes()).stdout)
    assert tree["name"] == "root"
    assert tree["value"] == 4063
    values = [child["value"] for child in tree["children"]]
    assert values == sorted(values, reverse=True), values
    assert tree["children"][0]["name"] == "tid:24892"


def test_bad_input_exits_2_with_empty_stdout() -> None:
    result = run(b"a;b nope\n")
    assert result.returncode == 2
    assert result.stdout == b""
    assert b"line 1" in result.stderr


def test_version_reports_the_package_version() -> None:
    result = subprocess.run(
        [str(EXE), "--version"], capture_output=True, check=False, timeout=60
    )
    assert result.returncode == 0
    assert result.stdout.decode().strip().startswith("pulse_fold ")
