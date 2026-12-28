"""T1.11 guards: smoke-test assertions, report output, and failure modes."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_FOLDED = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"
sys.path.insert(0, str(ROOT / "scripts"))

import smoke


def write_chunk(session_dir: Path, name: str, text: str) -> Path:
    chunks = session_dir / "chunks"
    chunks.mkdir(parents=True, exist_ok=True)
    path = chunks / name
    path.write_text(text, encoding="utf-8")
    return path


def test_load_folded_tree_parses_chunks_and_checks_root_total(tmp_path: Path) -> None:
    session_dir = tmp_path / "s_20261222T100000_1"
    shutil.copyfile(FIXTURE_FOLDED, write_chunk(session_dir, "000001.folded", ""))

    tree, files, samples = smoke.load_folded_tree(session_dir)

    assert len(files) == 1
    assert samples == 4063
    assert tree["value"] == 4063
    assert smoke.tree_has_frame(tree, "[task 30]")
    assert not smoke.tree_has_frame(tree, "<task>:Task-30:0")


def test_load_folded_tree_rejects_missing_or_empty_chunks(tmp_path: Path) -> None:
    session_dir = tmp_path / "s_20261222T100000_2"
    (session_dir / "chunks").mkdir(parents=True)
    with pytest.raises(smoke.SmokeError, match="no folded chunks"):
        smoke.load_folded_tree(session_dir)

    write_chunk(session_dir, "000001.folded", "\n")
    with pytest.raises(smoke.SmokeError, match="zero samples"):
        smoke.load_folded_tree(session_dir)


def test_load_folded_tree_rejects_malformed_folded_text(tmp_path: Path) -> None:
    session_dir = tmp_path / "s_20261222T100000_3"
    write_chunk(session_dir, "000001.folded", "not-a-valid-line\n")
    with pytest.raises(smoke.SmokeError, match="cannot parse"):
        smoke.load_folded_tree(session_dir)


def test_tree_has_frame_walks_all_branches() -> None:
    tree = {
        "name": "root",
        "value": 10,
        "children": [
            {"name": "tid:1", "value": 4, "children": [{"name": "a.py:f:1", "value": 4, "children": []}]},
            {
                "name": "tid:2",
                "value": 6,
                "children": [
                    {"name": "app.py:block:18", "value": 6, "children": []},
                ],
            },
        ],
    }
    assert smoke.tree_has_frame(tree, "app.py:block:18")
    assert not smoke.tree_has_frame(tree, "app.py:cpu:149")


def test_main_reports_smoke_failure_with_nonzero_exit(monkeypatch, capsys) -> None:
    def boom(**_kwargs):
        raise smoke.SmokeError("expected frame 'app.py:block:18' was not captured")

    monkeypatch.setattr(smoke, "run_smoke", boom)
    assert smoke.main(["--no-open"]) == 1
    captured = capsys.readouterr()
    assert "smoke: FAILED" in captured.err
    assert "app.py:block:18" in captured.err


def test_smoke_end_to_end_produces_tree_and_report(tmp_path: Path) -> None:
    result = smoke.run_smoke(
        out_root=tmp_path,
        duration_s=2.0,
        rate_hz=500,
        open_report=False,
    )

    assert result.session_dir.parent == tmp_path
    assert result.session_dir.name == result.session_id
    assert result.samples > 0
    assert result.tree["value"] == result.samples
    assert result.folded_files
    assert result.report_path == result.session_dir / "report.html"
    assert result.report_path.stat().st_size > 0

    manifest = json.loads((result.session_dir / "session.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["total_samples"] > 0
    assert manifest["pid"] == result.target_pid

    html = result.report_path.read_text(encoding="utf-8")
    assert "FLAMEGRAPH_DATA" in html
    assert smoke.BLOCK_FRAME in html
