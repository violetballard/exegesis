"""Transition plans for ingested and pending (buffered) mutation events.

A replicated mutation event arrives through
``TrustStoreDB.ingest_document_mutation_event``.  It either replays an event
that is already canonical, waits in ``pending_mutation_events`` until its
causal parents arrive, or is applied, after which any pending events it
unblocks are drained.  The decisions used to be interleaved inline with the
SQL, the in-memory attribution cache and receipt publication.  This module
holds the pure parts so the policy can be read in one place.

Incoming event (``plan_incoming_event``), first match wins:

=====================  ===================================  ==================
transition             when                                 caller-visible
                                                            status
=====================  ===================================  ==================
``replay_applied``     an ``audit_provenance`` row has the  ``already_applied``
                       event id (identity is asserted, a
                       matching pending row is deleted)
``buffer``             at least one causal parent id has    ``already_pending``
                       no ``audit_provenance`` row          if a matching
                       (existence only, not validity)       pending row exists,
                                                            else ``pending``
                                                            after the capacity
                                                            check and replay
                                                            validation
``apply_and_drain``    every causal parent id exists        ``applied``
=====================  ===================================  ==================

Pending row during a drain (``assess_pending_row_readiness``):

==========================  ==================================================
verdict (retention reason)  when
==========================  ==================================================
``ready``                   payload is a JSON object, its
                            ``causal_parent_event_ids`` is a list and every id
                            is a non-blank string that exists in
                            ``audit_provenance``
``awaiting_parents``        a parent id that is not yet applied was reached
                            before any invalid id
``retained``                decoded payload is not a dict
(``payload_not_object``)
``retained``                ``causal_parent_event_ids`` is not a list
(``parents_not_list``)
``retained``                a parent id is ``None``, not a string or blank,
(``invalid_parent_id``)     reached before any missing id
``retained``                decoding or the parent lookup raised
(``readiness_check_
failed``)
==========================  ==================================================

The store adds two more retention reasons itself, because they need its
connection: ``applied_identity_conflict`` (an ``audit_provenance`` row has
the pending event id but a different identity; a matching one is deleted
instead) and ``apply_failed`` (application raised inside the child
savepoint).

Retention is per call.  A retained row is never deleted and no error is
recorded on it; the drain only skips it for the rest of this call, and the
next ingest call reconsiders it.  Parent checks for the incoming event and
for ``get_pending_mutation_events`` diagnostics test existence only, whereas
application validates fully, so a row whose parents all exist can still be
retained with ``apply_failed``.

Caller-visible results (``IngestOutcome`` and ``IngestBatchTally``) are typed
here and projected to the historical dicts, with the same keys in the same
order, only at the public boundary:

===================  ==========================================================
status               result keys, in order
===================  ==========================================================
``already_applied``  ``status``, ``event_id``, ``applied`` (False),
                     ``pending`` (False)
``already_pending``  ``status``, ``event_id``, ``missing_parents``,
                     ``applied`` (False), ``pending`` (True)
``pending``          ``status``, ``event_id``, ``missing_parents``,
                     ``applied`` (False), ``pending`` (True)
``applied``          ``status``, ``event_id``, ``applied`` (True),
                     ``pending`` (False), ``drained_pending_events``
===================  ==========================================================

``missing_parents`` comes from the existence-only check, so it is not a
validity verdict.  The batch tally counts direct results by status only:
children drained by an applied event appear in that result's
``drained_pending_events`` and are never counted, and a status outside the
four above is listed in ``results`` but counted nowhere.

What stays in :mod:`exegesis_engine.storage.sqlite_store`: every read and
write on the caller's connection, the outer ``mutation_replay`` savepoint,
each child's ``pending_child_apply`` savepoint, the attribution cache and
receipt snapshots, and document causal-head reconciliation.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable

from exegesis_engine.storage._audit_encoding import (
    CANONICAL_STORAGE_MUTATION_DISCRIMINATOR,
)

INCOMING_REPLAY_APPLIED = "replay_applied"
INCOMING_BUFFER = "buffer"
INCOMING_APPLY_AND_DRAIN = "apply_and_drain"

READINESS_READY = "ready"
READINESS_AWAITING_PARENTS = "awaiting_parents"
READINESS_RETAINED = "retained"

RETAINED_PAYLOAD_NOT_OBJECT = "payload_not_object"
RETAINED_PARENTS_NOT_LIST = "parents_not_list"
RETAINED_INVALID_PARENT_ID = "invalid_parent_id"
RETAINED_READINESS_CHECK_FAILED = "readiness_check_failed"
RETAINED_APPLIED_IDENTITY_CONFLICT = "applied_identity_conflict"
RETAINED_APPLY_FAILED = "apply_failed"

STATUS_ALREADY_APPLIED = "already_applied"
STATUS_ALREADY_PENDING = "already_pending"
STATUS_PENDING = "pending"
STATUS_APPLIED = "applied"


@dataclass(frozen=True)
class IngestEventShape:
    """The normalized identity fields of one incoming mutation event."""

    payload: dict[str, Any]
    event_id: str
    event_type: str
    timestamp: str
    content: Any


@dataclass(frozen=True)
class PendingRowReadiness:
    """Readiness verdict for one stored pending row.

    ``payload`` is the decoded payload when ``verdict`` is ``ready``;
    ``retention_reason`` is set only when ``verdict`` is ``retained``. An
    awaiting row can be reconsidered once its first missing parent arrives.
    """

    verdict: str
    retention_reason: str | None = None
    payload: dict[str, Any] | None = None
    missing_parent_id: str | None = None


@dataclass(frozen=True)
class PendingDrainOutcome:
    """What one drain pass did.

    ``drained_event_ids`` is in application order.  ``retained`` maps each
    pending event id skipped for the rest of the call to its retention reason;
    it is never persisted.
    """

    drained_event_ids: tuple[str, ...]
    affected_document_ids: frozenset[Any]
    retained: dict[str, str]


@dataclass(frozen=True)
class IngestOutcome:
    """The caller-visible result of ingesting one event.

    ``missing_parents`` is meaningful only for ``already_pending`` and
    ``pending``; ``drained_event_ids`` only for ``applied``, in application
    order.  :meth:`as_result` is the one projection to the public dict.
    """

    status: str
    event_id: str
    missing_parents: tuple[str, ...] = ()
    drained_event_ids: tuple[str, ...] = ()

    def as_result(self) -> dict[str, Any]:
        """Project to the historical result dict (see the module table)."""
        if self.status == STATUS_ALREADY_APPLIED:
            return {
                "status": self.status,
                "event_id": self.event_id,
                "applied": False,
                "pending": False,
            }
        if self.status in (STATUS_ALREADY_PENDING, STATUS_PENDING):
            return {
                "status": self.status,
                "event_id": self.event_id,
                "missing_parents": list(self.missing_parents),
                "applied": False,
                "pending": True,
            }
        if self.status == STATUS_APPLIED:
            return {
                "status": self.status,
                "event_id": self.event_id,
                "applied": True,
                "pending": False,
                "drained_pending_events": list(self.drained_event_ids),
            }
        raise ValueError(f"unknown ingest outcome status {self.status!r}")


@dataclass(frozen=True)
class IngestBatchTally:
    """Direct-result counts for one batch call (drained children excluded)."""

    applied_count: int
    pending_count: int
    already_applied_count: int
    already_pending_count: int

    def as_result(self, *, total_events: int, results: list[Any]) -> dict[str, Any]:
        """Project to the historical batch dict; ``results`` is kept as given."""
        return {
            "applied_count": self.applied_count,
            "pending_count": self.pending_count,
            "already_applied_count": self.already_applied_count,
            "already_pending_count": self.already_pending_count,
            "total_events": total_events,
            "results": results,
        }


def tally_direct_ingest_results(results: list[dict[str, Any]]) -> IngestBatchTally:
    """Count direct per-event results by their ``status`` value.

    Drained children are not separate results, so they are never counted;
    a result with any other status is counted nowhere.
    """
    counts = {
        STATUS_APPLIED: 0,
        STATUS_PENDING: 0,
        STATUS_ALREADY_APPLIED: 0,
        STATUS_ALREADY_PENDING: 0,
    }
    for res in results:
        status = res.get("status")
        if status in counts:
            counts[status] += 1
    return IngestBatchTally(
        applied_count=counts[STATUS_APPLIED],
        pending_count=counts[STATUS_PENDING],
        already_applied_count=counts[STATUS_ALREADY_APPLIED],
        already_pending_count=counts[STATUS_ALREADY_PENDING],
    )


def normalize_ingest_event(event: dict[str, Any], content: str | None) -> IngestEventShape:
    """Normalize the two accepted event shapes; raise in the historical order.

    A wrapped event (``{"payload": {...}, ...}``) takes each identity field
    from the wrapper first and the payload second.  A bare canonical payload
    (discriminator ``True``) defaults ``event_type`` to ``document.written``.
    An explicit ``content`` argument always wins over a carried one.
    """
    if "payload" in event and isinstance(event["payload"], dict):
        payload = dict(event["payload"])
        event_id = str(event.get("event_id") or payload.get("event_id") or "").strip()
        event_type = str(event.get("event_type") or payload.get("event_type") or "").strip()
        timestamp = str(event.get("timestamp") or payload.get("timestamp") or "").strip()
        event_content = content if content is not None else event.get("content", payload.get("content"))
    elif event.get(CANONICAL_STORAGE_MUTATION_DISCRIMINATOR) is True:
        payload = dict(event)
        event_id = str(payload.get("event_id") or "").strip()
        event_type = str(payload.get("event_type") or "document.written").strip()
        timestamp = str(payload.get("timestamp") or "").strip()
        event_content = content if content is not None else payload.get("content")
    else:
        raise ValueError("invalid mutation event format")

    if not event_id:
        raise ValueError("event_id missing in mutation event")
    if not event_type:
        raise ValueError("event_type missing in mutation event")
    if not timestamp:
        raise ValueError("timestamp missing in mutation event")
    return IngestEventShape(
        payload=payload,
        event_id=event_id,
        event_type=event_type,
        timestamp=timestamp,
        content=event_content,
    )


def plan_incoming_event(*, applied_row_exists: bool, missing_parent_ids: list[str]) -> str:
    """Return the incoming event's transition (see the module table)."""
    if applied_row_exists:
        return INCOMING_REPLAY_APPLIED
    if missing_parent_ids:
        return INCOMING_BUFFER
    return INCOMING_APPLY_AND_DRAIN


def pending_duplicate_conflicts(
    stored: tuple[Any, Any, Any, Any],
    *,
    event_type: str,
    timestamp: str,
    payload: dict[str, Any],
    content: str | None,
) -> bool:
    """Whether a stored pending row conflicts with an incoming event of the same id.

    ``stored`` is ``(event_type, timestamp, payload_json, content)``.  Type,
    timestamp and decoded payload must be equal.  Content is compared exactly
    when both sides carry it; when only one side does, it must match the other
    side's ``content_hash`` (if that side declares one).
    """
    p_type, p_ts, p_pl_raw, p_cnt = stored
    try:
        p_pl = json.loads(p_pl_raw)
    except Exception:
        p_pl = None

    is_conflict = (
        p_type != event_type
        or p_ts != timestamp
        or p_pl != payload
    )
    if not is_conflict:
        if p_cnt is not None and content is not None:
            if p_cnt != content:
                is_conflict = True
        elif p_cnt is not None:
            expected_hash = payload.get("content_hash")
            if expected_hash and hashlib.sha256(p_cnt.encode("utf-8")).hexdigest() != expected_hash:
                is_conflict = True
        elif content is not None:
            expected_hash = (p_pl.get("content_hash") if isinstance(p_pl, dict) else None)
            if expected_hash and hashlib.sha256(content.encode("utf-8")).hexdigest() != expected_hash:
                is_conflict = True
    return is_conflict


def replay_dependency_ids(payload: dict[str, Any], parents: list[Any]) -> list[Any]:
    """Include the signed Restore As peer without making it a document's causal parent."""
    if "restore_as_peer_event_id" in payload:
        return [*parents, payload["restore_as_peer_event_id"]]
    return parents


def assess_pending_row_readiness(
    payload_raw: Any,
    parent_is_applied: Callable[[str], bool],
) -> PendingRowReadiness:
    """Decide whether a stored pending row can be applied now.

    Parent ids are checked in stored order and the walk stops at the first id
    that is invalid (retained) or not yet applied (awaiting), so an invalid id
    after a missing one is only seen once the missing parent arrives.
    ``parent_is_applied`` is the store's existence lookup; it runs inside the
    same exception guard as decoding, so a lookup failure retains the row.
    """
    try:
        p_pl = json.loads(payload_raw)
        if not isinstance(p_pl, dict):
            return PendingRowReadiness(READINESS_RETAINED, RETAINED_PAYLOAD_NOT_OBJECT)
        p_parents = p_pl.get("causal_parent_event_ids")
        if not isinstance(p_parents, list):
            return PendingRowReadiness(READINESS_RETAINED, RETAINED_PARENTS_NOT_LIST)
        for parent_id in replay_dependency_ids(p_pl, p_parents):
            if parent_id is None or not isinstance(parent_id, str) or not parent_id.strip():
                return PendingRowReadiness(READINESS_RETAINED, RETAINED_INVALID_PARENT_ID)
            normalized_parent_id = parent_id.strip()
            if not parent_is_applied(normalized_parent_id):
                return PendingRowReadiness(
                    READINESS_AWAITING_PARENTS, missing_parent_id=normalized_parent_id
                )
    except Exception:
        return PendingRowReadiness(READINESS_RETAINED, RETAINED_READINESS_CHECK_FAILED)
    return PendingRowReadiness(READINESS_READY, payload=p_pl)
