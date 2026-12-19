#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from release_helpers import (
    UnsafeArchiveEntry,
    download_atomically,
    extract_zip_safely,
    repair_wezterm_permissions,
    validate_https_url,
)

ROOT = Path(__file__).resolve().parents[2]
_PINS = json.loads(Path(__file__).resolve().with_name("release_pins.json").read_text(encoding="utf-8"))
WEZTERM_TAG = _PINS["wezterm_tag"]
WEZTERM_ARCHIVE = f"WezTerm-macos-{WEZTERM_TAG}.zip"
WEZTERM_BASE_URL = f"https://github.com/wezterm/wezterm/releases/download/{WEZTERM_TAG}"
WEZTERM_URL = f"{WEZTERM_BASE_URL}/{WEZTERM_ARCHIVE}"
WEZTERM_SHA256_URL = f"{WEZTERM_URL}.sha256"
VENDOR_DIR = ROOT / "packaging" / "macos" / "vendor"
DOWNLOADS_DIR = VENDOR_DIR / "downloads"
BUNDLED_APP = VENDOR_DIR / "WezTerm.app"
WEZTERM_EXECUTABLE_SHA256 = {
    "strip-ansi-escapes": "c53675d645c19a8a6052d9adc190e64b64c7baddc065cf3acc5559ceb97461b9",
    "wezterm": "ab71a230b6c65d52b611deadcb7188a79fb4b87831d88647c75b641afebfa920",
    "wezterm-gui": "994efe1b96a5d02df9405ef95f22f1836d34f9474a99b7c768b152e47e0dca7b",
    "wezterm-mux-server": "8a7e2ef3a5b6a59b5769916da3fe4a41eaa9d5c3c5e5485feff510e52be1b129",
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _allowed_redirect_hosts(origin_host: str) -> tuple[str, ...]:
    if origin_host == "github.com":
        return ("github.com", "*.githubusercontent.com")
    return (origin_host,)


DOWNLOAD_LABEL = "WezTerm download"


def _validate_https_url(url: str, allowed_hosts: tuple[str, ...] | None = None) -> str:
    return validate_https_url(url, allowed_hosts, label=DOWNLOAD_LABEL)


def download(url: str, destination: Path) -> Path:
    allowed_hosts = _allowed_redirect_hosts(_validate_https_url(url))
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        return destination
    return download_atomically(url, destination, allowed_hosts, label=DOWNLOAD_LABEL)


def expected_archive_hash(sha_file: Path) -> str:
    tokens = sha_file.read_text(encoding="utf-8").split()
    if not tokens:
        raise SystemExit(f"Unexpected WezTerm SHA256 file format: {sha_file}")
    first = tokens[0].lower()
    if len(first) != 64 or any(ch not in "0123456789abcdef" for ch in first):
        raise SystemExit(f"Unexpected WezTerm SHA256 file format: {sha_file}")
    return first


def _extract_zip_safely(archive_path: Path, destination: Path) -> None:
    try:
        extract_zip_safely(archive_path, destination)
    except UnsafeArchiveEntry as exc:
        raise SystemExit(f"Unsafe WezTerm archive entry: {exc.entry}") from exc


def fetch_wezterm(*, force: bool = False) -> Path:
    archive = DOWNLOADS_DIR / WEZTERM_ARCHIVE
    sha_file = DOWNLOADS_DIR / f"{WEZTERM_ARCHIVE}.sha256"
    if BUNDLED_APP.is_symlink():
        raise SystemExit(f"Bundled WezTerm path must not be a symlink: {BUNDLED_APP}")
    if force:
        archive.unlink(missing_ok=True)
        sha_file.unlink(missing_ok=True)
        shutil.rmtree(BUNDLED_APP, ignore_errors=True)
    download(WEZTERM_URL, archive)
    download(WEZTERM_SHA256_URL, sha_file)
    expected = expected_archive_hash(sha_file)
    actual = sha256(archive)
    if actual != expected:
        raise SystemExit(f"WezTerm SHA256 mismatch: expected {expected}, got {actual}")
    if not BUNDLED_APP.exists():
        temp_extract = VENDOR_DIR / "extract"
        shutil.rmtree(temp_extract, ignore_errors=True)
        temp_extract.mkdir(parents=True, exist_ok=True)
        _extract_zip_safely(archive, temp_extract)
        found = next(temp_extract.glob("**/WezTerm.app"), None)
        if found is None:
            raise SystemExit("Downloaded WezTerm archive did not contain WezTerm.app")
        shutil.move(str(found), BUNDLED_APP)
        shutil.rmtree(temp_extract, ignore_errors=True)
    verify_wezterm_bundle(BUNDLED_APP)
    repair_wezterm_permissions(BUNDLED_APP)
    return BUNDLED_APP


def verify_wezterm_bundle(app_bundle: Path) -> None:
    if not app_bundle.is_dir() or app_bundle.is_symlink():
        raise SystemExit(f"Bundled WezTerm path must be a real directory: {app_bundle}")
    macos_dir = app_bundle / "Contents" / "MacOS"
    if not macos_dir.is_dir() or macos_dir.is_symlink():
        raise SystemExit(f"Bundled WezTerm MacOS directory is missing or a symlink: {macos_dir}")
    for executable, expected_digest in WEZTERM_EXECUTABLE_SHA256.items():
        path = macos_dir / executable
        if path.is_symlink() or not path.is_file():
            raise SystemExit(f"Bundled WezTerm executable is missing or a symlink: {path}")
        actual_digest = sha256(path)
        if actual_digest != expected_digest:
            raise SystemExit(
                f"Bundled WezTerm executable SHA256 mismatch for {executable}: "
                f"expected {expected_digest}, got {actual_digest}"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Download and verify pinned WezTerm for Exegesis packaging.")
    parser.add_argument("--force", action="store_true", help="Redownload and re-extract the pinned WezTerm archive.")
    args = parser.parse_args()
    print(fetch_wezterm(force=args.force).relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
