"""Float conversion shared by every reader of a stored embedding."""
from __future__ import annotations

from collections.abc import Iterable


def float_values(values: Iterable[object]) -> tuple[float, ...]:
    """Convert each value with float(), reporting overflow as ValueError.

    float() already raises ValueError for text it cannot parse; an int too
    large for a float raises OverflowError instead, which callers that reject
    invalid stored rows by catching ValueError would otherwise let escape.
    """
    try:
        return tuple(float(value) for value in values)
    except OverflowError as exc:
        raise ValueError("embedding value is too large for a float") from exc
