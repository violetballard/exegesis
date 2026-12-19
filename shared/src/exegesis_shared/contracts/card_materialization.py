"""Card materialization and fallback: engine and Studio card preparation, payload size
limits, ``UnknownCard`` fallback, and canonical proposed-edit actions.

Every name here is re-exported from ``exegesis_shared.contracts.cards``.
"""

from __future__ import annotations

import json
from typing import Any

from exegesis_shared.contracts.action_refs import (
    action_ref_is_valid,
    materialize_card_actions,
)
from exegesis_shared.contracts.capabilities import (
    A2UICapabilities,
    validate_capabilities,
)
from exegesis_shared.contracts.card_schemas import (
    GENERIC_CARD_TYPE,
    KNOWN_CARD_TYPES,
    PROPOSED_EDIT_CARD_TYPE,
    UNKNOWN_CARD_TYPE,
    _VALIDATORS_BY_CARD_TYPE,
    validate_generic_card,
    validate_known_card,
    validate_primitive_block,
    validate_proposed_edit_card,
)
from exegesis_shared.contracts.patch_review_cli import (
    materialize_cli_fallback_card,
)


def engine_prepare_card(card: dict[str, Any], capabilities: A2UICapabilities) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    validate_capabilities(capabilities)
    card_type = str(card.get("type", "")).strip()
    if card_type == GENERIC_CARD_TYPE:
        validate_generic_card(card)
        prepared = _engine_filter_actions(card, capabilities)
        prepared = materialize_cli_fallback_card(prepared)
        validate_card_payload_size(prepared, capabilities)
        return prepared
    if card_type == PROPOSED_EDIT_CARD_TYPE:
        prepared = materialize_proposed_edit_card(card)
        if capabilities.supports_card(card_type):
            prepared = _engine_filter_actions(prepared, capabilities)
            prepared = materialize_cli_fallback_card(prepared)
            validate_card_payload_size(prepared, capabilities)
            return prepared
        card = prepared
    elif card_type in _VALIDATORS_BY_CARD_TYPE:
        validate_known_card(card)
        if capabilities.supports_card(card_type):
            prepared = _engine_filter_actions(card, capabilities)
            prepared = materialize_cli_fallback_card(prepared)
            validate_card_payload_size(prepared, capabilities)
            return prepared
    fallback_actions = _engine_fallback_actions(card, capabilities)
    fallback = {
        "type": GENERIC_CARD_TYPE,
        "title": f"Fallback view for {card_type or 'Unknown'}",
        "blocks": [
            {
                "type": "AlertBlock",
                "severity": "info",
                "message": "Rendered as GenericCard because client does not support this specialized card.",
            },
            {
                "type": "CodeBlock",
                "language": "json",
                "code": json.dumps(card, indent=2, sort_keys=True, ensure_ascii=True, default=str),
            },
        ],
        "actions": fallback_actions,
    }
    patch_id = card.get("patch_id")
    if isinstance(patch_id, str) and patch_id.strip():
        fallback["patch_id"] = patch_id.strip()
    fallback = materialize_cli_fallback_card(fallback)
    validate_card_payload_size(fallback, capabilities)
    return fallback


def studio_materialize_card(card: dict[str, Any], capabilities: A2UICapabilities) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    validate_capabilities(capabilities)
    card_type = str(card.get("type", "")).strip()
    if card_type == GENERIC_CARD_TYPE:
        validate_generic_card(card, strict_actions=False)
        materialized = materialize_cli_fallback_card(_studio_filter_actions(card, capabilities))
        materialized = _prune_incomplete_unknown_patch_review(materialized)
        validate_card_payload_size(materialized, capabilities)
        return materialized
    if card_type == PROPOSED_EDIT_CARD_TYPE:
        if not capabilities.supports_card(card_type):
            validate_proposed_edit_card(card, strict_actions=False)
            card = build_unknown_card(materialize_proposed_edit_card(card))
        else:
            card = materialize_proposed_edit_card(card)
        materialized = materialize_cli_fallback_card(_studio_filter_actions(card, capabilities))
        materialized = _prune_incomplete_unknown_patch_review(materialized)
        validate_card_payload_size(materialized, capabilities)
        return materialized
    if card_type in _VALIDATORS_BY_CARD_TYPE:
        validate_known_card(card, strict_actions=False)
        if not capabilities.supports_card(card_type):
            card = build_unknown_card(card)
        materialized = materialize_cli_fallback_card(_studio_filter_actions(card, capabilities))
        materialized = _prune_incomplete_unknown_patch_review(materialized)
        validate_card_payload_size(materialized, capabilities)
        return materialized
    materialized = materialize_cli_fallback_card(_studio_filter_actions(build_unknown_card(card), capabilities))
    materialized = _prune_incomplete_unknown_patch_review(materialized)
    validate_card_payload_size(materialized, capabilities)
    return materialized


def _prune_incomplete_unknown_patch_review(card: dict[str, Any]) -> dict[str, Any]:
    if card.get("type") != UNKNOWN_CARD_TYPE:
        return card
    patch_review = card.get("patch_review")
    if not isinstance(patch_review, dict):
        return card
    availability = patch_review.get("availability")
    if isinstance(availability, dict) and availability.get("is_complete") is True:
        return card
    patch_decision = card.get("patch_decision")
    decisions = patch_decision.get("decisions") if isinstance(patch_decision, dict) else None
    if isinstance(decisions, list) and decisions:
        return card
    pruned = dict(card)
    pruned.pop("patch_review", None)
    pruned.pop("patch_review_controls", None)
    pruned.pop("complete_patch_review_actions", None)
    return pruned


def validate_card_payload_size(card: dict[str, Any], capabilities: A2UICapabilities) -> None:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    validate_capabilities(capabilities)
    try:
        encoded = json.dumps(card, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    except TypeError as e:
        raise ValueError(f"A2UI card is not JSON-serializable: {e}") from e
    if len(encoded) > capabilities.max_payload_bytes:
        raise ValueError(
            "A2UI card payload exceeds negotiated max_payload_bytes "
            f"({len(encoded)} > {capabilities.max_payload_bytes})"
        )


def build_unknown_card(
    raw_card: dict[str, Any],
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    if not isinstance(raw_card, dict):
        raise ValueError("Card must be a dictionary")
    type_name = str(raw_card.get("type", "<missing>"))
    nested_blocks = raw_card.get("blocks")
    blocks: list[dict[str, Any]] = []
    if isinstance(nested_blocks, list):
        for block in nested_blocks:
            try:
                validate_primitive_block(block)
            except ValueError:
                continue
            if capabilities is not None:
                block_type = block.get("type")
                if not capabilities.supports_block(block_type):
                    continue
            blocks.append(block)
    blocks.append(_unknown_card_support_summary(raw_card))
    try:
        raw_card_json = json.dumps(raw_card, indent=2, sort_keys=True, ensure_ascii=True, default=str)
    except (ValueError, TypeError) as e:
        try:
            raw_repr = str(raw_card)
        except Exception as str_err:
            raw_repr = f"<Failed to get raw representation: {str_err}>"
        raw_card_json = f"<Unserializable card payload: {e}>\n\nRaw representation: {raw_repr}"

    blocks.append(
        {
            "type": "CodeBlock",
            "language": "json",
            "code": raw_card_json,
            "collapsed": True,
        }
    )
    patch_id = raw_card.get("patch_id")
    actions = _unknown_card_safe_actions(raw_card, patch_id)

    try:
        copy_text = json.dumps(raw_card, default=str)
    except (ValueError, TypeError) as e:
        try:
            raw_repr = str(raw_card)
        except Exception as str_err:
            raw_repr = f"<Failed to get raw representation: {str_err}>"
        copy_text = f"<Unserializable card payload: {e}>\n\nRaw representation: {raw_repr}"

    actions.append({"id": "copy_to_clipboard", "label": "Copy JSON", "payload": {"text": copy_text}})
    actions = materialize_card_actions({"actions": actions})
    if capabilities is not None:
        validate_capabilities(capabilities)
        actions = [
            action
            for action in actions
            if capabilities.supports_action(action.get("id"))
        ]
    fallback = {
        "type": UNKNOWN_CARD_TYPE,
        "title": f"Unsupported card type: {type_name}",
        "blocks": blocks,
        "actions": actions,
    }
    if isinstance(patch_id, str) and patch_id.strip():
        fallback["patch_id"] = patch_id.strip()
    return fallback


def _unknown_card_safe_actions(raw_card: dict[str, Any], patch_id: Any) -> list[dict[str, Any]]:
    """Keep unsupported cards inspectable without trusting future-card actions."""
    if raw_card.get("type") in KNOWN_CARD_TYPES:
        return materialize_card_actions(raw_card)
    if not isinstance(patch_id, str) or not patch_id.strip():
        return []
    expected_patch_id = patch_id.strip()
    safe_actions: list[dict[str, Any]] = []
    for action in materialize_card_actions(raw_card):
        if action.get("id") not in {"preview_patch", "apply_patch", "reject_patch"}:
            continue
        payload = action.get("payload")
        action_patch_id = payload.get("patch_id") if isinstance(payload, dict) else None
        if isinstance(action_patch_id, str) and action_patch_id.strip() == expected_patch_id:
            safe_actions.append(action)
    return safe_actions


def _unknown_card_support_summary(raw_card: dict[str, Any]) -> dict[str, Any]:
    raw_actions = raw_card.get("actions", [])
    raw_action_count = len(raw_actions) if isinstance(raw_actions, list) else 0
    materialized_actions = materialize_card_actions(raw_card)
    return {
        "type": "KeyValueBlock",
        "items": [
            {"key": "original_type", "value": str(raw_card.get("type", "<missing>"))},
            {"key": "fallback", "value": "UnknownCard"},
            {"key": "typed_action_candidates", "value": str(len(materialized_actions))},
            {"key": "invalid_actions_filtered", "value": str(raw_action_count - len(materialized_actions))},
            {"key": "raw_payload_available", "value": "true"},
        ],
    }


def materialize_proposed_edit_card(card: dict[str, Any]) -> dict[str, Any]:
    validate_proposed_edit_card(card, strict_actions=False)
    materialized = dict(card)
    patch_id = str(materialized["patch_id"]).strip()
    materialized["patch_id"] = patch_id
    actions = [
        action
        for action in materialize_card_actions(materialized)
        if not _is_same_patch_review_action(action, patch_id)
    ]
    actions.extend(_canonical_patch_review_actions(patch_id))
    materialized["actions"] = actions
    validate_proposed_edit_card(materialized)
    return materialized


def _is_same_patch_review_action(action: dict[str, Any], patch_id: str) -> bool:
    if action.get("id") not in {"preview_patch", "apply_patch", "reject_patch"}:
        return False
    payload = action.get("payload")
    action_patch_id = payload.get("patch_id") if isinstance(payload, dict) else None
    return isinstance(action_patch_id, str) and action_patch_id.strip() == patch_id


def _canonical_patch_review_actions(patch_id: str) -> list[dict[str, Any]]:
    return [
        {"id": "preview_patch", "label": "Preview patch", "payload": {"patch_id": patch_id}},
        {
            "id": "apply_patch",
            "label": "Apply patch",
            "payload": {"patch_id": patch_id},
            "confirm": {"title": "Apply patch?"},
            "policy_sensitive": True,
        },
        {
            "id": "reject_patch",
            "label": "Reject patch",
            "payload": {"patch_id": patch_id},
            "confirm": {"title": "Reject patch?"},
            "policy_sensitive": True,
        },
    ]


def _studio_filter_actions(card: dict[str, Any], capabilities: A2UICapabilities) -> dict[str, Any]:
    """Keep only normalized action refs, then share the engine's action pipeline.

    Studio input must already carry normalized labels and payloads, so it is
    pre-filtered with the strict check; capability filtering, identity
    deduplication and canonical ordering are the engine path's.
    """
    strict_actions = [action for action in card.get("actions", []) if action_ref_is_valid(action)]
    return _engine_filter_actions({**card, "actions": strict_actions}, capabilities)


def _engine_filter_actions(card: dict[str, Any], capabilities: A2UICapabilities) -> dict[str, Any]:
    filtered = dict(card)
    filtered["actions"] = [
        action
        for action in materialize_card_actions(card)
        if capabilities.supports_action(action.get("id"))
    ]
    return filtered


def _engine_fallback_actions(
    card: dict[str, Any],
    capabilities: A2UICapabilities,
) -> list[dict[str, Any]]:
    return _engine_filter_actions(card, capabilities)["actions"]
