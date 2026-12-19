"""Semantic field policy for operation-id replay comparison.

A mutation that carries an ``operation_id`` already bound to an applied,
envelope-verified mutation is a replay.  ``TrustStoreDB`` admits it only if
the retry's state-affecting and provenance-bearing inputs agree with the
prior mutation's payload.  The comparison used to be one long inline method
in which every field group repeated its own metadata/payload lookup, string
coercion and omission rule.  This module names those rules so a field can be
read, or added, in one place.

This is a comparison layer only.  It never authenticates anything: the store
verifies the prior event's causal envelope before calling here, and the
signing-key check below compares a fingerprint, which is not a signature
check.  Nothing here is persisted and no signed byte changes.

Input vocabulary
----------------

``prior``
    The prior mutation's decoded payload.
``argument``
    A keyword argument the caller passed to the store method directly
    (``content``, ``item_type``, ``source_path`` and so on).
``metadata``
    The caller's mutation metadata.  The store works on a copy
    (``meta_dict``) because it may fill derived fields into it; the caller's
    dict is never changed.
``payload``
    The event payload being built for this retry (``event_payload``).
``derived``
    A value the store fills into the metadata copy before a later group is
    compared: the implicit device authorization (when the prior payload was
    bound implicitly and the retry names no identity) and the producing
    model-run/proposal reconciliation.  Both need the connection and stay in
    the store.

``omitted`` means the key is absent *or* its value is ``None``: an explicit
``None`` is treated exactly like an omitted key everywhere except the two
places marked "key presence" below.  That merge is long-standing behaviour
and is kept on purpose; separating them would change which retries are
admitted.

Field groups, in comparison order (first conflict raises ``ValueError``)
----------------------------------------------------------------------

====  ===========================  =====================  ===================  ===========================
step  field(s)                     request sources        comparison           when the retry omits it
                                   (first wins)
====  ===========================  =====================  ===================  ===========================
1     document identity            argument (store)       store identity rule  n/a
2     operation                    argument               exact                n/a
3     event_type                   argument, metadata     stripped str; only   accepted
                                                          when both sides set
4     resulting_version_id         metadata               stripped str vs      accepted
                                                          prior resulting, then
                                                          version_id; only
                                                          when prior non-empty
5     content_hash                 sha256(argument        exact; only when     accepted
                                   content), argument     both sides set
                                   hash, metadata hash
6     label (write only)           argument requested,    see                  rejected unless prior label
                                   argument effective,    ``check_write_label``  equals the document id
                                   then metadata
7     rename target (rename only)  argument path/label    see                  accepted
                                                          ``check_rename_target``
8     item_type                    argument, metadata     stripped str; only   accepted
                                                          when both sides set
9     ancestry/merge               metadata               per                  accepted (never required)
                                                          ``ANCESTRY_FIELD_POLICY``
10    implicit identity            derived                store resolution     n/a
11    attribution                  metadata (+ derived)   stripped str,        rejected when prior set
                                                          symmetric
12    provenance                   metadata, payload      stripped str,        rejected when prior set
                                                          symmetric
13    committed_by                 metadata, payload      stripped str,        rejected unless prior equals
                                                          symmetric            prior author_principal_id
14    origin kinds                 metadata, payload      stripped str; prior  rejected unless prior is
                                                          unset accepts any    ``"human"``
15    model origin (key presence)  metadata key only      must stay ``model``  rejected on a write
16    signing key fingerprint      metadata               short or hex         accepted
                                                          fingerprint; not
                                                          authentication
17    device_instance_id           metadata, payload      as provenance        rejected when prior set
18    reason                       metadata, payload      redacted request vs  rejected when prior set
                                                          stored (already
                                                          redacted) prior
19    payload fields + delete ids  payload (every key),   stripped str,        delete ids rejected when
                                   metadata delete ids    symmetric            prior set; a metadata
                                   (key presence)                              delete id that is ``None``
                                                                               counts as omitted
20    source_path                  argument, metadata,    coerced, stripped    rejected when prior set
                                   payload                str, symmetric
====  ===========================  =====================  ===================  ===========================

Ordered lists (parent version ids, causal parent event ids) are compared in
order, never as sets.  Steps 1, 10, 11 (reconciliation) and 16 stay in the
store because they need its connection or key material; everything else is
here, moved verbatim, with every message unchanged.

The causal envelope construction that a fresh (non-replayed) mutation goes
through has its own field policy in ``_causal_construction_policy``.

``REPLAY_POLICY_REVISION`` names the revision of the rules above in code.  It
is never persisted or signed; a test pins it together with the field tables,
so changing a rule means bumping it deliberately.
"""

from __future__ import annotations

import hashlib
from typing import Any, Callable, Mapping, NamedTuple

from exegesis_engine.storage._store_vocabulary import coerce_str as _coerce_str

REPLAY_POLICY_REVISION = 1


class AncestryFieldPolicy(NamedTuple):
    """One ancestry/merge field: compared only when the retry supplies it."""

    key: str
    comparison: str  # "scalar", "ordered_list" or "mapping"


ANCESTRY_FIELD_POLICY: tuple[AncestryFieldPolicy, ...] = (
    AncestryFieldPolicy("base_version_id", "scalar"),
    AncestryFieldPolicy("target_version_id", "scalar"),
    AncestryFieldPolicy("parent_version_ids", "ordered_list"),
    AncestryFieldPolicy("causal_parent_event_ids", "ordered_list"),
    AncestryFieldPolicy("causal_parent_hashes", "mapping"),
    AncestryFieldPolicy("merge_policy", "scalar"),
    AncestryFieldPolicy("merge_policy_version", "scalar"),
)

# Explicit identity fields: naming any of them (non-None, in metadata or the
# event payload) means the retry is not relying on implicit device binding.
EXPLICIT_IDENTITY_KEYS: tuple[tuple[str, ...], ...] = (
    ("author_principal_id",),
    ("device_instance_id",),
    ("authorization_id", "device_authorization_id"),
    ("committed_by",),
)

# Attribution is read from metadata only (after derivation), never from the
# event payload.
ATTRIBUTION_KEYS: tuple[str, ...] = (
    "proposal_id",
    "model_run_id",
    "model_id",
    "producing_model",
    "producing_model_id",
    "instruction_message_id",
    "instruction_hash",
    "instruction_message_hash",
    "source_run_id",
    "action_run_id",
)

PROVENANCE_KEYS: tuple[str, ...] = (
    "author_principal_id",
    "session_id",
    "initiated_by",
    "decision_actor",
    "is_restore",
    "restored_from_document_id",
    "restored_as_document_id",
    "restored_from_version_id",
    "restored_content_origin_actor",
)

# Fields a retry may omit only when the prior value was ``"human"``.
HUMAN_DEFAULT_ORIGIN_KEYS: tuple[str, ...] = (
    "content_origin_actor",
    "origin_actor_kind",
)

DELETE_PROVENANCE_KEYS: tuple[str, ...] = ("internal_id", "original_id", "trash_id")


def _supplied(source: Mapping[str, Any] | None, key: str) -> bool:
    return isinstance(source, dict) and key in source and source[key] is not None


def requested_value(
    meta_dict: Mapping[str, Any],
    event_payload: Mapping[str, Any] | None,
    key: str,
) -> tuple[bool, Any]:
    """Return ``(supplied, raw value)`` with metadata taking precedence over the payload."""
    if key in meta_dict and meta_dict[key] is not None:
        return True, meta_dict[key]
    if _supplied(event_payload, key):
        return True, event_payload[key]  # type: ignore[index]
    return False, None


def check_operation(prior: Mapping[str, Any], *, operation_id: str, requested_operation: str) -> None:
    prior_op = prior.get("operation")
    if prior_op != requested_operation:
        raise ValueError(
            f"operation_id '{operation_id}' is already bound to operation '{prior_op}', "
            f"conflicting with '{requested_operation}'"
        )


def check_event_type(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    requested_event_type: str | None,
    metadata: Mapping[str, Any] | None,
) -> None:
    prior_event_type = prior.get("event_type")
    effective_req_event_type = requested_event_type
    if effective_req_event_type is None and isinstance(metadata, dict):
        effective_req_event_type = metadata.get("event_type")
    if effective_req_event_type is not None and prior_event_type is not None:
        if str(prior_event_type).strip() != str(effective_req_event_type).strip():
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with event_type '{prior_event_type}', "
                f"conflicting with '{effective_req_event_type}'"
            )


def check_resulting_version(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    metadata: Mapping[str, Any] | None,
) -> None:
    if isinstance(metadata, dict) and metadata.get("resulting_version_id") is not None:
        req_rv = str(metadata["resulting_version_id"]).strip()
        prior_rv = str(prior.get("resulting_version_id") or prior.get("version_id") or "").strip()
        if prior_rv and req_rv != prior_rv:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with resulting_version_id '{prior_rv}', "
                f"conflicting with '{req_rv}'"
            )


def check_content(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    content: str | None,
    content_hash: str | None,
    metadata: Mapping[str, Any] | None,
) -> None:
    req_hash = None
    if content is not None:
        req_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if content_hash is not None and content_hash != req_hash:
            raise ValueError(
                f"operation_id '{operation_id}' supplied content_hash does not match content"
            )
    elif content_hash is not None:
        req_hash = content_hash
    elif isinstance(metadata, dict) and metadata.get("content_hash") is not None:
        req_hash = str(metadata["content_hash"]).strip()

    prior_hash = prior.get("content_hash")
    if prior_hash and req_hash and prior_hash != req_hash:
        raise ValueError(
            f"operation_id '{operation_id}' was previously used with different content"
        )


def check_write_label(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    document_id: str,
    effective_label: str | None,
    requested_label: str | None,
    metadata: Mapping[str, Any] | None,
) -> None:
    prior_label = prior.get("label")
    if prior_label is not None:
        if requested_label:
            if requested_label != prior_label:
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different label"
                )
        elif effective_label:
            if effective_label != prior_label and prior_label != document_id:
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different label"
                )
        else:
            if prior_label != document_id and (effective_label is None or effective_label != prior_label):
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different label"
                )
    if isinstance(metadata, dict) and "label" in metadata and metadata["label"] is not None:
        meta_label = str(metadata["label"]).strip()
        if prior_label is not None and meta_label != prior_label:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with different label"
            )


def check_rename_target(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    requested_label: str | None,
    new_relative_path: str | None,
    new_label: str | None,
) -> None:
    prior_new_id = prior.get("new_id")
    prior_new_label = prior.get("new_label")
    if new_relative_path and prior_new_id and new_relative_path != prior_new_id:
        raise ValueError(
            f"operation_id '{operation_id}' was previously used with different rename target"
        )
    target_label = new_label or (requested_label if requested_label else None)
    if target_label and prior_new_label and target_label != prior_new_label:
        raise ValueError(
            f"operation_id '{operation_id}' was previously used with different rename target"
        )
    if new_relative_path and prior_new_label and not target_label:
        if new_relative_path != prior_new_label:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with different rename target"
            )


def check_item_type(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    item_type: str | None,
    metadata: Mapping[str, Any] | None,
) -> None:
    effective_req_item_type = None
    if item_type is not None:
        effective_req_item_type = str(item_type).strip()
    elif isinstance(metadata, dict) and metadata.get("item_type") is not None:
        effective_req_item_type = str(metadata["item_type"]).strip()

    prior_item_type = prior.get("item_type")
    if prior_item_type is not None and effective_req_item_type is not None:
        if effective_req_item_type != prior_item_type:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with different item_type "
                f"('{prior_item_type}' vs '{effective_req_item_type}')"
            )


def check_ancestry(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    metadata: Mapping[str, Any] | None,
) -> None:
    """Compare each ancestry/merge field the retry supplies, in policy order."""
    if not isinstance(metadata, dict):
        return
    for policy in ANCESTRY_FIELD_POLICY:
        key = policy.key
        if key not in metadata or metadata[key] is None:
            continue
        if policy.comparison == "scalar":
            req = str(metadata[key]).strip()
            prior_value = str(prior.get(key)).strip() if prior.get(key) is not None else None
            if req != prior_value:
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different {key} "
                    f"('{prior_value}' vs '{req}')"
                )
        elif policy.comparison == "ordered_list":
            req_list = [str(x).strip() for x in metadata[key]]
            prior_list = [str(x).strip() for x in prior.get(key) or []]
            if req_list != prior_list:
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different {key}: "
                    f"expected {prior_list}, got {req_list}"
                )
        elif policy.comparison == "mapping":
            if isinstance(metadata[key], dict):
                req_map = {str(k).strip(): str(v).strip() for k, v in metadata[key].items()}
                prior_map = prior.get(key) or {}
                if req_map != prior_map:
                    raise ValueError(
                        f"operation_id '{operation_id}' was previously used with different {key}"
                    )
        else:  # pragma: no cover - the policy table is fixed above
            raise AssertionError(f"unknown ancestry comparison {policy.comparison!r}")


def has_explicit_identity(meta_dict: Mapping[str, Any], event_payload: Mapping[str, Any] | None) -> bool:
    """Return whether the retry names any identity field itself."""
    return any(
        _supplied(meta_dict, key) or _supplied(event_payload, key)
        for group in EXPLICIT_IDENTITY_KEYS
        for key in group
    )


def apply_implicit_identity(
    meta_dict: dict[str, Any],
    prior: Mapping[str, Any],
    *,
    authorization_id: Any,
    principal_id: Any,
    device_instance_id: Any,
    public_key_fingerprint: Any,
) -> None:
    """Fill the store-resolved implicit identity into the metadata copy."""
    meta_dict["author_principal_id"] = principal_id
    meta_dict["device_instance_id"] = device_instance_id
    meta_dict["authorization_id"] = authorization_id
    meta_dict["device_authorization_id"] = authorization_id
    meta_dict["public_key_fingerprint"] = public_key_fingerprint
    if prior.get("committed_by") is not None:
        meta_dict["committed_by"] = principal_id


def _requested_attribution(meta_dict: Mapping[str, Any], attr_key: str) -> str | None:
    if attr_key not in meta_dict or meta_dict[attr_key] is None:
        return None
    return str(meta_dict[attr_key]).strip()


def check_supplied_attribution(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    meta_dict: Mapping[str, Any],
) -> None:
    """Reject attribution the retry supplied that contradicts the prior mutation.

    Runs before any derivation, so a contradiction is rejected on itself rather
    than on whatever reconciling the conflicting value would find.
    """
    for attr_key in ATTRIBUTION_KEYS:
        req_val = _requested_attribution(meta_dict, attr_key)
        if req_val is None:
            continue
        prior_val = prior.get(attr_key)
        if prior_val is None:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used without {attr_key}, "
                f"conflicting with '{req_val}'"
            )
        prior_str = str(prior_val).strip()
        if req_val != prior_str:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with different {attr_key}: "
                f"expected '{prior_str}', got '{req_val}'"
            )


def attribution_requires_reconciliation(meta_dict: Mapping[str, Any]) -> bool:
    """Return whether the store must derive producing-run attribution before step 11 finishes."""
    return bool(
        meta_dict.get("model_run_id")
        or meta_dict.get("proposal_id")
        or meta_dict.get("content_origin_actor") == "model"
        or meta_dict.get("origin_actor_kind") == "model"
        or meta_dict.get("actor_kind") == "model"
    )


def check_required_attribution(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    meta_dict: Mapping[str, Any],
) -> None:
    """Require every attribution field the prior mutation carried (after derivation)."""
    for attr_key in ATTRIBUTION_KEYS:
        prior_val = prior.get(attr_key)
        if prior_val is None:
            continue
        prior_str = str(prior_val).strip()
        req_val = _requested_attribution(meta_dict, attr_key)
        if req_val is None:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with {attr_key} '{prior_str}', "
                f"which is missing from retry request"
            )
        if req_val != prior_str:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with different {attr_key}: "
                f"expected '{prior_str}', got '{req_val}'"
            )


def check_symmetric_field(
    prior: Mapping[str, Any],
    key: str,
    *,
    operation_id: str,
    meta_dict: Mapping[str, Any],
    event_payload: Mapping[str, Any] | None,
) -> None:
    """Require the field on both sides or neither, with equal stripped values."""
    prior_val = prior.get(key)
    req_has_key, raw = requested_value(meta_dict, event_payload, key)
    req_val = str(raw).strip() if req_has_key else None

    if prior_val is not None:
        prior_str = str(prior_val).strip()
        if req_has_key:
            if req_val != prior_str:
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different {key}: "
                    f"expected '{prior_str}', got '{req_val}'"
                )
        else:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with {key} '{prior_str}', "
                f"which is missing from retry request"
            )
    elif req_has_key:
        raise ValueError(
            f"operation_id '{operation_id}' was previously used without {key}, "
            f"conflicting with '{req_val}'"
        )


def check_provenance(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    meta_dict: Mapping[str, Any],
    event_payload: Mapping[str, Any] | None,
) -> None:
    for prov_key in PROVENANCE_KEYS:
        check_symmetric_field(
            prior,
            prov_key,
            operation_id=operation_id,
            meta_dict=meta_dict,
            event_payload=event_payload,
        )


def check_committed_by(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    meta_dict: Mapping[str, Any],
    event_payload: Mapping[str, Any] | None,
) -> None:
    prior_committed_by = prior.get("committed_by")
    req_has_committed_by, raw = requested_value(meta_dict, event_payload, "committed_by")
    if req_has_committed_by:
        req_cb = str(raw).strip()
        if prior_committed_by is not None:
            if req_cb != str(prior_committed_by).strip():
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different committed_by: "
                    f"expected '{prior_committed_by}', got '{req_cb}'"
                )
        else:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used without committed_by, "
                f"conflicting with '{req_cb}'"
            )
    elif prior_committed_by is not None and prior_committed_by != prior.get("author_principal_id"):
        raise ValueError(
            f"operation_id '{operation_id}' was previously used with committed_by '{prior_committed_by}', "
            f"which is missing from retry request"
        )


def check_origin_kinds(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    meta_dict: Mapping[str, Any],
    event_payload: Mapping[str, Any] | None,
) -> None:
    for key in HUMAN_DEFAULT_ORIGIN_KEYS:
        prior_val = prior.get(key)
        req_has_key, raw = requested_value(meta_dict, event_payload, key)
        if req_has_key:
            req_val = str(raw).strip()
            if prior_val is not None and req_val != str(prior_val).strip():
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different {key}: "
                    f"expected '{prior_val}', got '{req_val}'"
                )
        elif prior_val is not None and prior_val != "human":
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with {key} '{prior_val}', "
                f"which is missing from retry request"
            )


def check_model_origin_presence(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    requested_operation: str,
    meta_dict: Mapping[str, Any],
) -> None:
    """A model-origin prior needs ``content_origin_actor`` in the metadata itself (key presence)."""
    if prior.get("content_origin_actor") == "model":
        if "content_origin_actor" in meta_dict and meta_dict.get("content_origin_actor") != "model":
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with content_origin_actor 'model', "
                f"conflicting with retry content_origin_actor '{meta_dict.get('content_origin_actor')}'"
            )
        elif "content_origin_actor" not in meta_dict and requested_operation == "write":
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with content_origin_actor 'model', "
                f"conflicting with retry content_origin_actor '{meta_dict.get('content_origin_actor')}'"
            )


def check_signing_fingerprint(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    fingerprint_short: str,
    fingerprint_hex: str,
) -> None:
    """Compare the supplied key's fingerprint with the prior one; this is not authentication."""
    prior_fp = prior.get("public_key_fingerprint")
    if prior_fp and prior_fp not in (fingerprint_short, fingerprint_hex):
        raise ValueError(
            f"operation_id '{operation_id}' was previously used with different signing key/fingerprint: "
            f"expected '{prior_fp}', got '{fingerprint_short}'"
        )


def check_reason(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    meta_dict: Mapping[str, Any],
    event_payload: Mapping[str, Any] | None,
    redact: Callable[[str], Any],
) -> None:
    """Compare the redacted retry reason with the stored (already redacted) prior reason."""
    prior_reason = prior.get("reason")
    req_has_reason, raw_reason = requested_value(meta_dict, event_payload, "reason")
    if req_has_reason:
        req_reason = redact(str(raw_reason))
        if prior_reason is not None:
            if req_reason != str(prior_reason):
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different reason"
                )
        else:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used without reason"
            )
    elif prior_reason is not None:
        raise ValueError(
            f"operation_id '{operation_id}' was previously used with reason '{prior_reason}', "
            f"which is missing from retry request"
        )


def check_payload_and_delete_provenance(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    metadata: Mapping[str, Any] | None,
    event_payload: Mapping[str, Any] | None,
) -> None:
    """Compare every supplied event-payload field, then require the prior's delete ids."""
    req_delete_payload: dict[str, Any] = {}
    if isinstance(event_payload, dict):
        req_delete_payload.update(event_payload)
    if isinstance(metadata, dict):
        for k in DELETE_PROVENANCE_KEYS:
            if k in metadata and k not in req_delete_payload:
                req_delete_payload[k] = metadata[k]

    for k, req_val in req_delete_payload.items():
        if req_val is not None:
            prior_val = prior.get(k)
            if prior_val is not None:
                if str(prior_val).strip() != str(req_val).strip():
                    raise ValueError(
                        f"operation_id '{operation_id}' was previously used with different {k}: "
                        f"expected '{prior_val}', got '{req_val}'"
                    )
            else:
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used without {k}, "
                    f"conflicting with '{req_val}'"
                )

    for k in DELETE_PROVENANCE_KEYS:
        prior_val = prior.get(k)
        if prior_val is not None:
            req_val = req_delete_payload.get(k)
            if req_val is None:
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with {k} '{prior_val}', "
                    f"which is missing from retry request"
                )
            if str(req_val).strip() != str(prior_val).strip():
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different {k}: "
                    f"expected '{prior_val}', got '{req_val}'"
                )


def check_source_path(
    prior: Mapping[str, Any],
    *,
    operation_id: str,
    source_path: str | None,
    metadata: Mapping[str, Any] | None,
    event_payload: Mapping[str, Any] | None,
) -> None:
    req_source: str | None = None
    if source_path is not None:
        req_source = _coerce_str(source_path).strip()
    elif isinstance(metadata, dict) and metadata.get("source_path") is not None:
        req_source = _coerce_str(metadata["source_path"]).strip()
    elif isinstance(event_payload, dict) and event_payload.get("source_path") is not None:
        req_source = _coerce_str(event_payload["source_path"]).strip()

    prior_source = prior.get("source_path")
    if prior_source is not None:
        prior_source_str = _coerce_str(prior_source).strip()
        if req_source is not None:
            if req_source != prior_source_str:
                raise ValueError(
                    f"operation_id '{operation_id}' was previously used with different source_path: "
                    f"expected '{prior_source_str}', got '{req_source}'"
                )
        else:
            raise ValueError(
                f"operation_id '{operation_id}' was previously used with source_path '{prior_source_str}', "
                f"which is missing from retry request"
            )
    elif req_source is not None:
        raise ValueError(
            f"operation_id '{operation_id}' was previously used without source_path, "
            f"conflicting with '{req_source}'"
        )
