"""Patch review control and CLI command resolution, the CLI fallback card, and the
policy-gated patch review execution wrappers.

Every name here is re-exported from ``exegesis_shared.contracts.actions``.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Callable, TYPE_CHECKING

from exegesis_shared.contracts.action_refs import (
    ActionRef,
    PATCH_REVIEW_ACTION_AUTHORITY,
    PolicyGate,
    _action_ref_from_contract,
    engine_authoritative_action_ref,
    execute_action_with_policy_gate,
    materialize_action_selection_contract,
    materialize_card_actions,
    validate_action_capabilities,
    validate_action_ref,
)
from exegesis_shared.contracts.patch_review import (
    PATCH_REVIEW_CLI_COMMAND_ALIASES,
    PATCH_REVIEW_CONTRACT_VERSION,
    PATCH_REVIEW_CONTROL_KINDS,
    PATCH_REVIEW_DECISION_GROUP,
    PATCH_REVIEW_DECISION_POLICY,
    PATCH_REVIEW_DEMO_PATH_STEP,
    PATCH_REVIEW_EXECUTION_POLICY,
    PATCH_REVIEW_FLOW,
    PATCH_REVIEW_REQUIRED_PARTS,
    _ACTION_TO_CONTROL,
    _validate_patch_review_execution_precondition,
    build_complete_patch_review_contract,
    build_patch_review_contract,
    complete_patch_review_action_from_card,
    complete_patch_review_actions_from_card,
    complete_patch_review_actions_from_contract,
    materialize_patch_decision_contract,
    materialize_patch_preview_contract,
    patch_review_action_selection_from_selection,
    patch_review_availability_from_contract,
    patch_review_control_actions_from_contract,
    patch_review_execution_preconditions,
    patch_review_resolved_status,
    validate_complete_patch_review_capabilities,
    validate_patch_review_contract,
)

if TYPE_CHECKING:
    from exegesis_shared.models.patch_review_state import PatchReviewState


def materialize_cli_fallback_card(card: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    materialized = deepcopy(card)
    materialized["actions"] = materialize_card_actions(card)
    materialized["action_selection"] = materialize_action_selection_contract(card)
    patch_id = card.get("patch_id")
    if isinstance(patch_id, str) and patch_id.strip() and _has_patch_review_action(materialized, patch_id):
        patch_preview = materialize_patch_preview_contract(materialized, patch_id)
        if patch_preview["previews"]:
            materialized["patch_preview"] = patch_preview
        patch_decision = materialize_patch_decision_contract(materialized, patch_id)
        if patch_decision["decisions"]:
            materialized["patch_decision"] = patch_decision
        try:
            materialized["patch_review"] = build_patch_review_contract(materialized, patch_id=patch_id)
        except ValueError as exc:
            if "not available" not in str(exc):
                raise
        else:
            materialized["patch_review_controls"] = patch_review_control_plan_from_contract(
                materialized,
                materialized["patch_review"],
                patch_id=patch_id,
            )
            try:
                materialized["complete_patch_review_actions"] = complete_patch_review_actions_from_contract(
                    materialized,
                    materialized["patch_review"],
                    patch_id=patch_id,
                ).as_contract()
            except ValueError as exc:
                if "missing" not in str(exc):
                    raise
        if materialized.get("type") == "UnknownCard":
            patch_review = materialized.get("patch_review")
            availability = patch_review.get("availability") if isinstance(patch_review, dict) else None
            if not (isinstance(availability, dict) and availability.get("is_complete") is True):
                materialized.pop("patch_review", None)
                materialized.pop("patch_review_controls", None)
                materialized.pop("complete_patch_review_actions", None)
    return materialized


def _has_patch_review_action(card: dict[str, Any], patch_id: str) -> bool:
    expected_patch_id = patch_id.strip()
    for action in materialize_card_actions(card):
        if action.get("id") not in {"preview_patch", "apply_patch", "reject_patch"}:
            continue
        payload = action.get("payload")
        action_patch_id = payload.get("patch_id") if isinstance(payload, dict) else None
        if isinstance(action_patch_id, str) and action_patch_id.strip() == expected_patch_id:
            return True
    return False


def resolve_patch_review_control_execution(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
    control: str,
    capabilities: Any | None = None,
) -> dict[str, Any]:
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    if normalized_control not in set(PATCH_REVIEW_REQUIRED_PARTS):
        raise ValueError("Patch review control must be 'preview', 'apply', or 'reject'")
    controls = patch_review_control_actions_from_contract(card, review, patch_id=patch_id)
    action_payload = controls.get(normalized_control)
    if not isinstance(action_payload, dict):
        raise ValueError(f"Patch review {normalized_control} is not available for the current patch")
    execution_policy = action_payload.get("execution_policy")
    if execution_policy != PATCH_REVIEW_EXECUTION_POLICY[normalized_control]:
        raise ValueError("Patch review control execution policy does not match engine policy")
    action_contract = action_payload.get("action_contract")
    if not isinstance(action_contract, dict):
        raise ValueError("Patch review control action contract must be an object")
    validate_action_ref(action_contract)
    if capabilities is not None:
        validate_action_capabilities(capabilities)
        action_id = str(action_payload["action_id"])
        if not (
            capabilities.supports_action(action_id)
            if hasattr(capabilities, "supports_action")
            else (action_id in set(capabilities.actions_supported))
        ):
            raise ValueError(f"Patch review {normalized_control} action is not supported by client")
    return {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": patch_id.strip(),
        "control": normalized_control,
        "slot": action_payload["slot"],
        "action_id": action_payload["action_id"],
        "action_identity": action_payload["action_identity"],
        "payload": deepcopy(action_payload["payload"]),
        "action_contract": deepcopy(action_contract),
        "selection": deepcopy(action_payload["selection"]),
        "execution_policy": deepcopy(execution_policy),
        "preconditions": patch_review_execution_preconditions(normalized_control),
        "resolved_status": patch_review_resolved_status(normalized_control),
        "requires_confirmation": bool(execution_policy.get("requires_confirmation")),
        "requires_preview": bool(execution_policy.get("requires_preview")),
        "policy_gate": execution_policy.get("policy_gate"),
        "policy_sensitive": action_payload["policy_sensitive"],
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
    }


def _complete_patch_review_execution_contract(review: dict[str, Any]) -> dict[str, Any]:
    availability = patch_review_availability_from_contract(review)
    return {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": availability["patch_id"],
        "flow": PATCH_REVIEW_FLOW,
        "decision_policy": PATCH_REVIEW_DECISION_POLICY,
        "decision_group": PATCH_REVIEW_DECISION_GROUP,
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY),
        "required": list(PATCH_REVIEW_REQUIRED_PARTS),
        "available": deepcopy(availability["available"]),
        "missing": deepcopy(availability["missing"]),
        "next_required": availability["next_required"],
        "is_complete": availability["is_complete"],
    }


def resolve_patch_review_cli_command_execution(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
    command: str,
    capabilities: Any | None = None,
) -> dict[str, Any]:
    command_text = command.strip()
    if not command_text:
        raise ValueError("Patch review CLI command is required")
    normalized_command = command_text.lower()
    command_lookup = patch_review_cli_command_lookup_from_contract(card, review, patch_id=patch_id)
    entry = command_lookup["commands"].get(normalized_command)
    if not isinstance(entry, dict):
        raise ValueError(f"Unsupported patch review CLI command: {command_text}")
    control = str(entry.get("control", "")).strip().lower()
    execution = resolve_patch_review_control_execution(
        card,
        review,
        patch_id=patch_id,
        control=control,
        capabilities=capabilities,
    )
    if execution["selection"] != entry.get("selection"):
        raise ValueError("Patch review CLI command selection does not match the current control")
    return {
        **execution,
        "command": command_text,
        "normalized_command": normalized_command,
    }


def resolve_complete_patch_review_control_execution(
    card: dict[str, Any],
    *,
    patch_id: str,
    control: str,
    capabilities: Any | None = None,
) -> dict[str, Any]:
    if capabilities is not None:
        validate_complete_patch_review_capabilities(capabilities)
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    complete_patch_review_actions_from_card(card, patch_id=expected_patch_id)
    review = _complete_patch_review_contract_from_card(card, patch_id=expected_patch_id)
    execution = resolve_patch_review_control_execution(
        card,
        review,
        patch_id=expected_patch_id,
        control=control,
        capabilities=capabilities,
    )
    execution["complete_patch_review"] = _complete_patch_review_execution_contract(review)
    return execution


def resolve_complete_patch_review_cli_command_execution(
    card: dict[str, Any],
    *,
    patch_id: str,
    command: str,
    capabilities: Any | None = None,
) -> dict[str, Any]:
    if capabilities is not None:
        validate_complete_patch_review_capabilities(capabilities)
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    complete_patch_review_actions_from_card(card, patch_id=expected_patch_id)
    review = _complete_patch_review_contract_from_card(card, patch_id=expected_patch_id)
    execution = resolve_patch_review_cli_command_execution(
        card,
        review,
        patch_id=expected_patch_id,
        command=command,
        capabilities=capabilities,
    )
    execution["complete_patch_review"] = _complete_patch_review_execution_contract(review)
    return execution


def resolve_complete_patch_review_decision_cli_command_execution(
    card: dict[str, Any],
    *,
    patch_id: str,
    command: str,
    capabilities: Any | None = None,
) -> dict[str, Any]:
    if capabilities is not None:
        validate_complete_patch_review_capabilities(capabilities)
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    complete_patch_review_actions_from_card(card, patch_id=expected_patch_id)
    review = _complete_patch_review_contract_from_card(card, patch_id=expected_patch_id)
    execution = resolve_patch_review_decision_cli_command_execution(
        card,
        review,
        patch_id=expected_patch_id,
        command=command,
        capabilities=capabilities,
    )
    execution["complete_patch_review"] = _complete_patch_review_execution_contract(review)
    return execution


def _complete_patch_review_contract_from_card(card: dict[str, Any], *, patch_id: str) -> dict[str, Any]:
    embedded_review = card.get("patch_review")
    if embedded_review is not None:
        if not isinstance(embedded_review, dict):
            raise ValueError("Patch review contract must be an object")
        review = embedded_review
    else:
        review = build_complete_patch_review_contract(card, patch_id=patch_id)
    validate_patch_review_contract(card, review, patch_id=patch_id, require_complete=True)
    return review


def patch_review_control_summary_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any]:
    controls = patch_review_control_actions_from_contract(card, review, patch_id=patch_id)
    availability = patch_review_availability_from_contract(review)
    control_plan = patch_review_control_plan_from_contract(card, review, patch_id=patch_id)
    next_required = availability["next_required"]
    next_required_aliases = (
        list(PATCH_REVIEW_CLI_COMMAND_ALIASES.get(next_required, ()))
        if isinstance(next_required, str)
        else []
    )
    ordered_controls = [
        {"control": control, **deepcopy(controls[control])}
        for control in PATCH_REVIEW_REQUIRED_PARTS
        if control in controls
    ]
    return {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": availability["patch_id"],
        "flow": availability["flow"],
        "decision_policy": availability["decision_policy"],
        "action_authority": availability["action_authority"],
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "required": deepcopy(availability["required"]),
        "available": deepcopy(availability["available"]),
        "missing": deepcopy(availability["missing"]),
        "next_required": next_required,
        "next_required_command_aliases": next_required_aliases,
        "is_complete": availability["is_complete"],
        "controls": deepcopy(controls),
        "control_plan": control_plan,
        "order": ordered_controls,
    }


def patch_review_next_control_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any] | None:
    summary = patch_review_control_summary_from_contract(card, review, patch_id=patch_id)
    next_required = summary["next_required"]
    if not isinstance(next_required, str):
        # Contract is complete; return the first canonical control as "available"
        # so callers can still present the preview→apply/reject workflow to the user.
        first_required = next(
            (part for part in PATCH_REVIEW_REQUIRED_PARTS if part in summary["controls"]),
            None,
        )
        if first_required is None:
            return None
        next_required = first_required
        # Recompute aliases for the overridden next_required.
        summary = dict(summary)
        summary["next_required"] = next_required
        summary["next_required_command_aliases"] = list(
            PATCH_REVIEW_CLI_COMMAND_ALIASES.get(next_required, ())
        )
    control = summary["controls"].get(next_required)
    if not isinstance(control, dict):
        return {
            "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
            "patch_id": summary["patch_id"],
            "control": next_required,
            "status": "missing",
            "command_aliases": deepcopy(summary["next_required_command_aliases"]),
            "action_authority": summary["action_authority"],
            "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        }
    slot = control["slot"]
    execution_policy = control["execution_policy"]
    return {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": summary["patch_id"],
        "control": next_required,
        "status": "available",
        "command": str(slot),
        "command_aliases": deepcopy(summary["next_required_command_aliases"]),
        "slot": slot,
        "action_id": control["action_id"],
        "action_identity": control["action_identity"],
        "label": control["label"],
        "payload": deepcopy(control["payload"]),
        "action_contract": deepcopy(control["action_contract"]),
        "selection": deepcopy(control["selection"]),
        "requires_confirmation": bool(
            isinstance(execution_policy, dict)
            and execution_policy.get("requires_confirmation") is True
        ),
        "policy_gate": (
            execution_policy.get("policy_gate")
            if isinstance(execution_policy, dict)
            else None
        ),
        "policy_sensitive": control["policy_sensitive"],
        "action_authority": summary["action_authority"],
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
    }


def complete_patch_review_available_controls_from_state(
    card: dict[str, Any],
    *,
    patch_id: str,
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> dict[str, Any]:
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")

    review = _complete_patch_review_contract_from_card(card, patch_id=expected_patch_id)
    complete_patch_review_actions_from_contract(card, review, patch_id=expected_patch_id)
    controls = patch_review_control_actions_from_contract(card, review, patch_id=expected_patch_id)

    if review_state is None:
        available_controls = ("preview",)
        state_contract = {
            "patch_id": expected_patch_id,
            "previewed": False,
            "resolved": False,
        }
    else:
        from exegesis_shared.models.patch_review_state import PatchReviewState

        state = (
            review_state
            if isinstance(review_state, PatchReviewState)
            else PatchReviewState.from_dict(review_state)
        )
        if state.patch_id != expected_patch_id:
            raise ValueError("Patch review state patch_id does not match the current patch")
        available_controls = state.available_controls()
        state_contract = state.as_dict()

    available = [
        {
            "control": control,
            "action_id": controls[control]["action_id"],
            "command": str(controls[control]["slot"]),
            "command_aliases": list(PATCH_REVIEW_CLI_COMMAND_ALIASES[control]),
            "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY[control]),
        }
        for control in PATCH_REVIEW_REQUIRED_PARTS
        if control in set(available_controls)
    ]
    return {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": expected_patch_id,
        "flow": PATCH_REVIEW_FLOW,
        "decision_policy": PATCH_REVIEW_DECISION_POLICY,
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "state": state_contract,
        "available_controls": [entry["control"] for entry in available],
        "available_action_ids": [entry["action_id"] for entry in available],
        "controls": available,
    }


def patch_review_cli_control_map_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any]:
    summary = patch_review_control_summary_from_contract(card, review, patch_id=patch_id)
    controls: list[dict[str, Any]] = []
    for entry in summary["order"]:
        if not isinstance(entry, dict):
            continue
        slot = entry.get("slot")
        if not isinstance(slot, int) or isinstance(slot, bool):
            continue
        execution_policy = entry.get("execution_policy", {})
        controls.append(
            {
                "control": entry["control"],
                "command": str(slot),
                "command_aliases": list(
                    PATCH_REVIEW_CLI_COMMAND_ALIASES.get(str(entry["control"]), ())
                ),
                "slot": slot,
                "action_id": entry["action_id"],
                "action_identity": entry["action_identity"],
                "label": entry["label"],
                "payload": deepcopy(entry["payload"]),
                "action_contract": deepcopy(entry["action_contract"]),
                "requires_confirmation": bool(
                    isinstance(execution_policy, dict)
                    and execution_policy.get("requires_confirmation") is True
                ),
                "policy_gate": (
                    execution_policy.get("policy_gate")
                    if isinstance(execution_policy, dict)
                    else None
                ),
                "policy_sensitive": entry["policy_sensitive"],
                "selection": deepcopy(entry["selection"]),
            }
        )
    return {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": summary["patch_id"],
        "flow": summary["flow"],
        "decision_policy": summary["decision_policy"],
        "action_authority": summary["action_authority"],
        "selection_model": "one_based_action_slot",
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "required": deepcopy(summary["required"]),
        "available": deepcopy(summary["available"]),
        "is_complete": summary["is_complete"],
        "missing": deepcopy(summary["missing"]),
        "next_required": summary["next_required"],
        "next_required_command_aliases": deepcopy(summary["next_required_command_aliases"]),
        "controls": controls,
    }


def patch_review_cli_command_lookup_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any]:
    command_map = patch_review_cli_control_map_from_contract(card, review, patch_id=patch_id)
    lookup: dict[str, dict[str, Any]] = {}
    for entry in command_map["controls"]:
        if not isinstance(entry, dict):
            continue
        command = entry.get("command")
        aliases = entry.get("command_aliases", [])
        terms = [command] if isinstance(command, str) and command else []
        if isinstance(aliases, list):
            terms.extend(str(alias) for alias in aliases if str(alias).strip())
        for term in terms:
            normalized = str(term).strip().lower()
            if not normalized:
                continue
            if normalized in lookup:
                raise ValueError(f"Duplicate patch review CLI command: {normalized}")
            lookup[normalized] = {
                "control": entry["control"],
                "command": entry["command"],
                "slot": entry["slot"],
                "action_id": entry["action_id"],
                "action_identity": entry["action_identity"],
                "payload": deepcopy(entry["payload"]),
                "action_contract": deepcopy(entry["action_contract"]),
                "requires_confirmation": entry["requires_confirmation"],
                "policy_gate": entry["policy_gate"],
                "policy_sensitive": entry["policy_sensitive"],
                "selection": deepcopy(entry["selection"]),
            }
    return {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": command_map["patch_id"],
        "flow": command_map["flow"],
        "decision_policy": command_map["decision_policy"],
        "decision_group": PATCH_REVIEW_DECISION_GROUP,
        "action_authority": command_map["action_authority"],
        "selection_model": command_map["selection_model"],
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "commands": lookup,
    }


def patch_review_decision_controls_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any]:
    command_map = patch_review_cli_control_map_from_contract(card, review, patch_id=patch_id)
    controls = [
        deepcopy(entry)
        for entry in command_map["controls"]
        if isinstance(entry, dict) and entry.get("control") in {"apply", "reject"}
    ]
    available = [entry["control"] for entry in controls]
    missing = [control for control in ("apply", "reject") if control not in set(available)]
    return {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": command_map["patch_id"],
        "flow": command_map["flow"],
        "decision_policy": command_map["decision_policy"],
        "decision_group": PATCH_REVIEW_DECISION_GROUP,
        "action_authority": command_map["action_authority"],
        "selection_model": command_map["selection_model"],
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "required": ["apply", "reject"],
        "available": available,
        "missing": missing,
        "is_complete": not missing,
        "controls": controls,
    }


def patch_review_decision_cli_command_lookup_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any]:
    decisions = patch_review_decision_controls_from_contract(
        card,
        review,
        patch_id=patch_id,
    )
    lookup: dict[str, dict[str, Any]] = {}
    for entry in decisions["controls"]:
        if not isinstance(entry, dict):
            continue
        command = entry.get("command")
        aliases = entry.get("command_aliases", [])
        terms = [command] if isinstance(command, str) and command else []
        if isinstance(aliases, list):
            terms.extend(str(alias) for alias in aliases if str(alias).strip())
        for term in terms:
            normalized = str(term).strip().lower()
            if not normalized:
                continue
            if normalized in lookup:
                raise ValueError(f"Duplicate patch decision CLI command: {normalized}")
            lookup[normalized] = {
                "control": entry["control"],
                "command": entry["command"],
                "slot": entry["slot"],
                "action_id": entry["action_id"],
                "action_identity": entry["action_identity"],
                "payload": deepcopy(entry["payload"]),
                "action_contract": deepcopy(entry["action_contract"]),
                "requires_confirmation": entry["requires_confirmation"],
                "policy_gate": entry["policy_gate"],
                "policy_sensitive": entry["policy_sensitive"],
                "selection": deepcopy(entry["selection"]),
            }
    return {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": decisions["patch_id"],
        "flow": decisions["flow"],
        "decision_policy": decisions["decision_policy"],
        "decision_group": PATCH_REVIEW_DECISION_GROUP,
        "action_authority": decisions["action_authority"],
        "selection_model": decisions["selection_model"],
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "required": deepcopy(decisions["required"]),
        "available": deepcopy(decisions["available"]),
        "missing": deepcopy(decisions["missing"]),
        "is_complete": decisions["is_complete"],
        "commands": lookup,
    }


def resolve_patch_review_decision_cli_command_execution(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
    command: str,
    capabilities: Any | None = None,
) -> dict[str, Any]:
    command_text = command.strip()
    if not command_text:
        raise ValueError("Patch review decision CLI command is required")
    normalized_command = command_text.lower()
    command_lookup = patch_review_decision_cli_command_lookup_from_contract(
        card,
        review,
        patch_id=patch_id,
    )
    entry = command_lookup["commands"].get(normalized_command)
    if not isinstance(entry, dict):
        raise ValueError(f"Unsupported patch review decision CLI command: {command_text}")
    control = str(entry.get("control", "")).strip().lower()
    if control not in {"apply", "reject"}:
        raise ValueError("Patch review decision CLI command must resolve to apply or reject")
    execution = resolve_patch_review_control_execution(
        card,
        review,
        patch_id=patch_id,
        control=control,
        capabilities=capabilities,
    )
    if execution["selection"] != entry.get("selection"):
        raise ValueError("Patch review decision CLI command selection does not match the current control")
    return {
        **execution,
        "command": command_text,
        "normalized_command": normalized_command,
        "decision_group": PATCH_REVIEW_DECISION_GROUP,
    }


def patch_review_selection_from_cli_command(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
    command: str,
) -> dict[str, Any]:
    command_text = command.strip()
    if not command_text:
        raise ValueError("Patch review CLI command is required")
    normalized_command = command_text.lower()

    command_lookup = patch_review_cli_command_lookup_from_contract(card, review, patch_id=patch_id)
    entry = command_lookup["commands"].get(normalized_command)
    if isinstance(entry, dict):
        selection = entry.get("selection")
        if not isinstance(selection, dict):
            raise ValueError("Patch review CLI command selection must be an object")
        patch_review_action_selection_from_selection(
            card,
            review,
            selection,
            patch_id=patch_id,
        )
        return deepcopy(selection)
    raise ValueError(f"Unsupported patch review CLI command: {command_text}")


def patch_review_action_ref_from_cli_command(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
    command: str,
) -> ActionRef:
    selection = patch_review_selection_from_cli_command(
        card,
        review,
        patch_id=patch_id,
        command=command,
    )
    return patch_review_action_selection_from_selection(
        card,
        review,
        selection,
        patch_id=patch_id,
    ).action


def patch_review_control_plan_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> list[dict[str, Any]]:
    controls = patch_review_control_actions_from_contract(card, review, patch_id=patch_id)
    availability = patch_review_availability_from_contract(review)
    missing = set(availability["missing"])
    plan: list[dict[str, Any]] = []
    for control in PATCH_REVIEW_REQUIRED_PARTS:
        entry: dict[str, Any] = {
            "control": control,
            "kind": PATCH_REVIEW_CONTROL_KINDS[control],
            "status": "missing" if control in missing else "available",
            "command_aliases": list(PATCH_REVIEW_CLI_COMMAND_ALIASES.get(control, ())),
            "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY[control]),
            "preconditions": patch_review_execution_preconditions(control),
            "resolved_status": patch_review_resolved_status(control),
        }
        if entry["kind"] == "decision":
            entry["decision_group"] = PATCH_REVIEW_DECISION_GROUP
            entry["decision"] = control
        control_payload = controls.get(control)
        if control_payload is not None:
            entry.update(
                {
                    "slot": control_payload["slot"],
                    "action_id": control_payload["action_id"],
                    "action_identity": control_payload["action_identity"],
                    "label": control_payload["label"],
                    "payload": deepcopy(control_payload["payload"]),
                    "action_contract": deepcopy(control_payload["action_contract"]),
                    "confirm": deepcopy(control_payload["confirm"]),
                    "policy_sensitive": control_payload["policy_sensitive"],
                }
            )
        plan.append(entry)
    return plan


def complete_patch_review_action_ref_from_cli_command(
    card: dict[str, Any],
    *,
    patch_id: str,
    command: str,
) -> ActionRef:
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    complete_patch_review_actions_from_card(
        card,
        patch_id=expected_patch_id,
    )
    review = _complete_patch_review_contract_from_card(card, patch_id=expected_patch_id)
    return patch_review_action_ref_from_cli_command(
        card,
        review,
        patch_id=expected_patch_id,
        command=command,
    )


def complete_patch_review_decision_action_ref_from_cli_command(
    card: dict[str, Any],
    *,
    patch_id: str,
    command: str,
) -> ActionRef:
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    complete_patch_review_actions_from_card(
        card,
        patch_id=expected_patch_id,
    )
    review = _complete_patch_review_contract_from_card(card, patch_id=expected_patch_id)
    execution = resolve_patch_review_decision_cli_command_execution(
        card,
        review,
        patch_id=expected_patch_id,
        command=command,
    )
    return _action_ref_from_contract(execution["action_contract"])


def execute_patch_review_selection_with_policy_gate(
    *,
    card: dict[str, Any],
    review: dict[str, Any],
    selection: dict[str, Any],
    patch_id: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> Any:
    selected = patch_review_action_selection_from_selection(
        card,
        review,
        selection,
        patch_id=patch_id,
    )
    selected_control = selected.decision if selected.kind == "decision" else selected.kind
    _validate_patch_review_execution_precondition(
        control=str(selected_control),
        patch_id=patch_id,
        review_state=review_state,
    )
    return execute_action_with_policy_gate(
        action=engine_authoritative_action_ref(selected.action),
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_patch_review_cli_command_with_policy_gate(
    *,
    card: dict[str, Any],
    review: dict[str, Any],
    patch_id: str,
    command: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> Any:
    execution = resolve_patch_review_cli_command_execution(
        card,
        review,
        patch_id=patch_id,
        command=command,
        capabilities=capabilities,
    )
    _validate_patch_review_execution_precondition(
        control=str(execution["control"]),
        patch_id=patch_id,
        review_state=review_state,
    )
    return execute_action_with_policy_gate(
        action=_action_ref_from_contract(execution["action_contract"]),
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_patch_review_control_with_policy_gate(
    *,
    card: dict[str, Any],
    review: dict[str, Any],
    patch_id: str,
    control: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> Any:
    execution = resolve_patch_review_control_execution(
        card,
        review,
        patch_id=patch_id,
        control=control,
        capabilities=capabilities,
    )
    return execute_patch_review_selection_with_policy_gate(
        card=card,
        review=review,
        selection=execution["selection"],
        patch_id=patch_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
        review_state=review_state,
    )


def execute_patch_review_decision_cli_command_with_policy_gate(
    *,
    card: dict[str, Any],
    review: dict[str, Any],
    patch_id: str,
    command: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> Any:
    execution = resolve_patch_review_decision_cli_command_execution(
        card,
        review,
        patch_id=patch_id,
        command=command,
        capabilities=capabilities,
    )
    return execute_patch_review_selection_with_policy_gate(
        card=card,
        review=review,
        selection=execution["selection"],
        patch_id=patch_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
        review_state=review_state,
    )


def execute_complete_patch_review_action_with_policy_gate(
    *,
    card: dict[str, Any],
    patch_id: str,
    control: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> Any:
    validate_complete_patch_review_capabilities(capabilities)
    action = complete_patch_review_action_from_card(card, patch_id=patch_id, control=control)
    _validate_patch_review_execution_precondition(
        control=control,
        patch_id=patch_id,
        review_state=review_state,
    )
    return execute_action_with_policy_gate(
        action=engine_authoritative_action_ref(action),
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_complete_patch_review_control_with_policy_gate(
    *,
    card: dict[str, Any],
    patch_id: str,
    control: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> Any:
    execution = resolve_complete_patch_review_control_execution(
        card,
        patch_id=patch_id,
        control=control,
        capabilities=capabilities,
    )
    return execute_complete_patch_review_selection_with_policy_gate(
        card=card,
        selection=execution["selection"],
        patch_id=patch_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
        review_state=review_state,
    )


def execute_complete_patch_review_selection_with_policy_gate(
    *,
    card: dict[str, Any],
    selection: dict[str, Any],
    patch_id: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> Any:
    validate_complete_patch_review_capabilities(capabilities)
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    review = _complete_patch_review_contract_from_card(card, patch_id=expected_patch_id)
    complete_patch_review_actions_from_contract(card, review, patch_id=expected_patch_id)
    return execute_patch_review_selection_with_policy_gate(
        card=card,
        review=review,
        selection=selection,
        patch_id=expected_patch_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
        review_state=review_state,
    )


def execute_complete_patch_review_cli_command_with_policy_gate(
    *,
    card: dict[str, Any],
    patch_id: str,
    command: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> Any:
    validate_complete_patch_review_capabilities(capabilities)
    execution = resolve_complete_patch_review_cli_command_execution(
        card,
        patch_id=patch_id,
        command=command,
        capabilities=capabilities,
    )
    return execute_complete_patch_review_selection_with_policy_gate(
        card=card,
        selection=execution["selection"],
        patch_id=patch_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
        review_state=review_state,
    )


def execute_complete_patch_review_decision_cli_command_with_policy_gate(
    *,
    card: dict[str, Any],
    patch_id: str,
    command: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | "PatchReviewState" | None = None,
) -> Any:
    validate_complete_patch_review_capabilities(capabilities)
    execution = resolve_complete_patch_review_decision_cli_command_execution(
        card,
        patch_id=patch_id,
        command=command,
        capabilities=capabilities,
    )
    return execute_complete_patch_review_selection_with_policy_gate(
        card=card,
        selection=execution["selection"],
        patch_id=patch_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
        review_state=review_state,
    )
