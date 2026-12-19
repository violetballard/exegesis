"""Typed content-free diagnostic sources derived from document state.

Support bundles describe durable document versions and blocks without their
content.  The rows those descriptions start from are read by a diagnostic
reader in :mod:`exegesis_engine.storage.sqlite_store` that is deliberately
separate from the canonical content readers next to it (``get_document_version``,
``get_document_blocks`` and the history readers), which return content and
decoded metadata to callers that are entitled to them.  This module names the
diagnostic shapes so the two kinds of reader cannot be confused:

``DocumentVersionDiagnosticRow`` / ``DocumentBlockDiagnosticRow``
    One raw row of a document-derived table joined to its source document's
    lifecycle columns.  Raw: ``content`` and ``metadata`` are research data and
    never leave the store as they are.  The diagnostic reader's SELECT list is
    derived from these fields (``DocumentDiagnosticTable.select_columns``).
``ContentFreeSourceState``
    What the store derives from a row's lifecycle columns and metadata: the
    fail-closed lifecycle status (an orphaned row stays ``needs_review``), a
    presence-only metadata summary, and a malformed-metadata category.  It
    carries no metadata key or value.
``DocumentVersionSupportData`` / ``DocumentBlockSupportData``
    The exported data of one source: identity columns, content reduced to a
    character count, and the content-free state.  Field order is the exported
    key order.
``DocumentDerivedSupportSource``
    The source handed to ``store_support_bundle_sources``, which still applies
    the full write-time normalization; readers re-redact again on every read.
    Those later passes are defense in depth and are not removed because these
    builders already reduce content and metadata.

It is pure: no database, filesystem, environment or lock access.
"""

from __future__ import annotations

from typing import Any, NamedTuple, TypedDict, Union

from exegesis_engine.storage._support_source import CONTENT_FREE_METADATA_SOURCE_KINDS


DOCUMENT_VERSION_SOURCE_KIND = "document_version"
DOCUMENT_BLOCK_SOURCE_KIND = "document_block"

# The joined source document's lifecycle columns, in the order every
# diagnostic row ends with them.  ``source_document_id`` is ``d.document_id``,
# which is NULL when the derived row is orphaned.
SOURCE_LIFECYCLE_FIELDS = ("item_type", "deletion_state", "is_deleted", "source_document_id")
SOURCE_LIFECYCLE_COLUMNS = ("d.item_type", "d.deletion_state", "d.is_deleted", "d.document_id")


class DocumentVersionDiagnosticRow(NamedTuple):
    """One ``document_versions`` row with its source document's lifecycle."""

    version_id: Any
    document_id: Any
    content: Any
    created_at: Any
    metadata: Any
    item_type: Any
    deletion_state: Any
    is_deleted: Any
    source_document_id: Any


class DocumentBlockDiagnosticRow(NamedTuple):
    """One ``document_blocks`` row with its source document's lifecycle."""

    block_id: Any
    document_id: Any
    block_index: Any
    content: Any
    metadata: Any
    item_type: Any
    deletion_state: Any
    is_deleted: Any
    source_document_id: Any


DocumentDiagnosticRow = Union[DocumentVersionDiagnosticRow, DocumentBlockDiagnosticRow]


class DocumentDiagnosticTable(NamedTuple):
    """A document-derived table read by the diagnostic reader.

    ``table`` and ``order_by`` are store-internal constants interpolated into
    SQL; nothing caller-supplied reaches them.
    """

    table: str
    row_type: type[DocumentVersionDiagnosticRow] | type[DocumentBlockDiagnosticRow]
    order_by: str

    @property
    def select_columns(self) -> tuple[str, ...]:
        """Return the SELECT list: the table's own columns, then the lifecycle join."""
        own_fields = self.row_type._fields[: -len(SOURCE_LIFECYCLE_FIELDS)]
        return tuple(f"src.{field}" for field in own_fields) + SOURCE_LIFECYCLE_COLUMNS

    def decode(self, row: tuple[Any, ...]) -> DocumentDiagnosticRow:
        """Name the columns of one row selected with ``select_columns``.

        A row with the wrong number of columns raises ``ValueError``, as
        positional unpacking does.
        """
        if len(row) != len(self.row_type._fields):
            raise ValueError(
                f"{self.table} diagnostic row has {len(row)} columns, "
                f"expected {len(self.row_type._fields)}"
            )
        return self.row_type._make(row)


DOCUMENT_VERSION_DIAGNOSTIC_TABLE = DocumentDiagnosticTable(
    table="document_versions",
    row_type=DocumentVersionDiagnosticRow,
    order_by="src.version_sequence ASC, src.created_at ASC",
)
DOCUMENT_BLOCK_DIAGNOSTIC_TABLE = DocumentDiagnosticTable(
    table="document_blocks",
    row_type=DocumentBlockDiagnosticRow,
    order_by="src.document_id ASC, src.block_index ASC",
)


class ContentFreeSourceState(NamedTuple):
    """Lifecycle status, metadata presence and anomaly category of one row."""

    lifecycle_status: str
    metadata_summary: dict[str, bool]
    metadata_anomaly: str | None


class _DocumentVersionSupportDataFields(TypedDict):
    version_id: Any
    document_id: Any
    item_type: str
    lifecycle_status: str
    created_at: Any
    version_size_chars: int
    metadata: dict[str, bool]


class DocumentVersionSupportData(_DocumentVersionSupportDataFields, total=False):
    """Exported data of one ``document_version`` source."""

    metadata_anomaly: str


class _DocumentBlockSupportDataFields(TypedDict):
    block_id: Any
    document_id: Any
    block_index: Any
    item_type: str
    lifecycle_status: str
    block_size_chars: int
    metadata: dict[str, bool]


class DocumentBlockSupportData(_DocumentBlockSupportDataFields, total=False):
    """Exported data of one ``document_block`` source."""

    metadata_anomaly: str


class DocumentDerivedSupportSource(TypedDict):
    """One document-derived source submitted to the support-source writer."""

    source_kind: str
    source_status: str
    data: DocumentVersionSupportData | DocumentBlockSupportData


def document_version_support_source(
    row: DocumentVersionDiagnosticRow,
    state: ContentFreeSourceState,
) -> DocumentDerivedSupportSource:
    """Return the content-free support source describing one version row.

    Content is reduced to its length; metadata is taken only from ``state``,
    never from ``row.metadata``.
    """
    data: DocumentVersionSupportData = {
        "version_id": row.version_id,
        "document_id": row.document_id,
        "item_type": row.item_type or "document",
        "lifecycle_status": state.lifecycle_status,
        "created_at": row.created_at,
        "version_size_chars": len(row.content or ""),
        "metadata": state.metadata_summary,
    }
    if state.metadata_anomaly is not None:
        data["metadata_anomaly"] = state.metadata_anomaly
    return {
        "source_kind": DOCUMENT_VERSION_SOURCE_KIND,
        "source_status": state.lifecycle_status,
        "data": data,
    }


def document_block_support_source(
    row: DocumentBlockDiagnosticRow,
    state: ContentFreeSourceState,
) -> DocumentDerivedSupportSource:
    """Return the content-free support source describing one block row.

    Content is reduced to its length; metadata is taken only from ``state``,
    never from ``row.metadata``.  Block metadata is user-controlled and may
    carry research content under harmless-looking keys, so only its presence
    crosses the support-bundle boundary; re-redacting on read is defense in
    depth, not the primary safeguard.
    """
    data: DocumentBlockSupportData = {
        "block_id": row.block_id,
        "document_id": row.document_id,
        "block_index": row.block_index,
        "item_type": row.item_type or "document",
        "lifecycle_status": state.lifecycle_status,
        "block_size_chars": len(row.content or ""),
        "metadata": state.metadata_summary,
    }
    if state.metadata_anomaly is not None:
        data["metadata_anomaly"] = state.metadata_anomaly
    return {
        "source_kind": DOCUMENT_BLOCK_SOURCE_KIND,
        "source_status": state.lifecycle_status,
        "data": data,
    }


def _require_layout() -> None:
    """Fail at import if a row type or policy row drifts from these builders."""
    for table in (DOCUMENT_VERSION_DIAGNOSTIC_TABLE, DOCUMENT_BLOCK_DIAGNOSTIC_TABLE):
        fields = table.row_type._fields
        if fields[-len(SOURCE_LIFECYCLE_FIELDS):] != SOURCE_LIFECYCLE_FIELDS:
            raise RuntimeError(f"{table.table} diagnostic row must end with the lifecycle join")
        if "content" not in fields or "metadata" not in fields:
            raise RuntimeError(f"{table.table} diagnostic row must name its raw columns")
    # The writer's second, kind-keyed metadata summary is what keeps a legacy
    # or future builder from exporting metadata; both kinds must keep it.
    for kind in (DOCUMENT_VERSION_SOURCE_KIND, DOCUMENT_BLOCK_SOURCE_KIND):
        if kind not in CONTENT_FREE_METADATA_SOURCE_KINDS:
            raise RuntimeError(f"{kind} must keep the content-free metadata rule")


_require_layout()
