"""Typed diagnostic metric definitions and the checkpoint diagnostic result.

Diagnostic counts and sizes in :mod:`exegesis_engine.storage.sqlite_store`
are declared as :class:`DiagnosticMetric` values instead of being written
inline by each view.  A definition says what one number means:

``unit``
    ``"rows"`` (a row count) or ``"utf8_bytes"`` (the UTF-8 byte length of
    stored text).  No metric reports SQLite character ``LENGTH``; the
    per-document size listing does, and says so.
``lifecycle_scope``
    Which rows are counted (see :data:`LifecycleScope`).  Metrics with the
    same table but different scopes are distinct definitions, so an
    active-only count and an all-state count can no longer be mistaken for
    each other.
``source_tables``
    The tables the SQL reads.
``key_vocabulary``
    For a grouped metric whose keys are a closed status vocabulary, that
    vocabulary: a view exports the metric only after collapsing every other
    persisted label into ``"unknown"``.  ``None`` means the keys are raw
    persisted values (document IDs, item types, free labels) and are not
    support-safe as they are; a caller that exports them applies its own
    normalizer (the support-bundle source getters map each key) or keeps
    them out of support data.

Source snapshot
    A metric holds SQL only and reads through the connection its caller
    passes, so every metric a view reads through one connection shares that
    connection's snapshot.  The checkpoint view and the general diagnostic
    view each read all of their SQL metrics through a single connection.
    Filesystem stat probes in the general view (database and key file
    existence, size, modification time) are taken outside that connection
    and are not atomic with the SQL counts.  The human-readable summary
    composes several views and getters, each with its own connection, so its
    lines can come from different snapshots.

:class:`TrustSubstrateCheckpointDiagnostics` is the typed result of the
checkpoint view; :meth:`~TrustSubstrateCheckpointDiagnostics.as_dict`
reproduces the exact keys and key order the view has always returned, for
both the available and the unavailable (open or query failure) shape.  It
infers no maturity or checkpoint status from the numbers.

It is pure: no database, filesystem, environment or lock access.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import AbstractSet, Any, Literal, Mapping, NamedTuple

MetricUnit = Literal["rows", "utf8_bytes"]
"""What one metric value measures."""

LifecycleScope = Literal[
    "active_documents",
    "all_document_states",
    "visible_indexing_sources",
    "all_rows",
]
"""Which rows a metric counts.

- ``"active_documents"``: only documents whose two lifecycle fields agree on
  active, or rows joined to such a document;
- ``"all_document_states"``: every document, grouped by a lifecycle state
  where contradictory or unknown fields fall into ``"unknown"``;
- ``"visible_indexing_sources"``: queue jobs without a source document or
  whose source is an active document;
- ``"all_rows"``: every row in the table, whatever its lifecycle (including
  rows whose document is trashed, deleted or missing).
"""

METRIC_UNITS: frozenset[str] = frozenset({"rows", "utf8_bytes"})
LIFECYCLE_SCOPES: frozenset[str] = frozenset(
    {"active_documents", "all_document_states", "visible_indexing_sources", "all_rows"}
)


class DiagnosticMetric(NamedTuple):
    """One diagnostic count or size with its unit, scope and source."""

    sql: str
    unit: MetricUnit
    lifecycle_scope: LifecycleScope
    source_tables: tuple[str, ...]
    key_vocabulary: AbstractSet[str] | None = None


BLOCK_LIFECYCLE_PARTITION_SQL = """
                    SELECT
                      COUNT(CASE WHEN d.document_id IS NULL THEN 1 END) AS orphaned_blocks,
                      COUNT(CASE WHEN d.document_id IS NOT NULL AND d.deletion_state = 'active' AND d.is_deleted = 0 THEN 1 END) AS active_blocks,
                      COUNT(CASE WHEN d.document_id IS NOT NULL AND d.deletion_state IN ('trashed', 'permanently_deleted') AND d.is_deleted = 1 THEN 1 END) AS inactive_document_blocks,
                      COUNT(
                        CASE
                          WHEN d.document_id IS NOT NULL
                            AND NOT (COALESCE(d.deletion_state, '') = 'active' AND COALESCE(d.is_deleted, -1) = 0)
                            AND NOT (COALESCE(d.deletion_state, '') IN ('trashed', 'permanently_deleted') AND COALESCE(d.is_deleted, -1) = 1)
                          THEN 1
                        END
                      ) AS unknown_document_blocks,
                      COUNT(DISTINCT CASE WHEN d.deletion_state = 'active' AND d.is_deleted = 0 THEN b.document_id END) AS active_docs_with_blocks
                    FROM document_blocks AS b
                    LEFT JOIN documents AS d ON d.document_id = b.document_id
                    """
"""Partition every document block by its document's lifecycle (one row).

Its columns are the fields of :class:`BlockLifecyclePartition`, in order.
Unit ``rows``; scope ``all_rows`` (orphaned and unknown-state blocks are kept
as evidence, never dropped)."""


@dataclass(frozen=True)
class BlockLifecyclePartition:
    """Document blocks by the lifecycle of the document they belong to."""

    orphaned: int
    """Blocks whose document row is missing."""
    active: int
    inactive_document: int
    """Blocks of a consistently trashed or permanently deleted document."""
    unknown_document: int
    """Blocks of a document whose lifecycle fields are contradictory or unknown."""
    active_documents_with_blocks: int
    """Distinct active documents that have at least one block (not a block count)."""

    def partitioned_total(self) -> int:
        return self.active + self.inactive_document + self.orphaned + self.unknown_document

    def reconciled(self, raw_total: int) -> tuple["BlockLifecyclePartition", int]:
        """Return the partition and total reconciled against a raw block count.

        Blocks the partition could not place are added to
        ``unknown_document`` so the parts always sum to the raw total; the
        total reported is the raw count.
        """
        derived = self.partitioned_total()
        if derived == raw_total:
            return self, derived
        return (
            replace(self, unknown_document=self.unknown_document + (raw_total - derived)),
            raw_total,
        )


@dataclass(frozen=True)
class TrustSubstrateCheckpointDiagnostics:
    """Raw count and integrity evidence for the trust-substrate checkpoints.

    Every count mapping is already support-safe: lifecycle and status counts
    are collapsed onto their closed vocabulary plus ``"unknown"``, and
    support-source kinds are mapped through the support-source normalizer.
    """

    store_available: bool
    error: str | None
    project_name_present: bool
    db_integrity: bool
    blocks: BlockLifecyclePartition
    total_blocks: int
    document_counts: Mapping[str, int]
    total_active_versions: int
    total_anchors: int
    anchors_needing_review: int
    """Anchors flagged for review in every document lifecycle state."""
    total_audit_events: int
    basket_counts: Mapping[str, int]
    indexing_counts: Mapping[str, int]
    support_bundle_source_kinds: Mapping[str, int] = field(default_factory=dict)

    @classmethod
    def unavailable(
        cls,
        error_code: str,
        *,
        document_counts: Mapping[str, int],
        basket_counts: Mapping[str, int],
        indexing_counts: Mapping[str, int],
    ) -> "TrustSubstrateCheckpointDiagnostics":
        """The result when the store could not be opened or read.

        The count mappings are the support-safe normalization of no rows, so
        the shape matches an available result with every count zero.
        """
        return cls(
            store_available=False,
            error=error_code,
            project_name_present=False,
            db_integrity=False,
            blocks=BlockLifecyclePartition(0, 0, 0, 0, 0),
            total_blocks=0,
            document_counts=document_counts,
            total_active_versions=0,
            total_anchors=0,
            anchors_needing_review=0,
            total_audit_events=0,
            basket_counts=basket_counts,
            indexing_counts=indexing_counts,
            support_bundle_source_kinds={},
        )

    def as_dict(self) -> dict[str, Any]:
        """The checkpoint view's exact keys and key order."""
        result: dict[str, Any] = {"store_available": self.store_available}
        if not self.store_available:
            result["error"] = self.error
        result["schema_canonical_open"] = {
            "checkpoint_id": "storage.schema.canonical-open",
            "project_name_present": self.project_name_present,
            "db_integrity": self.db_integrity,
        }
        result["documents_blocks"] = {
            "checkpoint_id": "storage.documents.blocks",
            "active_blocks": self.blocks.active,
            "total_blocks": self.total_blocks,
            "active_documents_with_blocks": self.blocks.active_documents_with_blocks,
            "orphaned_blocks": self.blocks.orphaned,
            "inactive_document_blocks": self.blocks.inactive_document,
            "unknown_document_blocks": self.blocks.unknown_document,
        }
        result["documents_versions"] = {
            "checkpoint_id": "storage.documents.versions",
            "active_documents": self.document_counts.get("active", 0),
            "trashed_documents": self.document_counts.get("trashed", 0),
            "deleted_documents": self.document_counts.get("permanently_deleted", 0),
            "unknown_documents": self.document_counts.get("unknown", 0),
            "total_active_versions": self.total_active_versions,
        }
        result["documents_anchors"] = {
            "checkpoint_id": "storage.documents.anchors",
            "total_anchors": self.total_anchors,
            "anchors_needing_review": self.anchors_needing_review,
        }
        result["trust_audit_provenance"] = {
            "checkpoint_id": "storage.trust.audit-provenance",
            "total_audit_events": self.total_audit_events,
            "basket_counts": self.basket_counts,
            "indexing_counts": self.indexing_counts,
            "support_bundle_source_kinds": self.support_bundle_source_kinds,
        }
        return result
