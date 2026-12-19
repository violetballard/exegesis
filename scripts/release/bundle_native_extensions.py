#!/usr/bin/env python3
"""Install the pinned Metal embedding extension into a Briefcase app bundle."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]
_PINS = json.loads(Path(__file__).resolve().with_name("release_pins.json").read_text(encoding="utf-8"))
SOURCE_REVISION = _PINS["sqlite_lembed_revision"]
NATIVE_LICENSE_NOTICE = (
    f"sqlite-lembed ({SOURCE_REVISION}) is dual-licensed under the MIT License and Apache License 2.0 "
    "(Copyright (c) 2024 Alex Garcia). Statically linked llama.cpp is licensed under the MIT License "
    "(Copyright (c) 2023-2024 The ggml authors).\n"
)


def install(app: Path, extension: Path) -> None:
    info_plist = app / "Contents" / "Info.plist"
    if not info_plist.is_file() or info_plist.is_symlink():
        raise ValueError("Expected a built macOS app bundle")
    if not extension.is_file() or extension.is_symlink():
        raise ValueError("Build the pinned sqlite-lembed Metal overlay first")
    libraries = subprocess.run(["/usr/bin/otool", "-L", str(extension)], check=True, capture_output=True, text=True).stdout
    dependencies = [line.strip().split(" (", 1)[0] for line in libraries.splitlines()[1:]]
    if any(not value.startswith(("/System/Library/", "/usr/lib/", "@rpath/lembed0.dylib")) for value in dependencies):
        raise ValueError("Embedding extension has unbundled non-system dependencies")
    if not any("Metal.framework" in item for item in dependencies):
        raise ValueError("Embedding extension lacks the required Metal linkage")
    # build_sqlite_lembed_metal.sh records the commit it built beside the extension.
    revision_file = extension.with_name(extension.name + ".source-revision")
    if revision_file.is_symlink() or not revision_file.is_file():
        raise ValueError("Embedding extension has no recorded source revision; rebuild it with build_sqlite_lembed_metal.sh")
    if revision_file.read_text(encoding="utf-8").strip() != SOURCE_REVISION:
        raise ValueError("Embedding extension was not built from the pinned sqlite-lembed revision")
    resources = app / "Contents" / "Resources"
    if resources.is_symlink():
        raise ValueError("Refusing to install native extension into symlinked Resources directory")
    destination = resources / "extensions"
    if destination.is_symlink():
        raise ValueError("Refusing to install native extension into symlinked extensions directory")
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / "lembed0.dylib"
    manifest_path = destination / "manifest.json"
    if target.is_symlink() or manifest_path.is_symlink():
        raise ValueError("Refusing to overwrite symlinked native extension or manifest")
    shutil.copyfile(extension, target)
    target.chmod(0o755)
    # Briefcase signs native libraries later. Hash the same ad-hoc signed bytes.
    subprocess.run(["codesign", "--force", "--sign", "-", str(target)], check=True)
    manifest_path.write_text(json.dumps({
        "schema_version": 1, "lembed0.dylib": hashlib.sha256(target.read_bytes()).hexdigest(),
        "source_revision": SOURCE_REVISION,
    }, indent=2) + "\n")
    notices = resources / "native-licenses"
    if notices.is_symlink():
        raise ValueError("Refusing to write native license into symlinked native-licenses directory")
    notices.mkdir(parents=True, exist_ok=True)
    notice_file = notices / "sqlite-lembed-llama-cpp.txt"
    if notice_file.is_symlink():
        raise ValueError("Refusing to overwrite symlinked native license notice")
    notice_file.write_text(NATIVE_LICENSE_NOTICE, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("app", type=Path)
    parser.add_argument("--extension", type=Path, default=ROOT / ".codex/build/sqlite-lembed-metal/dist/lembed0.dylib")
    args = parser.parse_args()
    install(args.app, args.extension)
