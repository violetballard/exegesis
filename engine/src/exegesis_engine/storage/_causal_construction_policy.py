"""Semantic field policy for causal envelope construction.

``TrustStoreDB._enrich_causal_envelope`` turns a fresh mutation's payload and
mutation metadata into its self-describing causal envelope.  Every envelope
field has a request source (the caller's payload or metadata, or a store
method argument), an omission rule (what counts as "not supplied") and a
derivation the store applies when the caller does not supply it.  Those rules
used to be spread through one long method; this module names them, keeps the
pure ones, and leaves the store only the steps that need its connection
(version and event lookups, parent verification, the hybrid logical clock).

This is a construction layer only.  It authenticates nothing and persists
nothing: the store still verifies every causal parent's envelope and computes
the event hash over the finished payload.  ``CONSTRUCTION_POLICY_REVISION``
names the revision of the rules below in code; it is never written into an
envelope, so no stored or signed byte depends on it.

Input vocabulary
----------------

``argument``
    A value the mutation path passes to ``_enrich_causal_envelope`` directly
    (``document_id``, ``version_id``, ``content_hash``, ``operation``,
    ``operation_id_key``).
``payload``
    The event payload being constructed (it is the envelope; the store writes
    every resolved field back into it).
``metadata``
    The caller's mutation metadata, when it is a dict.  The store writes the
    resolved operation id aliases, resulting version, merge policy and event
    id back into it.
``derived``
    A value the store computes when the field is omitted; see the
    ``when_omitted`` column.

Omission rules
--------------

``non_none``
    Supplied when the key is present with a non-``None`` value; the payload is
    consulted before the metadata, and a ``None`` falls through to the next
    source.  A supplied value is then validated, never coerced from a wrong
    type.  :class:`RequestedField` records which source supplied it.
``truthy``
    Supplied when the value is truthy (``or`` chains), so an empty value falls
    through.  Operation ids are type- and blank-checked across every candidate
    key before this resolution, so for them the two rules coincide.
``every_declaration``
    Every non-``None`` declaration in either source is validated; nothing is
    taken from the caller.
``store``
    The caller's value is ignored and overwritten.
``required``
    The argument must be a non-blank string.

Fields, in construction order (first refusal raises)
----------------------------------------------------

See ``CONSTRUCTION_FIELD_POLICY``; each row is ``(step, key, sources in
precedence order, omission rule, when omitted)``.  Two metadata-only hints
also steer derivation: a metadata ``base_version_id`` or
``parent_version_ids`` selects which stored events become the causal parents
when the caller names none (the payload copies of those keys do not).

Operation-specific rules
------------------------

* The operation must be one the event type allows
  (``resolve_operation``).
* Lifecycle event types (rename, trash, restore, delete, permanent delete)
  need non-empty causal parents once the document has audit history or the
  caller named parents, and version ancestry once it has version history or
  the caller named a base or parent versions (``check_lifecycle_ancestry``).
* Only ``merge`` may join several causal parents or parent versions and it
  needs at least two of each, matching the parents' resulting versions; a
  single parent's declared version must match its resulting version; a root
  carries no parent versions and no base (``check_parent_shape``).
* A non-human envelope carries no human-only identity field
  (``check_actor_identity_fields``).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, fields
from typing import Any, Callable, Iterable, Mapping, NamedTuple

CONSTRUCTION_POLICY_REVISION = 1

PAYLOAD = "payload"
METADATA = "metadata"
OMITTED = "omitted"

DEFAULT_MERGE_POLICY_VERSION = "v1"
MULTI_PARENT_MERGE_POLICY = "multi_parent_merge"

LIFECYCLE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "document.renamed",
        "document.trashed",
        "document.restored",
        "document.deleted",
        "document.permanently_deleted",
    }
)

SCHEMA_VERSION_KEYS: tuple[str, ...] = ("causal_schema_version", "schema_version")


class ConstructionFieldRule(NamedTuple):
    """One envelope field: where a caller may supply it and what replaces it when omitted."""

    step: int
    key: str
    sources: tuple[str, ...]
    omission: str  # "non_none", "truthy", "every_declaration", "store" or "required"
    when_omitted: str


CONSTRUCTION_FIELD_POLICY: tuple[ConstructionFieldRule, ...] = (
    ConstructionFieldRule(1, "project_id", (), "store", "the store's project id"),
    ConstructionFieldRule(2, "document_id", ("argument",), "required", "refused"),
    ConstructionFieldRule(
        3, "operation", (PAYLOAD, METADATA), "truthy", "the operation argument"
    ),
    ConstructionFieldRule(
        4,
        "operation_id",
        (
            "payload operation_id",
            "metadata operation_id",
            "metadata operation_id_key",
            "payload operation_id_key",
            "payload, then metadata, per specialized alias",
        ),
        "truthy",
        "generated '<operation prefix>-<12 hex>'",
    ),
    ConstructionFieldRule(
        5,
        "base_version_id",
        (PAYLOAD, METADATA),
        "non_none",
        "None for an explicit root marker, else the latest stored version",
    ),
    ConstructionFieldRule(
        6,
        "resulting_version_id",
        (PAYLOAD, METADATA),
        "non_none",
        "the version_id argument, else the base; a supplied value must equal it",
    ),
    ConstructionFieldRule(
        7,
        "parent_version_ids",
        (PAYLOAD, METADATA),
        "non_none",
        "[base] or []; then the causal parents' resulting versions, sorted",
    ),
    ConstructionFieldRule(
        8,
        "causal_parent_event_ids",
        (PAYLOAD, METADATA),
        "non_none",
        "the event of a metadata base, else of metadata parent versions, else the document heads",
    ),
    ConstructionFieldRule(
        9,
        "causal_parent_hashes",
        (PAYLOAD, METADATA),
        "non_none",
        "each causal parent's stored event_hash",
    ),
    ConstructionFieldRule(
        10,
        "causal_schema_version",
        (PAYLOAD, METADATA),
        "every_declaration",
        "the causal envelope schema version",
    ),
    ConstructionFieldRule(
        10,
        "schema_version",
        (PAYLOAD, METADATA),
        "every_declaration",
        "the causal envelope schema version",
    ),
    ConstructionFieldRule(
        11,
        "merge_policy",
        (PAYLOAD, METADATA),
        "non_none",
        "multi_parent_merge for several parents, else the default merge policy",
    ),
    ConstructionFieldRule(
        11, "merge_policy_version", (PAYLOAD, METADATA), "non_none", "v1"
    ),
    ConstructionFieldRule(
        12, "content_hash", ("argument", PAYLOAD), "truthy", "sha256 of empty bytes"
    ),
    ConstructionFieldRule(13, "event_id", (PAYLOAD, METADATA), "non_none", "a random uuid4"),
)


@dataclass(frozen=True)
class RequestedField:
    """A caller-supplied envelope input, or the record that the caller omitted it."""

    key: str
    source: str  # PAYLOAD, METADATA or OMITTED
    value: Any = None

    @property
    def supplied(self) -> bool:
        return self.source != OMITTED


def request_field(
    payload: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    key: str,
    *,
    sources: tuple[str, ...] = (PAYLOAD, METADATA),
) -> RequestedField:
    """Resolve a ``non_none`` field: the first source holding a non-``None`` value."""
    for source in sources:
        container = payload if source == PAYLOAD else metadata
        if isinstance(container, dict) and key in container and container[key] is not None:
            return RequestedField(key, source, container[key])
    return RequestedField(key, OMITTED)


@dataclass(frozen=True)
class CausalConstructionRequest:
    """The caller-supplied ancestry and policy inputs, read once before derivation.

    Every field is a ``non_none`` input from ``CONSTRUCTION_FIELD_POLICY``
    except the two metadata-only derivation hints at the end.
    """

    base_version_id: RequestedField
    resulting_version_id: RequestedField
    parent_version_ids: RequestedField
    causal_parent_event_ids: RequestedField
    causal_parent_hashes: RequestedField
    merge_policy: RequestedField
    merge_policy_version: RequestedField
    event_id: RequestedField
    metadata_base_version_id: RequestedField
    metadata_parent_version_ids: RequestedField

    @classmethod
    def read(
        cls, payload: Mapping[str, Any], metadata: Mapping[str, Any] | None
    ) -> "CausalConstructionRequest":
        values: dict[str, RequestedField] = {
            rule.key: request_field(payload, metadata, rule.key)
            for rule in CONSTRUCTION_FIELD_POLICY
            if rule.omission == "non_none"
        }
        values["metadata_base_version_id"] = request_field(
            payload, metadata, "base_version_id", sources=(METADATA,)
        )
        values["metadata_parent_version_ids"] = request_field(
            payload, metadata, "parent_version_ids", sources=(METADATA,)
        )
        return cls(**values)


def request_field_names() -> tuple[str, ...]:
    return tuple(f.name for f in fields(CausalConstructionRequest))


# --- 3. Operation -----------------------------------------------------------


def caller_operation(payload: Mapping[str, Any], metadata: Mapping[str, Any] | None) -> Any:
    """The caller's operation (``truthy``: an empty payload value falls through)."""
    return payload.get("operation") or (metadata.get("operation") if isinstance(metadata, dict) else None)


def _operation_refusal(shown: Any, operation: str, event_type: str) -> ValueError:
    if operation == "write":
        return ValueError(
            f"operation '{shown}' is not a valid write operation; "
            f"not allowed for event type '{event_type}'"
        )
    return ValueError(
        f"operation '{shown}' conflicts with operation '{operation}'; "
        f"not allowed for event type '{event_type}'"
    )


def resolve_operation(
    *,
    event_type: str,
    allowed_operations: frozenset[str],
    caller_op: Any,
    operation: str,
) -> str:
    """Return the envelope operation: the caller's if allowed for the event type, else the argument's."""
    if caller_op is not None:
        if not isinstance(caller_op, str) or not caller_op.strip():
            raise _operation_refusal(caller_op, operation, event_type)
        caller_op_str = str(caller_op).strip()
        if caller_op_str not in allowed_operations:
            raise _operation_refusal(caller_op_str, operation, event_type)
        op = caller_op_str
    else:
        op = operation
    if op not in allowed_operations:
        raise _operation_refusal(op, operation, event_type)
    return str(op).strip()


# --- 4. Operation id --------------------------------------------------------


def check_operation_id_candidates(
    payload: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    *,
    operation_id_key: str | None,
    specialized_keys: Iterable[str],
) -> None:
    """Refuse a non-string or blank operation id under any candidate key, in either source."""
    candidates = ["operation_id"]
    if operation_id_key:
        candidates.append(operation_id_key)
    candidates.extend(specialized_keys)
    for k in candidates:
        for src in (payload, metadata if isinstance(metadata, dict) else {}):
            if k in src:
                v = src[k]
                if v is not None:
                    if not isinstance(v, str) or isinstance(v, bool):
                        raise TypeError(f"operation_id must be a string, got {type(v).__name__}")
                    if not v.strip():
                        raise ValueError(f"mutation payload has invalid operation_id: '{v}'")


def requested_operation_id(
    payload: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    *,
    operation_id_key: str | None,
    specialized_keys: Iterable[str],
) -> Any:
    """The caller's operation id, in source precedence order (``truthy``); ``None`` when omitted."""
    md = isinstance(metadata, dict)
    op_id = (
        payload.get("operation_id")
        or (metadata.get("operation_id") if md else None)  # type: ignore[union-attr]
        or (metadata.get(operation_id_key) if operation_id_key and md else None)  # type: ignore[union-attr]
        or (payload.get(operation_id_key) if operation_id_key else None)
    )
    if not op_id:
        for alt_key in specialized_keys:
            if payload.get(alt_key):
                op_id = payload[alt_key]
                break
            if md and metadata.get(alt_key):  # type: ignore[union-attr]
                op_id = metadata[alt_key]  # type: ignore[index]
                break
    return op_id


def bind_operation_id(
    payload: dict[str, Any],
    metadata: dict[str, Any] | None,
    op_id: str,
    *,
    operation_id_key: str | None,
    specialized_keys: Iterable[str],
) -> None:
    """Write the resolved operation id into the envelope and every alias the caller used."""
    specialized = tuple(specialized_keys)
    payload["operation_id"] = op_id
    if operation_id_key and operation_id_key in payload:
        payload[operation_id_key] = op_id
    for alt_key in specialized:
        if alt_key in payload:
            payload[alt_key] = op_id
    if isinstance(metadata, dict):
        if "operation_id" in metadata:
            metadata["operation_id"] = op_id
        if operation_id_key and operation_id_key in metadata:
            metadata[operation_id_key] = op_id
        for alt_key in specialized:
            if alt_key in metadata:
                metadata[alt_key] = op_id


# --- 5-7. Version ids -------------------------------------------------------


def explicit_root_requested(payload: Mapping[str, Any], metadata: Mapping[str, Any] | None) -> bool:
    """Whether the caller marked the mutation as having no base (consulted only when no base is supplied)."""
    return (
        isinstance(metadata, dict)
        and (
            ("base_version_id" in metadata and metadata.get("base_version_id") is None)
            or metadata.get("parent_version_ids") == []
            or metadata.get("causal_parent_event_ids") == []
        )
    ) or payload.get("parent_version_ids") == [] or payload.get("causal_parent_event_ids") == []


def check_version_id_shape(value: Any, key: str) -> str:
    """Return a supplied version id stripped, refusing a non-string or blank one."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"mutation payload has invalid {key}")
    return value.strip()


def normalize_parent_version_ids(raw: Any) -> list[str]:
    """Validate a supplied parent version list, keeping its order."""
    if not isinstance(raw, list):
        raise ValueError("parent_version_ids must be a list")
    p_vers = []
    for pv in raw:
        if not isinstance(pv, str) or not pv.strip():
            raise ValueError("parent_version_ids contains invalid version id")
        p_vers.append(str(pv).strip())
    if len(set(p_vers)) != len(p_vers):
        raise ValueError("mutation payload has duplicate parent version IDs")
    return p_vers


# --- 8-9. Causal parents and their hashes -----------------------------------


def normalize_causal_parent_ids(raw: Any, canonical_event_id: Callable[[str], str]) -> list[str]:
    """Validate a supplied causal parent list, keeping its order.

    ``canonical_event_id`` keeps an id the store already holds and sanitizes
    any other; it runs per entry, in order, interleaved with validation.
    """
    if not isinstance(raw, list):
        raise ValueError("causal_parent_event_ids must be a list")
    causal_parents = []
    for peid in raw:
        if not isinstance(peid, str) or not peid.strip():
            raise ValueError("mutation payload has invalid causal_parent_event_ids")
        causal_parents.append(canonical_event_id(str(peid).strip()))
    check_unique_causal_parents(causal_parents)
    return causal_parents


def check_unique_causal_parents(causal_parents: list[str]) -> None:
    if len(set(causal_parents)) != len(causal_parents):
        raise ValueError("mutation payload has duplicate causal parent event IDs")


def normalize_supplied_parent_hashes(
    raw: Any,
    causal_parents: list[str],
    canonical_event_id: Callable[[str], str],
) -> dict[str, str]:
    """Validate supplied parent hashes and require exactly the causal parents as keys."""
    if not isinstance(raw, dict):
        raise ValueError("mutation payload has invalid causal_parent_hashes")
    supplied: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
            raise ValueError("mutation payload has invalid causal_parent_hashes")
        supplied[canonical_event_id(str(k).strip())] = str(v).strip()
    if set(supplied.keys()) != set(causal_parents):
        raise ValueError("mutation payload causal parent hashes do not match parent IDs")
    return supplied


def parent_resulting_versions(parent_payloads: Iterable[Mapping[str, Any]]) -> set[str]:
    """The resulting version each verified causal parent produced."""
    resulting = set()
    for p_pl in parent_payloads:
        p_rv = p_pl.get("resulting_version_id") or p_pl.get("version_id")
        if p_rv and isinstance(p_rv, str) and p_rv.strip():
            resulting.add(str(p_rv).strip())
    return resulting


def derived_parent_versions(
    provisional: list[str],
    parent_resulting: set[str],
    causal_parents: list[str],
) -> list[str]:
    """Parent versions when the caller named none: the parents' resulting versions, sorted."""
    if parent_resulting:
        return sorted(parent_resulting)
    if len(causal_parents) == 0:
        return []
    return provisional


# --- Operation-specific ancestry rules --------------------------------------


def check_lifecycle_ancestry(
    event_type: str,
    *,
    has_audit_history: bool,
    parents_requested: bool,
    causal_parents: list[str],
    has_version_history: bool,
    parent_versions_requested: bool,
    metadata_base_requested: bool,
    base_version_id: Any,
    parent_version_ids: Any,
) -> None:
    """A lifecycle mutation of a document with history must name where it comes from."""
    if event_type not in LIFECYCLE_EVENT_TYPES:
        return
    if has_audit_history or parents_requested:
        if not causal_parents:
            raise ValueError(
                f"lifecycle mutation event '{event_type}' requires non-empty causal_parent_event_ids"
            )
    if has_version_history or parent_versions_requested or metadata_base_requested:
        if not base_version_id and (not parent_version_ids or len(parent_version_ids) == 0):
            raise ValueError(
                f"lifecycle mutation event '{event_type}' requires valid version ancestry"
            )


def check_parent_shape(
    operation: str,
    *,
    causal_parents: list[str],
    parent_version_ids: list[str],
    parent_resulting: set[str],
    base_version_id: Any,
) -> None:
    """Merge, single-parent and root rules between causal parents and parent versions."""
    declared_pvids = set(parent_version_ids)
    if len(declared_pvids) != len(parent_version_ids):
        raise ValueError("mutation payload has duplicate parent version IDs")

    if operation == "merge":
        if len(causal_parents) < 2:
            raise ValueError(
                f"merge operation requires at least 2 causal parent events, got {len(causal_parents)}"
            )
        if len(declared_pvids) < 2:
            raise ValueError(
                f"merge operation requires at least 2 parent versions, got {len(declared_pvids)}"
            )
    else:
        if len(causal_parents) > 1 or len(declared_pvids) > 1:
            raise ValueError(
                f"operation '{operation}' cannot have multiple causal parents or parent versions; "
                f"only 'merge' operations can join concurrent heads"
            )

    if len(causal_parents) >= 2 or len(declared_pvids) >= 2 or operation == "merge":
        if declared_pvids != parent_resulting:
            raise ValueError(
                f"mismatched causal parents and parent versions for merge: "
                f"parent_version_ids={sorted(declared_pvids)} vs "
                f"causal_parents_resulting_versions={sorted(parent_resulting)}"
            )
    elif len(causal_parents) == 1:
        if parent_resulting and declared_pvids != parent_resulting:
            raise ValueError(
                f"single parent mutation parent_version_ids {sorted(declared_pvids)} "
                f"does not match causal parent resulting version {sorted(parent_resulting)}"
            )
    elif len(causal_parents) == 0:
        if declared_pvids:
            raise ValueError(
                f"root mutation cannot have parent_version_ids: {sorted(declared_pvids)}"
            )
        if base_version_id is not None:
            raise ValueError(
                f"root mutation cannot have base_version_id: {base_version_id!r}"
            )


# --- 10-13. Schema, merge policy, content hash, event id --------------------


def check_schema_declarations(
    payload: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    schema_version: str,
) -> None:
    """Refuse any declared schema version other than the store's, key by key, payload first."""
    for key in SCHEMA_VERSION_KEYS:
        val_in_payload = payload.get(key)
        if val_in_payload is not None and val_in_payload != schema_version:
            raise ValueError(f"invalid {key}: {val_in_payload!r}")
        if isinstance(metadata, dict) and key in metadata and metadata[key] is not None:
            val_in_meta = metadata[key]
            if val_in_meta != schema_version:
                raise ValueError(f"invalid {key}: {val_in_meta!r}")


def requested_policy_string(field: RequestedField) -> str | None:
    """Return a supplied merge policy (or version) stripped; refuse a non-string or blank one."""
    if not field.supplied:
        return None
    value = field.value
    if not isinstance(value, str) or isinstance(value, bool) or not value.strip():
        raise ValueError(f"mutation payload has invalid {field.key}")
    return value.strip()


def default_merge_policy(
    causal_parents: list[str], parent_version_ids: list[str], default_policy: str
) -> str:
    return MULTI_PARENT_MERGE_POLICY if (len(causal_parents) > 1 or len(parent_version_ids) > 1) else default_policy


def constructed_content_hash(content_hash: Any, payload: Mapping[str, Any]) -> str:
    """The argument hash, else the payload's, else the hash of empty content (``truthy``)."""
    if content_hash:
        return str(content_hash).strip()
    if "content_hash" not in payload or not payload["content_hash"]:
        return hashlib.sha256(b"").hexdigest()
    return str(payload["content_hash"]).strip()


def check_event_id_shape(value: Any) -> None:
    if not isinstance(value, str) or isinstance(value, bool) or not value.strip():
        raise ValueError("mutation payload has invalid event_id")


def check_actor_identity_fields(
    payload: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    human_only_fields: Iterable[str],
) -> None:
    """A non-human envelope (or its metadata) must not carry a human-only identity field."""
    actor_kind = payload.get("actor_kind")
    origin_actor_kind = payload.get("origin_actor_kind")
    if actor_kind != "human" or origin_actor_kind != "human":
        if actor_kind == "human" or origin_actor_kind == "human":
            raise ValueError("human mutation must have human actor_kind and origin_actor_kind")
        for h_field in human_only_fields:
            if payload.get(h_field) is not None:
                raise ValueError(f"non-human mutation payload must not contain human identity field '{h_field}'")
            if isinstance(metadata, dict) and metadata.get(h_field) is not None:
                raise ValueError(f"non-human mutation metadata must not contain human identity field '{h_field}'")
