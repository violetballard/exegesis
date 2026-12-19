"""Typed transaction-scoped basket lifecycle operations and their phase policy.

A basket write is built from four phases:

1. capture admission: read-only checks that choose the target row, bind
   ``source_document_id`` to an immutable document ID and refuse a status or
   version/hash claim the store contradicts.  Every refusal raises before any
   write.
2. immutable lifecycle event: one ``basket_lifecycle_events`` row.
3. mutable projection: the ``basket_lifecycle`` current-state row, replaced
   or deleted.
4. membership publication: an optional ``project_metadata`` row naming
   promotion IDs, with the ``project.metadata_updated`` audit event.

The writers use different subsets of these phases, in different orders, with
different target-identity precedence.  ``BASKET_WRITER_POLICIES`` records
that as data; the store's writers follow it and a characterization test runs
every row.

The operation objects carry a writer's validated inputs into the
transaction.  ``BasketCaptureAdmission`` is what admission returns: the
target, the admitted metadata (a new dictionary; the request is never
rewritten in place) and the documents whose deletion state was checked.

This module is pure: no database, filesystem, clock or lock access.
:mod:`exegesis_engine.storage.sqlite_store` keeps every read, write, audit
event and transaction.  A writer handed a caller ``conn`` runs on the
caller's transaction and never rolls it back: a failure in a later phase
leaves the earlier phases in that open transaction, so a caught exception is
not a rollback of every membership or lifecycle change.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping


# The two identity namespaces of a basket lifecycle row.  A retrieval
# promotion's raw ID lives in its own scope and names no document; a standard
# row's ID is a document ID or another durable source's own ID.  Both labels
# are persisted in ``basket_lifecycle`` and its events.
STANDARD_SCOPE = "standard"
RETRIEVAL_PROMOTION_SCOPE = "retrieval_promotion"
IDENTITY_SCOPES = frozenset({STANDARD_SCOPE, RETRIEVAL_PROMOTION_SCOPE})


def is_retrieval_promotion_scope(identity_scope: object) -> bool:
    """Whether a persisted scope label is the retrieval-promotion namespace."""

    return identity_scope == RETRIEVAL_PROMOTION_SCOPE


class BasketWritePhase(str, Enum):
    """One phase of a basket lifecycle write."""

    CAPTURE_ADMISSION = "capture_admission"
    LIFECYCLE_EVENT = "lifecycle_event"
    PROJECTION = "projection"
    MEMBERSHIP = "membership"


@dataclass(frozen=True)
class BasketWriterPolicy:
    """How one basket writer chooses its target and which phases it runs.

    ``phases`` is the execution order when every optional phase runs;
    ``optional_phases`` run only when the caller asks for them.
    ``audit_events`` are the event types written in that same full run, in
    order.  ``lifecycle_event_id`` says how the immutable event row is named.
    """

    writer: str
    target_identity: str
    phases: tuple[BasketWritePhase, ...]
    optional_phases: frozenset[BasketWritePhase]
    audit_events: tuple[str, ...]
    lifecycle_event_id: str
    exact_retry_short_circuit: bool


_A = BasketWritePhase.CAPTURE_ADMISSION
_E = BasketWritePhase.LIFECYCLE_EVENT
_P = BasketWritePhase.PROJECTION
_M = BasketWritePhase.MEMBERSHIP

_UPDATED = "basket_lifecycle.updated"
_REMOVED = "basket_lifecycle.removed"
_MEMBERSHIP_AUDIT = "project.metadata_updated"
_SNAPSHOT_AUDIT = "basket.snapshot_saved"


def _policy(
    writer: str,
    target_identity: str,
    phases: tuple[BasketWritePhase, ...],
    audit_events: tuple[str, ...],
    lifecycle_event_id: str,
    *,
    optional: tuple[BasketWritePhase, ...] = (),
    exact_retry_short_circuit: bool = False,
) -> BasketWriterPolicy:
    return BasketWriterPolicy(
        writer=writer,
        target_identity=target_identity,
        phases=phases,
        optional_phases=frozenset(optional),
        audit_events=audit_events,
        lifecycle_event_id=lifecycle_event_id,
        exact_retry_short_circuit=exact_retry_short_circuit,
    )


BASKET_WRITER_POLICIES: Mapping[str, BasketWriterPolicy] = MappingProxyType(
    {
        policy.writer: policy
        for policy in (
            _policy(
                "update_promotion",
                "raw id in the retrieval_promotion scope; names no document",
                (_A, _E, _P, _M),
                (_UPDATED, _MEMBERSHIP_AUDIT),
                "canonical_or_random",
                optional=(_M,),
                exact_retry_short_circuit=True,
            ),
            _policy(
                "update_standard",
                "exact immutable id, then current label, then raw id",
                (_A, _E, _P, _M),
                (_UPDATED, _MEMBERSHIP_AUDIT),
                "canonical_or_random",
                optional=(_M,),
                exact_retry_short_circuit=True,
            ),
            # An update whose projection row already holds this status and
            # metadata: no event and no lifecycle audit, because no
            # transition happened; the caller's membership value still lands.
            _policy(
                "update_exact_retry",
                "as the update it repeats",
                (_A, _M),
                (_MEMBERSHIP_AUDIT,),
                "none",
                optional=(_M,),
            ),
            # Precedence, first match wins: explicit identity_scope (raw id),
            # retrieval_promotion=True (raw id), an exact standard row, then
            # exact id/current label for retrieval_promotion=False or the
            # scope-unspecified lifecycle resolver.
            _policy(
                "remove",
                "explicit scope, promotion flag, exact standard row, then resolver",
                (_P, _E),
                (_REMOVED,),
                "random",
            ),
            # Retirement drops promotion-scope rows only; the membership
            # rewrite is its audit.  An optional manual basket snapshot is
            # written first and is not one of the four phases.
            _policy(
                "retire_with_membership",
                "raw ids in the retrieval_promotion scope only",
                (_P, _M),
                (_MEMBERSHIP_AUDIT,),
                "none",
            ),
            _policy(
                "document_transition",
                "every row whose item or source is the transitioned document",
                (_E, _P),
                (_UPDATED,),
                "canonical_or_random",
            ),
        )
    }
)


@dataclass(frozen=True)
class BasketMembershipWrite:
    """A membership row to publish: key, value and its serialized form.

    The value is serialized before the transaction opens, so a value that
    cannot be stored is refused before anything is written.
    """

    key: str
    value: Any
    serialized: str


@dataclass(frozen=True)
class BasketLifecycleUpdate:
    """Validated inputs of one ``update_basket_lifecycle`` call."""

    basket_item_id: str
    status: str
    requested_metadata: Mapping[str, Any]
    identity_scope: str
    membership: BasketMembershipWrite | None
    canonical_event_id: Any
    timestamp: str


@dataclass(frozen=True)
class BasketLifecycleRemoval:
    """Validated inputs of one ``remove_basket_lifecycle`` call."""

    basket_item_id: str
    metadata: Mapping[str, Any]
    retrieval_promotion: bool | None
    identity_scope: str | None
    timestamp: str


@dataclass(frozen=True)
class BasketLifecycleRetirement:
    """Validated inputs of one ``retire_basket_lifecycles_with_membership`` call."""

    membership: BasketMembershipWrite
    retired_basket_item_ids: tuple[str, ...]
    manual_basket_snapshot_value: str | None


@dataclass(frozen=True)
class BasketCaptureAdmission:
    """What capture admission established for one update.

    ``metadata`` is the admitted metadata the event, projection and audit
    record; ``document_sources`` lists each ``(document_id, kind)`` whose
    deletion state was checked against the requested status.
    """

    target_basket_item_id: str
    identity_scope: str
    metadata: dict[str, Any]
    document_sources: tuple[tuple[str, str], ...]


def frozen_metadata(metadata: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Return a read-only shallow copy of request metadata (``{}`` when empty)."""

    return MappingProxyType(dict(metadata) if metadata else {})


def source_document_label_to_bind(metadata: Mapping[str, Any]) -> str | None:
    """Return the ``source_document_id`` admission should resolve, if any.

    A non-blank string is bound to the document it currently resolves to,
    unless the item is already flagged ``needs_review``: a capture awaiting
    review keeps the reference it was recorded with.
    """

    source_document_id = metadata.get("source_document_id")
    if (
        isinstance(source_document_id, str)
        and source_document_id.strip()
        and metadata.get("needs_review") is not True
    ):
        return source_document_id
    return None


def admitted_metadata(
    metadata: Mapping[str, Any], resolved_source_document_id: str | None
) -> dict[str, Any]:
    """Return a new metadata dictionary with the resolved source bound.

    ``None`` keeps ``source_document_id`` as requested.  Key order is kept,
    so the stored JSON matches what an in-place rewrite produced.
    """

    admitted = dict(metadata)
    if resolved_source_document_id:
        admitted["source_document_id"] = resolved_source_document_id
    return admitted


def source_document_to_check(
    metadata: Mapping[str, Any], target_basket_item_id: str
) -> str | None:
    """Return the source whose deletion state the update must also agree with.

    A source that is the target itself is already checked as the document.
    """

    source_document_id = metadata.get("source_document_id")
    if (
        isinstance(source_document_id, str)
        and source_document_id.strip()
        and source_document_id != target_basket_item_id
    ):
        return source_document_id
    return None


def effective_canonical_event_id(
    canonical_event_id: str | None, metadata: Mapping[str, Any] | None
) -> Any:
    """The canonical mutation an update is bound to: the argument, else metadata's."""

    return canonical_event_id or (
        metadata.get("canonical_event_id") if isinstance(metadata, dict) else None
    )


@dataclass(frozen=True)
class BasketLifecycleProjectionRow:
    """One ``basket_lifecycle`` current-state row; values are raw persisted data."""

    basket_item_id: Any
    identity_scope: Any
    status: Any
    metadata: Any
    updated_at: Any


@dataclass(frozen=True)
class BasketLifecycleEventHead:
    """The newest ``basket_lifecycle_events`` row of one item and scope (raw)."""

    status: Any
    metadata: Any
    created_at: Any


def event_head_matches_projection(
    row: BasketLifecycleProjectionRow, head: BasketLifecycleEventHead
) -> bool:
    """Whether the newest event is the one that published the current row.

    Status and time must both match; the caller still requires that exactly
    one event has that status and time before trusting the event's metadata.
    """

    return row.status == head.status and row.updated_at == head.created_at
