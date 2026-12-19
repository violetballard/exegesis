"""Mandatory causal-envelope fields, checked at admission and verification strictness.

Two layers of ``TrustStoreDB`` check the mandatory identity, operation, schema
and ancestry fields of a canonical document-mutation envelope (the policy
matrix above ``TrustStoreDB._validate_causal_envelope_structure`` names every
layer):

- admission (``_validate_causal_envelope_structure``) raises the message of
  the first defect, in the order :func:`mandatory_envelope_field_defect`
  checks them;
- the single-envelope verifier's field repeat
  (``_causal_envelope_fields_repeat_valid``) refuses on any defect.  It stays
  enforced when the admission layer is replaced, so it is not removed.

Both call :func:`mandatory_envelope_field_defect` with their
:class:`FieldStrictness`, so a mandatory field is declared once, in
:data:`MANDATORY_ENVELOPE_FIELDS`, and every difference between the two layers
is a named entry below rather than a second hand-written predicate.  Apart
from the rename fields of ``document.rename_compensated`` (checked at
verification only), the verification strictness is never stricter than
admission.  Admission always runs before it on a stored
envelope, so the verifier's looser token rules and its legacy-root exemption
only matter when admission is replaced.

Token rules
-----------

``CANONICAL``  a ``str`` that is non-blank and has no surrounding whitespace
``PRESENT``    a ``str`` that is non-blank after stripping

Mandatory fields, in check order
--------------------------------

=========================  ===============  =========  ============  ========
field                      shape            admission  verification  bound to
=========================  ===============  =========  ============  ========
``event_id``               token            CANONICAL  PRESENT       row id
``event_type``             token            CANONICAL  PRESENT       row type
``timestamp``              token            CANONICAL  PRESENT       row time
``project_id``             token            CANONICAL  PRESENT
``document_id``            token            CANONICAL  PRESENT
``operation``              token            CANONICAL  CANONICAL
``operation_id``           token            CANONICAL  CANONICAL
``content_hash``           token            CANONICAL  CANONICAL
``merge_policy``           token            CANONICAL  CANONICAL
``merge_policy_version``   token            CANONICAL  CANONICAL
``causal_schema_version``  schema constant  equal      equal
``schema_version``         schema constant  equal      equal
``base_version_id``        version pointer  CANONICAL  PRESENT
``resulting_version_id``   version pointer  CANONICAL  PRESENT
``parent_version_ids``     token list       CANONICAL  PRESENT
``causal_parent_event_ids`` token list      CANONICAL  PRESENT
=========================  ===============  =========  ============  ========

A row binding compares the payload value with the stored row value: exactly at
admission; at verification the payload value is stripped first, and the row
type and timestamp are stripped too (the row id is compared as given).  A
version pointer must be present as a key and is either ``None`` or a token.

Rules after the field shapes, in check order
--------------------------------------------

- ``operation`` must be allowed for the row event type (both).
- distinct ancestry: ``causal_parent_event_ids`` at both strictnesses,
  ``parent_version_ids`` at admission only.
- a merge needs two causal parents and two parent versions; any other
  operation has at most one of each (both).
- a root (no causal parent) declares no parent version and no
  ``base_version_id``; at verification a truthy ``legacy_migrated_root``
  exempts it (:data:`LEGACY_ROOT_EXEMPT_AT`).  Admission never exempts it.
- ``causal_parent_hashes`` is a dict keyed exactly by the causal parents, each
  value a token (CANONICAL at admission, PRESENT at verification).
- lifecycle events with a causal parent need a base version or parent
  versions (admission only, :data:`LIFECYCLE_ANCESTRY_EVENT_TYPES`).
- rename fields are tokens (CANONICAL at admission, PRESENT at verification)
  on the event types :data:`RENAME_FIELD_EVENT_TYPES` names for each
  strictness.

The payload ``event_type`` must also be a canonical type at verification
(admission has already refused a non-canonical row type and binds the payload
type to it exactly).  Actor identity, the project binding, import
``source_path`` rules, the envelope hash and every authentication step stay
with their own layers.

This module is pure: it reads only the payload and the values it is given,
never mutates the payload, never authenticates anything and never reads
storage.  Collections of event types are tuples so membership stays total for
an unhashable value.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from exegesis_engine.storage._audit_encoding import (
    CANONICAL_STORAGE_MUTATION_DISCRIMINATOR,
)


class FieldStrictness(Enum):
    """Which layer is checking the mandatory fields."""

    ADMISSION = "admission"
    VERIFICATION = "verification"


class TokenRule(Enum):
    """How strictly a string field is read."""

    CANONICAL = "canonical"
    PRESENT = "present"


def token_satisfies(value: Any, rule: TokenRule) -> bool:
    """Return whether ``value`` is a token under ``rule``."""
    if not isinstance(value, str) or not value.strip():
        return False
    if rule is TokenRule.CANONICAL:
        return value == value.strip()
    return True


@dataclass(frozen=True)
class FieldTokens:
    """The token rule a field is read with at each strictness."""

    admission: TokenRule
    verification: TokenRule

    def at(self, strictness: FieldStrictness) -> TokenRule:
        if strictness is FieldStrictness.ADMISSION:
            return self.admission
        return self.verification


CANONICAL_AT_BOTH = FieldTokens(TokenRule.CANONICAL, TokenRule.CANONICAL)
PRESENT_ON_VERIFICATION = FieldTokens(TokenRule.CANONICAL, TokenRule.PRESENT)


class FieldShape(Enum):
    TOKEN = "token"
    SCHEMA_CONSTANT = "schema_constant"
    VERSION_POINTER = "version_pointer"
    TOKEN_LIST = "token_list"


class RowBinding(Enum):
    """The stored row value a payload field must repeat."""

    EVENT_ID = "event_id"
    EVENT_TYPE = "event_type"
    TIMESTAMP = "timestamp"


@dataclass(frozen=True)
class MandatoryEnvelopeField:
    name: str
    shape: FieldShape
    tokens: FieldTokens | None = None
    row_binding: RowBinding | None = None


MANDATORY_ENVELOPE_FIELDS: tuple[MandatoryEnvelopeField, ...] = (
    MandatoryEnvelopeField("event_id", FieldShape.TOKEN, PRESENT_ON_VERIFICATION, RowBinding.EVENT_ID),
    MandatoryEnvelopeField("event_type", FieldShape.TOKEN, PRESENT_ON_VERIFICATION, RowBinding.EVENT_TYPE),
    MandatoryEnvelopeField("timestamp", FieldShape.TOKEN, PRESENT_ON_VERIFICATION, RowBinding.TIMESTAMP),
    MandatoryEnvelopeField("project_id", FieldShape.TOKEN, PRESENT_ON_VERIFICATION),
    MandatoryEnvelopeField("document_id", FieldShape.TOKEN, PRESENT_ON_VERIFICATION),
    MandatoryEnvelopeField("operation", FieldShape.TOKEN, CANONICAL_AT_BOTH),
    MandatoryEnvelopeField("operation_id", FieldShape.TOKEN, CANONICAL_AT_BOTH),
    MandatoryEnvelopeField("content_hash", FieldShape.TOKEN, CANONICAL_AT_BOTH),
    MandatoryEnvelopeField("merge_policy", FieldShape.TOKEN, CANONICAL_AT_BOTH),
    MandatoryEnvelopeField("merge_policy_version", FieldShape.TOKEN, CANONICAL_AT_BOTH),
    MandatoryEnvelopeField("causal_schema_version", FieldShape.SCHEMA_CONSTANT),
    MandatoryEnvelopeField("schema_version", FieldShape.SCHEMA_CONSTANT),
    MandatoryEnvelopeField("base_version_id", FieldShape.VERSION_POINTER, PRESENT_ON_VERIFICATION),
    MandatoryEnvelopeField("resulting_version_id", FieldShape.VERSION_POINTER, PRESENT_ON_VERIFICATION),
    MandatoryEnvelopeField("parent_version_ids", FieldShape.TOKEN_LIST, PRESENT_ON_VERIFICATION),
    MandatoryEnvelopeField("causal_parent_event_ids", FieldShape.TOKEN_LIST, PRESENT_ON_VERIFICATION),
)
for _spec in MANDATORY_ENVELOPE_FIELDS:
    if (_spec.tokens is None) != (_spec.shape is FieldShape.SCHEMA_CONSTANT):
        raise RuntimeError(f"mandatory envelope field {_spec.name} has no token rule for its shape")
    if _spec.row_binding is not None and _spec.shape is not FieldShape.TOKEN:
        raise RuntimeError(f"mandatory envelope field {_spec.name} binds a row value but is not a token")
del _spec

# Ancestry lists whose entries must be distinct, in check order, with the
# wording admission reports and the strictnesses that enforce it.  The version
# list is distinct at admission only; the graph traversal's version-ancestry
# rule checks it again for verified histories.
DISTINCT_ANCESTRY_FIELDS: tuple[tuple[str, str, frozenset[FieldStrictness]], ...] = (
    (
        "causal_parent_event_ids",
        "causal parent event IDs",
        frozenset({FieldStrictness.ADMISSION, FieldStrictness.VERIFICATION}),
    ),
    ("parent_version_ids", "parent version IDs", frozenset({FieldStrictness.ADMISSION})),
)

# A legacy migrated root's root status is attested by the legacy-attestation
# layer; only the verifier's field repeat exempts it from the root rule.
LEGACY_ROOT_EXEMPT_AT = frozenset({FieldStrictness.VERIFICATION})

PARENT_HASH_TOKENS = PRESENT_ON_VERIFICATION

LIFECYCLE_ANCESTRY_EVENT_TYPES = (
    "document.renamed",
    "document.trashed",
    "document.restored",
    "document.deleted",
    "document.permanently_deleted",
)

RENAME_FIELDS = ("original_label", "new_label", "old_id", "new_id")
RENAME_FIELD_TOKENS = PRESENT_ON_VERIFICATION
RENAME_FIELD_EVENT_TYPES: Mapping[FieldStrictness, tuple[str, ...]] = {
    FieldStrictness.ADMISSION: ("document.renamed",),
    FieldStrictness.VERIFICATION: ("document.renamed", "document.rename_compensated"),
}


@dataclass(frozen=True)
class EnvelopeFieldVocabulary:
    """The store's closed mutation vocabulary the field rules read."""

    canonical_event_types: frozenset[str]
    allowed_operations: Mapping[str, frozenset[str]]
    schema_version: str


class EnvelopeFieldRule(Enum):
    DISCRIMINATOR = "discriminator"
    FIELD_INVALID = "field_invalid"
    ROW_BINDING_MISMATCH = "row_binding_mismatch"
    EVENT_TYPE_NOT_CANONICAL = "event_type_not_canonical"
    EVENT_TYPE_UNSUPPORTED = "event_type_unsupported"
    OPERATION_NOT_ALLOWED = "operation_not_allowed"
    SCHEMA_VERSION = "schema_version"
    VERSION_POINTER_MISSING = "version_pointer_missing"
    VERSION_POINTER_INVALID = "version_pointer_invalid"
    ANCESTRY_LIST_INVALID = "ancestry_list_invalid"
    DUPLICATE_ANCESTRY = "duplicate_ancestry"
    MERGE_PARENT_COUNT = "merge_parent_count"
    SINGLE_PARENT_COUNT = "single_parent_count"
    ROOT_DECLARES_ANCESTRY = "root_declares_ancestry"
    PARENT_HASHES_INVALID = "parent_hashes_invalid"
    PARENT_HASH_KEYS = "parent_hash_keys"
    PARENT_HASH_INVALID = "parent_hash_invalid"
    LIFECYCLE_ANCESTRY = "lifecycle_ancestry"
    RENAME_FIELD_INVALID = "rename_field_invalid"


@dataclass(frozen=True)
class EnvelopeFieldDefect:
    """The first mandatory-field rule a payload breaks, with admission's message."""

    rule: EnvelopeFieldRule
    field: str | None
    message: str


def _token_rule(spec: MandatoryEnvelopeField, strictness: FieldStrictness) -> TokenRule:
    tokens = spec.tokens
    if tokens is None:  # excluded for every non-schema field at import
        raise TypeError(f"mandatory envelope field {spec.name} has no token rule")
    return tokens.at(strictness)


def _row_binding_holds(
    value: str,
    binding: RowBinding,
    strictness: FieldStrictness,
    *,
    event_id: Any,
    event_type: Any,
    timestamp: Any,
) -> bool:
    expected = {
        RowBinding.EVENT_ID: event_id,
        RowBinding.EVENT_TYPE: event_type,
        RowBinding.TIMESTAMP: timestamp,
    }[binding]
    if strictness is FieldStrictness.ADMISSION:
        return value == expected
    if binding is RowBinding.EVENT_ID:
        return value.strip() == expected
    return value.strip() == str(expected).strip()


def mandatory_envelope_field_defect(
    payload: Mapping[str, Any],
    *,
    event_id: Any,
    event_type: Any,
    timestamp: Any,
    strictness: FieldStrictness,
    vocabulary: EnvelopeFieldVocabulary,
) -> EnvelopeFieldDefect | None:
    """Return the first mandatory-field defect of ``payload``, or None.

    ``event_id``, ``event_type`` and ``timestamp`` are the stored row values
    the payload must repeat.  Checks run in the order the module docstring
    lists; the first defect is returned with the message admission raises.
    """

    def defect(rule: EnvelopeFieldRule, field: str | None, message: str) -> EnvelopeFieldDefect:
        return EnvelopeFieldDefect(rule=rule, field=field, message=message)

    if payload.get(CANONICAL_STORAGE_MUTATION_DISCRIMINATOR) is not True:
        return defect(
            EnvelopeFieldRule.DISCRIMINATOR,
            CANONICAL_STORAGE_MUTATION_DISCRIMINATOR,
            "canonical mutation discriminator missing or false",
        )

    for spec in MANDATORY_ENVELOPE_FIELDS:
        if spec.shape is not FieldShape.TOKEN:
            continue
        value = payload.get(spec.name)
        if not token_satisfies(value, _token_rule(spec, strictness)):
            return defect(
                EnvelopeFieldRule.FIELD_INVALID, spec.name, f"mutation payload missing or invalid {spec.name}"
            )
        if spec.row_binding is not None and not _row_binding_holds(
            value,
            spec.row_binding,
            strictness,
            event_id=event_id,
            event_type=event_type,
            timestamp=timestamp,
        ):
            return defect(
                EnvelopeFieldRule.ROW_BINDING_MISMATCH,
                spec.name,
                f"mutation payload {spec.name} does not match envelope",
            )

    if strictness is FieldStrictness.VERIFICATION and payload["event_type"] not in vocabulary.canonical_event_types:
        return defect(
            EnvelopeFieldRule.EVENT_TYPE_NOT_CANONICAL,
            "event_type",
            f"mutation payload event_type is not canonical: {payload['event_type']!r}",
        )

    allowed_ops = vocabulary.allowed_operations.get(str(event_type))
    if allowed_ops is None:
        return defect(
            EnvelopeFieldRule.EVENT_TYPE_UNSUPPORTED,
            None,
            f"unsupported canonical mutation event type: {event_type!r}",
        )
    op_val = payload.get("operation")
    if op_val not in allowed_ops:
        return defect(
            EnvelopeFieldRule.OPERATION_NOT_ALLOWED,
            "operation",
            f"operation '{op_val}' is not allowed for event type '{event_type}'",
        )

    for spec in MANDATORY_ENVELOPE_FIELDS:
        if spec.shape is not FieldShape.SCHEMA_CONSTANT:
            continue
        if payload.get(spec.name) != vocabulary.schema_version:
            return defect(
                EnvelopeFieldRule.SCHEMA_VERSION, spec.name, f"invalid {spec.name}: {payload.get(spec.name)}"
            )

    for spec in MANDATORY_ENVELOPE_FIELDS:
        if spec.shape is not FieldShape.VERSION_POINTER:
            continue
        if spec.name not in payload:
            return defect(EnvelopeFieldRule.VERSION_POINTER_MISSING, spec.name, f"mutation payload missing {spec.name}")
        value = payload[spec.name]
        if value is not None and not token_satisfies(value, _token_rule(spec, strictness)):
            return defect(
                EnvelopeFieldRule.VERSION_POINTER_INVALID, spec.name, f"mutation payload has invalid {spec.name}"
            )

    for spec in MANDATORY_ENVELOPE_FIELDS:
        if spec.shape is not FieldShape.TOKEN_LIST:
            continue
        value = payload.get(spec.name)
        rule = _token_rule(spec, strictness)
        if not isinstance(value, list) or any(not token_satisfies(v, rule) for v in value):
            return defect(
                EnvelopeFieldRule.ANCESTRY_LIST_INVALID, spec.name, f"mutation payload has invalid {spec.name}"
            )

    for name, wording, enforced_at in DISTINCT_ANCESTRY_FIELDS:
        if strictness in enforced_at and len(set(payload[name])) != len(payload[name]):
            return defect(EnvelopeFieldRule.DUPLICATE_ANCESTRY, name, f"mutation payload has duplicate {wording}")

    causal_parents = payload["causal_parent_event_ids"]
    parent_versions = payload["parent_version_ids"]
    operation = payload["operation"]
    if operation == "merge":
        if len(causal_parents) < 2:
            return defect(
                EnvelopeFieldRule.MERGE_PARENT_COUNT,
                "causal_parent_event_ids",
                "merge mutation payload requires at least 2 causal parent events",
            )
        if len(parent_versions) < 2:
            return defect(
                EnvelopeFieldRule.MERGE_PARENT_COUNT,
                "parent_version_ids",
                "merge mutation payload requires at least 2 parent versions",
            )
    else:
        if len(causal_parents) > 1:
            return defect(
                EnvelopeFieldRule.SINGLE_PARENT_COUNT,
                "causal_parent_event_ids",
                f"operation '{operation}' cannot have multiple causal parents; "
                f"only 'merge' operations can join concurrent heads",
            )
        if len(parent_versions) > 1:
            return defect(
                EnvelopeFieldRule.SINGLE_PARENT_COUNT,
                "parent_version_ids",
                f"operation '{operation}' cannot have multiple parent versions; "
                f"only 'merge' operations can join concurrent heads",
            )

    legacy_exempt = strictness in LEGACY_ROOT_EXEMPT_AT and bool(payload.get("legacy_migrated_root"))
    if not causal_parents and not legacy_exempt:
        if parent_versions:
            return defect(
                EnvelopeFieldRule.ROOT_DECLARES_ANCESTRY,
                "parent_version_ids",
                "root mutation payload must not declare parent version IDs",
            )
        if payload["base_version_id"] is not None:
            return defect(
                EnvelopeFieldRule.ROOT_DECLARES_ANCESTRY,
                "base_version_id",
                "root mutation payload must not declare base_version_id",
            )

    parent_hashes = payload.get("causal_parent_hashes")
    if not isinstance(parent_hashes, dict):
        return defect(
            EnvelopeFieldRule.PARENT_HASHES_INVALID,
            "causal_parent_hashes",
            "mutation payload has invalid causal_parent_hashes",
        )
    if set(parent_hashes) != set(causal_parents):
        return defect(
            EnvelopeFieldRule.PARENT_HASH_KEYS,
            "causal_parent_hashes",
            "mutation payload causal parent hashes do not match parent IDs",
        )
    hash_rule = PARENT_HASH_TOKENS.at(strictness)
    for parent_id in causal_parents:
        if not token_satisfies(parent_hashes.get(parent_id), hash_rule):
            return defect(
                EnvelopeFieldRule.PARENT_HASH_INVALID,
                "causal_parent_hashes",
                f"mutation payload missing causal parent hash for {parent_id}",
            )

    if strictness is FieldStrictness.ADMISSION and event_type in LIFECYCLE_ANCESTRY_EVENT_TYPES:
        if causal_parents:
            base_ver = payload.get("base_version_id")
            if not base_ver and not parent_versions:
                return defect(
                    EnvelopeFieldRule.LIFECYCLE_ANCESTRY,
                    None,
                    f"lifecycle mutation event '{event_type}' requires valid version ancestry",
                )

    if event_type in RENAME_FIELD_EVENT_TYPES[strictness]:
        rename_rule = RENAME_FIELD_TOKENS.at(strictness)
        for field in RENAME_FIELDS:
            if not token_satisfies(payload.get(field), rename_rule):
                return defect(
                    EnvelopeFieldRule.RENAME_FIELD_INVALID, field, f"mutation payload missing or invalid {field}"
                )

    return None
