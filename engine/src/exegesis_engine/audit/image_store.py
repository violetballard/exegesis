"""Durable publication and the encrypted whole-image SQLite store behind the audit log.

The audit database lives on disk as one encrypted image of an in-memory SQLite
database.  :class:`EncryptedSQLiteImage` owns loading that image, caching the
decrypted connection while the file is unchanged, and publishing a new image;
:func:`publish_atomically` is the one write path for every file the audit log
replaces (the encrypted image and the legacy plaintext mirror), and
:class:`DirectoryLock` serializes the read-modify-publish cycles on one
directory across threads and processes.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Callable

from exegesis_engine.storage._corrupt_artifacts import fsync_parent_path
from exegesis_engine.storage.cipher import decrypt_artifact, encrypt_artifact

try:
    import fcntl
except ImportError:  # pragma: no cover - platforms without flock
    fcntl = None  # type: ignore[assignment]

# (device, inode, size, mtime_ns) of the file a cached image was read from or
# written to.  Every publication renames a fresh file into place, so the inode
# changes even when a coarse filesystem clock leaves the mtime unchanged.
FileIdentity = tuple[int, int, int, int]
AUDIT_IMAGE_DOMAIN = "audit-image"
LOCAL_AUDIT_IMAGE_OWNER = "local-audit"


def _identity_of(info: os.stat_result) -> FileIdentity:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _current_identity(path: Path) -> FileIdentity | None:
    try:
        return _identity_of(path.stat())
    except FileNotFoundError:
        return None


def publish_atomically(path: Path, data: bytes) -> FileIdentity:
    """Replace ``path`` with ``data`` durably and return the published file's identity.

    The bytes go to a new owner-only temporary file beside ``path``, are
    fsynced, and the file is renamed over ``path``; the parent directory is then
    flushed (best effort) so the rename itself survives a crash.  A failed write
    or rename removes the temporary file and leaves ``path`` as it was.  The
    identity is taken from the written descriptor, so it describes exactly these
    bytes even if another writer replaces ``path`` immediately afterwards.
    """
    tmp_path = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    published = False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            tmp_path.replace(path)
            published = True
            identity = _identity_of(os.fstat(handle.fileno()))
    finally:
        if not published:
            tmp_path.unlink(missing_ok=True)
    fsync_parent_path(path)
    return identity


class DirectoryLock:
    """A re-entrant lock that serializes one directory's writers across processes.

    Entering takes a thread lock and, on the outermost entry by the owning
    thread, an exclusive ``flock`` on a descriptor of ``directory`` itself.
    Every whole-image publication is a read-modify-replace of a file in that
    directory, so without the second lock two processes could each load the
    same image and the later publication would silently drop the other's
    events.  Locking the directory rather than a sidecar file adds nothing to
    the project tree.

    Nested entries by the owning thread only count depth: a second ``flock``
    from this process on a new descriptor would wait on the first forever.
    When ``directory`` does not exist (or is not a directory) there is nothing
    on disk to coordinate, so only the thread lock is held and the caller's own
    file operations report the problem as before.  Any other failure to open or
    lock the directory is raised.  On platforms without ``fcntl`` the lock is
    process-local for reads. Call :meth:`require_held` inside the lock before
    writing.

    :attr:`thread_lock` is the process-local part alone, for work that touches
    only in-memory state.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    @property
    def thread_lock(self) -> "threading.RLock":
        return self._thread_lock

    def __enter__(self) -> "DirectoryLock":
        self._thread_lock.acquire()
        try:
            if self._depth == 0:
                self._fd = self._lock_directory()
            self._depth += 1
        except BaseException:
            self._thread_lock.release()
            raise
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        try:
            self._depth -= 1
            if self._depth == 0:
                fd, self._fd = self._fd, None
                if fd is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)
        finally:
            self._thread_lock.release()

    def _lock_directory(self) -> int | None:
        if fcntl is None:
            return None
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self._directory, flags)
        except (FileNotFoundError, NotADirectoryError):
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def require_held(self) -> None:
        if self._fd is None:
            raise OSError("A safe directory lock is required to write audit data.")


class EncryptedSQLiteImage:
    """An in-memory SQLite database persisted as one encrypted file.

    :meth:`connection` returns the cached decrypted connection while the file
    on disk is the one it was read from or last written to, and reloads it
    otherwise.  A missing file is always a cache miss and yields a fresh
    database built by ``initialize_schema``; retaining an old image there would
    resurrect deleted events.  Callers serialize access with their own lock.
    """

    def __init__(
        self,
        path: Path,
        key: bytes,
        owner: str,
        initialize_schema: Callable[[sqlite3.Connection], None],
    ) -> None:
        self._path = path
        self._key = key
        self._owner = owner
        self._initialize_schema = initialize_schema
        self._conn: sqlite3.Connection | None = None
        self._identity: FileIdentity | None = None

    @property
    def cached_connection(self) -> sqlite3.Connection | None:
        """The decrypted image held in memory, or ``None`` when none is open."""
        return self._conn

    def connection(self) -> sqlite3.Connection:
        """Return a connection holding the current on-disk image."""
        current = _current_identity(self._path)
        if self._conn is not None and current is not None and current == self._identity:
            return self._conn
        self.discard()
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            identity = self._load_into(conn)
        except BaseException:
            conn.close()
            raise
        self._conn = conn
        self._identity = identity
        return conn

    def _load_into(self, conn: sqlite3.Connection) -> FileIdentity | None:
        try:
            handle = self._path.open("rb")
        except FileNotFoundError:
            self._initialize_schema(conn)
            return None
        with handle:
            # Identity and bytes come from one descriptor, so a concurrent
            # replacement cannot pair this image with another file's identity.
            identity = _identity_of(os.fstat(handle.fileno()))
            encrypted = handle.read()
        conn.deserialize(decrypt_artifact(
            encrypted, self._key, domain=AUDIT_IMAGE_DOMAIN, owner=self._owner
        ))
        return identity

    def publish(self, conn: sqlite3.Connection) -> None:
        """Commit ``conn``, encrypt its image and replace the file durably."""
        conn.commit()
        encrypted = encrypt_artifact(
            conn.serialize(), self._key, domain=AUDIT_IMAGE_DOMAIN, owner=self._owner
        )
        self._identity = publish_atomically(self._path, encrypted)

    def discard(self) -> None:
        """Close and forget the cached decrypted image, if one is open."""
        conn = self._conn
        self._conn = None
        self._identity = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


__all__ = ["DirectoryLock", "EncryptedSQLiteImage", "FileIdentity", "publish_atomically"]
