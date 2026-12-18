"""Parse C2 folded stack lines into frames.

This is the engine's only reader of the producer's folded format. The tree builder,
differ and report renderer all consume these frames, so parsing rules are kept exactly
in sync with ``docs/contracts.md`` C2:

* the count is split off with the **last** space;
* frames are split on ``;``;
* a Python frame is parsed from the **right** (``rsplit(":", 2)``) because Windows
  paths contain a colon;
* a non-integer trailing part means ``line=None``, never an exception;
* ``tid:<digits>``, ``<task>:...``, ``<native>`` and ``<GC>`` are markers.

Layer: ``pulse.engine`` (C0). Imports nothing from ``pulse.agent``/``pulse.server``.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

KIND_THREAD = "thread"
KIND_TASK = "task"
KIND_SPECIAL = "special"
KIND_PYTHON = "python"
FRAME_KINDS = (KIND_THREAD, KIND_TASK, KIND_SPECIAL, KIND_PYTHON)

ParsedStack = tuple[list["Frame"], int]


class FoldedParseError(ValueError):
    """A folded line violates contract C2."""


@dataclass(frozen=True, slots=True)
class Frame:
    """One C2 frame. ``name`` is the exact text, used as the tree node name."""

    name: str
    kind: str
    file: str | None
    func: str
    line: int | None


def _is_int(text: str) -> bool:
    return bool(text) and text.isascii() and text.isdigit()


def _parse_frame(frame: str) -> Frame:
    if frame.startswith("tid:") and frame[4:].isdigit():
        return Frame(name=frame, kind=KIND_THREAD, file=None, func=frame, line=None)

    if frame.startswith("<task>:"):
        _marker, _sep, rest = frame.partition(":")
        func, sep, tail = rest.rpartition(":")
        if sep and _is_int(tail):
            return Frame(
                name=frame,
                kind=KIND_TASK,
                file=None,
                func=func,
                line=int(tail),
            )
        return Frame(name=frame, kind=KIND_TASK, file=None, func=rest, line=None)

    if frame.startswith("<") and frame.endswith(">") and ":" not in frame:
        return Frame(name=frame, kind=KIND_SPECIAL, file=None, func=frame, line=None)

    # file:func:line - the last part is the line only when it is an integer.
    head, sep, tail = frame.rpartition(":")
    if sep and _is_int(tail):
        filename, sep2, funcname = head.rpartition(":")
        if sep2:
            return Frame(
                name=frame,
                kind=KIND_PYTHON,
                file=filename or None,
                func=funcname,
                line=int(tail),
            )

    # No usable line number: split file/func on the last colon and keep line=None.
    filename, sep, funcname = frame.rpartition(":")
    if sep and funcname:
        return Frame(
            name=frame,
            kind=KIND_PYTHON,
            file=filename or None,
            func=funcname,
            line=None,
        )

    return Frame(name=frame, kind=KIND_PYTHON, file=None, func=frame, line=None)


def parse_line(line: str) -> ParsedStack:
    """Parse one folded line into ``(frames, count)``.

    Frame order is preserved from root to leaf. A blank line is an error here; use
    :func:`parse_file` (or skip blanks yourself) when reading a whole file.
    """
    text = line.rstrip("\r\n")
    if not text.strip():
        raise FoldedParseError("empty folded line")

    if " " not in text:
        raise FoldedParseError("missing count, expected '<stack> <count>'")
    stack, count_text = text.rsplit(" ", 1)
    if not _is_int(count_text) or int(count_text) <= 0:
        raise FoldedParseError(f"count is not a positive integer: {count_text!r}")

    frame_texts = stack.split(";")
    if any(not frame for frame in frame_texts):
        raise FoldedParseError(f"empty frame in {stack!r}")

    return [_parse_frame(frame) for frame in frame_texts], int(count_text)


def parse_file(path: str | Path) -> Iterator[ParsedStack]:
    """Yield ``(frames, count)`` for every non-blank line in a folded file.

    Errors carry the file path and 1-based line number so a bad capture is easy to
    locate. Files are read as UTF-8 with ``surrogatepass`` to match the sampler's
    output on paths that are not valid UTF-8.
    """
    source = Path(path)
    try:
        handle = source.open("r", encoding="utf-8", errors="surrogatepass")
    except OSError as exc:
        raise FoldedParseError(f"cannot read {source}: {exc}") from exc

    with handle:
        for lineno, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                yield parse_line(line)
            except FoldedParseError as exc:
                raise FoldedParseError(f"{source}:{lineno}: {exc}") from None
