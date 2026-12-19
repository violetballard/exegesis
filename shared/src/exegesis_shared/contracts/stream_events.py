"""A2UI stream events: wire-event builders and per-event validation.

Cross-event engine-loop analysis lives in ``contracts.engine_loop``;
``contracts.events`` re-exports both modules' public names.
"""

from __future__ import annotations

from copy import deepcopy
import json
from typing import Any

from exegesis_shared.contracts.actions import (
    ACTION_SELECTION_CONTRACT_VERSION,
    ACTION_SELECTION_FIELDS,
    ALLOWED_ACTION_IDS,
    PATCH_DECISION_CONTRACT_VERSION,
    PATCH_DECISION_SELECTION_FIELDS,
    PATCH_PREVIEW_CONTRACT_VERSION,
    PATCH_PREVIEW_SELECTION_FIELDS,
    PATCH_REVIEW_SELECTION_FIELDS,
    action_ref_from_selection,
    build_complete_patch_review_contract,
    build_patch_review_selection,
    patch_review_resolved_status,
    validate_patch_review_selection_metadata,
    validate_selection_fields,
)
from exegesis_shared.contracts.cards import (
    A2UI_V1_PROTOCOL_VERSION,
    A2UICapabilities,
    GENERIC_CARD_TYPE,
    PROPOSED_EDIT_CARD_TYPE,
    PatchReviewExecutionOutcome,
    UNKNOWN_CARD_TYPE,
    engine_prepare_card,
    materialize_cli_fallback_card,
    validate_card_payload_size,
)

A2UI_EVENT_CONTRACT_VERSION = 1

A2UI_STREAM_EVENT_TYPES: tuple[str, ...] = (
    "card_published",
    "action_selected",
    "action_resolved",
)
_A2UI_STREAM_EVENT_SET = set(A2UI_STREAM_EVENT_TYPES)
_ALLOWED_ACTION_SET = set(ALLOWED_ACTION_IDS)
_BASE_EVENT_FIELDS: frozenset[str] = frozenset(
    {"contract_version", "protocol_version", "event_id", "run_id", "sequence", "event_type"}
)
_EVENT_FIELDS_BY_TYPE: dict[str, frozenset[str]] = {
    "card_published": _BASE_EVENT_FIELDS | {"card"},
    "action_selected": _BASE_EVENT_FIELDS | {"action_id", "selection"},
    "action_resolved": _BASE_EVENT_FIELDS | {"action_id", "status", "selection", "message"},
}
_PATCH_REVIEW_METADATA_FIELDS: frozenset[str] = (
    PATCH_REVIEW_SELECTION_FIELDS - ACTION_SELECTION_FIELDS
)


def build_card_published_event(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    card: dict[str, Any],
    capabilities: A2UICapabilities,
) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("card must be a dictionary")
    prepared_card = materialize_cli_fallback_card(engine_prepare_card(card, capabilities))
    event = _base_event(event_id=event_id, run_id=run_id, sequence=sequence, event_type="card_published")
    event["card"] = prepared_card
    validate_stream_event(event, capabilities)
    return event


def build_action_selected_event(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    selection: dict[str, Any],
    action_id: str,
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    if not isinstance(selection, dict):
        raise ValueError("action selection must be an object")
    event = _base_event(event_id=event_id, run_id=run_id, sequence=sequence, event_type="action_selected")
    event["action_id"] = action_id
    event["selection"] = deepcopy(selection)
    validate_stream_event(event, capabilities)
    return event


def build_action_selected_event_from_selection(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    card: dict[str, Any],
    selection: dict[str, Any],
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("card must be a dictionary")
    if not isinstance(selection, dict):
        raise ValueError("action selection must be an object")
    action = action_ref_from_selection(card, selection)
    return build_action_selected_event(
        event_id=event_id,
        run_id=run_id,
        sequence=sequence,
        action_id=action.id,
        selection=selection,
        capabilities=capabilities,
    )


def build_complete_patch_review_action_selected_event(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    card: dict[str, Any],
    patch_id: str,
    control: str,
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("card must be a dictionary")
    review = build_complete_patch_review_contract(card, patch_id=patch_id)
    selection = build_patch_review_selection(
        card,
        review,
        patch_id=patch_id,
        control=control,
    )
    return build_action_selected_event_from_selection(
        event_id=event_id,
        run_id=run_id,
        sequence=sequence,
        card=card,
        selection=selection,
        capabilities=capabilities,
    )


def build_complete_patch_review_action_resolved_event(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    card: dict[str, Any],
    patch_id: str,
    control: str,
    status: str | None = None,
    message: str | None = None,
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("card must be a dictionary")
    review = build_complete_patch_review_contract(card, patch_id=patch_id)
    normalized_control = control.strip().lower()
    if normalized_control not in {"preview", "apply", "reject"}:
        raise ValueError("Patch review control must be 'preview', 'apply', or 'reject'")
    selection = build_patch_review_selection(
        card,
        review,
        patch_id=patch_id,
        control=normalized_control,
    )
    _TERMINAL_OVERRIDE_STATUSES: frozenset[str] = frozenset({"blocked", "failed"})
    expected_status = patch_review_resolved_status(normalized_control)
    resolved_status = status or expected_status
    if resolved_status not in _TERMINAL_OVERRIDE_STATUSES and resolved_status != expected_status:
        raise ValueError("Patch review resolved status does not match the selected control")
    return build_action_resolved_event_from_selection(
        event_id=event_id,
        run_id=run_id,
        sequence=sequence,
        card=card,
        selection=selection,
        status=resolved_status,
        message=message,
        capabilities=capabilities,
    )


def build_complete_patch_review_action_resolved_event_from_outcome(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    card: dict[str, Any],
    outcome: PatchReviewExecutionOutcome,
    message: str | None = None,
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    """Build an action_resolved event directly from a PatchReviewExecutionOutcome.

    Convenience builder for callers that already hold an outcome from
    execute_complete_patch_review_action_and_advance_state and don't want to
    re-extract patch_id, control, and status fields separately.
    """
    return build_complete_patch_review_action_resolved_event(
        event_id=event_id,
        run_id=run_id,
        sequence=sequence,
        card=card,
        patch_id=outcome.patch_id,
        control=outcome.control,
        status=outcome.status,
        message=message,
        capabilities=capabilities,
    )


def build_patch_review_action_resolved_event_from_outcome(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    outcome: PatchReviewExecutionOutcome,
    message: str | None = None,
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    """Build an action_resolved event from a basic PatchReviewExecutionOutcome.

    Convenience builder for the basic ``execute_patch_review_action_and_advance_state``
    flow.  Unlike the ``complete`` variant, no ``card`` argument is needed because the
    basic path does not require reconstructing a full selection envelope — the engine
    loop emits the event using the outcome's own patch_id, control, and status fields.
    """
    _control_to_action_id = {
        "preview": "preview_patch",
        "apply": "apply_patch",
        "reject": "reject_patch",
    }
    action_id = _control_to_action_id.get(outcome.control)
    if action_id is None:
        raise ValueError(
            f"PatchReviewExecutionOutcome.control must be one of "
            f"{sorted(_control_to_action_id)!r}, got {outcome.control!r}"
        )
    return build_action_resolved_event(
        event_id=event_id,
        run_id=run_id,
        sequence=sequence,
        action_id=action_id,
        status=outcome.status,
        message=message,
        capabilities=capabilities,
    )


def build_patch_review_action_selected_event(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    patch_id: str,
    control: str,
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    """Build an action_selected event for the basic patch review path.

    Convenience builder symmetric with
    ``build_patch_review_action_resolved_event_from_outcome``.  No ``card``
    argument is needed; the selection envelope is a minimal generic action
    selection that encodes the patch_id and control via action_identity so
    the engine loop can correlate the selection with its prior card_published
    event without requiring the full card to be re-passed.
    """
    _control_to_action_id = {
        "preview": "preview_patch",
        "apply": "apply_patch",
        "reject": "reject_patch",
    }
    action_id = _control_to_action_id.get(control)
    if action_id is None:
        raise ValueError(
            f"control must be one of {sorted(_control_to_action_id)!r}, got {control!r}"
        )
    if not isinstance(patch_id, str) or not patch_id.strip():
        raise ValueError("patch_id is required")
    action_identity = json.dumps(
        {"id": action_id, "patch_id": patch_id, "control": control},
        sort_keys=True,
        separators=(",", ":"),
    )
    selection = {
        "contract_version": ACTION_SELECTION_CONTRACT_VERSION,
        "selection_model": "one_based_action_slot",
        "slot": 1,
        "action_identity": action_identity,
    }
    return build_action_selected_event(
        event_id=event_id,
        run_id=run_id,
        sequence=sequence,
        action_id=action_id,
        selection=selection,
        capabilities=capabilities,
    )


def build_action_resolved_event(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    action_id: str,
    status: str,
    selection: dict[str, Any] | None = None,
    message: str | None = None,
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    if selection is not None and not isinstance(selection, dict):
        raise ValueError("action selection must be an object")
    event = _base_event(event_id=event_id, run_id=run_id, sequence=sequence, event_type="action_resolved")
    event["action_id"] = action_id
    event["status"] = status
    if selection is not None:
        event["selection"] = deepcopy(selection)
    if message is not None:
        event["message"] = message
    validate_stream_event(event, capabilities)
    return event


def build_action_resolved_event_from_selection(
    *,
    event_id: str,
    run_id: str,
    sequence: int,
    card: dict[str, Any],
    selection: dict[str, Any],
    status: str,
    message: str | None = None,
    capabilities: A2UICapabilities | None = None,
) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("card must be a dictionary")
    if not isinstance(selection, dict):
        raise ValueError("action selection must be an object")
    action = action_ref_from_selection(card, selection)
    return build_action_resolved_event(
        event_id=event_id,
        run_id=run_id,
        sequence=sequence,
        action_id=action.id,
        status=status,
        selection=selection,
        message=message,
        capabilities=capabilities,
    )


def validate_stream_event(
    event: dict[str, Any],
    capabilities: A2UICapabilities | None = None,
) -> None:
    if not isinstance(event, dict):
        raise ValueError("A2UI stream event must be an object")
    event_ver = event.get("contract_version")
    if event_ver != A2UI_EVENT_CONTRACT_VERSION or isinstance(event_ver, bool):
        raise ValueError("Unsupported A2UI stream event contract version")

    protocol_ver = event.get("protocol_version")
    if protocol_ver != A2UI_V1_PROTOCOL_VERSION or isinstance(protocol_ver, bool):
        raise ValueError("Unsupported A2UI protocol version")

    event_type = event.get("event_type")
    if event_type not in _A2UI_STREAM_EVENT_SET:
        raise ValueError(f"Unsupported A2UI stream event type: {event_type}")
    _validate_event_fields(event, str(event_type))
    _validate_required_text(event, "event_id")
    _validate_required_text(event, "run_id")
    sequence = event.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        raise ValueError("A2UI stream event sequence must be a positive integer")
    if capabilities is not None and not capabilities.supports_streaming:
        raise ValueError("Client does not support A2UI streaming events")

    if event_type == "card_published":
        card = event.get("card")
        if not isinstance(card, dict):
            raise ValueError("card_published event requires a card object")
        card_type = card.get("type")
        if not isinstance(card_type, str) or not card_type.strip():
            raise ValueError("card_published event card must have a non-empty type")
        card_title = card.get("title")
        if not isinstance(card_title, str) or not card_title.strip():
            raise ValueError("card_published event card must have a non-empty title")
        if card_type == PROPOSED_EDIT_CARD_TYPE:
            patch_id = card.get("patch_id")
            if not isinstance(patch_id, str) or not patch_id.strip():
                raise ValueError(
                    "card_published event ProposedEditCard must have a non-empty patch_id"
                )
            if patch_id != patch_id.strip():
                raise ValueError(
                    "card_published event ProposedEditCard patch_id must be normalized"
                )
        if capabilities is not None:
            validate_card_payload_size(card, capabilities)
            if card_type not in {UNKNOWN_CARD_TYPE, GENERIC_CARD_TYPE} and not capabilities.supports_card(card_type):
                raise ValueError(f"Client does not support card type: {card_type}")
        return
    if event_type == "action_selected":
        _validate_required_text(event, "action_id")
        action_id = _validate_action_id(event, capabilities)
        selection = event.get("selection")
        if not isinstance(selection, dict):
            raise ValueError("action_selected event requires a selection object")
        _validate_action_selection(selection, action_id)
        return
    if event_type == "action_resolved":
        _validate_required_text(event, "action_id")
        action_id = _validate_action_id(event, capabilities)
        status = event.get("status")
        if status not in {"previewed", "applied", "rejected", "completed", "blocked", "failed"}:
            raise ValueError("Unsupported action_resolved status")
        _validate_action_resolved_status_for_action(action_id, str(status))
        message = event.get("message")
        if message is not None:
            if not isinstance(message, str) or not message.strip():
                raise ValueError("action_resolved event message must be a non-empty string")
            if message != message.strip():
                raise ValueError("action_resolved event message must be normalized")
        selection = event.get("selection")
        if selection is not None:
            if not isinstance(selection, dict):
                raise ValueError("action_resolved event selection must be an object")
            _validate_action_selection(selection, action_id)


def _base_event(*, event_id: str, run_id: str, sequence: int, event_type: str) -> dict[str, Any]:
    return {
        "contract_version": A2UI_EVENT_CONTRACT_VERSION,
        "protocol_version": A2UI_V1_PROTOCOL_VERSION,
        "event_id": event_id,
        "run_id": run_id,
        "sequence": sequence,
        "event_type": event_type,
    }


def _validate_required_text(event: dict[str, Any], key: str) -> None:
    value = event.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"A2UI stream event {key} is required")
    if value != value.strip():
        formatted_key = key.replace("_", " ")
        raise ValueError(f"A2UI stream event {formatted_key} must be normalized")


def _validate_event_fields(event: dict[str, Any], event_type: str) -> None:
    allowed_fields = _EVENT_FIELDS_BY_TYPE[event_type]
    unexpected_fields = set(event) - allowed_fields
    if unexpected_fields:
        field_list = ", ".join(sorted(unexpected_fields))
        raise ValueError(f"Unsupported A2UI stream event field(s): {field_list}")


def _validate_action_id(event: dict[str, Any], capabilities: A2UICapabilities | None) -> str:
    raw_action_id = str(event.get("action_id", ""))
    action_id = raw_action_id.strip()
    if raw_action_id != action_id:
        raise ValueError("A2UI stream event action id must be normalized")
    if action_id not in _ALLOWED_ACTION_SET:
        raise ValueError(f"Unsupported A2UI stream event action id: {action_id}")
    if capabilities is not None and not capabilities.supports_action(action_id):
        raise ValueError(f"Client does not support A2UI stream event action id: {action_id}")
    return action_id


CONTEXT_BASKET_ACTION_IDS: frozenset[str] = frozenset(
    {"promote_to_basket", "pin_to_context_set", "create_context_set", "gather_context"}
)
_CONTEXT_BASKET_ACTION_IDS = CONTEXT_BASKET_ACTION_IDS


def _validate_action_resolved_status_for_action(action_id: str, status: str) -> None:
    if status in {"blocked", "failed"}:
        return
    patch_review_expected: dict[str, str] = {
        "preview_patch": "previewed",
        "apply_patch": "applied",
        "reject_patch": "rejected",
    }
    expected_patch_status = patch_review_expected.get(action_id)
    if expected_patch_status is not None and status != expected_patch_status:
        raise ValueError("Patch review resolved status does not match action id")
    if action_id in _CONTEXT_BASKET_ACTION_IDS and status != "completed":
        raise ValueError("Context and basket action resolved status must be 'completed'")
    if action_id not in patch_review_expected and action_id not in _CONTEXT_BASKET_ACTION_IDS:
        if status != "completed":
            raise ValueError(f"Generic action resolved status must be 'completed', got: {status!r}")


def _validate_action_selection(selection: dict[str, Any], action_id: str) -> None:
    contract_ver = selection.get("contract_version")
    if contract_ver != ACTION_SELECTION_CONTRACT_VERSION or isinstance(contract_ver, bool):
        raise ValueError("Unsupported action selection contract version")
    if selection.get("selection_model") != "one_based_action_slot":
        raise ValueError("Unsupported action selection model")
    slot = selection.get("slot")
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 1:
        raise ValueError("Action selection slot must be a positive integer")
    action_identity = selection.get("action_identity")
    if not isinstance(action_identity, str) or not action_identity.strip():
        raise ValueError("Action selection identity is required")
    if action_identity != action_identity.strip():
        raise ValueError("Action selection identity must be normalized")

    patch_decision = selection.get("patch_decision")
    if patch_decision is not None:
        validate_selection_fields(
            selection,
            PATCH_DECISION_SELECTION_FIELDS,
            "patch decision selection",
        )
        _validate_patch_review_selection_patch_id(selection)
        decision_ver = selection.get("patch_decision_contract_version")
        if decision_ver != PATCH_DECISION_CONTRACT_VERSION or isinstance(decision_ver, bool):
            raise ValueError("Unsupported patch decision selection contract version")
        expected_action_id = {"apply": "apply_patch", "reject": "reject_patch"}.get(str(patch_decision))
        if expected_action_id is None:
            raise ValueError("Unsupported patch decision selection")
        if action_id != expected_action_id:
            raise ValueError("Action id does not match patch decision selection")
        validate_patch_review_selection_metadata(selection)
        return

    if "patch_preview_contract_version" in selection:
        validate_selection_fields(
            selection,
            PATCH_PREVIEW_SELECTION_FIELDS,
            "patch preview selection",
        )
        _validate_patch_review_selection_patch_id(selection)
        preview_ver = selection.get("patch_preview_contract_version")
        if preview_ver != PATCH_PREVIEW_CONTRACT_VERSION or isinstance(preview_ver, bool):
            raise ValueError("Unsupported patch preview selection contract version")
        if action_id != "preview_patch":
            raise ValueError("Action id does not match patch preview selection")
        validate_patch_review_selection_metadata(selection)
        return

    if set(selection) & _PATCH_REVIEW_METADATA_FIELDS:
        raise ValueError("Patch review selection must identify preview or decision policy")
    _validate_selection_identity_action_id(action_identity, action_id)
    validate_selection_fields(selection, ACTION_SELECTION_FIELDS, "action selection")


def _validate_patch_review_selection_patch_id(selection: dict[str, Any]) -> None:
    patch_id = selection.get("patch_id")
    if not isinstance(patch_id, str) or not patch_id.strip():
        raise ValueError("Patch review selection patch_id is required")
    if patch_id != patch_id.strip():
        raise ValueError("Patch review selection patch_id must be normalized")


def _validate_selection_identity_action_id(action_identity: str, action_id: str) -> None:
    try:
        identity = json.loads(action_identity)
    except json.JSONDecodeError:
        return
    if not isinstance(identity, dict):
        return
    identity_action_id = identity.get("id")
    if identity_action_id is not None and identity_action_id != action_id:
        raise ValueError("Action id does not match action selection identity")


def stream_event_key(event: dict[str, Any]) -> str:
    validate_stream_event(event)
    return json.dumps(
        {
            "contract_version": event["contract_version"],
            "event_id": event["event_id"],
            "run_id": event["run_id"],
            "sequence": event["sequence"],
            "event_type": event["event_type"],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
