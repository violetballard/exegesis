"""Producer classification and payload encoding for canonical audit records.

``TrustStoreDB._insert_audit_event`` persists every row of
``audit_provenance``.  Before it writes, it has to decide which redaction
policy owns the payload, and that decision used to be one long ``if`` chain
mixed in with event-ID assignment, envelope authentication, duplicate
detection and receipt publication.  This module holds the two pure parts:

1. :func:`classify_audit_producer` names the producer class.  The first
   matching row wins; ``event_type`` is the sanitized name and ``raw_type`` the
   caller's original spelling, and most rows match on either:

   ========================  =================================================
   producer class            when
   ========================  =================================================
   ``lifecycle_reason``      a document trash/restore/delete lifecycle type
   ``quarantine_diagnostic`` a document projection or deferred-mutation
                             quarantine type
   ``project_metadata``      ``project.metadata_updated`` (sanitized name only)
   ``basket_source_state``   ``basket.source_state_unavailable``
   ``test_probe``            a ``test.`` name
   ``canonical_exact``       the payload is a dict and either carries the
                             canonical storage-mutation discriminator or is an
                             authorship lifecycle type
   ``support_safe``          an ``indexing_queue.``, ``support_bundle.``,
                             ``basket_lifecycle.`` or ``notebook.compacted``
                             name
   ``workflow_action``       a sanitized ``action.`` or ``workflow.`` name
   ``domain_observation``    a sanitized patch/proposal/model/document/
                             session/basket/indexing/audit name
   ``unknown``               anything else
   ========================  =================================================

   The order matters: a ``test.`` probe that carries the discriminator is still
   sanitized, and a lifecycle type keeps its exact fields apart from ``reason``
   even when it is a canonical envelope.

2. :func:`encode_audit_payload` turns the payload into the exact text stored
   in ``audit_provenance.payload`` for that class.  The JSON encoding is the
   plain ``json.dumps`` default (ASCII escapes, ``", "`` separators, insertion
   order), so a signed canonical envelope is stored byte for byte as it was
   authenticated.  Sanitizing classes restamp a surviving ``event_id`` with the
   stored event ID, and ``workflow_action``/``domain_observation`` restamp it
   twice (after the workflow redactor and again after the audit sanitizer).

:func:`audit_payloads_equivalent` is the duplicate comparison: an existing row
counts as an identical replay only when both stored texts parse and their
sorted, compact re-encodings are equal.

Event-ID assignment, the public observation-link existence check, envelope
authentication, the duplicate SQL read, the insert and receipt/cache
publication stay in ``sqlite_store``; they read or write the connection or the
store's process state.
"""

from __future__ import annotations

import json
import re
from typing import Any

from exegesis_engine.audit.payload_sanitizer import sanitize_with_redactions
from exegesis_engine.audit.redaction import (
    PROJECT_REMOVAL_EVENT_TYPES, PROJECT_RENAME_EVENT_TYPES, SIGNED_PROMOTION_REVIEW_EVENT, sanitize_audit_payload,
)

from .redaction import redact_support_bundle_data

CANONICAL_STORAGE_MUTATION_DISCRIMINATOR = "canonical_storage_mutation"
PROJECT_REMOVAL_ACTION_SCHEMA = "project_removal_action_schema"
PROJECT_RENAME_ACTION_SCHEMA = "project_rename_action_schema"
FOLDER_ACTION_SCHEMA = "project_folder_action_schema"
FOLDER_ACTION_EVENT_TYPES = frozenset({
    "action.request.create_folder",
    "folder.created",
    "action.response.create_folder",
    "action.failed.create_folder",
})

LIFECYCLE_REASON = "lifecycle_reason"
QUARANTINE_DIAGNOSTIC = "quarantine_diagnostic"
PROJECT_METADATA = "project_metadata"
BASKET_SOURCE_STATE = "basket_source_state"
TEST_PROBE = "test_probe"
CANONICAL_EXACT = "canonical_exact"
SUPPORT_SAFE = "support_safe"
WORKFLOW_ACTION = "workflow_action"
DOMAIN_OBSERVATION = "domain_observation"
UNKNOWN = "unknown"

AUDIT_PRODUCER_CLASSES = (
    LIFECYCLE_REASON,
    QUARANTINE_DIAGNOSTIC,
    PROJECT_METADATA,
    BASKET_SOURCE_STATE,
    TEST_PROBE,
    CANONICAL_EXACT,
    SUPPORT_SAFE,
    WORKFLOW_ACTION,
    DOMAIN_OBSERVATION,
    UNKNOWN,
)

# Device and entitlement evidence is written only by the dedicated authorship
# lifecycle methods; the public audit writers refuse these names.
AUTHORSHIP_LIFECYCLE_EVENT_TYPES = frozenset({
    "device.authorized",
    "device.revoked",
    "device.superseded",
    "entitlement.snapshot_recorded",
})

DOCUMENT_LIFECYCLE_REASON_EVENT_TYPES = (
    "document.trashed",
    "document.restored",
    "document.deleted",
    "document.permanently_deleted",
    "document.trash_recovered",
)

QUARANTINE_DIAGNOSTIC_EVENT_TYPES = (
    "document.divergent_stale_projection_quarantined",
    "document.deferred_mutation_quarantined",
)

SUPPORT_SAFE_EVENT_PREFIXES = (
    "indexing_queue.",
    "support_bundle.",
    "basket_lifecycle.",
)

WORKFLOW_ACTION_EVENT_PREFIXES = ("action.", "workflow.")

DOMAIN_OBSERVATION_EVENT_PREFIXES = (
    "patch.", "proposal.", "model.", "document.",
    "session.", "basket.", "indexing.", "audit.",
)

_PROJECT_VERSION_PATTERN = r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}"


def classify_audit_producer(event_type: str, raw_type: str, payload: Any) -> str:
    """Return the producer class whose encoding owns this audit payload."""
    if (
        event_type in DOCUMENT_LIFECYCLE_REASON_EVENT_TYPES
        or raw_type in DOCUMENT_LIFECYCLE_REASON_EVENT_TYPES
    ):
        return LIFECYCLE_REASON
    if (
        event_type in QUARANTINE_DIAGNOSTIC_EVENT_TYPES
        or raw_type in QUARANTINE_DIAGNOSTIC_EVENT_TYPES
    ):
        return QUARANTINE_DIAGNOSTIC
    if event_type == "project.metadata_updated":
        return PROJECT_METADATA
    if (
        event_type == "basket.source_state_unavailable"
        or raw_type == "basket.source_state_unavailable"
    ):
        return BASKET_SOURCE_STATE
    if raw_type.startswith("test.") or event_type.startswith("test."):
        return TEST_PROBE
    if isinstance(payload, dict) and (
        payload.get(CANONICAL_STORAGE_MUTATION_DISCRIMINATOR) is True
        or event_type in AUTHORSHIP_LIFECYCLE_EVENT_TYPES
        or event_type == SIGNED_PROMOTION_REVIEW_EVENT
        or (event_type in FOLDER_ACTION_EVENT_TYPES and payload.get(FOLDER_ACTION_SCHEMA) == 1)
        or (event_type in PROJECT_REMOVAL_EVENT_TYPES and payload.get(PROJECT_REMOVAL_ACTION_SCHEMA) == 1)
        or (event_type in PROJECT_RENAME_EVENT_TYPES and payload.get(PROJECT_RENAME_ACTION_SCHEMA) == 1)
        or raw_type in AUTHORSHIP_LIFECYCLE_EVENT_TYPES
    ):
        return CANONICAL_EXACT
    if (
        raw_type.startswith(SUPPORT_SAFE_EVENT_PREFIXES)
        or event_type.startswith(SUPPORT_SAFE_EVENT_PREFIXES)
        or raw_type == "notebook.compacted"
        or event_type == "notebook.compacted"
    ):
        return SUPPORT_SAFE
    if event_type.startswith(WORKFLOW_ACTION_EVENT_PREFIXES):
        return WORKFLOW_ACTION
    if event_type.startswith(DOMAIN_OBSERVATION_EVENT_PREFIXES):
        return DOMAIN_OBSERVATION
    return UNKNOWN


def _restamp_event_id(value: Any, stored_event_id: str) -> None:
    if isinstance(value, dict) and "event_id" in value:
        value["event_id"] = stored_event_id


def encode_audit_payload(
    producer_class: str,
    payload: Any,
    stored_event_id: str,
    *,
    event_type: str | None = None,
) -> str:
    """Return the exact ``audit_provenance.payload`` text for ``producer_class``."""
    if producer_class == LIFECYCLE_REASON:
        lifecycle_payload = dict(payload) if isinstance(payload, dict) else payload
        if isinstance(lifecycle_payload, dict) and "reason" in lifecycle_payload:
            lifecycle_payload["reason"] = redact_support_bundle_data(
                lifecycle_payload["reason"]
            )
        return json.dumps(lifecycle_payload)
    if producer_class == QUARANTINE_DIAGNOSTIC:
        # Quarantine diagnostics are storage observations, not workflow
        # cards. Preserve audit fingerprints without trusting caller-supplied
        # filenames, identifiers, or the internal authentication flag.
        sanitized_payload = sanitize_audit_payload(payload)
        _restamp_event_id(sanitized_payload, stored_event_id)
        return json.dumps(sanitized_payload)
    if producer_class == PROJECT_METADATA:
        sanitized_payload = sanitize_audit_payload(payload)
        # Retain only a bounded numeric semantic version for diagnostics;
        # arbitrary project metadata and metadata keys remain sanitized.
        if (
            isinstance(payload, dict)
            and payload.get("key") == "version"
            and isinstance(payload.get("value"), str)
            and re.fullmatch(_PROJECT_VERSION_PATTERN, payload["value"])
        ):
            sanitized_payload["value"] = payload["value"]
        return json.dumps(sanitized_payload)
    if producer_class == BASKET_SOURCE_STATE:
        # Storage lifecycle degradation diagnostics are not workflow cards.
        # The audit sanitizer owns them so recovery can still read the
        # canonical degrade reason, while arbitrary caller text, storage
        # error strings, and content keys stay redacted.
        sanitized_payload = sanitize_audit_payload(payload)
        _restamp_event_id(sanitized_payload, stored_event_id)
        return json.dumps(sanitized_payload)
    if producer_class == TEST_PROBE:
        # Synthetic probe events carry arbitrary caller labels, so they stay
        # on the audit sanitizer rather than the canonical storage-producer
        # passthrough.
        sanitized_payload = sanitize_audit_payload(payload)
        _restamp_event_id(sanitized_payload, stored_event_id)
        return json.dumps(sanitized_payload)
    if producer_class == CANONICAL_EXACT:
        # Canonical mutations and internal storage provenance records are
        # authenticated from their exact, structured payload.
        return json.dumps(payload)
    if producer_class == SUPPORT_SAFE:
        # Queue diagnostics, support bundles, basket lifecycle updates, and
        # notebook compactions retain their support-safe job identity and
        # metadata contract so quarantine/recovery lookups remain usable.
        return json.dumps(redact_support_bundle_data(payload))
    if producer_class in (WORKFLOW_ACTION, DOMAIN_OBSERVATION):
        sanitized, _ = sanitize_with_redactions(payload)
        _restamp_event_id(sanitized, stored_event_id)
        sanitized_payload = sanitize_audit_payload(sanitized, event_type=event_type)
        _restamp_event_id(sanitized_payload, stored_event_id)
        return json.dumps(sanitized_payload)
    if producer_class == UNKNOWN:
        # Unknown event names are fingerprinted before persistence. Use the
        # audit sanitizer directly so redaction envelopes retain their
        # original fingerprints and character counts across sink relays.
        sanitized_payload = sanitize_audit_payload(payload)
        _restamp_event_id(sanitized_payload, stored_event_id)
        return json.dumps(sanitized_payload)
    raise ValueError(f"unknown audit producer class: {producer_class!r}")


def audit_payloads_equivalent(existing_payload_text: str, incoming_payload_text: str) -> bool:
    """Return whether two stored payload texts encode the same JSON value."""
    try:
        existing_payload = json.loads(existing_payload_text)
        incoming_payload = json.loads(incoming_payload_text)
        return json.dumps(
            existing_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ) == json.dumps(
            incoming_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
