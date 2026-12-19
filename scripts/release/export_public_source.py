#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import sys
import zipfile

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

# The manifest path/deny policy lives in the standalone pre-push guard so the
# hook copy in .git/hooks and this export enforce one rule set.
from public_push_guard import (
    GuardError,
    allowed_destinations as _guard_allowed_destinations,
    manifest_denies,
    manifest_include_paths,
    manifest_root_file_mappings,
    path_is_allowed,
)

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / "packaging" / "release" / "public_source_manifest.json"
DEFAULT_OUTPUT = ROOT / "packaging" / "release" / "public-source" / "exegesis-developer-preview-source"
BINARY_EXPORT_SUFFIXES = {".icns", ".ico", ".png"}
FORBIDDEN_EXPORT_CONTENT_PATTERNS = (
    r"sk-(?!test-)[A-Za-z0-9_-]{20,}",
    r"xai-[A-Za-z0-9_-]{20,}",
    r"AIza[A-Za-z0-9_-]{20,}",
    r"(?<![A-Za-z0-9_])mistral_[A-Za-z0-9_-]{20,}",
    r"gh[pousr]_[A-Za-z0-9_]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"AKIA[0-9A-Z]{16}",
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
    r"\bPRR-[0-9]+\.[0-9A-Za-z._-]+-[0-9]+\b",
    r"(?<!\\)\.codex/packet_router",
)


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SystemExit("Public source manifest must be a JSON object")
    return payload


def _policy(check, *args):
    try:
        return check(*args)
    except GuardError as exc:
        raise SystemExit(str(exc)) from None


def _has_symlink_ancestor(path: Path, root: Path) -> bool:
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _has_symlink_component(path: Path) -> bool:
    if path.is_symlink():
        return True
    candidate = path if path.is_absolute() else (Path.cwd() / path)
    current = Path(candidate.anchor) if candidate.anchor else Path("/")
    parts = candidate.parts[1 if candidate.anchor else 0 :]
    for index, part in enumerate(parts):
        if part in {"", "."}:
            continue
        current = current / part
        if index == 0 and current in {Path("/tmp"), Path("/var"), Path("/etc")}:
            continue
        if current.is_symlink():
            return True
    return False


def _display_path(path: Path) -> Path:
    resolved = path.resolve()
    try:
        return resolved.relative_to(ROOT)
    except ValueError:
        return path


def _is_denied(relative_path: Path, manifest: dict[str, object]) -> bool:
    return _policy(manifest_denies, relative_path.as_posix(), manifest)


def find_forbidden_export_content(text: str) -> str | None:
    for pattern in FORBIDDEN_EXPORT_CONTENT_PATTERNS:
        if re.search(pattern, text) is not None:
            return pattern
    return None


def _validated_root_file_mappings(manifest: dict[str, object]) -> dict[Path, Path]:
    return {
        Path(source): Path(destination)
        for source, destination in _policy(manifest_root_file_mappings, manifest).items()
    }


def allowed_destinations(manifest: dict[str, object]) -> tuple[str, ...]:
    return _policy(_guard_allowed_destinations, manifest)


def is_allowed_destination(relative_path: Path, destinations: tuple[str, ...]) -> bool:
    posix = relative_path.as_posix().strip("/")
    return bool(posix) and path_is_allowed(posix, destinations)


def included_paths(manifest: dict[str, object]) -> list[Path]:
    allowed_destinations(manifest)
    paths = []
    for raw in _policy(manifest_include_paths, manifest):
        rel = Path(raw)
        source = ROOT / rel
        if _has_symlink_ancestor(source, ROOT):
            raise SystemExit(f"Public manifest path must not be or traverse a symlink: {rel}")
        if not source.exists():
            raise SystemExit(f"Public manifest path does not exist: {rel}")
        if not (source.is_dir() or source.is_file()):
            raise SystemExit(f"Public manifest path must be a regular file or directory: {rel}")
        paths.append(rel)
    return paths


def copy_public_source(output_dir: Path = DEFAULT_OUTPUT, *, clean: bool = True) -> Path:
    manifest = load_manifest()
    if _has_symlink_component(output_dir):
        raise SystemExit(f"Public source output path must not be or traverse a symlink: {output_dir}")
    if clean:
        shutil.rmtree(output_dir, ignore_errors=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    mappings = _validated_root_file_mappings(manifest)
    for rel in included_paths(manifest):
        source = ROOT / rel
        destination_rel = mappings.get(rel, rel)
        destination = output_dir / destination_rel
        if source.is_dir():
            for path in source.rglob("*"):
                item_rel = path.relative_to(ROOT)
                if _is_denied(item_rel, manifest):
                    continue
                if path.is_symlink():
                    raise SystemExit(f"Public source tree contains a symlink: {item_rel}")
                if not path.is_file():
                    continue
                item_destination = output_dir / destination_rel / path.relative_to(source)
                if _has_symlink_ancestor(item_destination, output_dir):
                    raise SystemExit(f"Public source destination traverses a symlink: {item_destination}")
                item_destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, item_destination, follow_symlinks=False)
        else:
            if _has_symlink_ancestor(destination, output_dir):
                raise SystemExit(f"Public source destination traverses a symlink: {destination}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination, follow_symlinks=False)
    return output_dir


def make_zip(source_dir: Path) -> Path:
    if _has_symlink_component(source_dir):
        raise SystemExit(f"Public source directory must not be or traverse a symlink: {source_dir}")
    archive = source_dir.with_suffix(".zip")
    archive.unlink(missing_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zip_handle:
        for path in sorted(source_dir.rglob("*")):
            if path.is_symlink():
                raise SystemExit(f"Public source tree contains a symlink: {path.relative_to(source_dir)}")
            if path.is_file():
                zip_handle.write(path, path.relative_to(source_dir.parent))
    return archive


def main() -> int:
    parser = argparse.ArgumentParser(description="Export source files allowed for the public Developer preview branch.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--no-zip", action="store_true")
    args = parser.parse_args()
    output = copy_public_source(args.output)
    print(_display_path(output))
    if not args.no_zip:
        archive = make_zip(output)
        print(_display_path(archive))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
