"""Provenance reference selection and action-ref normalization for A2UI surfaces.

Capture and local provenance inspection use the same reference allowlist
and action-ref shape with their own input precedence.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

from exegesis_engine.audit.payload_sanitizer import payload_fingerprint
from exegesis_engine.services.a2ui_surface_preview import _MAX_CANDIDATE_ACTION_REFS

_ALLOWLISTED_PROVENANCE_REF_KEYS: frozenset[str] = frozenset(
    {
        "event_id",
        "audit_event_id",
        "event_ref",
        "source_event_id",
        "workflow_id",
        "workflow_run_id",
        "engine_run_id",
        "run_id",
        "source_run_id",
        "execution_id",
        "workflow_card_id",
        "card_id",
        "candidate_id",
        "candidate_ref_sha256",
        "workflow_card_type_ref_sha256",
        "card_schema_ref_sha256",
        "model_run_id",
        "model_run_ref",
        "request_id",
        "session_id",
        "trace_id",
        "context_ref",
        "context_fingerprint",
        "basket_item_refs",
        "basket_item_ids",
        "basket_item_id",
        "source_basket_item_ids",
        "document_id",
        "document_ref",
        "document_version_id",
        "version_id",
        "version_ref",
        "patch_id",
        "patch_ref",
        "intended_target",
        "target_document_id",
    }
)
# Card identity and type keys have their own canonical slots in the captured
# shape, so they are never read as references from the top level of a record.
_TOP_LEVEL_EXCLUDED_REF_KEYS: frozenset[str] = frozenset(
    {"workflow_card_id", "workflow_card_type_ref_sha256", "card_schema_ref_sha256"}
)


def _allowlisted_reference_items(source: object) -> Iterator[tuple[str, Any]]:
    """Yield (normalized key, value) for each allowlisted key of a reference mapping.

    Keys are compared stripped and lowercased; anything that is not a dict
    yields nothing.
    """
    if not isinstance(source, dict):
        return
    for key, value in source.items():
        if isinstance(key, str):
            normalized_key = key.strip().lower()
            if normalized_key in _ALLOWLISTED_PROVENANCE_REF_KEYS:
                yield normalized_key, value


def _top_level_reference_items(prov: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    """Yield the allowlisted references named directly on a provenance record."""
    for key, value in _allowlisted_reference_items(prov):
        if key not in _TOP_LEVEL_EXCLUDED_REF_KEYS:
            yield key, value


def _has_safe_references(prov: dict[str, Any]) -> bool:
    safe_refs = prov.get("safe_references")
    return isinstance(safe_refs, dict) and bool(safe_refs)


def _select_provenance_references(
    prov: dict[str, Any],
    *,
    precedence: tuple[str, ...],
    top_level_only_without_safe_references: bool,
) -> dict[str, Any]:
    """Select allowlisted references from the nested mappings named in precedence.

    Within the first mapping a later spelling of the same normalized key
    replaces an earlier one; every later mapping, and then the top level, only
    fills keys still missing. The top level is consulted always, or, when
    top_level_only_without_safe_references is set, only if the record has no
    non-empty ``safe_references`` mapping.

    The two rules in use:
    - capture reads caller input: ``raw_references`` first, then
      ``safe_references``, and the top level only without safe references;
    - the legacy bridge reads stored rows: ``safe_references`` first, then
      ``raw_references``, then the top level always.
    """
    first, *rest = precedence
    selected = dict(_allowlisted_reference_items(prov.get(first)))
    for name in rest:
        for key, value in _allowlisted_reference_items(prov.get(name)):
            selected.setdefault(key, value)
    if not top_level_only_without_safe_references or not _has_safe_references(prov):
        for key, value in _top_level_reference_items(prov):
            selected.setdefault(key, value)
    return selected


def _normalize_action_refs(raw_action_refs: object) -> list[dict[str, Any]]:
    """Return supported action IDs with their payload fingerprints."""
    if not isinstance(raw_action_refs, Sequence) or isinstance(raw_action_refs, (str, bytes)):
        return []
    normalized: list[dict[str, Any]] = []
    for act in list(raw_action_refs)[:_MAX_CANDIDATE_ACTION_REFS]:
        if not isinstance(act, dict):
            continue
        act_id = act.get("id") or act.get("action_id")
        if not isinstance(act_id, (str, int)):
            continue
        clean_act_id = str(act_id).strip()
        if not clean_act_id:
            continue
        payload = act.get("payload")
        payload_fp = payload_fingerprint(payload if isinstance(payload, dict) else {})
        normalized.append({"action_id": clean_act_id, "payload_fingerprint": payload_fp})
    return normalized
