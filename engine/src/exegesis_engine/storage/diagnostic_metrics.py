"""Read database aggregate evidence for diagnostics."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from exegesis_engine.storage._diagnostic_image import _decrypted_db_conn, _read_only_db_conn
from exegesis_engine.storage.diagnostic_artifacts import (
    ProjectStoreArtifacts,
    _is_regular_diagnostic_artifact,
)


if TYPE_CHECKING:
    from exegesis_engine.storage.sqlite_store import TrustStoreDB


@dataclass(frozen=True)
class AuditProvenanceDiagnostic:
    event_id: str | None
    event_type: str | None
    timestamp: str | None
    payload: dict[str, object] | None = None


def read_audit_provenance(
    database_path: Path, *, event_id: str | None = None,
) -> list[AuditProvenanceDiagnostic]:
    """Read audit summaries, or the projected payload for one selected event."""
    with _read_only_db_conn(database_path) as connection:
        try:
            if event_id is None:
                return [
                    AuditProvenanceDiagnostic(*row)
                    for row in connection.execute(
                        "SELECT event_id, event_type, timestamp "
                        "FROM audit_provenance ORDER BY timestamp ASC"
                    )
                ]
            row = connection.execute(
                "SELECT event_id, event_type, timestamp, payload "
                "FROM audit_provenance WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise

        if row is None:
            return []
        from exegesis_engine.storage.sqlite_store import _audit_event_diagnostic_view

        event_id, event_type, timestamp, payload_json = row
        try:
            payload = json.loads(payload_json) if payload_json is not None else {}
        except (TypeError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        projected = _audit_event_diagnostic_view(connection, event_type, timestamp, payload, audit_event_id=event_id)
        return [AuditProvenanceDiagnostic(event_id, event_type, timestamp, projected)]


def read_auxiliary_audit_event_counts(
    database_path: Path, key_path: Path,
) -> dict[str, int] | None:
    """Count event names from an authenticated image, or return None on failure."""
    if not (
        _is_regular_diagnostic_artifact(database_path)
        and _is_regular_diagnostic_artifact(key_path)
    ):
        return None

    from exegesis_engine.storage.sqlite_store import _read_regular_diagnostic_file

    try:
        key = _read_regular_diagnostic_file(key_path)
        if len(key) < 32:
            return None
        with _decrypted_db_conn(database_path, key[:32]) as connection:
            rows = connection.execute(
                "SELECT CAST(name AS TEXT), COUNT(*) FROM audit_events "
                "WHERE name IS NOT NULL GROUP BY CAST(name AS TEXT) ORDER BY MIN(id)"
            )
            return {name: count for name, count in rows}
    except Exception:
        return None


class DatabaseDiagnosticCounts(TypedDict):
    integrity: str
    user_version: int
    tables: list[str]
    diagnostics_count: int
    index_jobs: dict[str, int]
    vector_jobs: dict[str, int]
    fts_count: int
    basket_items_by_status: dict[str, int]
    document_count: int
    documents_by_deletion_state: dict[str, int]
    document_version_count: int
    audit_event_count: int


def read_database_diagnostic_counts(db_or_path: Path | TrustStoreDB) -> DatabaseDiagnosticCounts:
    """Read database diagnostics without sharing the authorized image connection."""
    with _read_only_db_conn(db_or_path) as connection:
        return _query_db_diagnostics(connection)


def _query_db_diagnostics(conn: sqlite3.Connection) -> DatabaseDiagnosticCounts:
    cursor = conn.cursor()
    cursor.execute("PRAGMA integrity_check")
    integrity = cursor.fetchone()[0]

    cursor.execute("PRAGMA user_version")
    user_version = cursor.fetchone()[0]

    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [r[0] for r in cursor.fetchall()]

    diagnostics_count = 0
    if "diagnostics_check" in tables:
        cursor.execute("SELECT count(*) FROM diagnostics_check")
        diagnostics_count = cursor.fetchone()[0]

    index_jobs = {}
    if "rag_index_jobs" in tables:
        cursor.execute("SELECT status, count(*) FROM rag_index_jobs GROUP BY status")
        index_jobs = {r[0]: r[1] for r in cursor.fetchall()}
    if not index_jobs and "indexing_queue" in tables:
        if "documents" in tables:
            from exegesis_engine.storage.sqlite_store import (
                _INDEXING_QUEUE_ACTIVE_SOURCE_JOIN,
                _INDEXING_QUEUE_VISIBLE_SOURCE_WHERE,
            )

            cursor.execute(
                f"""
                SELECT COALESCE(indexing_queue.status, 'unknown'), COUNT(*)
                FROM indexing_queue
                {_INDEXING_QUEUE_ACTIVE_SOURCE_JOIN}
                WHERE {_INDEXING_QUEUE_VISIBLE_SOURCE_WHERE}
                GROUP BY COALESCE(indexing_queue.status, 'unknown')
                """
            )
        else:
            cursor.execute(
                "SELECT COALESCE(status, 'unknown'), count(*) FROM indexing_queue GROUP BY COALESCE(status, 'unknown')"
            )
        index_jobs = {r[0]: r[1] for r in cursor.fetchall()}

    vector_jobs = {}
    if "rag_document_vectors" in tables:
        cursor.execute("SELECT model_name, count(*) FROM rag_document_vectors GROUP BY model_name")
        vector_jobs = {r[0]: r[1] for r in cursor.fetchall()}

    fts_count = 0
    if "fts_entries" in tables:
        cursor.execute("SELECT count(*) FROM fts_entries")
        fts_count = cursor.fetchone()[0]

    basket_items_by_status = {}
    if "basket_lifecycle" in tables:
        cursor.execute("SELECT status, count(*) FROM basket_lifecycle GROUP BY status")
        basket_items_by_status = {r[0]: r[1] for r in cursor.fetchall()}

    document_count = 0
    documents_by_deletion_state = {}
    if "documents" in tables:
        cursor.execute("SELECT count(*) FROM documents")
        document_count = cursor.fetchone()[0]
        columns = {
            row[1]
            for row in cursor.execute("PRAGMA table_info(documents)").fetchall()
        }
        if "deletion_state" in columns:
            cursor.execute(
                "SELECT COALESCE(deletion_state, 'active'), count(*) FROM documents GROUP BY COALESCE(deletion_state, 'active')"
            )
            raw_deletion_counts = {r[0]: r[1] for r in cursor.fetchall()}
        elif "is_deleted" in columns:
            cursor.execute(
                "SELECT CASE WHEN is_deleted = 1 THEN 'permanently_deleted' ELSE 'active' END, count(*) FROM documents GROUP BY CASE WHEN is_deleted = 1 THEN 'permanently_deleted' ELSE 'active' END"
            )
            raw_deletion_counts = {r[0]: r[1] for r in cursor.fetchall()}
        else:
            if document_count > 0:
                raw_deletion_counts = {"active": document_count}
            else:
                raw_deletion_counts = {}

        from exegesis_engine.storage.sqlite_store import (
            _DOCUMENT_DELETION_STATES,
            _support_safe_status_counts,
        )

        documents_by_deletion_state = _support_safe_status_counts(
            raw_deletion_counts, _DOCUMENT_DELETION_STATES
        )
    else:
        from exegesis_engine.storage.sqlite_store import (
            _DOCUMENT_DELETION_STATES,
            _support_safe_status_counts,
        )

        documents_by_deletion_state = _support_safe_status_counts(
            {}, _DOCUMENT_DELETION_STATES
        )

    document_version_count = 0
    if "document_versions" in tables:
        cursor.execute("SELECT count(*) FROM document_versions")
        document_version_count = cursor.fetchone()[0]

    audit_event_count = 0
    if "audit_provenance" in tables:
        cursor.execute("SELECT count(*) FROM audit_provenance")
        audit_event_count = cursor.fetchone()[0]

    return {
        "integrity": integrity,
        "user_version": user_version,
        "tables": tables,
        "diagnostics_count": diagnostics_count,
        "index_jobs": index_jobs,
        "vector_jobs": vector_jobs,
        "fts_count": fts_count,
        "basket_items_by_status": basket_items_by_status,
        "document_count": document_count,
        "documents_by_deletion_state": documents_by_deletion_state,
        "document_version_count": document_version_count,
        "audit_event_count": audit_event_count,
    }


def _count_a2ui_candidates(conn: sqlite3.Connection) -> int:
    """Count stored A2UI promotion candidates, or 0 when the table is absent."""
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='a2ui_candidates'")
    if cursor.fetchone() is None:
        return 0
    cursor.execute("SELECT count(*) FROM a2ui_candidates")
    return cursor.fetchone()[0]


@dataclass(frozen=True)
class ProvenanceDatabaseSummary:
    integrity: str
    audit_event_count: int


def read_provenance_database_summary(database_path: Path) -> ProvenanceDatabaseSummary:
    """Read closeout integrity and audit counts from an authenticated image."""
    with _read_only_db_conn(database_path) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        audit_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_provenance'"
        ).fetchone()
        audit_event_count = 0
        if audit_table is not None:
            audit_event_count = connection.execute("SELECT count(*) FROM audit_provenance").fetchone()[0]
    return ProvenanceDatabaseSummary(integrity, audit_event_count)


@dataclass(frozen=True)
class SupportDatabaseSummary:
    counts: dict[str, object] | None
    candidate_count: int | None


def read_support_database_summary(
    database_path: Path, *, include_candidates: bool
) -> SupportDatabaseSummary:
    """Read independent rollups from one image without authenticating project envelopes."""
    candidate_count = None
    with _read_only_db_conn(database_path, authenticate_envelope=False) as connection:
        try:
            counts = _query_db_diagnostics(connection)
        except Exception:
            counts = None
        if include_candidates:
            try:
                candidate_count = _count_a2ui_candidates(connection)
            except Exception:
                pass
    return SupportDatabaseSummary(counts=counts, candidate_count=candidate_count)


class IncompleteDiagnosticStoreError(Exception):
    """The selected encrypted database or its envelope could not be found safely."""


def read_project_support_source_counts(
    project_root: Path, *, require_envelope: bool = False,
) -> tuple[dict[str, int], dict[str, int]]:
    """Read aggregate source counts from an authenticated, read-only project image."""
    from exegesis_engine.storage.sqlite_store import (
        read_support_bundle_source_counts,
        resolve_project_credentials,
    )

    artifacts = ProjectStoreArtifacts.at(project_root)
    database_path = artifacts.canonical_db
    envelope_path = artifacts.envelope
    key_path = artifacts.legacy_key
    if require_envelope and not (
        _is_regular_diagnostic_artifact(database_path) and _is_regular_diagnostic_artifact(envelope_path)
    ):
        raise IncompleteDiagnosticStoreError()
    if not require_envelope and not any(
        path.exists() or path.is_symlink() for path in (database_path, envelope_path, key_path)
    ):
        return {}, {}
    if (
        database_path.is_symlink()
        or not database_path.exists()
        or not (envelope_path.exists() or key_path.exists())
    ):
        raise IncompleteDiagnosticStoreError()
    resolve_project_credentials(project_root)
    with _read_only_db_conn(database_path) as connection:
        return read_support_bundle_source_counts(connection)

class _ReadOnlyCanonicalIndexQueue:
    """Project queue adapter for diagnostics without queued source text."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def get_indexing_jobs(
        self, *, consumer: str, job_id: str | None = None, include_claim: bool = False,
        include_source_text: bool = False,
    ) -> list[dict[str, Any]]:
        from exegesis_engine.storage.sqlite_store import TrustStoreDB

        return TrustStoreDB._indexing_job_rows(
            nullcontext(self._connection),
            consumer=consumer,
            job_id=job_id,
            include_claim=include_claim,
            include_source_text=False,
        )

    def get_indexing_job_runtime_metadata(
        self, job_id: str, *, generation: str | None = None, document_version_id: str | None = None
    ) -> dict[str, str | None]:
        from exegesis_engine.storage.sqlite_store import _read_indexing_job_runtime_metadata

        return _read_indexing_job_runtime_metadata(
            self._connection, job_id, generation=generation, document_version_id=document_version_id,
        )

    def push_indexing_job(self, *_args: object, **_kwargs: object) -> None:
        raise RuntimeError("indexing status queue is read-only")

    def claim_resumable_indexing_jobs(
        self, *_args: object, **_kwargs: object,
    ) -> list[dict[str, Any]]:
        raise RuntimeError("indexing status queue is read-only")

    def update_indexing_status(self, *_args: object, **_kwargs: object) -> None:
        raise RuntimeError("indexing status queue is read-only")


@contextmanager
def open_indexing_diagnostic_queue(database_path: Path) -> Iterator[_ReadOnlyCanonicalIndexQueue]:
    """Expose only the diagnostic queue view from one authenticated database image."""
    with _read_only_db_conn(database_path) as connection:
        yield _ReadOnlyCanonicalIndexQueue(connection)
