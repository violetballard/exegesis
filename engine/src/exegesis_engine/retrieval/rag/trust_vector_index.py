"""sqlite-vec adapter over the canonical encrypted project connection."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
import logging
from pathlib import Path
import sqlite3
from typing import Protocol

from exegesis_engine.retrieval.rag.vector_table import RagVectorTable, _create_document_vector_table

logger = logging.getLogger(__name__)

# The same fixed text the standalone adapter raises.  The index worker turns a
# RuntimeError into FTS-only retrieval with a warning, and the retrieval layer
# copies the message into results and logs, so it must not carry the loader's
# own text, which can quote the absolute path of the library.
_EXTENSIONS_UNAVAILABLE = "sqlite-vec/sqlite-lembed extensions are unavailable"


def _load_sqlite_vec(conn: sqlite3.Connection) -> None:
    """Load the pinned sqlite-vec package into ``conn`` or raise the fixed RuntimeError."""
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
    except Exception as exc:
        logger.debug("sqlite-vec is unavailable for the project connection (%s)", type(exc).__name__)
        raise RuntimeError(_EXTENSIONS_UNAVAILABLE) from None
    try:
        sqlite_vec.load(conn)
    except Exception as exc:
        logger.debug("sqlite-vec could not be loaded into the project connection (%s)", type(exc).__name__)
        raise RuntimeError(_EXTENSIONS_UNAVAILABLE) from None
    finally:
        conn.enable_load_extension(False)


class DerivedDataStore(Protocol):
    """The part of the encrypted project store a derived-data adapter uses."""

    @property
    def db_path(self) -> Path: ...

    def derived_data_connection(self, *, readonly: bool) -> AbstractContextManager[sqlite3.Connection]: ...


class TrustStoreVectorIndex(RagVectorTable):
    """The product's vector adapter: table operations over the encrypted project connection.

    It borrows one TrustStoreDB transaction per call and loads only the pinned
    ``sqlite_vec`` package's library into it.  It has no file-backed
    connection, no library finder and no extension cache of its own.  Reads
    borrow read-only and create no table, so a search neither republishes the
    image nor adds the vector table to a project that never indexed anything.
    """

    def __init__(self, db: DerivedDataStore, *, load_extensions: bool = True):
        # No project root is kept: the standalone adapter treats its root as a
        # place native extensions may be loaded from, and the folder of the
        # project the user opened must never be one.
        super().__init__(load_extensions=load_extensions)
        self.db = db
        self.db_path = db.db_path

    @property
    def fence_path(self) -> Path:
        """The encrypted project database, beside which the worker's fence lock lives."""
        return Path(self.db_path)

    def has_stored_vectors(self) -> bool:
        """Inspect encrypted index presence without loading extensions or creating tables."""
        with self.db.derived_data_connection(readonly=True) as conn:
            return bool(
                self._document_table_exists(conn)
                and conn.execute("SELECT 1 FROM rag_document_vectors LIMIT 1").fetchone()
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        # TrustStoreDB owns encryption, locking, transactions and in-memory
        # serialization. No standalone plaintext vector database is created.
        with self._borrow(readonly=False) as conn:
            yield conn

    @contextmanager
    def _read_connection(self) -> Iterator[sqlite3.Connection]:
        # A read-only borrow neither serializes nor republishes the image, and
        # refuses any write, so a read can never create or change a table.
        with self._borrow(readonly=True) as conn:
            yield conn

    def _never_indexed(self, conn: sqlite3.Connection) -> bool:
        # Only a write creates the rows table, so its absence means no vector
        # was ever stored in this project.
        return not self._document_table_exists(conn)

    @contextmanager
    def _borrow(self, *, readonly: bool) -> Iterator[sqlite3.Connection]:
        with self.db.derived_data_connection(readonly=readonly) as conn:
            old_factory = conn.row_factory
            conn.row_factory = sqlite3.Row
            try:
                if self._load_extensions:
                    _load_sqlite_vec(conn)
                if not readonly:
                    _create_document_vector_table(conn)
                yield conn
            finally:
                conn.row_factory = old_factory
