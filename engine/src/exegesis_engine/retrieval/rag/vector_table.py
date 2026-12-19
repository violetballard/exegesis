"""sqlite-vec table operations written against a connection the caller supplies.

``RagVectorTable`` implements upsert, delete, lookup, search, legacy-id listing
and upkeep of the ``vec_rag_document_vectors`` virtual table.  It never opens a
database or loads an extension itself: a subclass supplies ``_connection()``,
a context manager yielding one ``sqlite3.Connection`` (with ``sqlite3.Row``
rows) for one transaction, and sets ``_load_extensions`` to say whether
sqlite-vec is loaded into that connection.  Lookups, listings and searches
go through ``_read_connection()`` instead, which by default is the same
connection; an adapter whose writable connection costs a read more than it
should supplies a read-only one that creates no table. The product adapter,
``trust_vector_index.TrustStoreVectorIndex``, borrows the encrypted project connection.
"""
from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
from collections.abc import Iterable

from exegesis_engine.rag.manifest import (
    NOMIC_DOCUMENT_PREFIX,
    NOMIC_EMBEDDING_DIMENSION,
    NOMIC_Q8_MODEL_NAME,
)
from exegesis_engine.retrieval.rag.vector_records import (
    RagVectorRecord,
    RagVectorSearchResult,
    _check_identifier,
    _cosine_similarity,
    _serialize_f32,
    _source_filter,
    _validate_query_embedding,
    _validate_record,
    embedding_problem,
)
from exegesis_engine.retrieval.vector_values import float_values

logger = logging.getLogger(__name__)

# sqlite-vec refuses a k-nearest-neighbour query for more than this many rows.
_SQLITE_VEC_KNN_MAX = 4096


def _create_document_vector_table(conn: sqlite3.Connection) -> None:
    """Create the canonical vector rows table and its source index if absent.

    The one definition of ``rag_document_vectors``, used by every adapter.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rag_document_vectors (
            job_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            embedding_json TEXT NOT NULL,
            model_name TEXT NOT NULL,
            prefix TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_rag_document_vectors_source
        ON rag_document_vectors(source_id, model_name)
        """
    )


class RagVectorTable:
    """Vector table operations over a caller-supplied connection."""

    def __init__(self, *, load_extensions: bool) -> None:
        self._load_extensions = load_extensions

    def _connection(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        raise NotImplementedError("RagVectorTable subclasses must supply _connection()")

    def _read_connection(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        """A connection for one read: a lookup, a listing or a search.

        It loads sqlite-vec exactly when ``_connection()`` does, so a missing
        extension fails a read the same way it fails a write.  It need not
        create ``rag_document_vectors``; an adapter whose read connection
        creates no table also answers ``_never_indexed``.  By default it is
        the writable connection.
        """
        return self._connection()

    def _never_indexed(self, conn: sqlite3.Connection) -> bool:
        """Whether a read connection shows a database that has never stored a vector.

        By default ``rag_document_vectors`` exists for every read, so a
        missing table is a real error that must reach the caller rather than
        read as an empty index; an adapter whose read connection creates no
        table answers from the schema.
        """
        return False

    def upsert_document(self, record: RagVectorRecord) -> bool:
        _validate_record(record)
        dimension = len(record.embedding)
        with self._connection() as conn:
            # The row is written again below, so an emptied native table is kept
            # rather than dropped and immediately recreated.
            self._delete_job_record(conn, job_id=record.job_id, drop_empty_vec_table=False)
            self._delete_stale_source_records(
                conn,
                source_id=record.source_id,
                except_job_id=record.job_id,
                drop_empty_vec_table=False,
            )
            self._ensure_virtual_table(conn, dimension)
            conn.execute(
                """
                INSERT INTO rag_document_vectors(job_id, source_id, embedding_json, model_name, prefix, updated_at)
                VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                ON CONFLICT(job_id) DO UPDATE SET
                    source_id = excluded.source_id,
                    embedding_json = excluded.embedding_json,
                    model_name = excluded.model_name,
                    prefix = excluded.prefix,
                    updated_at = excluded.updated_at
                """,
                (
                    record.job_id,
                    record.source_id,
                    json.dumps(list(record.embedding), allow_nan=False, separators=(",", ":")),
                    record.model_name,
                    record.prefix,
                ),
            )
            if self._load_extensions:
                conn.execute(
                    "DELETE FROM vec_rag_document_vectors WHERE job_id = ?",
                    (record.job_id,),
                )
                conn.execute(
                    "INSERT INTO vec_rag_document_vectors(job_id, embedding) VALUES (?, ?)",
                    (record.job_id, _serialize_f32(record.embedding)),
                )
        return True

    def _delete_job_record(
        self,
        conn: sqlite3.Connection,
        *,
        job_id: str,
        drop_empty_vec_table: bool = True,
    ) -> int:
        cursor = conn.execute(
            "DELETE FROM rag_document_vectors WHERE job_id = ?",
            (job_id,),
        )
        deleted = int(cursor.rowcount if cursor.rowcount is not None else 0)
        if deleted and self._load_extensions and self._vec_table_exists(conn):
            conn.execute(
                "DELETE FROM vec_rag_document_vectors WHERE job_id = ?",
                (job_id,),
            )
            if drop_empty_vec_table:
                self._drop_vec_table_if_no_rows(conn)
        return deleted

    def delete_source(self, source_id: str) -> int:
        _check_identifier(source_id, "source_id")
        with self._connection() as conn:
            return self._delete_stale_source_records(conn, source_id=source_id)

    def _delete_stale_source_records(
        self,
        conn: sqlite3.Connection,
        *,
        source_id: str,
        except_job_id: str | None = None,
        drop_empty_vec_table: bool = True,
    ) -> int:
        if except_job_id is None:
            rows = conn.execute(
                """
                SELECT job_id
                FROM rag_document_vectors
                WHERE source_id = ?
                """,
                (source_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT job_id
                FROM rag_document_vectors
                WHERE source_id = ? AND job_id <> ?
                """,
                (source_id, except_job_id),
            ).fetchall()
        stale_job_ids = [str(row["job_id"]) for row in rows]
        if not stale_job_ids:
            return 0
        conn.executemany(
            "DELETE FROM rag_document_vectors WHERE job_id = ?",
            [(job_id,) for job_id in stale_job_ids],
        )
        if self._load_extensions and self._vec_table_exists(conn):
            conn.executemany(
                "DELETE FROM vec_rag_document_vectors WHERE job_id = ?",
                [(job_id,) for job_id in stale_job_ids],
            )
            if drop_empty_vec_table:
                self._drop_vec_table_if_no_rows(conn)
        return len(stale_job_ids)

    @staticmethod
    def _drop_vec_table_if_no_rows(conn: sqlite3.Connection) -> None:
        # An empty vec0 table still holds a preallocated chunk; dropping it once
        # the last document is deleted returns that space to the image.
        if conn.execute("SELECT 1 FROM rag_document_vectors LIMIT 1").fetchone() is None:
            conn.execute("DROP TABLE vec_rag_document_vectors")

    def search_documents(
        self,
        query_embedding: tuple[float, ...],
        *,
        limit: int = 10,
        source_ids: Iterable[str] | None = None,
    ) -> list[RagVectorSearchResult]:
        """Return up to ``limit`` canonical documents ranked by cosine similarity.

        With ``source_ids`` only those documents are ranked, so ``limit``
        counts candidates; a row outside them is never parsed.  A stored row
        that no longer parses as a valid record is skipped (and logged by job
        id) instead of failing the whole search.  A ``limit`` above sqlite-vec's nearest-neighbour cap is
        answered by the exact scan, and so is a native search that found fewer
        than ``limit`` documents among the nearest neighbours it may ask for
        while more current rows exist than it could examine.
        """
        _validate_query_embedding(query_embedding, limit)
        sources = _source_filter(source_ids)
        if sources is not None and not sources:
            return []
        native = self._load_extensions and limit <= _SQLITE_VEC_KNN_MAX
        # One read borrow answers the search unless the native table holds
        # rows that are no longer current: only then is a writable borrow
        # taken, to delete them before the native query, so a search never
        # writes when there is nothing to remove.  The exact scan's rows are
        # read through the same borrow as the native attempt and ranked after
        # it is released.
        stale_native_rows = False
        native_results: list[RagVectorSearchResult] | None = None
        rows: list[sqlite3.Row] = []
        with self._read_connection() as conn:
            if self._never_indexed(conn):
                return []
            if not (native and self._vec_table_exists(conn)):
                rows = self._current_rows(conn)
            elif self._native_table_has_stale_rows(conn):
                stale_native_rows = True
            else:
                native_results, rows = self._native_results_or_current_rows(conn, query_embedding, limit, sources)
        if stale_native_rows:
            with self._connection() as conn:
                self._delete_stale_native_rows(conn)
                native_results, rows = self._native_results_or_current_rows(conn, query_embedding, limit, sources)
        if native_results is not None:
            return native_results
        return self._exact_search(rows, query_embedding, limit, sources)

    def _native_results_or_current_rows(
        self,
        conn: sqlite3.Connection,
        query_embedding: tuple[float, ...],
        limit: int,
        sources: frozenset[str] | None,
    ) -> tuple[list[RagVectorSearchResult] | None, list[sqlite3.Row]]:
        """The native answer, or (None, the rows for the exact scan) when its neighbours were not enough.

        Every native row must be a current row when this runs.
        """
        results = self._native_search(conn, query_embedding, limit, sources)
        if len(results) >= limit or not self._more_rows_than_native_search_examines(conn):
            return results, []
        return None, self._current_rows(conn)

    @staticmethod
    def _more_rows_than_native_search_examines(conn: sqlite3.Connection) -> bool:
        """Whether the current rows outnumber the neighbours one native query returns.

        Every native row is a current row when the native search runs, so
        when this is False its neighbours were every row.
        """
        row = conn.execute(
            "SELECT COUNT(*) FROM rag_document_vectors WHERE model_name = ? AND prefix = ?",
            (NOMIC_Q8_MODEL_NAME, NOMIC_DOCUMENT_PREFIX),
        ).fetchone()
        return int(row[0]) > _SQLITE_VEC_KNN_MAX

    @staticmethod
    def _current_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        """Every current canonical row of the plain table, for the exact scan."""
        return conn.execute(
            """
            SELECT job_id, source_id, embedding_json, model_name, prefix
            FROM rag_document_vectors
            WHERE model_name = ? AND prefix = ?
            """,
            (NOMIC_Q8_MODEL_NAME, NOMIC_DOCUMENT_PREFIX),
        ).fetchall()

    def _exact_search(
        self,
        rows: Iterable[sqlite3.Row],
        query_embedding: tuple[float, ...],
        limit: int,
        sources: frozenset[str] | None = None,
    ) -> list[RagVectorSearchResult]:
        """Rank the current canonical rows by cosine similarity.

        ``rows`` come from ``_current_rows``: only ``rag_document_vectors`` is
        read and no extension or virtual table is needed, so this answers on
        its own whenever native search cannot.  The rows are ranked after the
        connection is released; a row whose source is outside ``sources``
        (when given) is not parsed.
        """
        results: list[RagVectorSearchResult] = []
        for row in rows:
            if sources is not None and str(row["source_id"]) not in sources:
                continue
            record = self._stored_record_or_none(row)
            if record is not None:
                results.append(
                    RagVectorSearchResult(
                        record=record,
                        score=_cosine_similarity(query_embedding, record.embedding),
                    )
                )
        results.sort(key=lambda result: (-result.score, result.record.job_id))
        return results[:limit]

    def _native_search(
        self,
        conn: sqlite3.Connection,
        query_embedding: tuple[float, ...],
        limit: int,
        sources: frozenset[str] | None = None,
    ) -> list[RagVectorSearchResult]:
        # It only reads: a native row that is not a current row would take a
        # neighbour slot, so the caller has first found there are none or
        # deleted them (_delete_stale_native_rows).
        cursor = conn.execute(
            """
            SELECT
                d.job_id,
                d.source_id,
                d.embedding_json,
                d.model_name,
                d.prefix,
                v.distance
            FROM (
                SELECT job_id, distance
                FROM vec_rag_document_vectors
                WHERE embedding MATCH ?
                LIMIT ?
            ) v
            JOIN rag_document_vectors d ON v.job_id = d.job_id
            WHERE d.model_name = ? AND d.prefix = ?
            ORDER BY v.distance ASC, d.job_id ASC
            """,
            (
                _serialize_f32(query_embedding),
                _SQLITE_VEC_KNN_MAX,
                NOMIC_Q8_MODEL_NAME,
                NOMIC_DOCUMENT_PREFIX,
            ),
        )
        # Rows are read in rank order and parsing stops once ``limit`` valid
        # records are collected, so a skipped row does not shorten the result.
        # A neighbour outside the candidate sources is passed over unparsed.
        results: list[RagVectorSearchResult] = []
        for row in cursor:
            # sqlite-vec returns a NULL distance when either vector has zero
            # magnitude; such a row cannot be ranked, so it is no match.
            if row["distance"] is None:
                continue
            if sources is not None and str(row["source_id"]) not in sources:
                continue
            record = self._stored_record_or_none(row)
            if record is None:
                continue
            score = max(-1.0, min(1.0, 1.0 - float(row["distance"])))
            results.append(RagVectorSearchResult(record=record, score=score))
            if len(results) >= limit:
                break
        return results

    @staticmethod
    def _native_table_has_stale_rows(conn: sqlite3.Connection) -> bool:
        """Whether the native table holds a row that is not a current canonical row."""
        row = conn.execute(
            """
            SELECT 1
            FROM vec_rag_document_vectors
            WHERE job_id NOT IN (
                SELECT job_id
                FROM rag_document_vectors
                WHERE model_name = ? AND prefix = ?
            )
            LIMIT 1
            """,
            (NOMIC_Q8_MODEL_NAME, NOMIC_DOCUMENT_PREFIX),
        ).fetchone()
        return row is not None

    @staticmethod
    def _delete_stale_native_rows(conn: sqlite3.Connection) -> None:
        """Delete every native row that is not a current canonical row (legacy or orphaned)."""
        conn.execute(
            """
            DELETE FROM vec_rag_document_vectors
            WHERE job_id NOT IN (
                SELECT job_id
                FROM rag_document_vectors
                WHERE model_name = ? AND prefix = ?
            )
            """,
            (NOMIC_Q8_MODEL_NAME, NOMIC_DOCUMENT_PREFIX),
        )

    @staticmethod
    def _stored_record_or_none(row: sqlite3.Row) -> RagVectorRecord | None:
        try:
            return RagVectorRecord.from_stored_row(
                job_id=str(row["job_id"]),
                source_id=str(row["source_id"]),
                embedding=float_values(json.loads(str(row["embedding_json"]))),
                model_name=str(row["model_name"]),
                prefix=str(row["prefix"]),
            )
        except (TypeError, ValueError) as err:
            logger.warning(
                "Skipping stored RAG vector row %s that is not a valid record: %s",
                row["job_id"],
                type(err).__name__,
            )
            return None

    def get_legacy_job_ids(
        self,
        target_model_name: str,
        target_prefix: str,
    ) -> list[str]:
        if not isinstance(target_model_name, str):
            raise TypeError("target_model_name must be a string")
        if not isinstance(target_prefix, str):
            raise TypeError("target_prefix must be a string")
        if "\x00" in target_model_name:
            raise ValueError("target_model_name cannot contain null bytes")
        if "\x00" in target_prefix:
            raise ValueError("target_prefix cannot contain null bytes")
        with self._read_connection() as conn:
            if self._never_indexed(conn):
                return []
            rows = conn.execute(
                "SELECT job_id FROM rag_document_vectors WHERE model_name <> ? OR prefix <> ?",
                (target_model_name, target_prefix),
            ).fetchall()
        return [str(row["job_id"]) for row in rows]

    def _validate_and_serialize_eligible_rows(self, conn: sqlite3.Connection, target_dimension: int) -> list[tuple[str, bytes]]:
        rows = conn.execute(
            "SELECT job_id, embedding_json FROM rag_document_vectors WHERE model_name = ? AND prefix = ?",
            (NOMIC_Q8_MODEL_NAME, NOMIC_DOCUMENT_PREFIX),
        ).fetchall()
        validated_vectors = []
        for row in rows:
            job_id = str(row["job_id"])
            try:
                emb = json.loads(str(row["embedding_json"]))
            except (ValueError, RecursionError) as err:
                raise ValueError(f"Invalid JSON/type for job_id {job_id}: {err}") from err
            problem = embedding_problem(emb)
            if problem is None and len(emb) != target_dimension:
                problem = "dimension"
            if problem is not None:
                raise ValueError(f"Invalid JSON/type for job_id {job_id}: stored vector fails the {problem} rule")
            validated_vectors.append((job_id, _serialize_f32(emb)))
        return validated_vectors

    def _ensure_virtual_table(self, conn: sqlite3.Connection, dimension: int = NOMIC_EMBEDDING_DIMENSION) -> None:
        if not isinstance(dimension, int) or isinstance(dimension, bool):
            raise TypeError("dimension must be an integer")
        if dimension <= 0:
            raise ValueError("dimension must be a positive integer")
        if dimension != NOMIC_EMBEDDING_DIMENSION:
            raise ValueError(
                f"native vector table requires {NOMIC_EMBEDDING_DIMENSION}-dimensional embeddings for the pinned Q8 Nomic model, got {dimension}"
            )
        if not self._load_extensions:
            return

        table_existed = self._vec_table_exists(conn)
        should_create = not table_existed

        validated_vectors = []
        if table_existed:
            existing_dim = self._vec_table_dimension(conn)
            if existing_dim is None or existing_dim != dimension:
                validated_vectors = self._validate_and_serialize_eligible_rows(conn, dimension)
                should_create = True

        if should_create:
            conn.execute("SAVEPOINT rebuild_index")
            try:
                if table_existed:
                    conn.execute("DROP TABLE IF EXISTS vec_rag_document_vectors")
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE vec_rag_document_vectors USING vec0(
                        job_id TEXT PRIMARY KEY,
                        embedding float[{dimension}] distance_metric=cosine
                    )
                    """
                )
                if table_existed:
                    for job_id, serialized in validated_vectors:
                        conn.execute(
                            "DELETE FROM vec_rag_document_vectors WHERE job_id = ?",
                            (job_id,),
                        )
                        conn.execute(
                            "INSERT INTO vec_rag_document_vectors(job_id, embedding) VALUES (?, ?)",
                            (job_id, serialized),
                        )
                conn.execute("RELEASE SAVEPOINT rebuild_index")
            except Exception:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT rebuild_index")
                except Exception as rollback_err:
                    logger.error("Failed to rollback savepoint during rebuild index: %s", rollback_err)
                try:
                    conn.execute("RELEASE SAVEPOINT rebuild_index")
                except Exception as release_err:
                    logger.error("Failed to release savepoint during rebuild index: %s", release_err)
                # Preserve the rebuild failure even when best-effort savepoint
                # cleanup also fails; callers need the actionable root cause to
                # retain FTS-only fallback behavior.
                raise

    @staticmethod
    def _vec_table_dimension(conn: sqlite3.Connection) -> int | None:
        cursor = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='vec_rag_document_vectors'"
        )
        row = cursor.fetchone()
        if row is None:
            return None
        sql = row[0]
        if not sql:
            return None
        match = re.search(r"float\s*\[\s*(\d+)\s*\]", sql)
        return int(match.group(1)) if match else None

    @staticmethod
    def _document_table_exists(conn: sqlite3.Connection) -> bool:
        cursor = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rag_document_vectors'"
        )
        return cursor.fetchone() is not None

    @staticmethod
    def _vec_table_exists(conn: sqlite3.Connection) -> bool:
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='vec_rag_document_vectors'"
        )
        return cursor.fetchone() is not None
