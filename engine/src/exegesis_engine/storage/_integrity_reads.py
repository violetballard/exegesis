"""Ordered integrity queries over a caller-owned SQLite snapshot.

The readers report stored observations without repairing or rerouting a source
binding. The caller projects lifecycle metadata through its existing safe
reader. Observation rendering and support-safe counts are separate.
"""

from __future__ import annotations

from collections.abc import Callable
import sqlite3
from typing import Any

from exegesis_engine.storage import _integrity_observations as _integrity


_LifecycleMetadataReader = Callable[[object], dict[str, Any]]


def _basket_source_document_binding(
    item_id: Any, metadata: object, safe_lifecycle_metadata: _LifecycleMetadataReader
) -> tuple[Any, str]:
    """Resolve the document a basket row tracks, without guessing a source."""
    source_id = safe_lifecycle_metadata(metadata).get("source_document_id")
    if isinstance(source_id, str) and source_id.strip():
        return source_id, _integrity.SOURCE_BINDING_METADATA
    return item_id, _integrity.SOURCE_BINDING_ITEM_ID


def _observe_basket_item_lifecycle(
    conn: sqlite3.Connection, safe_lifecycle_metadata: _LifecycleMetadataReader
) -> list[_integrity.IntegrityObservation]:
    """Compare each basket item with its source document and review anchors."""
    observations: list[_integrity.IntegrityObservation] = []
    cursor = conn.execute("SELECT basket_item_id, status, metadata, identity_scope FROM basket_lifecycle")
    basket_items = cursor.fetchall()

    for item_id, status, metadata_str, identity_scope in basket_items:
        document_id, binding = _basket_source_document_binding(item_id, metadata_str, safe_lifecycle_metadata)

        def observe(anomaly_type: str) -> None:
            observations.append(_integrity.IntegrityObservation(
                anomaly_type,
                subject_id=item_id,
                record_id=item_id,
                referenced_id=document_id,
                source_binding=binding,
                basket_status=status,
                identity_scope=identity_scope,
            ))

        doc_cursor = conn.execute(
            "SELECT is_deleted, deletion_state FROM documents WHERE document_id = ?",
            (document_id,)
        )
        doc_row = doc_cursor.fetchone()

        if not doc_row:
            observe("missing_document")
            continue

        is_deleted, deletion_state = doc_row

        # Check alignment with document deletion state
        if deletion_state == "trashed" and status != "trashed":
            observe("status_mismatch_trashed")
        elif deletion_state == "permanently_deleted" and status != "source_deleted":
            observe("status_mismatch_deleted")
        elif deletion_state not in ("trashed", "permanently_deleted"):
            if status == "trashed":
                observe("status_mismatch_active_trashed")
            elif status == "source_deleted":
                observe("status_mismatch_active_deleted")

        # Check needs_review status vs segment anchors
        anchor_cursor = conn.execute(
            "SELECT COUNT(*) FROM segment_anchors WHERE document_id = ? AND needs_review = 1",
            (document_id,)
        )
        needing_review_count = anchor_cursor.fetchone()[0]
        if status == "needs_review":
            if needing_review_count == 0:
                observe("superfluous_needs_review")
        elif deletion_state not in ("trashed", "permanently_deleted") and needing_review_count > 0 and status != "restored":
            observe("missing_needs_review_status")
    return observations


# (anomaly_type, query) pairs; each query returns (record_id, missing parent id).
_INTEGRITY_DOCUMENT_CHILD_ORPHAN_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "orphan_anchor",
        """
                SELECT sa.anchor_id, sa.document_id
                FROM segment_anchors sa
                LEFT JOIN documents d ON sa.document_id = d.document_id
                WHERE d.document_id IS NULL
                """,
    ),
    (
        "orphan_version",
        """
                SELECT dv.version_id, dv.document_id
                FROM document_versions dv
                LEFT JOIN documents d ON dv.document_id = d.document_id
                WHERE d.document_id IS NULL
                """,
    ),
    (
        "orphan_block",
        """
                SELECT db.block_id, db.document_id
                FROM document_blocks db
                LEFT JOIN documents d ON db.document_id = d.document_id
                WHERE d.document_id IS NULL
                """,
    ),
)

_INTEGRITY_OPERATIONAL_ORPHAN_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "orphan_support_bundle_source",
        """
                SELECT sbs.source_row_id, sbs.bundle_id
                FROM support_bundle_sources sbs
                LEFT JOIN support_bundles sb ON sbs.bundle_id = sb.bundle_id
                WHERE sb.bundle_id IS NULL
                """,
    ),
    (
        "orphan_indexing_event",
        """
                SELECT iqe.event_id, iqe.job_id
                FROM indexing_queue_events iqe
                LEFT JOIN indexing_queue iq ON iqe.job_id = iq.job_id
                WHERE iq.job_id IS NULL
                """,
    ),
)

# (anomaly_type, query, column label); each query returns (record_id, raw JSON).
_INTEGRITY_JSON_OBJECT_COLUMN_CHECKS: tuple[tuple[str, str, str], ...] = (
    ("malformed_indexing_queue_event", "SELECT event_id, payload FROM indexing_queue_events", "payload"),
    ("malformed_notebook_compaction", "SELECT compaction_id, metadata FROM notebook_compactions", "metadata"),
    ("malformed_audit_provenance", "SELECT event_id, payload FROM audit_provenance", "payload"),
)


def _observe_orphan_references(
    conn: sqlite3.Connection, checks: tuple[tuple[str, str], ...]
) -> list[_integrity.IntegrityObservation]:
    observations: list[_integrity.IntegrityObservation] = []
    for anomaly_type, query in checks:
        for record_id, referenced_id in conn.execute(query).fetchall():
            observations.append(_integrity.IntegrityObservation(
                anomaly_type,
                subject_id=referenced_id,
                record_id=record_id,
                referenced_id=referenced_id,
            ))
    return observations


def _observe_indexing_jobs(conn: sqlite3.Connection) -> list[_integrity.IntegrityObservation]:
    """Report malformed queue payloads and jobs whose document is missing."""
    observations: list[_integrity.IntegrityObservation] = []
    cursor = conn.execute("SELECT job_id, payload FROM indexing_queue")
    for job_id, payload_str in cursor.fetchall():
        decoded = _integrity.classify_json_object_column(payload_str, "payload")
        if decoded.value is None:
            observations.append(_integrity.IntegrityObservation(
                "malformed_indexing_job",
                subject_id=None,
                record_id=job_id,
                malformation=decoded.malformation,
                malformation_detail=decoded.detail,
            ))
            continue

        doc_id = decoded.value.get("document_id")
        if doc_id is None or not isinstance(doc_id, str):
            observations.append(_integrity.IntegrityObservation(
                "malformed_indexing_job",
                subject_id=None,
                record_id=job_id,
                malformation="missing_field" if doc_id is None else "field_not_string",
                malformation_detail="document_id",
            ))
        else:
            doc_cursor = conn.execute("SELECT 1 FROM documents WHERE document_id = ?", (doc_id,))
            if not doc_cursor.fetchone():
                observations.append(_integrity.IntegrityObservation(
                    "orphan_indexing_job",
                    subject_id=doc_id,
                    record_id=job_id,
                    referenced_id=doc_id,
                ))
    return observations


def _observe_basket_lifecycle_events(
    conn: sqlite3.Connection, safe_lifecycle_metadata: _LifecycleMetadataReader
) -> list[_integrity.IntegrityObservation]:
    """Report lifecycle events whose resolved source document is missing."""
    observations: list[_integrity.IntegrityObservation] = []
    orphan_lifecycle_events_cursor = conn.execute(
        """
                SELECT event_id, basket_item_id, metadata, identity_scope
                FROM basket_lifecycle_events
                """
    )
    for event_id, basket_item_id, metadata, identity_scope in orphan_lifecycle_events_cursor.fetchall():
        document_id, binding = _basket_source_document_binding(basket_item_id, metadata, safe_lifecycle_metadata)
        if conn.execute(
            "SELECT 1 FROM documents WHERE document_id = ?", (document_id,)
        ).fetchone():
            continue
        observations.append(_integrity.IntegrityObservation(
            "orphan_lifecycle_event",
            subject_id=basket_item_id,
            record_id=event_id,
            referenced_id=document_id,
            source_binding=binding,
            identity_scope=identity_scope,
        ))
    return observations


def _observe_malformed_json_objects(conn: sqlite3.Connection) -> list[_integrity.IntegrityObservation]:
    observations: list[_integrity.IntegrityObservation] = []
    for anomaly_type, query, column in _INTEGRITY_JSON_OBJECT_COLUMN_CHECKS:
        for record_id, raw in conn.execute(query).fetchall():
            decoded = _integrity.classify_json_object_column(raw, column)
            if decoded.value is None:
                observations.append(_integrity.IntegrityObservation(
                    anomaly_type,
                    subject_id=None,
                    record_id=record_id,
                    malformation=decoded.malformation,
                    malformation_detail=decoded.detail,
                ))
    return observations


def collect_store_integrity_observations(
    conn: sqlite3.Connection, *, safe_lifecycle_metadata: _LifecycleMetadataReader
) -> list[_integrity.IntegrityObservation]:
    """Run every integrity reader over one connection, in report order."""
    observations = _observe_basket_item_lifecycle(conn, safe_lifecycle_metadata)
    observations.extend(_observe_orphan_references(conn, _INTEGRITY_DOCUMENT_CHILD_ORPHAN_CHECKS))
    observations.extend(_observe_indexing_jobs(conn))
    observations.extend(_observe_basket_lifecycle_events(conn, safe_lifecycle_metadata))
    observations.extend(_observe_orphan_references(conn, _INTEGRITY_OPERATIONAL_ORPHAN_CHECKS))
    observations.extend(_observe_malformed_json_objects(conn))
    return observations
