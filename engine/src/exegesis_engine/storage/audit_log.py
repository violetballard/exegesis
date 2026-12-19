"""Vault save audit log.

``append_audit_record`` appends one JSON object per line to a store's audit
log (``audit_log_path`` names it). The vault is the only store that writes
through it. Each record is serialized with sorted keys and written with one
write on a descriptor opened ``O_APPEND``; the bytes are fsynced before the
append returns and the parent directory is flushed best-effort afterwards.
"""

from __future__ import annotations

import errno
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from exegesis_engine.storage._json_values import (
    as_plain_str as _as_plain_str,
    safe_json_value as _safe_json_value,
)
from exegesis_engine.storage._corrupt_artifacts import (
    quarantine_corrupt_artifact,
    state_root_uses_symlink_alias,
)

# ``audit_log_path`` is imported by name where it is used and is deliberately
# left out of ``__all__``.
__all__ = ["append_audit_record", "utc_now_iso"]


def utc_now_iso() -> str:
    """Return the current UTC time as ISO-8601 with an explicit ``+00:00`` offset."""

    return datetime.now(timezone.utc).isoformat()


def append_audit_record(log_path: Path | str, record: Dict[str, Any], *, root: Path | str) -> None:
    """Append ``record`` as a JSON line to ``log_path``.

    Parameters
    ----------
    log_path:
        Path to the audit log file.  It must lie inside ``root``; missing
        directories between ``root`` and the log are created.
    root:
        The existing directory the caller owns. Nothing above it is created,
        renamed or quarantined; it is rejected when it uses a symlink alias
        under the same rule as the vault's state root.
    record:
        Dictionary containing audit information.  It will be serialized with
        ``json.dumps``.

    Notes
    -----
    The record goes through ``_safe_json_value`` and ``json.dumps`` with sorted
    keys and is written, with its trailing newline, in one write so an
    interrupted append cannot leave a partial line that the next record would
    join. If the log already ends in a fragment without a newline (an older
    writer, a truncation), a newline is written first so the fragment stays a
    line of its own. The log is opened only as a regular file (see
    :func:`_open_audit_log`), created with mode ``0600``; an existing log that
    group or other users can access is narrowed to ``0600`` before the write,
    and a log whose mode cannot be narrowed is not written. The record is
    fsynced before the append returns and a failed write or fsync propagates;
    the fsync of the parent directory, through the descriptor the walk opened,
    is best-effort because some filesystems reject a directory fsync.
    """

    if not isinstance(log_path, (Path, str)):
        raise TypeError("log_path must be a Path or str instance")
    if not isinstance(record, dict):
        raise TypeError("record must be a dict instance")
    if not isinstance(root, (Path, str)):
        raise TypeError("root must be a Path or str instance")
    path = Path(_as_plain_str(log_path) if isinstance(log_path, str) else log_path)
    root_path = Path(_as_plain_str(root) if isinstance(root, str) else root)
    data = (json.dumps(_safe_json_value(record), sort_keys=True) + "\n").encode("utf-8")
    parent_fd, fd = _open_audit_log(path, root_path)
    try:
        try:
            if _audit_log_lacks_final_newline(fd):
                data = b"\n" + data
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.fsync(parent_fd)
        except (OSError, RuntimeError):
            pass
    finally:
        os.close(parent_fd)


def audit_log_path(state_path: Path, store_name: str) -> Path:
    """Return the ``{store_name}_audit.jsonl`` log beside *state_path*.

    ``store_name`` is the writing store's class name, so the vault's log is
    ``VaultService_audit.jsonl`` in the directory of its state file.
    """

    return state_path.parent / f"{store_name}_audit.jsonl"


def _audit_log_lacks_final_newline(fd: int) -> bool:
    """Return whether the open audit log ends without its trailing newline.

    A non-empty log whose final byte is not ``\\n`` carries a stranded record
    fragment that the next ``O_APPEND`` write would merge with (see
    :func:`append_audit_record`). The byte is read with ``pread`` through the
    descriptor :func:`_open_audit_log` already opened and checked, so the
    probe inspects exactly the file the record is about to land in.
    """

    size = os.fstat(fd).st_size
    if size == 0:
        return False
    return os.pread(fd, 1, size - 1) not in (b"\n", b"")


def _write_all(fd: int, data: bytes) -> None:
    """Write *data* to *fd*, continuing after a short write."""

    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(f"audit log write made no progress ({written})")
        view = view[written:]


def _quarantine_blocking_audit_artifact(path: Path) -> None:
    """Quarantine path aliases that would make audit appends unsafe."""

    if path.is_symlink() or (path.exists() and not path.is_file()):
        quarantine_corrupt_artifact(path, _audit_corrupt_path(path))


_AUDIT_LOG_OPEN_FLAGS = (
    os.O_RDWR
    | os.O_CREAT
    | os.O_APPEND
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_NOFOLLOW", 0)
)
_AUDIT_LOG_RETRY_ERRNOS = frozenset(
    {errno.ELOOP, errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.ENXIO, errno.EOPNOTSUPP}
)
_AUDIT_DIR_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NONBLOCK", 0)
_AUDIT_CHILD_DIR_OPEN_FLAGS = _AUDIT_DIR_OPEN_FLAGS | getattr(os, "O_NOFOLLOW", 0)
_AUDIT_CHILD_DIR_ATTEMPTS = 3


def _open_audit_log(path: Path, root: Path) -> tuple[int, int]:
    """Open the audit log for append; return its parent's and its own descriptor.

    The directories from ``root`` down to the log are opened one at a time by
    descriptor (see :func:`_open_audit_parent`), so a component swapped for a
    symlink after it was checked cannot redirect the write. The log itself is
    opened once relative to its parent's descriptor, read-write so the
    trailing-byte probe can use the same descriptor, with ``O_NOFOLLOW`` so a
    symlink is refused and ``O_NONBLOCK`` so a FIFO or device raced onto the
    path cannot stall the open. The descriptor's file type is checked before any
    byte is written. When a blocking artifact occupies the log path, the
    ancestors are walked again, the artifact is quarantined and the open is
    retried once; if that still does not yield a regular file the append fails
    instead of writing elsewhere. The caller closes both descriptors.
    """

    parts = _audit_relative_parts(path, root)
    parent_parts, name = parts[:-1], parts[-1]
    parent_fd = _open_audit_parent(root, parent_parts)
    try:
        fd = _open_regular_audit_log(parent_fd, name)
        if fd is None:
            os.close(parent_fd)
            parent_fd = -1
            parent_fd = _open_audit_parent(root, parent_parts)
            _quarantine_blocking_audit_artifact(path)
            fd = _open_regular_audit_log(parent_fd, name)
            if fd is None:
                raise OSError(f"audit log path is not a regular file: {path!r}")
    except BaseException:
        if parent_fd >= 0:
            os.close(parent_fd)
        raise
    return parent_fd, fd


def _audit_relative_parts(path: Path, root: Path) -> tuple[str, ...]:
    """Return the components of *path* below *root*, refusing any escape."""

    try:
        parts = path.relative_to(root).parts
    except ValueError:
        raise ValueError(f"audit log {str(path)!r} is not inside its root {str(root)!r}") from None
    if not parts or any(part in (os.curdir, os.pardir) for part in parts):
        raise ValueError(f"audit log {str(path)!r} is not a file below its root {str(root)!r}")
    return parts


def _open_regular_audit_log(parent_fd: int, name: str) -> int | None:
    """Open *name* under *parent_fd* for append; ``None`` when a blocking artifact occupies it."""

    try:
        fd = os.open(name, _AUDIT_LOG_OPEN_FLAGS, 0o600, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno not in _AUDIT_LOG_RETRY_ERRNOS:
            raise
        return None
    try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISREG(mode) and stat.S_IMODE(mode) & 0o077:
            # A log created by older tooling or restored from a backup may be
            # readable by other users; make it owner-only before writing to it.
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    if not stat.S_ISREG(mode):
        os.close(fd)
        return None
    return fd


def _open_audit_parent(root: Path, parts: tuple[str, ...]) -> int:
    """Open the log's parent directory by descriptor, walking down from *root*.

    *root* must exist and must not use a symlink alias (the vault's state-root
    rule, which exempts platform aliases directly under the filesystem anchor).
    Each component below it is opened relative to the previous descriptor with
    ``O_NOFOLLOW``: a missing directory is created owner-only (``0700``), and a
    symlink, regular file
    or other non-directory is quarantined beside itself and replaced by a new
    directory. Nothing above *root* is touched.
    """

    if state_root_uses_symlink_alias(root):
        raise ValueError(f"audit log root uses a symlink alias: {str(root)!r}")
    dir_fd = os.open(root, _AUDIT_DIR_OPEN_FLAGS)
    current = root
    try:
        for name in parts:
            current = current / name
            child_fd = _open_audit_child_dir(dir_fd, name, current)
            os.close(dir_fd)
            dir_fd = child_fd
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


def _open_audit_child_dir(dir_fd: int, name: str, path: Path) -> int:
    for _ in range(_AUDIT_CHILD_DIR_ATTEMPTS):
        try:
            return os.open(name, _AUDIT_CHILD_DIR_OPEN_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            try:
                os.mkdir(name, 0o700, dir_fd=dir_fd)
            except FileExistsError:
                pass
        except OSError as exc:
            if exc.errno not in (errno.ENOTDIR, errno.ELOOP):
                raise
            quarantine_corrupt_artifact(path, _audit_corrupt_path(path))
    raise OSError(f"audit log directory could not be opened: {str(path)!r}")


def _audit_corrupt_path(path: Path) -> Path:
    if path.name.endswith(".jsonl"):
        return path.with_name(f"{path.name[:-6]}.corrupt.jsonl")
    return path.with_name(f"{path.name}.corrupt")
