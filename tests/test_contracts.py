"""Contract tests: the guard that keeps the layers compatible.

These tests do not import product code (some modules are built later), so they run from
day 1 and must stay green on every commit. Changing a contract in `docs/contracts.md`
requires updating this file in the same commit.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CHUNK_RE = re.compile(r"^\d{6}\.folded$")
EXPECTED_FIXTURE_TOTAL = 4063
EXPECTED_FIXTURE_LINES = 3


def test_repo_layout_exists() -> None:
    for rel in (
        "pulse/agent",
        "pulse/engine",
        "pulse/server",
        "pulse/ui",
        "docs",
        "fixtures",
        "tests",
        "spikes",
        "bench",
        "targets",
        "rust",
    ):
        assert (ROOT / rel).is_dir(), f"missing directory: {rel}"


def test_python_version_is_pinned() -> None:
    assert (ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.15.2"


def test_contracts_document_defines_all_sections() -> None:
    text = (ROOT / "docs" / "contracts.md").read_text(encoding="utf-8")
    for tag in ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8"):
        assert f"## {tag}" in text, f"contracts.md is missing {tag}"


def test_folded_fixture_matches_c2() -> None:
    path = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    assert len(lines) == EXPECTED_FIXTURE_LINES

    total = 0
    for line in lines:
        head, count = line.rsplit(" ", 1)
        assert count.isdigit(), f"count is not an integer: {line!r}"
        assert int(count) > 0
        total += int(count)

        frames = head.split(";")
        assert frames and all(frames), f"empty frame in: {line!r}"
        for frame in frames:
            assert ":" in frame, f"frame is not file:func:line: {frame!r}"

    assert total == EXPECTED_FIXTURE_TOTAL


def test_chunk_naming_contract() -> None:
    assert CHUNK_RE.match("000001.folded")
    assert CHUNK_RE.match("123456.folded")
    assert not CHUNK_RE.match("1.folded")
    assert not CHUNK_RE.match("000001.txt")
    assert not CHUNK_RE.match("chunk-1.folded")


def test_no_cross_imports_between_layer_packages() -> None:
    """C0: the data layers must communicate through files, not imports."""
    forbidden = {
        "engine": r"^\s*(?:from|import)\s+pulse\.agent\b",
        "agent": r"^\s*(?:from|import)\s+pulse\.engine\b",
        "server": r"^\s*(?:from|import)\s+pulse\.agent\b",
    }
    for package, pattern in forbidden.items():
        regex = re.compile(pattern, re.MULTILINE)
        for path in (ROOT / "pulse" / package).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert not regex.search(text), f"{path} violates the C0 import rule"
