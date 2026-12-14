"""Bounded, paged results (docs/tool-contract.md, "Paging")."""

from collections.abc import Sequence
from typing import Any

from pyvoyant.errors import ToolFailure

MAX_PAGE = 1000


def check_range(max_items: int, offset: int) -> None:
    if not 1 <= max_items <= MAX_PAGE:
        raise ToolFailure(f"max must be between 1 and {MAX_PAGE}, got {max_items}.")
    if offset < 0:
        raise ToolFailure(f"offset must be 0 or greater, got {offset}.")


def page(items: Sequence[Any], max_items: int, offset: int) -> dict[str, Any]:
    """One page of ``items``. ``nextOffset`` is present exactly when ``truncated`` is true."""
    check_range(max_items, offset)
    chunk = list(items[offset : offset + max_items])
    result: dict[str, Any] = {"items": chunk, "total": len(items), "truncated": False}
    if offset + len(chunk) < len(items):
        result["truncated"] = True
        result["nextOffset"] = offset + len(chunk)
    return result
