"""Support-source normalization policy and pure normalizers.

This module owns one boundary of the encrypted trust store: how a support
bundle source is normalized on every write, read and nested-audit path.  It
owns

- the read-only per-kind policy matrix (``SUPPORT_SOURCE_POLICY``) and the
  kind sets derived from its redaction rules,
- the source-status normalization and use of the shared source-kind taxonomy,
- the opaque per-bundle source handle (``support-source:<index>``) and the
  structural keys a redacted payload may not carry,
- the write-time redaction of one source, the read-time decode and
  re-redaction of a persisted payload, the nested audit-source re-redaction,
  and the projection of one persisted support-source row.

It is pure: no database, filesystem, environment or lock access.  Rows arrive
already read by :mod:`exegesis_engine.storage.sqlite_store`, which keeps the
SQL, the transactions and the audit writes, and which binds every historical
underscore name to the same objects.  The generic key- and text-based
redaction stays in :mod:`exegesis_engine.storage.redaction`.

Persisted values are untrusted on every read: the stored ``source_ref`` column
is never returned, kind and status are re-normalized, and payloads are
re-redacted with the kind-specific rules.  Weakening any of these rules is a
confidentiality regression.

The policies are deliberately not merged into one universal sanitizer: the
audit log's own sanitizer (``exegesis_engine.audit.redaction``) and the
workflow executor's sanitizer (``exegesis_engine.audit.payload_sanitizer``)
keep their separate contracts and are not routed here.  "Neighbouring
sanitizers" below records how each one treats the same support-source fields.

Adapters
--------
``raw_support_source_from_entry`` / ``raw_support_source_from_fields``
    Input adapters.  They hold the caller-input validation of the batch
    writer (``store_support_bundle_sources``, one entry at a time) and of the
    single writer (``store_support_bundle_source``) and return the
    ``RawSupportSource`` each writer prepares.  The two stay separate because
    the writers' contracts differ: a batch entry is an exact ``dict`` whose
    identity may be absent or spelled ``kind``/``status``; the single writer
    takes positional identity arguments, requires a kind and validates the
    caller's ``source_ref`` before discarding it.
``prepare_support_source_write``
    Write adapter.  Both store writers call it on the adapter's result.
    Persistence stays with the writers because its transaction semantics
    differ: the batch writer replaces a bundle's whole collection and ensures
    a content-free parent in the same transaction; the single writer inserts
    one record and creates no parent.
``read_persisted_support_source``
    Read adapter for one persisted ``support_bundle_sources`` row; every
    row reader reaches it through ``project_support_bundle_source_row``.
``read_support_source_audit_payload``
    Legacy adapter for ``support_bundle.sources_stored`` audit payloads, which
    duplicate the source rows and may predate the current write rules.
``read_redacted_support_bundle_data``
    Reader for the parent bundle's own data (not a source row).

The write and read adapters share these shape adapters, each applied by both
``redact_support_bundle_source`` and the persisted-row re-read:

``support_safe_history_statuses``
    History adapter: ``history[].status`` of a lifecycle or indexing source is
    constrained to known labels, and basket-lifecycle history ``metadata``
    becomes a presence summary.
``redact_nested_support_source_metadata``
    Nested-audit adapter: each source embedded in an ``audit_event`` payload
    gets its identity re-derived, its structural keys dropped and the
    read-time rule chain (``reapply_persisted_support_source_rules``) applied
    to its data, within the depth and cycle limit.
``content_free_audit_event_metadata``
    Audit-event metadata adapter: an ``audit_event`` source whose event type
    names a content-free kind gets that kind's metadata summary.

Boundary matrix
---------------
Steps run top to bottom; ``x`` marks a step the boundary applies.

=====================================================  =====  ====  =====  ======
Step                                                   write  read  audit  bundle
=====================================================  =====  ====  =====  ======
decode persisted JSON; malformed or non-dict -> {}       -     x     -      x
``redact_support_bundle_export`` on the data/payload     x     x     x      x
drop structural keys (exact ``str`` keys only)           x     x     n      -
kind: closed taxonomy, anything else -> ``unknown``      x     x     n      -
status: known lifecycle/indexing label, else             x     x     n      -
``needs_review``; empty -> none
ref: opaque ``support-source:<index>`` (or ``unknown``)  x     x     n      -
content-free kinds: ``metadata`` -> presence summary     x     x     n      -
lifecycle/queue/latest-event status fields normalized    x     x     -      -
history statuses normalized (lifecycle and indexing;     x     x     n      -
lifecycle history metadata -> presence summary)
audit-event payload metadata summarized when the         x     x     n      -
event type names a content-free kind
indexing payloads -> diagnostic payload (text dropped)   x     x     -      -
nested audit sources re-normalized, depth <= 8, cycles   x     x     x      -
replaced by a ``nested_sources_redacted`` marker
legacy known top-level ``status`` retained               -     x     -      -
=====================================================  =====  ====  =====  ======

``n`` means the step applies to each nested source row inside the audit
payload, not to the audit payload itself.  The ``read`` column repeats the
write policy on every read because older rows may predate it; ``read`` also
re-derives identity columns (kind, status, index, ref) from the persisted
columns rather than trusting them.

Presence summaries
------------------
Three content-free summaries replace user-controlled values.  They are kept
separate because they do not agree on what counts as present, and each
answer is a public diagnostic shape that counters and readers depend on:

=========================================  ==========  =========  =============
summary                                    ``None``    ``{}``     summarized
=========================================  ==========  =========  =============
``support_metadata_summary``               absent      absent     kept
``basket_lifecycle_support_summary``       absent      present    kept
``project_metadata_support_value_summary`` ``null``    ``dict``   not special
=========================================  ==========  =========  =============

``support_metadata_summary`` is the ``metadata_summary`` rule of the policy
matrix: a falsy value (``None``, ``{}``, ``""``, ``0``) is absent.
``basket_lifecycle_support_summary`` is used for basket lifecycle metadata
(the lifecycle builder and lifecycle history): any non-``None`` value is
present, so an empty mapping still reports that metadata was recorded.
"summarized" is an exact ``{"metadata_present": <bool>}`` mapping, which both
keep as it is so a second pass does not change a summary.
``project_metadata_support_value_summary`` is the data of a
``project_metadata`` source: the value's type tag (``null``, ``bool``,
``int``, ``float``, ``str``, ``list``, ``dict`` or ``unknown``; ``bool`` is
checked before ``int``) and ``value_present`` (``value is not None``).  The
metadata key is never part of it.

Diagnostic layers
-----------------
Three layers redact what a diagnostic reader returns, and only the first two
are support-source policy:

- this module owns the source-kind taxonomy, the identity re-derivation, the
  presence summaries and the shape adapters above;
- ``exegesis_engine.storage.redaction`` owns the generic key- and text-based
  redaction every column of the matrix starts with;
  ``safe_diagnostic_payload`` here is that redaction followed by replacing
  the value of every ``str`` key that lowercases to ``text`` with
  ``"[REDACTED]"``, and it is what the ``diagnostic_payload`` rule applies to
  indexing payloads;
- ``sqlite_store`` keeps the store's own diagnostic readers.  Its
  ``_diagnostic_audit_payload`` (also imported by the runtime provenance
  command) routes a ``support_bundle.sources_stored`` payload to
  ``read_support_source_audit_payload``, replaces ``segment_anchor.created``
  content with ``"[REDACTED]"``, and otherwise returns a shallow copy: it is
  not a general re-sanitizer of stored audit payloads.  Indexing-queue
  payloads are decoded with ``_indexing_payload_anomaly`` on the worker and
  diagnostic paths alike (keeping only the anomaly category, never decoder
  text), and the diagnostic readers pass them through
  ``safe_diagnostic_payload`` or ``redact_support_bundle_data``;
  ``_support_safe_metadata`` decodes persisted metadata for the source
  builders without echoing malformed input.  Those decoders are store row
  parsing, not support-source policy, and stay with the SQL that reads the
  rows.

Neighbouring sanitizers
-----------------------
Three other sanitizers can see support-source fields (``source_kind``,
``source_status``, ``source_ref``, ``metadata``, nested ``sources``).  Each
keeps its own contract, and none of them calls this module.  The columns above
are this module's; the rows below are theirs, as they behave today.

``exegesis_engine.storage.redaction.redact_support_bundle_export`` / ``_data``
    The generic key- and text-based support redactor.  It is the first step
    of every column above, and it alone redacts the whole payload of a store
    audit row whose producer class is ``support_safe`` (``support_bundle.``,
    ``indexing_queue.`` and ``basket_lifecycle.`` names and
    ``notebook.compacted``; see ``storage._audit_encoding``).  Redacted values
    become ``"[REDACTED]"``.  It has no support-source taxonomy: identity
    fields, structural keys and metadata keys pass unless its key or text
    rules catch them.  The per-source rules of this module reach a
    ``support_bundle.sources_stored`` row twice: at write time, because the
    writers record the prepared sources, and at diagnostic read time through
    ``read_support_source_audit_payload``.
``exegesis_engine.audit.redaction.sanitize_audit_payload``
    The audit allowlist sanitizer.  It runs on every ``AuditLog`` event and on
    store audit rows of the ``quarantine_diagnostic``, ``project_metadata``,
    ``basket_source_state``, ``test_probe``, ``workflow_action``,
    ``domain_observation`` and ``unknown`` producer classes.  Values it
    does not admit become fingerprint envelopes (``value_fingerprint``,
    ``char_count``), not ``"[REDACTED]"``.  Compared with this module:

    - ``source_kind`` is kept only as an exact member of its own copy of the
      closed taxonomy, without strip or casefold, and is otherwise
      ``unknown``; this module strips and casefolds first, so
      ``" Notebook "`` is ``notebook`` here and ``unknown`` there.  The two taxonomies must stay
      equal (a test pins it). Audit redaction owns its own copy so it does
      not have to import this storage projection.
    - ``source_ref`` is kept only in the opaque ``support-source:<n>`` or
      ``support-source:unknown`` form this module produces; any other value
      becomes an envelope.  This module never keeps a supplied ref.
    - an unrecognized ``source_status`` becomes an envelope, not
      ``needs_review``.
    - ``metadata`` keeps its keys with sanitized values; there is no presence
      summary.  Structural keys are kept, and nested ``sources`` are
      sanitized key by key without re-deriving their identity.
``exegesis_engine.audit.payload_sanitizer.sanitize_with_redactions``
    The workflow executor's key-classified redactor, which also returns the
    list of redacted fields.  It runs on executor request and result
    payloads and on store ``workflow_action``/``domain_observation`` rows,
    and its output then passes through ``sanitize_audit_payload`` in both
    audit sinks.  It has no support-source taxonomy: a kind or status value
    its key and value rules do not flag passes unchanged.

Representations
---------------
A support source has three shapes, each named here so a step cannot silently
hand one shape to a reader expecting another:

``RawSupportSource``
    What a caller submits: identity under ``source_kind``/``kind`` and
    ``source_status``/``status``, data under ``data`` (or, without ``data``,
    the whole mapping).  Untrusted; built by an input adapter and consumed
    only by ``prepare_support_source_write``.
``SupportSourceWrite`` -> ``PersistedSupportSourceRow``
    What the store persists: canonical identity columns and the redacted data
    serialized as JSON, in ``support_bundle_sources`` column order.  The same
    row type is what readers decode, where every value is untrusted again
    because older or tampered rows may not satisfy the write policy.
    ``SUPPORT_BUNDLE_SOURCE_COLUMNS`` is derived from its fields, so the
    INSERT, the SELECT and the read-side unpacking share one column order.
``SupportSourceExport`` / ``SupportSourceRowExport``
    What readers return: re-derived identity fields and re-redacted data
    (``read_persisted_support_source``), wrapped with the row and bundle ids
    and creation time (``project_support_bundle_source_row``).  The stored
    ``source_ref`` column never reaches this shape.

``SupportSourceAuditRecord`` is the nested record the
``support_bundle.sources_stored`` audit event keeps for each written source.

Export callers
--------------
A ``SupportSourceRowExport`` is a diagnostic projection, not an export-safe
type: re-redaction removes keyed secrets and summarizes content-free kinds,
but an arbitrary string under an unremarkable key in a content-bearing kind
can survive it.  Callers outside the store that write a projection to a file
therefore keep their own final pass, and none may treat a projection as
already safe:

- the shell's support export (``engine_adapter.export_support_bundle`` in
  ``client-textual``) feeds projected ``source_kind``, ``source_status`` and
  ``redacted_data`` back through ``store_support_bundle_sources`` as
  untrusted ``data``, so the full write policy runs again, and passes the
  whole export through ``redact_support_bundle_data`` before writing it;
- the engine ``support-bundle`` commands export only the per-kind and
  per-status counts from ``read_support_bundle_source_counts``, never a
  projected payload.
"""

from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any, Mapping, NamedTuple, Sequence, TypedDict

from exegesis_engine.audit.redaction import SUPPORT_BUNDLE_SOURCE_KINDS, SUPPORT_SOURCE_REF_PREFIX
from exegesis_engine.storage._store_vocabulary import (
    BASKET_LIFECYCLE_EVENT_STATUSES,
    INDEXING_QUEUE_EVENT_STATUSES,
    coerce_str,
)
from exegesis_engine.storage.redaction import (
    _SUPPORT_REDACTED,
    redact_support_bundle_export,
)


RawSupportSource = dict[str, Any]
"""A caller-submitted support source; untrusted (see "Representations")."""


SUPPORT_SOURCE_STRUCTURAL_KEYS = {
    "kind",
    "ref",
    "source_kind",
    "source_reference",
    "source_ref",
    "source_status",
    "status",
}


def safe_diagnostic_payload(payload: Any) -> Any:
    redacted = redact_support_bundle_export(payload)

    def _strip_text(obj: Any) -> Any:
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if isinstance(k, str) and k.lower() == "text":
                    out[k] = _SUPPORT_REDACTED
                else:
                    out[k] = _strip_text(v)
            return out
        if isinstance(obj, list):
            return [_strip_text(x) for x in obj]
        return obj

    return _strip_text(redacted)


# Support-source normalization policy matrix.  Each row names a source kind
# and the content-free rules its support data carries on every write, read and
# nested-audit path. The audit taxonomy defines exported kinds. This table
# adds the redaction rules each kind also needs.
#
# Rules:
#   exported           -- the kind is part of the closed support-bundle
#                         taxonomy; any other label reads back as ``unknown``.
#   metadata_summary   -- ``metadata`` is reduced to presence only, both on the
#                         source itself and inside an audit event whose type is
#                         named for the kind (``<kind>.<action>``).
#   history_statuses   -- ``history[].status`` is constrained to known labels.
#   diagnostic_payload -- queue payloads are re-redacted as diagnostics.
#   audit_payload      -- audit rows: ``payload.metadata`` follows the metadata
#                         rule of the event's family, and ``payload.sources``
#                         re-applies the per-kind rules to each embedded source.
#
# ``instruction_message`` and ``action_instruction`` are audit event families,
# not exported source kinds: they carry only the metadata rule.
_ADDITIONAL_SOURCE_RULES: dict[str, frozenset[str]] = {
    "action_instruction": frozenset({"metadata_summary"}),
    "audit_event": frozenset({"audit_payload"}),
    "basket_lifecycle": frozenset({"metadata_summary", "history_statuses"}),
    "device_authorization": frozenset({"metadata_summary"}),
    "document_block": frozenset({"metadata_summary"}),
    "document_version": frozenset({"metadata_summary"}),
    "indexing_queue": frozenset({"history_statuses", "diagnostic_payload"}),
    "instruction_message": frozenset({"metadata_summary"}),
    "notebook": frozenset({"metadata_summary"}),
    "notebook_compaction": frozenset({"metadata_summary"}),
    "segment_anchor": frozenset({"metadata_summary"}),
}

SUPPORT_SOURCE_POLICY: Mapping[str, frozenset[str]] = MappingProxyType({
    kind: _ADDITIONAL_SOURCE_RULES.get(kind, frozenset())
    | (frozenset({"exported"}) if kind in SUPPORT_BUNDLE_SOURCE_KINDS else frozenset())
    for kind in sorted(SUPPORT_BUNDLE_SOURCE_KINDS | _ADDITIONAL_SOURCE_RULES.keys())
})


def support_source_kinds_with(rule: str) -> frozenset[str]:
    """Return the source kinds whose policy row carries ``rule``."""
    return frozenset(
        kind for kind, rules in SUPPORT_SOURCE_POLICY.items() if rule in rules
    )


CONTENT_FREE_METADATA_SOURCE_KINDS = support_source_kinds_with("metadata_summary")
HISTORY_STATUS_SOURCE_KINDS = support_source_kinds_with("history_statuses")
DIAGNOSTIC_PAYLOAD_SOURCE_KINDS = support_source_kinds_with("diagnostic_payload")
AUDIT_PAYLOAD_SOURCE_KINDS = support_source_kinds_with("audit_payload")
MAX_NESTED_SUPPORT_SOURCE_DEPTH = 8


def support_metadata_summary(metadata: object) -> dict[str, bool]:
    """Return metadata presence without exporting user-controlled keys or values."""
    if (
        isinstance(metadata, dict)
        and set(metadata) == {"metadata_present"}
        and isinstance(metadata["metadata_present"], bool)
    ):
        return {"metadata_present": metadata["metadata_present"]}
    return {"metadata_present": bool(metadata)}


def summarize_content_free_source_metadata(
    normalized_kind: str, data: dict[str, Any]
) -> dict[str, Any]:
    """Apply the content-free metadata rule to one source-shaped mapping.

    ``normalized_kind`` must already be a closed-taxonomy kind.  Sources of a
    content-free kind keep only metadata presence; every other kind, and a
    mapping without ``metadata``, is returned unchanged (same object).
    """
    if normalized_kind in CONTENT_FREE_METADATA_SOURCE_KINDS and "metadata" in data:
        data = dict(data)
        data["metadata"] = support_metadata_summary(data["metadata"])
    return data


def strip_support_source_structural_keys(data: dict[Any, Any]) -> dict[Any, Any]:
    """Drop caller-supplied structural fields that readers re-derive.

    Only exact ``str`` keys are compared: opaque key objects are kept and never
    coerced, since a key may override ``str`` or ``lower`` at this boundary.
    """
    return {
        key: value
        for key, value in data.items()
        if type(key) is not str or key.lower() not in SUPPORT_SOURCE_STRUCTURAL_KEYS
    }


def re_redact_legacy_metadata(source_kind: object, data: dict[str, Any]) -> dict[str, Any]:
    """Fail closed when reading legacy support rows for content-bearing sources."""
    return summarize_content_free_source_metadata(
        support_bundle_source_kind(source_kind), data
    )


def content_free_audit_event_metadata(
    source_kind: object,
    data: dict[str, Any],
) -> dict[str, Any]:
    """Summarize lifecycle metadata carried inside an exported audit event.

    A lifecycle write copies its caller-supplied ``metadata`` verbatim into the
    matching audit event, and ``store_audit_event_support_bundle_sources``
    exports that payload as an ``audit_event`` source.  ``audit_event`` is not a
    content-free kind, so the identical metadata that
    ``support_metadata_summary`` collapses when it arrives as a
    ``basket_lifecycle`` (or notebook, block, version, anchor) source used to
    leave the store unsummarized by the audit route.  Redaction here is keyed on
    source kind, so close the gap where the two routes disagree: an audit event
    named for a content-free source kind carries that kind's metadata rule.
    """
    if support_bundle_source_kind(source_kind) not in AUDIT_PAYLOAD_SOURCE_KINDS:
        return data
    payload = data.get("payload")
    if not isinstance(payload, dict) or "metadata" not in payload:
        return data
    event_type = data.get("event_type")
    # Only exact strings name an event; a ``str`` subclass could override
    # ``split``/``casefold`` at this trust boundary.
    if type(event_type) is not str:
        return data
    event_source_kind = event_type.split(".", 1)[0].strip().casefold()
    if event_source_kind not in CONTENT_FREE_METADATA_SOURCE_KINDS:
        return data
    normalized_payload = dict(payload)
    normalized_payload["metadata"] = support_metadata_summary(payload["metadata"])
    normalized_data = dict(data)
    normalized_data["payload"] = normalized_payload
    return normalized_data


def redact_nested_support_source_metadata(
    source_kind: object,
    data: dict[str, Any],
    *,
    depth: int = 0,
    active_data_ids: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    """Reapply content-free metadata rules to source rows embedded in audit data.

    Support-source write events retain their source rows inside the audit payload.
    Rows written before the current redaction rules can therefore be returned by
    an audit export even though the corresponding support-source reader now
    summarizes their metadata.  Normalize those nested rows too, without
    changing unrelated audit payload fields.
    """
    if support_bundle_source_kind(source_kind) not in AUDIT_PAYLOAD_SOURCE_KINDS:
        return data
    payload = data.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("sources"), list):
        return data

    # Persisted JSON cannot contain reference cycles, but this helper also runs
    # on in-memory source data before it is serialized.  Fail closed instead of
    # recursing indefinitely or returning an unreviewed nested source chain.
    if id(data) in active_data_ids or depth >= MAX_NESTED_SUPPORT_SOURCE_DEPTH:
        normalized_data = dict(data)
        normalized_payload = dict(payload)
        normalized_payload["sources"] = [
            {
                "source_kind": support_bundle_source_kind(
                    source.get("source_kind", source.get("kind", ""))
                ) if isinstance(source, dict) else "unknown",
                "redacted_data": {"nested_sources_redacted": True},
            }
            for source in payload["sources"]
        ]
        normalized_data["payload"] = normalized_payload
        return normalized_data

    sources: list[object] = []
    changed = False
    for source in payload["sources"]:
        if not isinstance(source, dict):
            sources.append(
                {
                    "source_index": None,
                    "source_kind": "unknown",
                    "source_status": "unknown",
                    "source_ref": f"{SUPPORT_SOURCE_REF_PREFIX}unknown",
                }
            )
            changed = True
            continue
        plain_source = dict(source)
        # The embedded identity fields follow the same normalization as a
        # persisted support-source row's columns.
        identity = read_support_bundle_source_row(
            plain_source.get("source_index"),
            plain_source.get("source_kind", plain_source.get("kind", "")),
            plain_source.get("source_status", plain_source.get("status", "")),
        )
        nested_kind = identity["source_kind"]
        # Nested audit sources can originate from in-memory support data
        # before JSON serialization, so the structural-key adapter keeps the
        # top-level exact-string rule: opaque keys are never coerced merely
        # to decide whether they are structural fields.
        nested = strip_support_source_structural_keys(plain_source)
        nested.update(identity)
        changed = True
        # Some early audit exports stored a source's redacted fields directly
        # on the source record instead of under ``data`` or ``redacted_data``.
        # Apply the same content-free metadata rule to that legacy shape before
        # considering its nested payload, otherwise notebook labels and tags
        # can be returned from an otherwise redacted audit row.
        nested = summarize_content_free_source_metadata(nested_kind, nested)
        for data_key in ("redacted_data", "data"):
            nested_data = nested.get(data_key)
            if isinstance(nested_data, dict):
                normalized = reapply_persisted_support_source_rules(
                    nested_kind,
                    nested_data,
                    include_history=True,
                    depth=depth + 1,
                    active_data_ids=active_data_ids | {id(data)},
                )
                if normalized is not nested_data:
                    nested[data_key] = normalized
                    changed = True
        sources.append(nested)
    if not changed:
        return data
    normalized_payload = dict(payload)
    normalized_payload["sources"] = sources
    normalized_data = dict(data)
    normalized_data["payload"] = normalized_payload
    return normalized_data


def reapply_persisted_support_source_rules(
    source_kind: object,
    data: dict[str, Any],
    *,
    include_history: bool,
    depth: int = 0,
    active_data_ids: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    """Reapply read-time rules to support data that may predate them.

    The order is fixed: content-free metadata summary, then (for the nested
    audit adapter) legacy history statuses, then lifecycle metadata carried in
    an audit event, then sources nested inside an audit payload.  The
    top-level persisted-row reader has already normalized history through
    ``redact_support_bundle_source`` and passes ``include_history=False``.
    """
    normalized = re_redact_legacy_metadata(source_kind, data)
    if include_history:
        normalized = support_safe_history_statuses(source_kind, normalized)
    normalized = content_free_audit_event_metadata(source_kind, normalized)
    return redact_nested_support_source_metadata(
        source_kind,
        normalized,
        depth=depth,
        active_data_ids=active_data_ids,
    )


def support_bundle_source_ref(source_index: int) -> str:
    return f"{SUPPORT_SOURCE_REF_PREFIX}{source_index}"


def support_bundle_source_index(value: object) -> int | None:
    """Return a persisted source index only when it is a safe non-negative integer."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def support_bundle_source_kind(value: object) -> str:
    source_kind = coerce_str(value).strip().casefold()
    # Source kinds are diagnostic taxonomy labels, not user-facing titles.  A
    # free-form label here would be returned by support-bundle listing and
    # aggregate APIs outside the redacted payload boundary.  Preserve only the
    # closed diagnostic taxonomy, so user-derived machine-looking labels from
    # submitted or legacy rows cannot become support-bundle identifiers.
    if source_kind not in SUPPORT_BUNDLE_SOURCE_KINDS:
        return "unknown"
    return source_kind


def support_bundle_source_status(value: object) -> str | None:
    source_status = coerce_str(value).strip()
    if not source_status:
        return None
    if is_known_support_bundle_source_status(source_status):
        return source_status
    return "needs_review"


def is_known_support_bundle_source_status(value: str) -> bool:
    """Return whether a normalized support-source status is recognized."""
    return value in BASKET_LIFECYCLE_EVENT_STATUSES or value in INDEXING_QUEUE_EVENT_STATUSES


def support_bundle_source_status_from_redacted_payload(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    return support_bundle_source_status(
        payload.get("source_status", payload.get("status", ""))
    )


def support_bundle_source_status_count_key(value: object) -> str:
    """Return the redacted lifecycle-status bucket that source counts report."""
    normalized_status = coerce_str("unknown" if value is None else value).strip()
    if normalized_status in {"", "unknown"}:
        return "unknown"
    return support_bundle_source_status(normalized_status) or "unknown"


def support_safe_history_statuses(
    source_kind: object, data: dict[str, Any]
) -> dict[str, Any]:
    """Normalize legacy history statuses for lifecycle and indexing sources."""
    if support_bundle_source_kind(source_kind) not in HISTORY_STATUS_SOURCE_KINDS:
        return data
    history = data.get("history")
    if not isinstance(history, list):
        return data

    normalized_history: list[object] = []
    for record in history:
        if not isinstance(record, dict) or "status" not in record:
            normalized_history.append(record)
            continue
        normalized_record = dict(record)
        normalized_record["status"] = (
            support_bundle_source_status(record["status"]) or "needs_review"
        )
        # Basket lifecycle metadata can contain source labels, excerpts, or
        # paths under arbitrary keys. Legacy support rows may predate the
        # write-time summary, so apply the same content-free envelope when
        # exporting their event history.
        if source_kind == "basket_lifecycle" and "metadata" in normalized_record:
            normalized_record["metadata"] = basket_lifecycle_support_summary(
                normalized_record["metadata"]
            )
        normalized_history.append(normalized_record)
    normalized_data = dict(data)
    normalized_data["history"] = normalized_history
    return normalized_data


def redact_support_bundle_source(source: dict[str, Any]) -> dict[str, Any]:
    redacted = redact_support_bundle_export(source.get("data", source))
    if not isinstance(redacted, dict):
        redacted = {"value": redacted}
    # ``redact_support_bundle_data`` deliberately accepts exact dictionaries
    # with opaque keys, but converts them to content-free labels.  The
    # structural-key adapter never invokes ``str`` on a user-provided key: a
    # key object may override it to expose content or fail while the support
    # bundle is assembled.
    redacted = strip_support_source_structural_keys(redacted)
    source_kind = support_bundle_source_kind(
        source.get("source_kind", source.get("kind", ""))
    )
    redacted = summarize_content_free_source_metadata(source_kind, redacted)
    source_status = support_bundle_source_status(
        source.get("source_status", source.get("status", ""))
    )
    if source_status is not None:
        redacted = {**redacted, "source_status": source_status}
    # Lifecycle and indexing summaries carry status fields inside their data
    # payload.  Older rows may have been persisted before those values were
    # constrained at write time, so treat them as untrusted on every read as
    # well.  This keeps a malformed value from becoming diagnostic output.
    for status_field in ("lifecycle_status", "queue_status", "latest_event_status"):
        if status_field in redacted:
            redacted[status_field] = (
                support_bundle_source_status(redacted[status_field]) or "needs_review"
            )
    redacted = support_safe_history_statuses(source_kind, redacted)
    redacted = content_free_audit_event_metadata(source_kind, redacted)
    if source_kind in DIAGNOSTIC_PAYLOAD_SOURCE_KINDS:
        if "payload" in redacted:
            redacted["payload"] = safe_diagnostic_payload(redacted["payload"])
        if "latest_event_payload" in redacted:
            redacted["latest_event_payload"] = safe_diagnostic_payload(redacted["latest_event_payload"])
        if isinstance(redacted.get("history"), list):
            redacted["history"] = [
                {
                    **h,
                    "payload": safe_diagnostic_payload(h["payload"]),
                }
                if isinstance(h, dict) and "payload" in h
                else h
                for h in redacted["history"]
            ]
    return redact_nested_support_source_metadata(source_kind, redacted)


def read_redacted_support_bundle_source(
    payload: object,
    source_kind: object | None = None,
) -> dict[str, Any]:
    """Decode and re-redact persisted support data before returning it."""
    try:
        decoded = json.loads(payload) if isinstance(payload, str) else None
    except (TypeError, ValueError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    redacted = redact_support_bundle_source(
        {"source_kind": source_kind, "data": decoded}
    )
    source_status = support_bundle_source_status_from_redacted_payload(decoded)
    if source_status is not None:
        redacted["source_status"] = source_status
    # Older support rows kept the original, already-redacted ``status`` field
    # inside their payload. Preserve that compatibility shape only when its
    # value is a known lifecycle state; arbitrary tampered strings stay out.
    legacy_status = decoded.get("status")
    if isinstance(legacy_status, str) and is_known_support_bundle_source_status(legacy_status.strip()):
        redacted["status"] = legacy_status
    return reapply_persisted_support_source_rules(
        source_kind, redacted, include_history=False
    )


def read_support_bundle_source_identity(
    source_index: object,
    source_kind: object,
    source_status: object,
) -> tuple[str, str | None, str]:
    """Return support-source metadata without trusting persisted columns."""
    safe_kind = support_bundle_source_kind(source_kind)
    safe_status = support_bundle_source_status(source_status)
    safe_index = support_bundle_source_index(source_index)
    if safe_index is not None:
        safe_ref = support_bundle_source_ref(safe_index)
    else:
        safe_ref = f"{SUPPORT_SOURCE_REF_PREFIX}unknown"
    return safe_kind, safe_status, safe_ref


def read_support_bundle_source_row(
    source_index: object,
    source_kind: object,
    source_status: object,
) -> dict[str, int | str | None]:
    """Return the public identity fields for a persisted support source."""
    safe_kind, safe_status, safe_ref = read_support_bundle_source_identity(
        source_index, source_kind, source_status
    )
    return {
        "source_index": support_bundle_source_index(source_index),
        "source_kind": safe_kind,
        "source_status": safe_status,
        "source_ref": safe_ref,
    }


class PersistedSupportSourceRow(NamedTuple):
    """One ``support_bundle_sources`` row, in column order.

    The writers build it from a ``SupportSourceWrite``; the readers decode it
    from SQLite, where every field is untrusted (a row may predate the write
    policy or have been altered), so readers re-derive the public fields from
    it rather than returning it.
    """

    source_row_id: Any
    bundle_id: Any
    source_index: Any
    source_kind: Any
    source_status: Any
    source_ref: Any
    redacted_data: Any
    created_at: Any


# Every support-source writer inserts, and every reader selects, these columns
# in this order; readers hand each row to ``project_support_bundle_source_row``.
SUPPORT_BUNDLE_SOURCE_COLUMNS = ", ".join(PersistedSupportSourceRow._fields)
SUPPORT_BUNDLE_SOURCE_SELECT_COLUMNS = SUPPORT_BUNDLE_SOURCE_COLUMNS
SUPPORT_BUNDLE_SOURCE_INSERT_PLACEHOLDERS = ", ".join(
    "?" for _ in PersistedSupportSourceRow._fields
)


class SupportSourceExport(TypedDict):
    """The read-time shape of one persisted support source's public fields."""

    source_index: int | None
    source_kind: str
    source_status: str | None
    source_ref: str
    redacted_data: dict[str, Any]


class SupportSourceRowExport(SupportSourceExport):
    """``SupportSourceExport`` with the row id, bundle id and creation time."""

    source_row_id: Any
    bundle_id: Any
    created_at: Any


class SupportSourceAuditRecord(TypedDict):
    """The nested record a ``support_bundle.sources_stored`` event keeps."""

    source_row_id: str
    source_index: int
    source_kind: str
    source_status: str | None
    source_ref: str
    redacted_data: dict[str, Any]


def decode_persisted_support_source_row(row: Sequence[Any]) -> PersistedSupportSourceRow:
    """Name the columns of one row selected with ``SUPPORT_BUNDLE_SOURCE_COLUMNS``.

    A row with the wrong number of columns raises ``ValueError``, as
    positional unpacking does.  No value is normalized here.
    """
    (
        source_row_id,
        bundle_id,
        source_index,
        source_kind,
        source_status,
        source_ref,
        redacted_data,
        created_at,
    ) = row
    return PersistedSupportSourceRow(
        source_row_id,
        bundle_id,
        source_index,
        source_kind,
        source_status,
        source_ref,
        redacted_data,
        created_at,
    )


def project_support_bundle_source_row(row: Sequence[Any]) -> SupportSourceRowExport:
    """Return the read-time projection of one persisted support-source row.

    This is the single read path for every support-source getter.  Persisted
    columns and payloads are untrusted: the stored ``source_ref`` column is
    never returned (the opaque per-bundle handle is rebuilt from the index),
    kind and status are re-normalized to the closed taxonomy, and the payload
    is decoded and re-redacted with the kind-specific policy on every read so
    legacy or tampered rows cannot reach diagnostic output.  The result is a
    diagnostic projection, not proof that a value is export-safe.
    """
    persisted = decode_persisted_support_source_row(row)
    return {
        "source_row_id": persisted.source_row_id,
        "bundle_id": persisted.bundle_id,
        **read_persisted_support_source(
            persisted.source_index,
            persisted.source_kind,
            persisted.source_status,
            persisted.redacted_data,
        ),
        "created_at": persisted.created_at,
    }


class SupportSourceWrite(NamedTuple):
    """One support source prepared for persistence: identity columns and redacted data."""

    source_kind: str
    source_status: str | None
    source_ref: str
    redacted_data: dict[str, Any]

    def persisted_row(
        self,
        *,
        source_row_id: str,
        bundle_id: str,
        source_index: int,
        created_at: str,
    ) -> PersistedSupportSourceRow:
        """Return the row to insert, with the redacted data serialized as JSON."""
        return PersistedSupportSourceRow(
            source_row_id=source_row_id,
            bundle_id=bundle_id,
            source_index=source_index,
            source_kind=self.source_kind,
            source_status=self.source_status,
            source_ref=self.source_ref,
            redacted_data=json.dumps(self.redacted_data),
            created_at=created_at,
        )


def _check_support_source_text(field: str, value: object) -> None:
    """Reject an identity value that is not a non-blank exact ``str``.

    Exact ``str`` only: a subclass may override ``strip`` or ``lower`` before
    the value reaches the normalizers.
    """
    if type(value) is not str:
        raise TypeError(f"{field} must be a plain string")
    if not value.strip():
        raise ValueError(f"{field} cannot be empty")


def raw_support_source_from_entry(source: object) -> RawSupportSource:
    """Validate one entry of a batch write and return the source to prepare.

    Input adapter for ``store_support_bundle_sources``.  The entry must be an
    exact ``dict`` (a subclass can override lookup or iteration before its
    values reach the redactor).  Identity values, under either spelling, must
    be non-blank exact strings when present.  Data may arrive as ``data`` or
    as ``redacted_data`` but not both, and must be an exact ``dict`` or
    ``None``; ``redacted_data`` is treated as untrusted ``data``, so a caller
    claiming prior redaction gets the full write policy again.  The returned
    mapping is a shallow copy; the caller's entry is not modified.
    """
    if type(source) is not dict:
        raise TypeError(
            "support bundle source entries must be mappings "
            "(support bundle source entries must be plain mappings; "
            "exact built-in mappings required)"
        )

    for field, fallback in (("source_kind", "kind"), ("source_status", "status")):
        value = source.get(field, source.get(fallback))
        if value is not None:
            _check_support_source_text(field, value)

    if "redacted_data" in source and "data" in source:
        raise ValueError("cannot specify both 'data' and 'redacted_data'")

    raw: RawSupportSource = dict(source)
    if "redacted_data" in source:
        redacted_data = source["redacted_data"]
        if redacted_data is not None and type(redacted_data) is not dict:
            raise TypeError(
                "redacted_data must be a plain dictionary "
                "(exact built-in dictionary required)"
            )
        raw["data"] = raw.pop("redacted_data")
    elif "data" in source:
        data = source["data"]
        if data is not None and type(data) is not dict:
            raise TypeError(
                "data must be a plain dictionary "
                "(exact built-in dictionary required)"
            )
    return raw


def raw_support_source_from_fields(
    source_index: object,
    source_kind: object,
    source_status: object,
    source_ref: object,
    redacted_data: object,
) -> RawSupportSource:
    """Validate the single writer's arguments and return the source to prepare.

    Input adapter for ``store_support_bundle_source``.  ``source_index`` must
    be a non-negative ``int`` (not ``bool``); ``source_kind`` a non-blank
    exact string; ``source_status`` and ``source_ref`` ``None`` or non-blank
    exact strings; ``redacted_data`` ``None`` or a ``dict``.  The caller's
    ``source_ref`` is validated but never kept: the identity fields are
    canonicalized here, the ref rebuilt from the index, so the write policy's
    own canonicalization is a no-op on them.
    """
    if not isinstance(source_index, int) or isinstance(source_index, bool):
        raise TypeError("source_index must be an integer")
    if source_index < 0:
        raise ValueError("source_index must be non-negative")

    _check_support_source_text("source_kind", source_kind)
    if source_status is not None:
        _check_support_source_text("source_status", source_status)
    if source_ref is not None:
        _check_support_source_text("source_ref", source_ref)

    if redacted_data is not None and not isinstance(redacted_data, dict):
        raise TypeError("redacted_data must be a dictionary")

    raw: RawSupportSource = {
        "source_index": source_index,
        "source_kind": support_bundle_source_kind(source_kind),
        "source_status": support_bundle_source_status(source_status),
        "source_ref": support_bundle_source_ref(source_index),
    }
    if redacted_data is not None:
        raw["data"] = redacted_data
    return raw


def prepare_support_source_write(
    source_index: int,
    source: RawSupportSource,
) -> SupportSourceWrite:
    """Apply the write policy to one validated source before it is persisted."""
    return SupportSourceWrite(
        source_kind=support_bundle_source_kind(
            source.get("source_kind", source.get("kind", ""))
        ),
        source_status=support_bundle_source_status(
            source.get("source_status", source.get("status", ""))
        ),
        source_ref=support_bundle_source_ref(source_index),
        redacted_data=redact_support_bundle_source(source),
    )


def read_persisted_support_source(
    source_index: object,
    source_kind: object,
    source_status: object,
    redacted_payload: object,
) -> SupportSourceExport:
    """Apply the read policy to one persisted support-source row.

    Returns the public identity fields followed by the re-redacted data.
    """
    return {
        **read_support_bundle_source_row(source_index, source_kind, source_status),
        "redacted_data": read_redacted_support_bundle_source(redacted_payload, source_kind),
    }


def read_support_source_audit_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Apply the legacy policy to a ``support_bundle.sources_stored`` audit payload.

    Support-source audit events duplicate source records so a diagnostic
    export can explain what was collected.  Legacy rows may still carry a
    caller-provided source ref in that nested record, though source readers
    expose only an opaque per-bundle handle.  Reapply that same boundary when
    reading the audit trail.
    """
    redacted_payload = redact_support_bundle_export(payload)
    if not isinstance(redacted_payload, dict):
        return {}
    normalized = redact_nested_support_source_metadata(
        "audit_event", {"payload": redacted_payload}
    )
    return normalized["payload"]


def support_bundle_source_audit_record(
    source_row_id: str,
    source_index: int,
    source_kind: str,
    source_status: str | None,
    source_ref: str,
    redacted_data: dict[str, Any],
) -> SupportSourceAuditRecord:
    """Return the nested record a ``support_bundle.sources_stored`` event keeps.

    Both source writers record exactly the canonical identity and the redacted
    payload they persisted.  Their transaction semantics differ and stay with
    the writers: the batch writer replaces a bundle's whole collection and
    ensures a content-free parent, while the single writer inserts one record
    and creates no parent.
    """
    return {
        "source_row_id": source_row_id,
        "source_index": source_index,
        "source_kind": source_kind,
        "source_status": source_status,
        "source_ref": source_ref,
        "redacted_data": redacted_data,
    }


def read_redacted_support_bundle_data(payload: object) -> dict[str, Any]:
    """Decode persisted bundle data without trusting its prior redaction state."""
    try:
        decoded = json.loads(payload) if isinstance(payload, str) else None
    except (TypeError, ValueError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    redacted = redact_support_bundle_export(decoded)
    return redacted if isinstance(redacted, dict) else {}


def project_support_bundle_record(
    bundle_id: str, payload: object, created_at: str
) -> dict[str, Any]:
    """Project a stored bundle for local diagnostics and reapply payload redaction."""
    return {
        "bundle_id": bundle_id,
        "redacted_data": read_redacted_support_bundle_data(payload),
        "created_at": created_at,
    }


def basket_lifecycle_support_summary(metadata: object) -> dict[str, bool]:
    """Describe lifecycle metadata without exporting user-controlled fields.

    Basket metadata can contain source labels, excerpts, paths, or provider
    payloads under arbitrary keys. Key-based redaction is intentionally not a
    sufficient boundary for support bundles, so retain only whether metadata
    was present.
    """
    if (
        isinstance(metadata, dict)
        and set(metadata) == {"metadata_present"}
        and isinstance(metadata["metadata_present"], bool)
    ):
        return {"metadata_present": metadata["metadata_present"]}
    return {"metadata_present": metadata is not None}


def project_metadata_support_value_summary(value: object) -> dict[str, bool | str]:
    """Describe a metadata value without exposing its user-controlled value or key."""
    if value is None:
        value_type = "null"
    elif isinstance(value, bool):
        value_type = "bool"
    elif isinstance(value, int):
        value_type = "int"
    elif isinstance(value, float):
        value_type = "float"
    elif isinstance(value, str):
        value_type = "str"
    elif isinstance(value, list):
        value_type = "list"
    elif isinstance(value, dict):
        value_type = "dict"
    else:
        value_type = "unknown"
    return {"value_type": value_type, "value_present": value is not None}
