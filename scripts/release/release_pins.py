#!/usr/bin/env python3
"""The release version, app bundle identifier and native dependency pins.

They are kept once, in release_pins.json beside this file. The Python release
scripts read that file; the shell scripts call this one with the key they need,
for example `release_pins.py wezterm_tag`. pyproject.toml keeps its own literal
version for Briefcase, and the release readiness audit checks it against these.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

PINS_FILE = Path(__file__).resolve().with_name("release_pins.json")
KEYS = ("version", "bundle_id", "wezterm_tag", "wezterm_revision", "sqlite_lembed_revision")


def load(path: Path = PINS_FILE) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or set(data) != set(KEYS)
        or not all(isinstance(data[key], str) and data[key] and data[key] == data[key].strip() for key in KEYS)
    ):
        raise ValueError(f"{path.name} must hold exactly {', '.join(KEYS)} as non-empty strings")
    return data


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in KEYS:
        print(f"usage: {Path(sys.argv[0]).name} {{{'|'.join(KEYS)}}}", file=sys.stderr)
        sys.exit(2)
    print(load()[sys.argv[1]])
