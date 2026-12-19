"""Thread-local joining of encrypted project-store transactions.

Each encrypted project store materializes its SQLite image into one private
in-memory connection per outermost transaction.  Nested store calls made by
the same thread for the same project (identified by its resolved lock path)
join that connection instead of opening a second image:

* a nested write joins the outer transaction; its changes are published only
  when the outermost transaction exits cleanly, and a caller that catches an
  inner exception keeps the inner writes pending on the shared connection;
* a nested write inside a read-only transaction is refused;
* a nested read-only context inside a write transaction turns on
  ``PRAGMA query_only`` for its duration and restores it on exit.  If the
  restore cannot be confirmed, the transaction stays recorded as read-only so
  later nested writes fail closed instead of running on an unknown state.

This module is the project transaction coordinator.  It owns that registry
and joining state machine, the typed public view of it (the transaction
handle a caller receives, ``StoreTransaction``; the mode in force,
``READ_ONLY`` / ``WRITE``; and an observation of every context the store
entered, ``StoreTransactionRecord``), and the lifecycle of one outermost
context's encrypted image:

* ``open_outermost_transaction`` loads, registers, yields, commits,
  serializes, releases and closes one private in-memory connection, and
  hands a committed write image to publication;
* ``load_store_image`` reuses the decrypted image cache only when the cached
  key and the entire re-read ciphertext both match, otherwise authenticates
  the file again, and returns the ``StoreImageBasis`` the context started
  from;
* ``publish_store_image`` skips an identical image under the same key,
  otherwise encrypts and atomically replaces the file, and on a failed
  publication drops the cache and rolls back only its own image, never a
  foreign replacement.

The store supplies everything outside this lifecycle: the project lock, the
in-memory schema reconciliation, the cipher and file primitives
(``ImageFileOps``), the slot holding its decrypted image cache
(``ImageCacheSlot``) and its public error types.  Nothing here adds
savepoints or changes thread or project identity.
"""

from __future__ import annotations

import hmac
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Literal, NamedTuple, Optional, Tuple

# Shared with the store's project lock, which records the lock keys this
# thread already holds under ``held_locks``.  Active transactions live under
# ``active_conns`` as ``{lock_key: ActiveTransaction(connection, readonly)}``.
PROJECT_TRANSACTION_CONTEXT = threading.local()


class ActiveTransaction(NamedTuple):
    """The transaction context a thread has registered for one project lock.

    It stays a tuple so ``conn, readonly = ...`` unpacking and positional reads
    keep working; ``readonly`` is the mode currently in force on ``conn`` (a
    read-only context nested in a write context flips it for its own
    duration).
    """

    conn: sqlite3.Connection
    readonly: bool


TransactionMode = Literal["read_only", "write"]
READ_ONLY: TransactionMode = "read_only"
WRITE: TransactionMode = "write"


def transaction_mode(readonly: bool) -> TransactionMode:
    """Name the mode of a context opened with ``readonly``."""
    return READ_ONLY if readonly else WRITE


@dataclass(frozen=True)
class StoreTransaction:
    """The explicit transaction context a store hands to its caller.

    ``conn`` is the project's private in-memory connection, ``mode`` the mode
    the caller asked for and that is in force on ``conn`` for this context
    (a write inside a read-only transaction is refused before a handle
    exists), and ``outermost`` whether this context loaded the image itself
    (and so owns commit and publication) or joined one already open on this
    thread.
    """

    conn: sqlite3.Connection
    mode: TransactionMode
    outermost: bool

    @property
    def readonly(self) -> bool:
        return self.mode == READ_ONLY


TransactionOutcome = Literal[
    "refused", "joined", "read_only", "published", "unchanged", "discarded"
]
# How one entered store context ended:
#   refused    raised before yielding a connection (open/decrypt/schema
#              failure, or a write inside a read-only transaction)
#   joined     a nested context that used the outer connection; the
#              outermost context owns commit and publication, and a nested
#              exception the caller catches keeps its uncommitted changes
#   read_only  an outermost read-only context closed; it never writes the
#              store file (in-memory schema reconciliation included)
#   published  an outermost write committed and republished the image
#   unchanged  an outermost write committed an identical image under the same
#              key, so the file was not republished
#   discarded  an outermost context ended in an exception after yielding (in
#              the body, at commit or at publication); its image is not kept
TRANSACTION_OUTCOMES: tuple[TransactionOutcome, ...] = (
    "refused",
    "joined",
    "read_only",
    "published",
    "unchanged",
    "discarded",
)


@dataclass(frozen=True)
class StoreTransactionRecord:
    """One store context entered for a project, as an observer sees it."""

    mode: TransactionMode
    outermost: bool
    outcome: TransactionOutcome

    @property
    def readonly(self) -> bool:
        return self.mode == READ_ONLY


_TRANSACTION_OBSERVERS: ContextVar[
    tuple[tuple[str, list[StoreTransactionRecord]], ...]
] = ContextVar("project_transaction_observers", default=())


@contextmanager
def observe_transactions(lock_key: str) -> Iterator[list[StoreTransactionRecord]]:
    """Collect, in completion order, every store context entered for a project.

    Observation is confined to the current execution context (contexts
    entered on other threads are not seen) and only reads what the store
    reports; it never changes how a context opens, joins or publishes.
    """
    records: list[StoreTransactionRecord] = []
    token = _TRANSACTION_OBSERVERS.set(
        (*_TRANSACTION_OBSERVERS.get(), (lock_key, records))
    )
    try:
        yield records
    finally:
        _TRANSACTION_OBSERVERS.reset(token)


def record_transaction(lock_key: str, record: StoreTransactionRecord) -> None:
    """Report one finished store context to every observer of its project."""
    for observed_key, records in _TRANSACTION_OBSERVERS.get():
        if observed_key == lock_key:
            records.append(record)


def active_transaction(lock_key: str) -> ActiveTransaction | None:
    """Return this thread's active ``(connection, readonly)`` for a project."""
    return getattr(PROJECT_TRANSACTION_CONTEXT, "active_conns", {}).get(lock_key)


def register_transaction(
    lock_key: str, conn: sqlite3.Connection, readonly: bool
) -> None:
    """Record ``conn`` as this thread's outermost transaction for a project."""
    active_conns = getattr(PROJECT_TRANSACTION_CONTEXT, "active_conns", {})
    active_conns[lock_key] = ActiveTransaction(conn, readonly)
    PROJECT_TRANSACTION_CONTEXT.active_conns = active_conns


def release_transaction(lock_key: str) -> None:
    """Forget this thread's transaction for a project, if one is recorded."""
    active_conns = getattr(PROJECT_TRANSACTION_CONTEXT, "active_conns", {})
    active_conns.pop(lock_key, None)
    PROJECT_TRANSACTION_CONTEXT.active_conns = active_conns


@contextmanager
def join_active_transaction(
    lock_key: str,
    conn: sqlite3.Connection,
    active_readonly: bool,
    *,
    readonly: bool,
    refuse_write: Callable[[], BaseException],
) -> Iterator[sqlite3.Connection]:
    """Join this thread's active transaction for a nested store call.

    ``refuse_write`` builds the exception raised when a write tries to join a
    read-only transaction; the store supplies its public error type.
    """
    if not readonly and active_readonly:
        raise refuse_write()
    if not (readonly and not active_readonly):
        yield conn
        return
    conn.execute("PRAGMA query_only = ON")
    active_conns = getattr(PROJECT_TRANSACTION_CONTEXT, "active_conns", {})
    active_conns[lock_key] = ActiveTransaction(conn, True)
    body_exc: BaseException | None = None
    try:
        yield conn
    except BaseException as exc:
        body_exc = exc
        raise
    finally:
        pragma_exc: Exception | None = None
        try:
            conn.execute("PRAGMA query_only = OFF")
            is_query_only = bool(conn.execute("PRAGMA query_only").fetchone()[0])
            if is_query_only:
                raise sqlite3.OperationalError("failed to disable PRAGMA query_only")
        except Exception as exc:
            pragma_exc = exc

        active_conns = getattr(PROJECT_TRANSACTION_CONTEXT, "active_conns", {})
        if lock_key in active_conns:
            if pragma_exc is not None:
                active_conns[lock_key] = ActiveTransaction(conn, True)
            else:
                active_conns[lock_key] = ActiveTransaction(conn, False)

        if pragma_exc is not None:
            if body_exc is not None:
                raise pragma_exc from body_exc
            raise pragma_exc


class StoreImageBasis(NamedTuple):
    """What a fresh transaction context loaded before running any SQL.

    ``key`` is the store key captured at open, ``ciphertext`` the exact file
    bytes read (``None`` when no store file existed) and ``plaintext`` the
    authenticated image deserialized into the connection (``None`` likewise).
    Publication compares the committed image and the current key against this
    basis, and its rollback restores ``ciphertext`` only over its own image.
    """

    key: bytes
    ciphertext: bytes | None
    plaintext: bytes | None


class PublicationResult:
    """Whether an outermost write context's publication rewrote the file.

    ``published`` stays ``None`` until a committed image reaches publication;
    it is only read to name a context's outcome for observers.
    """

    __slots__ = ("published",)

    def __init__(self) -> None:
        self.published: bool | None = None


def image_requires_publication(
    basis: StoreImageBasis,
    plaintext: bytes,
    current_key: bytes,
) -> bool:
    """Return whether a closed write context must republish the store file.

    Some legacy callers use a write-capable context for reads.  Compare
    complete images so no real change (including schema or PRAGMA changes) is
    mistaken for a no-op, and treat a key change as a change.
    """
    return (
        basis.plaintext is None
        or plaintext != basis.plaintext
        or not hmac.compare_digest(basis.key, current_key)
    )


# One decrypted image: ``(key, ciphertext, plaintext)``.
CachedImage = Tuple[bytes, bytes, bytes]


def cached_image_matches(
    cached: Optional[CachedImage], key: bytes, ciphertext: bytes
) -> bool:
    """Whether a cached decrypted image may stand in for decrypting ``ciphertext``.

    Only the same key and the entire, byte-identical ciphertext qualify; file
    stats never do, so external writes, tampering and key changes all miss.
    """
    return (
        cached is not None
        and hmac.compare_digest(cached[0], key)
        and cached[1] == ciphertext
    )


@dataclass(frozen=True)
class ImageCacheSlot:
    """Where the store keeps its decrypted image cache.

    ``get`` returns the current entry (or ``None``); ``put`` replaces it,
    ``None`` dropping it.
    """

    get: Callable[[], Optional[CachedImage]]
    put: Callable[[Optional[CachedImage]], None]


@dataclass(frozen=True)
class ImageFileOps:
    """The cipher and file primitives one image lifecycle uses.

    ``verify_not_symlink`` raises for a symlinked path; ``read`` returns the
    bytes of a regular file; ``decrypt(ciphertext, key)`` authenticates and
    decrypts; ``encrypt(plaintext, key)`` encrypts; ``atomic_write(path,
    data)`` replaces a file atomically; ``fsync_parent(path)`` makes a removal
    durable.
    """

    verify_not_symlink: Callable[[Path], None]
    read: Callable[[Path], bytes]
    decrypt: Callable[[bytes, bytes], bytes]
    encrypt: Callable[[bytes, bytes], bytes]
    atomic_write: Callable[[Path, bytes], None]
    fsync_parent: Callable[[Path], None]


def load_store_image(
    conn: sqlite3.Connection,
    *,
    path: Path,
    key: bytes,
    cache: ImageCacheSlot,
    files: ImageFileOps,
    open_error: Callable[[], BaseException],
) -> StoreImageBasis:
    """Authenticate the current store file into ``conn`` and return its basis.

    The decrypted image is reused only when ``cached_image_matches``; a fresh
    decryption replaces the cache entry.  Any read, decrypt or deserialize
    failure is reported as ``open_error()`` chained to its cause and leaves
    the store file untouched.  A symlinked store file raises from
    ``files.verify_not_symlink`` unwrapped.  The caller owns closing ``conn``.
    """
    original_plaintext = None
    original_ciphertext = None
    original_key = bytes(key)
    if path.exists():
        files.verify_not_symlink(path)
        try:
            encrypted = files.read(path)
            original_ciphertext = encrypted
            cached = cache.get()
            if cached is not None and cached_image_matches(cached, key, encrypted):
                plaintext = cached[2]
            else:
                plaintext = files.decrypt(encrypted, original_key)
                cache.put((original_key, encrypted, plaintext))
            original_plaintext = plaintext
            conn.deserialize(plaintext)
        except Exception as exc:
            raise open_error() from exc
    return StoreImageBasis(original_key, original_ciphertext, original_plaintext)


def publish_store_image(
    basis: StoreImageBasis,
    plaintext: bytes,
    *,
    path: Path,
    key: bytes,
    cache: ImageCacheSlot,
    files: ImageFileOps,
    rollback_error: Callable[[], BaseException],
) -> bool:
    """Publish a committed write-context image and refresh the image cache.

    Returns whether the store file was rewritten.  An unchanged image under
    an unchanged key is not republished.  If publication fails, the cache is
    dropped and, still under the caller's project lock, only our own image is
    rolled back: the basis ciphertext is restored (or the file removed when
    there was none) only while the file still holds exactly what we wrote, so
    an unrelated or externally replaced file is never overwritten.  The
    original publication error is re-raised unless the rollback itself fails,
    which raises ``rollback_error()`` chained to the rollback failure.
    """
    encrypted = basis.ciphertext
    original_ciphertext = basis.ciphertext
    published = image_requires_publication(basis, plaintext, key)
    if published:
        encrypted = files.encrypt(plaintext, key)
        try:
            files.atomic_write(path, encrypted)
        except Exception as publication_error:
            cache.put(None)
            # A parent-fsync failure can happen after replacement.
            # Under the project lock, roll back only our own image;
            # never overwrite an unrelated or externally replaced file.
            files.verify_not_symlink(path)
            current = files.read(path) if path.exists() else None
            if current == encrypted:
                try:
                    if original_ciphertext is None:
                        path.unlink()
                        files.fsync_parent(path)
                    else:
                        files.atomic_write(path, original_ciphertext)
                except Exception as restore_error:
                    raise rollback_error() from restore_error
            raise publication_error
    cache.put((bytes(key), encrypted, plaintext))
    return published


@contextmanager
def open_outermost_transaction(
    lock_key: str,
    *,
    readonly: bool,
    open_connection: Callable[[], sqlite3.Connection],
    load: Callable[[sqlite3.Connection], StoreImageBasis],
    reconcile: Callable[[sqlite3.Connection], None],
    publish: Callable[[StoreImageBasis, bytes], bool],
    publication: PublicationResult | None = None,
) -> Iterator[sqlite3.Connection]:
    """Load, register, yield, commit and publish one outermost store image.

    ``load`` deserializes the authenticated image into the fresh connection
    and returns its basis; ``reconcile`` brings the in-memory schema up to
    date (a read-only context never persists it).  A read-only context runs
    with ``PRAGMA query_only`` on and never commits, serializes or publishes.
    A write context commits and serializes after a clean body, releases and
    closes the connection, then calls ``publish``; ``publication`` (when
    given) learns whether the image was republished.  An exception from the
    body, commit or serialize skips publication and discards the image; the
    connection is always released and closed.  No savepoint is added.
    """
    conn = open_connection()
    conn_closed = False
    try:
        basis = load(conn)
        reconcile(conn)
        try:
            if readonly:
                conn.execute("PRAGMA query_only = ON")
            register_transaction(lock_key, conn, readonly)
            yield conn
            if not readonly:
                conn.commit()
                plaintext = conn.serialize()
        finally:
            if readonly:
                try:
                    conn.execute("PRAGMA query_only = OFF")
                except Exception:
                    pass
            release_transaction(lock_key)
            conn.close()
            conn_closed = True
        if not readonly:
            published = publish(basis, plaintext)
            if publication is not None:
                publication.published = published

    except Exception:
        if not conn_closed:
            conn.close()
        raise
