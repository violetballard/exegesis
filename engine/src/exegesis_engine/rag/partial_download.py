"""Private, identity-bound staging files retained only for resumable transfers."""
from __future__ import annotations

import errno
import os
import stat

from .verified_file import UnverifiedFileError, open_private_entry

try:
    import fcntl
except ImportError:  # pragma: no cover - this release supports POSIX hosts only
    fcntl = None  # type: ignore[assignment]


class RangeNotHonored(RuntimeError):
    """The server returned a complete representation instead of the remainder."""


class DownloadCancelled(RuntimeError):
    """Explicit cancellation discards staged bytes, unlike shutdown or network loss."""


def open_partial(entry, *, dir_fd=None, limit):
    """Open and exclusively lock a staged entry, or refuse before creating it.

    The staged entry is only safe to resume while this process holds its
    ``flock``.  This release supports POSIX hosts only; without ``fcntl`` the
    entry is refused with ``OSError`` before anything is created, which the
    downloader already treats as a failed attempt.
    """
    if fcntl is None:
        raise OSError(errno.ENOTSUP, "Staged model downloads require POSIX file locks")
    try:
        fd, metadata = open_private_entry(entry, dir_fd=dir_fd, nonblocking=True)
    except UnverifiedFileError as err:
        raise ValueError("Unsafe partial model cache entry") from err
    try:
        entry_metadata = os.stat(entry, dir_fd=dir_fd, follow_symlinks=False)
        if (metadata.st_nlink != 1
                or not stat.S_ISREG(entry_metadata.st_mode)
                or (entry_metadata.st_dev, entry_metadata.st_ino) != (metadata.st_dev, metadata.st_ino)
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or (hasattr(os, "getuid") and metadata.st_uid != os.getuid())
                or not 0 <= metadata.st_size <= limit):
            raise ValueError("Unsafe partial model cache entry")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise
