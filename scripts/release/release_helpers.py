#!/usr/bin/env python3
"""Shared helpers for the release packaging scripts.

Pinned HTTPS downloads with atomic ``.partial`` staging, zip extraction that
rejects traversal and symlink entries, and the bundled WezTerm executable list
with its permission repair. Standard library only.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import shutil
import stat
from urllib.parse import urlsplit
import urllib.request
import zipfile

WEZTERM_EXECUTABLES = ("strip-ansi-escapes", "wezterm", "wezterm-gui", "wezterm-mux-server")


def repair_wezterm_permissions(wezterm_app: Path) -> None:
    macos_dir = wezterm_app / "Contents" / "MacOS"
    for executable in WEZTERM_EXECUTABLES:
        path = macos_dir / executable
        if path.is_symlink():
            raise SystemExit(f"Refusing to chmod symlinked WezTerm executable: {path}")
        if path.exists():
            path.chmod(path.stat().st_mode | 0o755)


def _host_matches(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    for pattern in allowed_hosts:
        if pattern.startswith("*.") and host.endswith(pattern[1:]) and host != pattern[2:]:
            return True
        if host == pattern:
            return True
    return False


def validate_https_url(url: str, allowed_hosts: tuple[str, ...] | None = None, *, label: str) -> str:
    """Return the URL's host, or raise ValueError unless it is credential-free HTTPS on an allowed host."""
    if not isinstance(url, str) or not url.strip() or any(ord(ch) <= 32 for ch in url):
        raise ValueError(f"Invalid {label} URL: {url!r}")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold().rstrip(".")
    if parsed.scheme != "https" or not host or parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} URL must use HTTPS without credentials: {url}")
    if allowed_hosts is not None and not _host_matches(host, allowed_hosts):
        raise ValueError(f"{label} redirect host is not permitted: {host}")
    return host


class HttpsRedirectDict(dict):
    """Redirect bookkeeping for urllib that validates every redirect target."""

    def __init__(self, allowed_hosts: tuple[str, ...], label: str) -> None:
        super().__init__()
        self.allowed_hosts = allowed_hosts
        self.label = label

    def get(self, key: object, default: object = None) -> object:
        validate_https_url(str(key), self.allowed_hosts, label=self.label)
        return super().get(key, default)

    def __setitem__(self, key: object, value: object) -> None:
        validate_https_url(str(key), self.allowed_hosts, label=self.label)
        super().__setitem__(key, value)


def download_atomically(
    url: str,
    destination: Path,
    allowed_hosts: tuple[str, ...],
    *,
    label: str,
    verify: Callable[[Path], None] | None = None,
    timeout: float = 90,
) -> Path:
    """Stream ``url`` into ``destination.partial`` and move it into place only when complete.

    ``verify`` runs on the finished partial file before the move; any failure
    removes the partial file and leaves ``destination`` untouched.
    """
    partial = destination.with_suffix(destination.suffix + ".partial")
    request = urllib.request.Request(url)
    setattr(request, "redirect_dict", HttpsRedirectDict(allowed_hosts, label))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, partial.open("wb") as handle:
            final_url = getattr(response, "geturl", lambda: None)()
            if isinstance(final_url, str) and final_url:
                validate_https_url(final_url, allowed_hosts, label=label)
            shutil.copyfileobj(response, handle)
        if verify is not None:
            verify(partial)
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
    return destination


class UnsafeArchiveEntry(ValueError):
    def __init__(self, message: str, entry: str) -> None:
        super().__init__(message)
        self.entry = entry


def extract_zip_safely(archive_path: Path, destination: Path) -> None:
    """Extract only after every entry is proven relative, non-symlink and inside ``destination``."""
    resolved_dest = destination.resolve()
    with zipfile.ZipFile(archive_path) as archive:
        for info in archive.infolist():
            member_path = Path(info.filename)
            if (
                member_path.is_absolute()
                or not member_path.parts
                or any(part in {".", ".."} for part in member_path.parts)
                or stat.S_ISLNK(info.external_attr >> 16)
            ):
                raise UnsafeArchiveEntry(f"Unsafe zip archive entry: {info.filename}", info.filename)
            target = (resolved_dest / member_path).resolve()
            try:
                target.relative_to(resolved_dest)
            except ValueError as exc:
                raise UnsafeArchiveEntry(
                    f"Zip archive entry escapes destination: {info.filename}", info.filename
                ) from exc
        archive.extractall(destination)
