"""Normalize ``updated_at`` values read back from on-disk state during recovery."""

from __future__ import annotations

from datetime import datetime, timezone

__all__ = ["fold_trailing_zulu", "has_trailing_zulu", "parse_recovered_timestamp"]


def has_trailing_zulu(candidate: str) -> bool:
    """Return whether ``candidate`` ends with a UTC zulu designator (``z``/``Z``).

    Only the final character counts: a ``z`` anywhere else cannot be an ISO-8601
    zone designator and must make parsing fail rather than be folded. This is
    the single definition :func:`fold_trailing_zulu` and
    :func:`parse_recovered_timestamp` share.
    """

    return candidate.endswith(("z", "Z"))


def fold_trailing_zulu(candidate: str) -> str:
    """Fold a trailing lowercase ``z`` UTC designator to uppercase ``Z``.

    Hand-edited or legacy timestamps sometimes spell UTC as ``...00z``. Only the
    trailing designator (per :func:`has_trailing_zulu`) is rewritten; any other
    ``z`` is left for the parser to reject. Folding is idempotent.
    """

    if has_trailing_zulu(candidate):
        return candidate[:-1] + "Z"
    return candidate


def parse_recovered_timestamp(value: object) -> str | None:
    """Parse an on-disk ``updated_at`` value into a canonical UTC ISO-8601 string.

    Surrounding whitespace is stripped, a trailing zulu designator (either
    case) is rewritten to ``+00:00`` (``datetime.fromisoformat`` rejects ``Z``
    on Python 3.9), a naive value is taken as UTC, and the result is emitted in
    the ``+00:00`` spelling. ``None`` is returned for non-strings, blanks,
    anything ``fromisoformat`` rejects, a ``Z`` that is not the final
    character, and a value whose UTC instant falls outside the years
    ``datetime`` can represent, so a caller treats every unusable timestamp the
    same way.
    """

    if not isinstance(value, str):
        return None
    candidate = fold_trailing_zulu(value.strip())
    if not candidate:
        return None
    if has_trailing_zulu(candidate):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc).isoformat()
    except (OverflowError, ValueError):
        # A value at the edge of the supported range parses (year 1 with a
        # positive offset, year 9999 with a negative one) but has no UTC
        # equivalent to emit. It is unrecoverable like any other malformed
        # timestamp; raising here would abort the recovery reader instead of
        # letting it quarantine the state that carries the value.
        return None
