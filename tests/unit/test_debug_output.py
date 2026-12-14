"""The bounded buffer that keeps a launched program's most recent output."""

from pyvoyant.debug.engine import OutputBuffer


def test_the_most_recent_output_is_kept_and_a_cut_is_reported():
    buffer = OutputBuffer(limit=10)
    buffer.add("12345")
    assert buffer.tail(100) == ("12345", False)
    assert buffer.tail(2) == ("45", True)
    buffer.add("6789abcdef")
    assert buffer.tail(100) == ("6789abcdef", True)  # older output was dropped
    buffer.clear()
    assert buffer.tail(100) == ("", False)
