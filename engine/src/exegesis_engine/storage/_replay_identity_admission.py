"""Replay identity admission for ingested mutation events.

An ingested mutation event (``TrustStoreDB.ingest_document_mutation_event``)
carries three identities.  Each one is admitted against applied state
(``audit_provenance`` and ``document_versions``) and against pending state
(``pending_mutation_events``) by exactly one rule.  :data:`ADMISSION_MATRIX`
states every cell and names the function that enforces it; the comparisons
themselves are the pure functions below.  The store keeps the SQL reads, the
validation savepoint and every write.

=============  ====================================  ====================================
identity       applied                               pending
=============  ====================================  ====================================
event_id       exact retry only: same type,          exact duplicate only: same type,
               timestamp and decoded payload, and    timestamp, decoded payload and
               any supplied content hashes to the    content (or content hashing to the
               payload's ``content_hash``; the       carried ``content_hash``); otherwise
               retry is a no-op that also clears a   rejected
               matching pending copy; otherwise      (``_pending_events.
               rejected                              pending_duplicate_conflicts``)
               (:func:`assert_applied_retry_identity`)
operation_id   admitted only when the authenticated  admitted only when no other pending
               prior operation is this same event    event carries the same operation_id
               (:func:`assert_operation_id_free_     (:func:`assert_operation_id_free_
               of_applied`)                          of_pending`)
version_id     admitted only when the existing       not persisted: validation binds it
               version has the same document_id and  inside a rolled-back savepoint
               content; its event hash is then       (:func:`admit_replay_version`, run
               bound, never overwritten              inside that savepoint)
               (:func:`admit_replay_version`)
=============  ====================================  ====================================

Drain rule: while draining, a pending row whose event_id is already applied
is dropped only when :func:`pending_row_matches_applied` holds; any other
match is retained as an applied-identity conflict.

These rules are deliberately not one rule.  The pending duplicate compares
stored content because pending rows keep it; applied audit rows do not, so an
applied retry can only check content against ``content_hash``.  Distinct
events are never collapsed merely because their operation IDs agree.  Local
(non-replay) writes admit operation IDs through
``TrustStoreDB._validate_operation_replay_semantics`` and
``_replay_field_policy`` instead; they are outside this matrix.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Sequence

EVENT_ID = "event_id"
OPERATION_ID = "operation_id"
VERSION_ID = "version_id"
IDENTITIES = (EVENT_ID, OPERATION_ID, VERSION_ID)

APPLIED = "applied"
PENDING = "pending"
STATES = (APPLIED, PENDING)


@dataclass(frozen=True)
class AdmissionCell:
    """One cell of the matrix: how ``identity`` is admitted against ``state``.

    ``enforced_by`` is the dotted name, relative to
    ``exegesis_engine.storage``, of the function that enforces the rule.
    """

    identity: str
    state: str
    rule: str
    enforced_by: str


ADMISSION_MATRIX: tuple[AdmissionCell, ...] = (
    AdmissionCell(
        EVENT_ID,
        APPLIED,
        "exact retry only: same type, timestamp and payload, and supplied "
        "content hashes to content_hash",
        "_replay_identity_admission.assert_applied_retry_identity",
    ),
    AdmissionCell(
        EVENT_ID,
        PENDING,
        "exact duplicate only: same type, timestamp, payload and content "
        "(or content hashing to the carried content_hash)",
        "_pending_events.pending_duplicate_conflicts",
    ),
    AdmissionCell(
        OPERATION_ID,
        APPLIED,
        "admitted only when the authenticated prior operation is this same event",
        "_replay_identity_admission.assert_operation_id_free_of_applied",
    ),
    AdmissionCell(
        OPERATION_ID,
        PENDING,
        "admitted only when no other pending event carries the same operation_id",
        "_replay_identity_admission.assert_operation_id_free_of_pending",
    ),
    AdmissionCell(
        VERSION_ID,
        APPLIED,
        "admitted only when the existing version has the same document_id and "
        "content; its event hash is bound, never overwritten",
        "_replay_identity_admission.admit_replay_version",
    ),
    AdmissionCell(
        VERSION_ID,
        PENDING,
        "not persisted: validation binds it inside a rolled-back savepoint",
        "_replay_identity_admission.admit_replay_version",
    ),
)


def admission_cell(identity: str, state: str) -> AdmissionCell:
    """Return the matrix cell for ``identity`` against ``state``."""
    for cell in ADMISSION_MATRIX:
        if cell.identity == identity and cell.state == state:
            return cell
    raise KeyError((identity, state))


def assert_applied_retry_identity(
    existing: Sequence[Any],
    *,
    event_type: str,
    timestamp: str,
    payload: dict[str, Any],
    content: object,
) -> None:
    """Admit a retry of an applied event only when it is the exact same event.

    ``existing`` is the applied ``(event_type, timestamp, payload_json)`` row.
    """
    if (existing[0] != event_type or existing[1] != timestamp
            or json.loads(existing[2]) != payload):
        raise ValueError("conflicting duplicate mutation event_id")
    if content is not None and (
        not isinstance(content, str)
        or hashlib.sha256(content.encode("utf-8")).hexdigest() != payload["content_hash"]
    ):
        raise ValueError("conflicting duplicate mutation content")


def pending_row_matches_applied(
    applied: Sequence[Any],
    *,
    event_type: object,
    timestamp: object,
    payload_raw: object,
) -> bool:
    """Whether a pending row is the exact event already applied under its event_id.

    ``applied`` is the applied ``(event_type, timestamp, payload_json)`` row.
    Undecodable payloads never match.
    """
    try:
        pending_payload = json.loads(payload_raw)
    except Exception:
        pending_payload = None
    applied_payload = None
    try:
        applied_payload = json.loads(applied[2])
    except Exception:
        pass
    return (
        applied[0] == event_type
        and applied[1] == timestamp
        and applied_payload is not None
        and applied_payload == pending_payload
    )


def assert_operation_id_free_of_applied(
    prior_operation: Sequence[Any] | None, *, event_id: str,
) -> None:
    """Admit a replayed operation_id only when its applied owner is this event.

    ``prior_operation`` is the authenticated prior-operation lookup result
    ``(payload, event_id, event_type, timestamp)`` or ``None``.
    """
    if prior_operation is not None and prior_operation[1] != event_id:
        raise ValueError("operation_id is already bound to another mutation event")


def assert_operation_id_free_of_pending(other_pending_event: object) -> None:
    """Refuse a replayed operation_id another pending event already carries.

    ``other_pending_event`` is the first pending row with a different event_id
    and the same operation_id, or ``None``.
    """
    if other_pending_event is not None:
        raise ValueError("operation_id is already bound to another pending mutation event")


def admit_replay_version(
    existing_version: Sequence[Any] | None, *, document_id: object, content: object,
) -> bool:
    """Admit a replayed version_id; return whether an existing version is bound.

    ``existing_version`` is the stored ``(document_id, content)`` row for the
    version_id, or ``None`` when the version is new (the caller inserts it).
    An existing version is admitted only when both fields are equal.
    """
    if existing_version is None:
        return False
    if existing_version != (document_id, content):
        raise ValueError("conflicting mutation version_id")
    return True
