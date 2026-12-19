"""The one statement of how a model file is opened, checked and hashed.

Every model-file check in the RAG package goes through this leaf module: the
downloader's digest check, its private cache check and its staged-entry hash,
and the embedding provider's open before registration.  Each caller chooses
how strict the file contract is (any regular file, or the private cache
entry contract); what it means to open a file without following a link, to
see that it is still the file that was examined, and to hash it while it
stays unchanged is written here once.

The private read-write entries the package creates beside them (the staged
download and the vector fence's lock file) are opened by ``open_private_entry``
here as well, so a link planted at one of those names is refused the same way.

It imports nothing from the rest of the package, so the downloader, the model
checks, the embedding provider and the index worker can all depend on it.
"""

from __future__ import annotations

import hashlib
import os
import stat
from typing import NamedTuple

from .path_checks import _is_reg_mode

_HASH_BLOCK_BYTES = 65536


class UnverifiedFileError(ValueError):
    """The opened entry is not the stable file the caller's contract asks for."""


class HashedFile(NamedTuple):
    """An open descriptor with the digest of its bytes and its final metadata.

    The caller owns ``descriptor`` and must close it.  ``metadata`` is taken
    after the last byte was read, the snapshot a verification cache may key on.
    """

    descriptor: int
    sha256: str
    metadata: os.stat_result


def _owned_by_current_user(metadata: object) -> bool:
    """Return whether ``metadata`` names an entry the current account owns.

    A private cache is meaningful only when no other local account can replace
    its directories or the model file after verification.  Mode bits alone do
    not establish that: the owner of a directory may rewrite it whatever its
    mode.  This release supports POSIX hosts only: where the platform has no
    user ids no owner can be established, so no entry counts as owned.
    """
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return False
    owner = getattr(metadata, "st_uid", None)
    return isinstance(owner, int) and not isinstance(owner, bool) and owner == getuid()


def _has_int_mode(metadata: object) -> bool:
    mode = getattr(metadata, "st_mode", None)
    return isinstance(mode, int) and not isinstance(mode, bool)


def _private_directory_problem(metadata: object) -> str | None:
    """Return why ``metadata`` fails the private cache-directory contract.

    The one statement of that contract: a directory that no group, other
    account or foreign owner can modify.  The result completes a message such
    as ``"rag model cache " + problem``; ``None`` means the directory passes.
    Callers check for a symlink themselves, because that needs the path.
    """
    if not _has_int_mode(metadata) or not stat.S_ISDIR(metadata.st_mode):
        return "path must be a directory"
    if metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return "directory must not be group or world writable"
    if not _owned_by_current_user(metadata):
        return "directory must be owned by the current user"
    return None


def _is_private_regular_metadata(metadata: object) -> bool:
    """Return whether ``metadata`` passes the private model-file contract.

    A regular file with a single link (a hard link would let bytes outside
    the cache appear as a cache entry), no group or other write bit, and owned
    by the current account.
    """
    return (
        _has_int_mode(metadata)
        and _is_reg_mode(metadata.st_mode)
        and getattr(metadata, "st_nlink", None) == 1
        and not metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        and _owned_by_current_user(metadata)
    )


def _regular_file_snapshot(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    """Return the file attributes that must stay stable while bytes are hashed."""
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _snapshots_match(meta1: object, meta2: object) -> bool:
    try:
        return _regular_file_snapshot(meta1) == _regular_file_snapshot(meta2)
    except Exception:
        return False


def _is_acceptable(metadata: object, *, private: bool) -> bool:
    if private:
        return _is_private_regular_metadata(metadata)
    return _is_reg_mode(getattr(metadata, "st_mode", None))


def _require_acceptable(metadata: object, *, private: bool) -> None:
    if not _is_acceptable(metadata, private=private):
        raise UnverifiedFileError("not a private regular file" if private else "not a regular file")


def open_no_follow(entry: str | os.PathLike[str], *, dir_fd: int | None = None) -> int:
    """Open ``entry`` read-only without following a link at its name.

    With ``dir_fd`` the entry is addressed relative to that open directory, so
    a parent replaced after it was checked cannot redirect the open.  The open
    never blocks: a FIFO placed at the name opens and is then refused as not
    regular, instead of holding the caller until a writer appears.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if dir_fd is None:
        return os.open(entry, flags)
    return os.open(entry, flags, dir_fd=dir_fd)


def hash_open_regular_file(
    descriptor: int,
    *,
    expected_metadata: object | None = None,
    private: bool = False,
) -> tuple[str, os.stat_result]:
    """Hash the file open at ``descriptor`` while checking that it stays the same file.

    The opened file must be a regular file (with ``private``, one passing the
    private model-file contract) and, when ``expected_metadata`` is given (an
    ``lstat`` taken before the open), the same unchanged file it describes.
    After the last byte it must still pass and be unchanged since the open.
    Returns the hex digest with that final metadata.  Raises
    ``UnverifiedFileError`` when a check fails; read errors propagate.
    """
    if expected_metadata is not None:
        _require_acceptable(expected_metadata, private=private)
    opened_metadata = os.fstat(descriptor)
    _require_acceptable(opened_metadata, private=private)
    if expected_metadata is not None and not _snapshots_match(opened_metadata, expected_metadata):
        raise UnverifiedFileError("changed while being opened")
    sha256_hash = hashlib.sha256()
    with os.fdopen(descriptor, "rb", closefd=False) as opened_file:
        for byte_block in iter(lambda: opened_file.read(_HASH_BLOCK_BYTES), b""):
            sha256_hash.update(byte_block)
    final_metadata = os.fstat(descriptor)
    if not _is_acceptable(final_metadata, private=private) or not _snapshots_match(
        final_metadata, opened_metadata
    ):
        raise UnverifiedFileError("changed while being hashed")
    return sha256_hash.hexdigest(), final_metadata


def open_hashed_regular_file(
    entry: str | os.PathLike[str],
    *,
    dir_fd: int | None = None,
    expected_metadata: object | None = None,
    private: bool = False,
) -> HashedFile:
    """Open ``entry`` without following links, check it, hash it and keep it open.

    Combines ``open_no_follow`` and ``hash_open_regular_file``; on any failure
    the descriptor is closed before the error propagates.  The caller owns the
    returned descriptor, so the bytes it goes on to use are the bytes that
    were hashed.
    """
    if expected_metadata is not None:
        # Refuse what the caller's ``lstat`` already shows is unacceptable
        # before anything is opened.
        _require_acceptable(expected_metadata, private=private)
    descriptor = open_no_follow(entry, dir_fd=dir_fd)
    try:
        digest, final_metadata = hash_open_regular_file(
            descriptor, expected_metadata=expected_metadata, private=private
        )
    except BaseException:
        os.close(descriptor)
        raise
    return HashedFile(descriptor, digest, final_metadata)


def open_private_entry(
    entry: str | os.PathLike[str],
    *,
    dir_fd: int | None = None,
    nonblocking: bool = False,
) -> tuple[int, os.stat_result]:
    """Open or create a private read-write entry without following a link at its name.

    A new entry is created with mode ``0o600``.  The opened file must be a
    regular file with no other name; a link count of zero is accepted,
    because a lock holder may remove the name between this open and the
    check, and each caller confirms the name itself.  Returns the descriptor,
    which the caller owns, with the opened file's metadata; on refusal the
    descriptor is closed and ``UnverifiedFileError`` is raised.  Callers add
    their own stricter rules (exact mode, owner, size) on that metadata.
    """
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    if nonblocking:
        flags |= getattr(os, "O_NONBLOCK", 0)
    if dir_fd is None:
        descriptor = os.open(entry, flags, 0o600)
    else:
        descriptor = os.open(entry, flags, 0o600, dir_fd=dir_fd)
    try:
        metadata = os.fstat(descriptor)
        if not _is_reg_mode(metadata.st_mode) or metadata.st_nlink > 1:
            raise UnverifiedFileError("not a regular file of its own")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor, metadata
