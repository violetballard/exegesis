from __future__ import annotations

import re

from exegesis_engine.api.commands.command_lookup import canonical_command as _canonical_command


def canonical_command(name: str) -> str:
    """Validate a command name, then resolve it exactly as the catalog's canonical_command does.

    The catalog's function normalizes any string; this one first refuses names
    that are not plain words (wrong type, too long, null bytes, punctuation),
    so a caller that must not pass such a name on gets a ValueError instead.
    """
    if not isinstance(name, str):
        raise TypeError("name must be a string")
    if len(name) > 255:
        raise ValueError("name length cannot exceed 255 characters")
    if "\x00" in name:
        raise ValueError("name cannot contain null bytes")
    if not name.strip():
        raise ValueError("name cannot be empty or whitespace only")
    if not re.match(r"^[a-zA-Z0-9\-_ \.]+$", name):
        raise ValueError("name contains invalid punctuation or special characters")
    stripped = name.strip()
    for word in re.split(r"[\-_ ]+", stripped):
        if len(word) > 50:
            raise ValueError("individual words in name cannot exceed 50 characters")
    return str(_canonical_command(name))
