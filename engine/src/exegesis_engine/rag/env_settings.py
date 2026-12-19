"""Read the numeric environment settings of the local retrieval stack."""
from __future__ import annotations

import logging
import math
import os


def read_env_number(
    name: str,
    default: float,
    *,
    log: logging.Logger,
    minimum: float = 0,
    exclusive_minimum: bool = False,
    integer: bool = False,
) -> float:
    """Return the number set in environment variable ``name``, or ``default``.

    Surrounding whitespace is ignored and an unset or empty value gives the
    default silently.  A value that does not parse (as an integer when
    ``integer`` is set), is not finite or is below ``minimum`` (or equal to
    it with ``exclusive_minimum``) is logged as a warning on ``log`` and
    gives the default.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    raw = raw.strip()
    # ``os.environ`` cannot hold a NUL byte, but callers and tests may
    # substitute their own mapping; a value with one is refused as before.
    if "\x00" in raw:
        log.warning("%s contains null bytes", name)
        return default
    if not raw:
        return default
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        log.warning("Invalid %s value: %s. Using default of %s.", name, raw, default)
        return default
    if (
        not math.isfinite(value)
        or value < minimum
        or (exclusive_minimum and value == minimum)
    ):
        bound = ">" if exclusive_minimum else ">="
        log.warning(
            "%s is %s, but must be finite and %s %s. Using default of %s.",
            name, raw, bound, minimum, default,
        )
        return default
    return value
