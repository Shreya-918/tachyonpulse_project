"""T1.5 guards: C2 folded parsing, including Windows paths and marker frames."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "folded" / "tiny_uvicorn.folded"

sys.path.insert(0, str(ROOT))
from pulse.engine.folded import (
    KIND_PYTHON,
    KIND_SPECIAL,
    KIND_TASK,
    KIND_THREAD,
    FoldedParseError,
    Frame,
    parse_file,
    parse_line,
)


def test_canonical_line_from_contract() -> None:
    frames, count = parse_line(
        "tid:3636;<task>:Task-34:0;app.py:cpu:22;app.py:burn:7 507"
    )

    assert count == 507
    assert [frame.kind for frame in frames] == [
        KIND_THREAD,
        KIND_TASK,
        KIND_PYTHON,
        KIND_PYTHON,
    ]
    assert frames[0] == Frame("tid:3636", KIND_THREAD, None, "tid:3636", None)
    assert frames[1] == Frame("<task>:Task-34:0", KIND_TASK, None, "Task-34", 0)
    assert frames[2] == Frame("app.py:cpu:22", KIND_PYTHON, "app.py", "cpu", 22)
    assert frames[3] == Frame("app.py:burn:7", KIND_PYTHON, "app.py", "burn", 7)


def test_windows_path_is_split_from_the_right() -> None:
    frames, count = parse_line(r"C:\work\app.py:burn:7 5")

    assert count == 5
    assert len(frames) == 1
    assert frames[0].file == r"C:\work\app.py"
    assert frames[0].func == "burn"
    assert frames[0].line == 7
    assert frames[0].name == r"C:\work\app.py:burn:7"


def test_missing_line_number_never_raises() -> None:
    frames, count = parse_line("app.py:burn 4")
    assert count == 4
    assert frames[0].file == "app.py"
    assert frames[0].func == "burn"
    assert frames[0].line is None

    windows, _ = parse_line(r"C:\work\app.py:burn 1")
    assert windows[0].file == r"C:\work\app.py"
    assert windows[0].func == "burn"
    assert windows[0].line is None

    bare, _ = parse_line("GC 2")
    assert bare[0].file is None
    assert bare[0].func == "GC"
    assert bare[0].line is None


def test_special_markers() -> None:
    frames, _ = parse_line("<native>;<GC>;app.py:burn:1 9")
    assert frames[0].kind == KIND_SPECIAL
    assert frames[0].func == "<native>"
    assert frames[1].kind == KIND_SPECIAL
    assert frames[2].kind == KIND_PYTHON


def test_task_marker_without_offset() -> None:
    frames, _ = parse_line("<task>:Task-9 3")
    assert frames[0].kind == KIND_TASK
    assert frames[0].func == "Task-9"
    assert frames[0].line is None


def test_fixture_file_totals_and_kinds() -> None:
    stacks = list(parse_file(FIXTURE))

    assert len(stacks) == 3
    assert sum(count for _frames, count in stacks) == 4063
    assert stacks[0][0][0].kind == KIND_THREAD
    assert stacks[2][0][1].kind == KIND_TASK
    assert stacks[2][0][-1].name == "app.py:block:18"
    assert stacks[2][1] == 63


def test_file_parser_skips_blank_lines_and_handles_crlf(tmp_path) -> None:
    path = tmp_path / "mixed.folded"
    path.write_bytes(
        b"tid:1;app.py:f:2 3\r\n\r\n   \ntid:2;app.py:g:4 5\r\n"
    )

    stacks = list(parse_file(path))
    assert [count for _frames, count in stacks] == [3, 5]


def test_parse_line_rejects_bad_counts_and_frames() -> None:
    for line in ("", "   ", "tid:1;app.py:f:2", "tid:1 0", "tid:1 -2", "tid:1 2.5"):
        with pytest.raises(FoldedParseError):
            parse_line(line)

    with pytest.raises(FoldedParseError, match="empty frame"):
        parse_line("tid:1;;app.py:f:2 3")


def test_file_error_has_path_and_line_number(tmp_path) -> None:
    path = tmp_path / "bad.folded"
    path.write_text("tid:1;app.py:f:2 3\nbroken line\n", encoding="utf-8")

    with pytest.raises(FoldedParseError) as excinfo:
        list(parse_file(path))
    message = str(excinfo.value)
    assert str(path) in message
    assert ":2:" in message
    assert "positive integer" in message


def test_missing_file_is_reported_as_folded_error(tmp_path) -> None:
    with pytest.raises(FoldedParseError, match="cannot read"):
        list(parse_file(tmp_path / "missing.folded"))
