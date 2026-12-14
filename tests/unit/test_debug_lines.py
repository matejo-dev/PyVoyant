"""Choosing a breakpoint's file and line from the source text, on files written here."""

import os
from pathlib import Path

import pytest

from pyvoyant.debug import lines
from pyvoyant.debug.lines import choose_line, resolve_file
from pyvoyant.errors import ToolFailure

SOURCE = """\
def price(order, items):
    total = sum(items)
    return total


def again(items):
    total = sum(items)
    return total  # the second return
    return totals
"""


@pytest.fixture
def source(tmp_path: Path) -> str:
    path = tmp_path / "pkg" / "orders.py"
    path.parent.mkdir()
    path.write_text(SOURCE, encoding="utf-8")
    return str(path)


def test_a_relative_file_is_taken_from_the_working_directory(tmp_path, source):
    assert resolve_file("pkg/orders.py", str(tmp_path)) == source
    assert resolve_file(os.path.join("pkg", "..", "pkg", "orders.py"), str(tmp_path)) == source
    assert resolve_file(source, "/nowhere") == source


def test_a_missing_or_empty_file_is_refused_with_where_it_was_looked_for(tmp_path):
    with pytest.raises(ToolFailure, match=r"There is no file .*missing\.py.*working directory"):
        resolve_file("missing.py", str(tmp_path))
    with pytest.raises(ToolFailure, match="file is empty"):
        resolve_file("  ", str(tmp_path))


def test_the_text_of_a_line_finds_it_whatever_its_indentation(source):
    assert choose_line(source, "return total  # the second return", None) == 8
    assert choose_line(source, "def again(items):", None) == 6


def test_exact_text_wins_over_a_line_that_only_contains_it(source):
    # "return total" is contained in three lines and equal to one of them.
    assert choose_line(source, "return total", None) == 3


def test_several_matches_need_line_and_the_nearest_is_taken(source):
    message = None
    with pytest.raises(ToolFailure) as refused:
        choose_line(source, "total = sum(items)", None)
    message = str(refused.value)
    assert "2 lines" in message and "line 2:" in message and "line 7:" in message
    assert choose_line(source, "total = sum(items)", 6) == 7
    assert choose_line(source, "total = sum(items)", 1) == 2


def test_two_matches_equally_near_are_not_guessed(tmp_path):
    path = tmp_path / "twice.py"
    path.write_text("x = 1\npass\nx = 1\n", encoding="utf-8")
    with pytest.raises(ToolFailure, match="equally near line 2"):
        choose_line(str(path), "x = 1", 2)


def test_text_found_nowhere_or_not_one_line_is_refused(source):
    with pytest.raises(ToolFailure, match="No line of"):
        choose_line(source, "not in the file", None)
    with pytest.raises(ToolFailure, match="one source line"):
        choose_line(source, "a\nb", None)
    with pytest.raises(ToolFailure, match="one source line"):
        choose_line(source, "   ", None)


def test_without_text_the_line_number_is_checked_against_the_file(source):
    assert choose_line(source, None, 9) == 9
    with pytest.raises(ToolFailure, match="has 9 lines: line 10"):
        choose_line(source, None, 10)
    with pytest.raises(ToolFailure, match=r"content .* or line"):
        choose_line(source, None, None)


def test_many_candidates_are_listed_only_up_to_a_bound(tmp_path):
    path = tmp_path / "many.py"
    path.write_text("x = 1\n" * 15, encoding="utf-8")
    with pytest.raises(ToolFailure, match=r"15 lines .*\(and 5 more\)"):
        choose_line(str(path), "x = 1", None)


def test_a_file_too_large_to_read_asks_for_the_line_number(tmp_path, monkeypatch):
    monkeypatch.setattr(lines, "MAX_SOURCE_BYTES", 10)
    path = tmp_path / "big.py"
    path.write_text("x = 1\n" * 3, encoding="utf-8")
    with pytest.raises(ToolFailure, match="pass line instead"):
        choose_line(str(path), "x = 1", None)
