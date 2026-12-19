#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path
import sys

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from export_public_source import (
    BINARY_EXPORT_SUFFIXES,
    DEFAULT_OUTPUT,
    _display_path,
    _has_symlink_component,
    _is_denied,
    allowed_destinations,
    copy_public_source,
    find_forbidden_export_content,
    included_paths,
    is_allowed_destination,
    load_manifest,
)

ROOT = Path(__file__).resolve().parents[2]


def verify_public_source(source_dir: Path = DEFAULT_OUTPUT) -> None:
    manifest = load_manifest()
    if _has_symlink_component(source_dir):
        raise SystemExit(f"Public source export root must not be or traverse a symlink: {source_dir}")
    if not source_dir.exists():
        copy_public_source(source_dir)
    if not source_dir.is_dir():
        raise SystemExit(f"Public source export root is not a directory: {source_dir}")
    destinations = allowed_destinations(manifest)
    missing = [
        destination
        for destination in destinations
        if not (source_dir / destination).exists()
    ]
    if missing:
        raise SystemExit("Public source export is missing required manifest paths:\n" + "\n".join(missing))
    offenders = []
    for path in sorted(source_dir.rglob("*")):
        rel = path.relative_to(source_dir)
        posix = rel.as_posix().strip("/")
        if path.is_symlink() or _is_denied(rel, manifest):
            offenders.append(str(rel))
        elif path.is_dir():
            if not any(
                posix == destination
                or posix.startswith(destination + "/")
                or destination.startswith(posix + "/")
                for destination in destinations
            ):
                offenders.append(str(rel))
        elif not path.is_file() or not is_allowed_destination(rel, destinations):
            offenders.append(str(rel))
        elif path.suffix.casefold() not in BINARY_EXPORT_SUFFIXES:
            text = path.read_text(encoding="utf-8", errors="surrogateescape")
            if find_forbidden_export_content(text) is not None:
                offenders.append(str(rel))
    if offenders:
        raise SystemExit("Public source export contains denied files:\n" + "\n".join(offenders))


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify the public source export excludes internal material.")
    parser.add_argument("--source", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--manifest-only", action="store_true", help="Validate manifest include paths without copying export output.")
    args = parser.parse_args()
    if args.manifest_only:
        manifest = load_manifest()
        included_paths(manifest)
        allowed_destinations(manifest)
        print("public source manifest validated")
        return 0
    if _has_symlink_component(args.source):
        raise SystemExit(f"Public source export root must not be or traverse a symlink: {args.source}")
    source = args.source.resolve()
    verify_public_source(source)
    print(f"verified {_display_path(source)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
