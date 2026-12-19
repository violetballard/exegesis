"""Typed results and read contracts for the diagnostic event readers.

The basket-lifecycle event, indexing-queue event and audit/provenance readers
of :class:`exegesis_engine.storage.sqlite_store.TrustStoreDB` (all, latest,
latest for one key, by status or type, for one key, and timestamp range)
read the same three event logs but differ on purpose in ordering and in how
they treat a damaged row.  Each reader declares one :class:`EventReadContract`
in :data:`READER_CONTRACTS`; the reader builds its SQL from the contract
(:func:`select_sql`) and projects every row through the table's typed row
(:class:`BasketLifecycleEventRow`, :class:`IndexingQueueEventRow`,
:class:`AuditEventRow`), whose fields are the SELECT list in order and whose
``as_dict`` reproduces the exact keys and key order the reader has always
returned.

What a contract states:

``time_order`` and ``tie_break``
    ``order_by`` is the SQL ``ORDER BY`` text.  ``time_order`` names its
    first key's direction; ``tie_break`` names what orders rows whose
    timestamps are equal: the event ID either way, or ``rowid DESC``
    (``"insertion_desc"``) for the single-row "latest" readers.
Time comparison
    Timestamps are persisted text and are ordered and range-bounded as text
    (lexical ISO-8601 order).  Nothing here parses or reformats them, so
    mixed offsets or precisions sort lexically, not chronologically.  This
    display order is not causal order: no reader here is evidence of what
    happened before what.
``snapshot``
    ``"per_call"``: every reader reads one store snapshot of its own, so two
    calls (or one caller combining several readers) may see different
    states.  The document audit reader is the one ``"single"`` contract: it
    reads the audit log and the basket events it matches against in one
    snapshot.
``lifecycle_scope``
    ``"all_rows"``: event logs are history.  Rows whose basket item, job or
    document has since been trashed, deleted or removed are still returned.
Filtering and limits
    Every filter (key, status, type, time range) applies before ``LIMIT``;
    the document audit reader filters in Python and stops at ``limit``
    matches.
``malformed_json`` and ``redaction``
    Basket metadata is decoded strictly (a damaged row raises) and returned
    raw, unredacted.  Queue payloads become ``{}`` when they are malformed or
    not objects and are support-redacted.  Audit payloads become ``{}`` in
    the same cases and are passed through the store's content-free audit
    diagnostic view.  None of these rows is support-safe output as a whole:
    identifiers, statuses and basket metadata are raw persisted values.

It is pure: no database, filesystem, environment or lock access.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields
from types import MappingProxyType
from typing import Any, Callable, Literal, Mapping, Sequence

TimeOrder = Literal["newest_first", "oldest_first"]
TieBreak = Literal["event_id_asc", "event_id_desc", "insertion_desc"]
SnapshotScope = Literal["per_call", "single"]
LifecycleScope = Literal["all_rows"]
MalformedJsonPolicy = Literal["raise", "empty_object"]
RedactionPolicy = Literal["raw", "support_redacted", "audit_diagnostic_view"]

BASKET_LIFECYCLE_EVENTS = "basket_lifecycle_events"
INDEXING_QUEUE_EVENTS = "indexing_queue_events"
AUDIT_PROVENANCE = "audit_provenance"


def _as_dict(row: object) -> dict[str, Any]:
    return {f.name: getattr(row, f.name) for f in fields(row)}  # type: ignore[arg-type]


def decode_basket_metadata(raw: Any) -> Any:
    """Decode basket event metadata strictly; empty or NULL becomes ``{}``.

    Malformed JSON raises: these readers have no anomaly field and never
    invent an empty record for a damaged row.  A non-object value is
    returned as decoded.
    """
    return json.loads(raw) if raw else {}


def decode_audit_payload(raw: Any) -> dict[str, Any]:
    """Decode an audit payload; anything malformed or not an object is ``{}``."""
    try:
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    return payload


@dataclass(frozen=True)
class BasketLifecycleEventRow:
    """One ``basket_lifecycle_events`` row; values are raw persisted data."""

    event_id: Any
    basket_item_id: Any
    status: Any
    metadata: Any
    created_at: Any

    @classmethod
    def from_sql_row(cls, row: Sequence[Any]) -> "BasketLifecycleEventRow":
        return cls(row[0], row[1], row[2], decode_basket_metadata(row[3]), row[4])

    def as_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass(frozen=True)
class IndexingQueueEventRow:
    """One ``indexing_queue_events`` row with a support-redacted payload."""

    event_id: Any
    job_id: Any
    status: Any
    payload: dict[str, Any]
    created_at: Any

    @classmethod
    def from_sql_row(
        cls, row: Sequence[Any], redacted_payload: Callable[[Any], dict[str, Any]]
    ) -> "IndexingQueueEventRow":
        """``redacted_payload`` decodes (``{}`` when damaged) and redacts."""
        return cls(row[0], row[1], row[2], redacted_payload(row[3]), row[4])

    def as_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass(frozen=True)
class AuditEventRow:
    """One ``audit_provenance`` row with its content-free diagnostic payload."""

    event_id: Any
    event_type: Any
    timestamp: Any
    payload: dict[str, Any]

    @classmethod
    def from_sql_row(
        cls,
        row: Sequence[Any],
        diagnostic_view: Callable[[Any, dict[str, Any]], dict[str, Any]],
    ) -> "AuditEventRow":
        """``diagnostic_view(event_type, payload)`` is the store's audit view."""
        return cls(row[0], row[1], row[2], diagnostic_view(row[1], decode_audit_payload(row[3])))

    def as_dict(self) -> dict[str, Any]:
        return _as_dict(self)


def select_columns(row_type: type) -> str:
    """The SELECT list of a typed row: its field names, in order."""
    return ", ".join(f.name for f in fields(row_type))


_ROW_TYPES: Mapping[str, type] = MappingProxyType(
    {
        BASKET_LIFECYCLE_EVENTS: BasketLifecycleEventRow,
        INDEXING_QUEUE_EVENTS: IndexingQueueEventRow,
        AUDIT_PROVENANCE: AuditEventRow,
    }
)

_MALFORMED_JSON: Mapping[str, MalformedJsonPolicy] = MappingProxyType(
    {
        BASKET_LIFECYCLE_EVENTS: "raise",
        INDEXING_QUEUE_EVENTS: "empty_object",
        AUDIT_PROVENANCE: "empty_object",
    }
)

_REDACTION: Mapping[str, RedactionPolicy] = MappingProxyType(
    {
        BASKET_LIFECYCLE_EVENTS: "raw",
        INDEXING_QUEUE_EVENTS: "support_redacted",
        AUDIT_PROVENANCE: "audit_diagnostic_view",
    }
)


@dataclass(frozen=True)
class EventReadContract:
    """What one diagnostic event reader returns and in which order."""

    table: str
    timestamp_column: str
    """The persisted text timestamp the reader orders and range-bounds by."""
    order_by: str
    time_order: TimeOrder
    tie_break: TieBreak
    single_row: bool = False
    snapshot: SnapshotScope = "per_call"
    lifecycle_scope: LifecycleScope = "all_rows"

    @property
    def row_type(self) -> type:
        return _ROW_TYPES[self.table]

    @property
    def malformed_json(self) -> MalformedJsonPolicy:
        return _MALFORMED_JSON[self.table]

    @property
    def redaction(self) -> RedactionPolicy:
        return _REDACTION[self.table]


def select_sql(contract: EventReadContract, where: str = "") -> str:
    """The reader's SELECT: typed columns, optional fixed WHERE, contract order.

    ``where`` is a literal clause written by the store with ``?``
    placeholders; values are always bound parameters.  A single-row contract
    ends in ``LIMIT 1``; any other limit is appended by the caller.
    """
    query = f"SELECT {select_columns(contract.row_type)} FROM {contract.table}"
    if where:
        query += f" WHERE {where}"
    query += f" ORDER BY {contract.order_by}"
    if contract.single_row:
        query += " LIMIT 1"
    return query


def select_from(contract: EventReadContract) -> str:
    """``SELECT <typed columns> FROM <table>`` for the timestamp-range builder."""
    return f"SELECT {select_columns(contract.row_type)} FROM {contract.table}"


def _contract(table: str, timestamp: str, order: TimeOrder, tie: TieBreak, **extra: Any) -> EventReadContract:
    direction = "DESC" if order == "newest_first" else "ASC"
    tie_sql = {
        "event_id_asc": "event_id ASC",
        "event_id_desc": "event_id DESC",
        "insertion_desc": "rowid DESC",
    }[tie]
    return EventReadContract(
        table=table,
        timestamp_column=timestamp,
        order_by=f"{timestamp} {direction}, {tie_sql}",
        time_order=order,
        tie_break=tie,
        **extra,
    )


_B, _Q, _A = BASKET_LIFECYCLE_EVENTS, INDEXING_QUEUE_EVENTS, AUDIT_PROVENANCE

READER_CONTRACTS: Mapping[str, EventReadContract] = MappingProxyType(
    {
        # Basket lifecycle events.
        "get_all_basket_lifecycle_events": _contract(_B, "created_at", "newest_first", "event_id_asc"),
        "get_latest_basket_lifecycle_event": _contract(
            _B, "created_at", "newest_first", "insertion_desc", single_row=True
        ),
        "get_basket_lifecycle_events_for_item": _contract(_B, "created_at", "oldest_first", "event_id_asc"),
        "get_latest_basket_lifecycle_event_by_item": _contract(
            _B, "created_at", "newest_first", "event_id_desc", single_row=True
        ),
        "get_basket_lifecycle_events_by_status": _contract(_B, "created_at", "newest_first", "event_id_desc"),
        "get_basket_lifecycle_events_by_timestamp_range": _contract(
            _B, "created_at", "oldest_first", "event_id_asc"
        ),
        # Indexing queue events.
        "get_all_indexing_queue_events": _contract(_Q, "created_at", "newest_first", "event_id_asc"),
        "get_latest_indexing_queue_event": _contract(
            _Q, "created_at", "newest_first", "insertion_desc", single_row=True
        ),
        "get_indexing_queue_events_for_job": _contract(_Q, "created_at", "oldest_first", "event_id_asc"),
        "get_latest_indexing_queue_event_by_job": _contract(
            _Q, "created_at", "newest_first", "event_id_desc", single_row=True
        ),
        "get_indexing_queue_events_by_status": _contract(_Q, "created_at", "newest_first", "event_id_desc"),
        "get_indexing_queue_events_by_timestamp_range": _contract(
            _Q, "created_at", "oldest_first", "event_id_asc"
        ),
        # Audit/provenance events.
        "get_all_audit_events": _contract(_A, "timestamp", "oldest_first", "event_id_asc"),
        "get_latest_audit_event": _contract(
            _A, "timestamp", "newest_first", "insertion_desc", single_row=True
        ),
        "get_audit_events_by_type": _contract(_A, "timestamp", "oldest_first", "event_id_asc"),
        "get_audit_events_by_timestamp_range": _contract(_A, "timestamp", "oldest_first", "event_id_asc"),
        "get_audit_events_for_document": _contract(
            _A, "timestamp", "oldest_first", "event_id_asc", snapshot="single"
        ),
    }
)
"""One contract per public reader, keyed by the ``TrustStoreDB`` method name."""
