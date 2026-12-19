"""Plain-text output for CLI command runners."""

from __future__ import annotations

import sys


def write_command_output(text: str) -> None:
    """Write command text to stdout, ending it with one newline when non-empty."""
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
