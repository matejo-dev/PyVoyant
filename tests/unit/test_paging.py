import pytest

from pyvoyant.errors import ToolFailure
from pyvoyant.paging import page


def test_a_page_in_the_middle_says_where_the_next_one_starts():
    assert page(list(range(10)), 3, 3) == {
        "items": [3, 4, 5],
        "total": 10,
        "truncated": True,
        "nextOffset": 6,
    }


def test_the_last_page_has_no_next_offset():
    assert page(list(range(10)), 3, 9) == {"items": [9], "total": 10, "truncated": False}


def test_an_offset_past_the_end_is_an_empty_page_not_an_error():
    assert page([1, 2], 5, 7) == {"items": [], "total": 2, "truncated": False}


@pytest.mark.parametrize(("max_items", "offset"), [(0, 0), (1001, 0), (10, -1)])
def test_out_of_range_arguments_are_refused_with_the_allowed_range(max_items, offset):
    with pytest.raises(ToolFailure, match="must be"):
        page([1], max_items, offset)
