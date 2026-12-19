#!/usr/bin/env python3
"""Rebuild only bundled CPython's SQLite module with extension loading enabled.

Pins mirror the current Briefcase Python support package; changing that package
requires a dependency refresh, not compiling against mismatched Python headers.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from release_helpers import download_atomically, extract_zip_safely, validate_https_url

ROOT = Path(__file__).resolve().parents[2]
PYTHON_VERSION = "3.12.8"
PYTHON_URL = "https://www.python.org/ftp/python/3.12.8/Python-3.12.8.tgz"
PYTHON_SHA256 = "5978435c479a376648cb02854df3b892ace9ed7d32b1fead652712bee9d03a45"
SQLITE_URL = "https://www.sqlite.org/2024/sqlite-amalgamation-3450300.zip"
SQLITE_SHA256 = "ea170e73e447703e8359308ca2e4366a3ae0c4304a8665896f068c736781c651"


def _allowed_redirect_hosts(origin_host: str) -> tuple[str, ...]:
    if origin_host in {"www.python.org", "python.org"}:
        return ("www.python.org", "python.org")
    if origin_host in {"www.sqlite.org", "sqlite.org"}:
        return ("www.sqlite.org", "sqlite.org")
    return (origin_host,)


DOWNLOAD_LABEL = "Native build source"


def _validate_https_url(url: str, allowed_hosts: tuple[str, ...] | None = None) -> str:
    return validate_https_url(url, allowed_hosts, label=DOWNLOAD_LABEL)


def _verify_digest(digest: str) -> Callable[[Path], None]:
    def verify(path: Path) -> None:
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("Native build source checksum mismatch")

    return verify


def fetch(url: str, digest: str, cache: Path) -> Path:
    allowed_hosts = _allowed_redirect_hosts(_validate_https_url(url))
    target = cache / url.rsplit("/", 1)[-1]
    if not target.exists():
        download_atomically(url, target, allowed_hosts, label=DOWNLOAD_LABEL, verify=_verify_digest(digest))
    if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
        raise ValueError("Cached native build source checksum mismatch; remove the cache entry and retry")
    return target


def build(app: Path, cache: Path) -> None:
    framework = app / "Contents/Frameworks/Python.framework/Versions/3.12"
    headers = framework / "include/python3.12"
    if not (headers / "patchlevel.h").is_file() or f'"{PYTHON_VERSION}"' not in (headers / "patchlevel.h").read_text():
        raise ValueError("Bundled Python version changed. Refresh the pinned SQLite-module overlay before packaging.")
    cache.mkdir(parents=True, exist_ok=True)
    python_archive = fetch(PYTHON_URL, PYTHON_SHA256, cache)
    sqlite_archive = fetch(SQLITE_URL, SQLITE_SHA256, cache)
    source = cache / f"Python-{PYTHON_VERSION}"
    sqlite = cache / "sqlite-amalgamation-3450300"
    if source.is_symlink() or sqlite.is_symlink():
        raise ValueError("Cached native build directory must not be a symlink")
    shutil.rmtree(source, ignore_errors=True)
    shutil.rmtree(sqlite, ignore_errors=True)
    with tarfile.open(python_archive) as archive:
        archive.extractall(cache, filter="data")
    extract_zip_safely(sqlite_archive, cache)
    c_sources = sorted((source / "Modules/_sqlite").glob("*.c"))
    sqlite_c = sqlite / "sqlite3.c"
    if not c_sources or not sqlite_c.is_file() or any(path.is_symlink() for path in (*c_sources, sqlite_c)):
        raise ValueError("Extracted SQLite build sources are missing or contain symlinks")
    output = cache / "_sqlite3.cpython-312-darwin.so"
    subprocess.run([
        "clang", "-shared", "-fPIC", "-O2", "-arch", "arm64", "-mmacosx-version-min=11.0",
        "-undefined", "dynamic_lookup", "-DPY_SQLITE_ENABLE_LOAD_EXTENSION=1",
        "-DPY_SQLITE_HAVE_SERIALIZE=1", "-DSQLITE_ENABLE_FTS5=1", "-DSQLITE_ENABLE_RTREE=1",
        "-DSQLITE_ENABLE_COLUMN_METADATA=1", "-DSQLITE_THREADSAFE=1", "-DSQLITE_USE_URI=1",
        f"-ffile-prefix-map={ROOT}=.", f"-fdebug-prefix-map={ROOT}=.",
        "-I", str(headers), "-I", str(source / "Include/internal"),
        "-I", str(source / "Modules/_sqlite"), "-I", str(sqlite),
        *[str(path) for path in c_sources],
        str(sqlite_c), "-o", str(output),
    ], check=True)
    destination = framework / "lib/python3.12/lib-dynload" / output.name
    if destination.is_symlink():
        raise ValueError(f"Refusing to overwrite symlinked SQLite extension: {destination}")
    shutil.copyfile(output, destination)
    subprocess.run(["codesign", "--force", "--sign", "-", str(destination)], check=True)
    resources = app / "Contents/Resources"
    if resources.is_symlink():
        raise ValueError(f"Refusing to write native licenses into symlinked Resources directory: {resources}")
    notices = resources / "native-licenses"
    if notices.is_symlink():
        raise ValueError(f"Refusing to write native licenses into symlinked native-licenses directory: {notices}")
    notices.mkdir(parents=True, exist_ok=True)
    cpython_license = notices / "CPython-LICENSE.txt"
    sqlite_license = notices / "SQLite.txt"
    if cpython_license.is_symlink() or sqlite_license.is_symlink() or (source / "LICENSE").is_symlink():
        raise ValueError("Refusing to overwrite or copy symlinked native license notice")
    shutil.copyfile(source / "LICENSE", cpython_license)
    sqlite_license.write_text("SQLite 3.45.3 is in the public domain. https://sqlite.org/copyright.html\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("app", type=Path)
    parser.add_argument("--cache", type=Path, default=ROOT / ".codex/build/python-sqlite")
    args = parser.parse_args()
    build(args.app.resolve(), args.cache.resolve())
