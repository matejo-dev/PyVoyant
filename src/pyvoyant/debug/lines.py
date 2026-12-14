"""Choosing the line of a breakpoint: from the source text of the line, or its number.

A breakpoint's file is a path on disk that the server shares with the target (the
debug profile is a local tool). The text of the line is preferred to its number: it
survives a miscount and a file that changed by a few lines.
"""

import os
from pathlib import Path

from pyvoyant.errors import ToolFailure

MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_CANDIDATES = 10
SHOWN_TEXT = 80


def resolve_file(file: str, base: str) -> str:
    """An absolute path to an existing file; a relative ``file`` is taken from ``base``."""
    if not file.strip():
        raise ToolFailure("file is empty: pass the path of a source file.")
    path = Path(file)
    if not path.is_absolute():
        path = Path(base) / path
    if not path.is_file():
        raise ToolFailure(
            f"There is no file {path}. A relative path is taken from the target's working "
            f"directory ({base}); pass an absolute path otherwise."
        )
    return os.path.abspath(path)  # "..", as written, would not match the path the code runs from


def _rows(path: str) -> list[str]:
    with open(path, "rb") as source:
        data = source.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise ToolFailure(
            f"{path} is larger than {MAX_SOURCE_BYTES // (1024 * 1024)} MiB: pass line instead."
        )
    return data.decode("utf-8", "replace").splitlines()


def _candidates(rows: list[str], lines: list[int]) -> str:
    shown = [f"line {n}: {rows[n - 1].strip()[:SHOWN_TEXT]}" for n in lines[:MAX_CANDIDATES]]
    more = f" (and {len(lines) - MAX_CANDIDATES} more)" if len(lines) > MAX_CANDIDATES else ""
    return "; ".join(shown) + more


def choose_line(path: str, content: str | None, line: int | None) -> int:
    """The 1-based line to break on.

    With ``content``, the lines whose text equals it (ignoring surrounding blanks) are the
    matches, or else the lines that contain it; ``line`` then picks the nearest match.
    Without it, ``line`` is the answer.
    """
    rows = _rows(path)
    if content is None:
        if line is None:
            raise ToolFailure("Pass content (the source text of the line, preferred) or line.")
        if not 1 <= line <= len(rows):
            raise ToolFailure(f"{path} has {len(rows)} lines: line {line} is not one of them.")
        return line
    needle = content.strip()
    if not needle or "\n" in needle:
        raise ToolFailure("content must be the text of one source line.")
    matches = [n for n, row in enumerate(rows, 1) if row.strip() == needle]
    if not matches:
        matches = [n for n, row in enumerate(rows, 1) if needle in row]
    if not matches:
        raise ToolFailure(f"No line of {path} contains that text. Check the file, or pass line alone.")
    if len(matches) == 1:
        return matches[0]
    if line is None:
        raise ToolFailure(
            f"{len(matches)} lines of {path} match: {_candidates(rows, matches)}. "
            "Pass line to pick one, or a longer content."
        )
    nearest = sorted(matches, key=lambda n: abs(n - line))
    if abs(nearest[0] - line) == abs(nearest[1] - line):
        raise ToolFailure(
            f"Two matching lines are equally near line {line}: {_candidates(rows, nearest[:2])}. "
            "Pass the line of the one you mean."
        )
    return nearest[0]
