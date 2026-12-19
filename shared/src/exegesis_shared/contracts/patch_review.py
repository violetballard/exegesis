"""Patch review contract: preview/apply/reject selections, the review contract and its
availability projection, typed review actions, and review execution state.

Every name here is re-exported from ``exegesis_shared.contracts.actions``.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

from exegesis_shared.contracts.action_refs import (
    ACTION_SELECTION_CONTRACT_VERSION,
    ActionRef,
    PATCH_DECISION_ACTION_IDS,
    PATCH_DECISION_SELECTION_FIELDS,
    PATCH_PREVIEW_SELECTION_FIELDS,
    PATCH_REVIEW_ACTION_AUTHORITY,
    PATCH_REVIEW_CONFIRMATION_TITLES,
    PATCH_REVIEW_SELECTION_FIELDS,
    _resolve_card_selection_contract,
    action_ref_from_selection,
    canonical_action_identity_key,
    engine_authoritative_action_ref,
    materialize_card_actions,
    validate_action_capabilities,
    validate_selection_fields,
)

if TYPE_CHECKING:
    from exegesis_shared.models.patch_review_state import PatchReviewState

PATCH_DECISION_CONTRACT_VERSION = 1
PATCH_REVIEW_CONTRACT_VERSION = 1

PATCH_DECISION_BY_ACTION_ID: dict[str, str] = {
    "apply_patch": "apply",
    "reject_patch": "reject",
}
PATCH_PREVIEW_CONTRACT_VERSION = 1
PATCH_REVIEW_FLOW = "preview_then_decide"
PATCH_REVIEW_DECISION_POLICY = "apply_or_reject"
PATCH_REVIEW_DECISION_GROUP = "patch_terminal_decision"

PATCH_REVIEW_DEMO_PATH_STEP = "preview_apply_or_reject_patch"
PATCH_REVIEW_EXECUTION_POLICY: dict[str, dict[str, Any]] = {
    "preview": {
        "policy_gate": "optional",
        "requires_confirmation": False,
        "requires_preview": False,
        "mutates_patch": False,
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
    },
    "apply": {
        "policy_gate": "required",
        "requires_confirmation": True,
        "requires_preview": True,
        "mutates_patch": True,
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
    },
    "reject": {
        "policy_gate": "required",
        "requires_confirmation": True,
        "requires_preview": True,
        "mutates_patch": True,
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
    },
}
PATCH_REVIEW_EXECUTION_PRECONDITIONS: dict[str, dict[str, bool]] = {
    control: {
        "requires_preview": bool(policy["requires_preview"]),
        "requires_confirmation": bool(policy["requires_confirmation"]),
        "requires_policy_gate": policy["policy_gate"] == "required",
    }
    for control, policy in PATCH_REVIEW_EXECUTION_POLICY.items()
}

PATCH_REVIEW_REQUIRED_PARTS: tuple[str, ...] = ("preview", "apply", "reject")
PATCH_REVIEW_CLI_COMMAND_ALIASES: dict[str, tuple[str, ...]] = {
    "preview": ("preview", "preview_patch"),
    "apply": ("apply", "apply_patch"),
    "reject": ("reject", "reject_patch"),
}
_ACTION_TO_CONTROL: dict[str, str] = {
    "preview_patch": "preview",
    "apply_patch": "apply",
    "reject_patch": "reject",
}
PATCH_REVIEW_CONTROL_KINDS: dict[str, str] = {
    "preview": "preview",
    "apply": "decision",
    "reject": "decision",
}
PATCH_REVIEW_RESOLVED_STATUSES: dict[str, str] = {
    "preview": "previewed",
    "apply": "applied",
    "reject": "rejected",
}
# The keys a patch review execution state may carry (PatchReviewState's fields).
_PATCH_REVIEW_EXECUTION_STATE_FIELDS: frozenset[str] = frozenset(
    {"patch_id", "previewed", "resolved", "resolved_as"}
)

_PATCH_REVIEW_CONTRACT_FIELDS: frozenset[str] = frozenset(
    {
        "contract_version",
        "patch_id",
        "flow",
        "decision_policy",
        "action_authority",
        "demo_path_step",
        "execution_policy",
        "preview",
        "decisions",
        "availability",
    }
)
_PATCH_REVIEW_DECISION_ENTRY_FIELDS: frozenset[str] = frozenset(
    {"decision", "slot", "action_id", "action_identity", "selection"}
)
_PATCH_REVIEW_AVAILABILITY_FIELDS: frozenset[str] = frozenset(
    {
        "contract_version",
        "patch_id",
        "flow",
        "decision_policy",
        "action_authority",
        "demo_path_step",
        "required",
        "available",
        "missing",
        "next_required",
        "is_complete",
    }
)


@dataclass(frozen=True)
class PatchReviewActionSelection:
    kind: str
    patch_id: str
    action: ActionRef
    decision: str | None = None

    def __post_init__(self) -> None:
        expected_patch_id = self.patch_id.strip()
        if not expected_patch_id:
            raise ValueError("Patch review patch_id is required")
        if expected_patch_id != self.patch_id:
            raise ValueError("Patch review patch_id must be normalized")
        if self.kind == "preview":
            if self.decision is not None:
                raise ValueError("Patch preview selection must not include a decision")
            if self.action.id != "preview_patch":
                raise ValueError("Patch preview selection must use preview_patch")
        elif self.kind == "decision":
            if self.decision not in {"apply", "reject"}:
                raise ValueError("Patch review decision must be 'apply' or 'reject'")
            expected_action_id = "apply_patch" if self.decision == "apply" else "reject_patch"
            if self.action.id != expected_action_id:
                raise ValueError("Patch review decision does not match the selected action")
        else:
            raise ValueError("Patch review kind must be 'preview' or 'decision'")
        if self.action.payload.get("patch_id") != expected_patch_id:
            raise ValueError("Patch review action does not match the current patch")

    def as_contract(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
            "kind": self.kind,
            "patch_id": self.patch_id,
            "flow": PATCH_REVIEW_FLOW,
            "decision_policy": PATCH_REVIEW_DECISION_POLICY,
            "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
            "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
            "action": self.action.as_contract(),
        }
        if self.kind == "decision":
            payload["decision"] = self.decision
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PatchReviewActionSelection:
        """Construct a PatchReviewActionSelection from a dictionary representation."""
        if not isinstance(data, dict):
            raise ValueError("PatchReviewActionSelection data must be a dict")
        unexpected_keys = set(data) - {
            "contract_version",
            "kind",
            "patch_id",
            "flow",
            "decision_policy",
            "action_authority",
            "demo_path_step",
            "action",
            "decision",
        }
        if unexpected_keys:
            field_list = ", ".join(sorted(unexpected_keys))
            raise ValueError(f"Unsupported PatchReviewActionSelection field(s): {field_list}")
        for key in ("kind", "patch_id", "action"):
            if key not in data:
                raise ValueError(f"PatchReviewActionSelection data missing required key: {key}")

        action_data = data["action"]
        if not isinstance(action_data, dict):
            raise ValueError("PatchReviewActionSelection.action must be a dict")
        action = ActionRef.from_dict(action_data)

        return cls(
            kind=data["kind"],
            patch_id=data["patch_id"],
            action=action,
            decision=data.get("decision"),
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the dictionary representation of this selection."""
        return self.as_contract()


@dataclass(frozen=True)
class CompletePatchReviewActions:
    patch_id: str
    preview: ActionRef
    apply: ActionRef
    reject: ActionRef

    def __post_init__(self) -> None:
        expected_patch_id = self.patch_id.strip()
        if not expected_patch_id:
            raise ValueError("Patch review patch_id is required")
        if expected_patch_id != self.patch_id:
            raise ValueError("Patch review patch_id must be normalized")
        object.__setattr__(
            self,
            "preview",
            _validate_patch_review_control_action(
                "preview",
                self.preview,
                expected_patch_id,
                expected_action_id="preview_patch",
            ),
        )
        object.__setattr__(
            self,
            "apply",
            _validate_patch_review_control_action(
                "apply",
                self.apply,
                expected_patch_id,
                expected_action_id="apply_patch",
            ),
        )
        object.__setattr__(
            self,
            "reject",
            _validate_patch_review_control_action(
                "reject",
                self.reject,
                expected_patch_id,
                expected_action_id="reject_patch",
            ),
        )

    def as_contract(self) -> dict[str, Any]:
        return {
            "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
            "patch_id": self.patch_id,
            "flow": PATCH_REVIEW_FLOW,
            "decision_policy": PATCH_REVIEW_DECISION_POLICY,
            "decision_group": PATCH_REVIEW_DECISION_GROUP,
            "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
            "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
            "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY),
            "preview": self.preview.as_contract(),
            "decisions": {
                "apply": self.apply.as_contract(),
                "reject": self.reject.as_contract(),
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CompletePatchReviewActions:
        """Construct a CompletePatchReviewActions from a dictionary representation."""
        if not isinstance(data, dict):
            raise ValueError("CompletePatchReviewActions data must be a dict")
        unexpected_keys = set(data) - {
            "contract_version",
            "patch_id",
            "flow",
            "decision_policy",
            "decision_group",
            "action_authority",
            "demo_path_step",
            "execution_policy",
            "preview",
            "decisions",
        }
        if unexpected_keys:
            field_list = ", ".join(sorted(unexpected_keys))
            raise ValueError(f"Unsupported CompletePatchReviewActions field(s): {field_list}")
        for key in ("patch_id", "preview", "decisions"):
            if key not in data:
                raise ValueError(f"CompletePatchReviewActions data missing required key: {key}")

        preview_data = data["preview"]
        if not isinstance(preview_data, dict):
            raise ValueError("CompletePatchReviewActions.preview must be a dict")
        preview = ActionRef.from_dict(preview_data)

        decisions_data = data["decisions"]
        if not isinstance(decisions_data, dict):
            raise ValueError("CompletePatchReviewActions.decisions must be a dict")
        for k in ("apply", "reject"):
            if k not in decisions_data:
                raise ValueError(f"CompletePatchReviewActions.decisions missing required key: {k}")
            if not isinstance(decisions_data[k], dict):
                raise ValueError(f"CompletePatchReviewActions.decisions[{k}] must be a dict")

        apply = ActionRef.from_dict(decisions_data["apply"])
        reject = ActionRef.from_dict(decisions_data["reject"])

        return cls(
            patch_id=data["patch_id"],
            preview=preview,
            apply=apply,
            reject=reject,
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the dictionary representation of these actions."""
        return self.as_contract()


def validate_complete_patch_review_capabilities(capabilities: Any) -> None:
    validate_action_capabilities(capabilities)
    supported_actions = set(capabilities.actions_supported)
    missing = [
        control
        for control in PATCH_REVIEW_REQUIRED_PARTS
        for action_id in PATCH_REVIEW_CLI_COMMAND_ALIASES[control]
        if action_id.endswith("_patch") and not (
            capabilities.supports_action(action_id)
            if hasattr(capabilities, "supports_action")
            else (action_id in supported_actions)
        )
    ]
    if missing:
        raise ValueError(f"Complete patch review client support is missing: {', '.join(missing)}")


def patch_review_execution_preconditions(control: str) -> dict[str, bool]:
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    if normalized_control not in set(PATCH_REVIEW_REQUIRED_PARTS):
        raise ValueError("Patch review control must be 'preview', 'apply', or 'reject'")
    return deepcopy(PATCH_REVIEW_EXECUTION_PRECONDITIONS[normalized_control])


def patch_review_resolved_status(control: str) -> str:
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    if normalized_control not in set(PATCH_REVIEW_REQUIRED_PARTS):
        raise ValueError("Patch review control must be 'preview', 'apply', or 'reject'")
    return PATCH_REVIEW_RESOLVED_STATUSES[normalized_control]


def validate_patch_review_execution_state(
    *,
    control: str,
    patch_id: str,
    review_state: dict[str, Any] | "PatchReviewState",
) -> None:
    """Check that *control* may execute for *patch_id* from *review_state*.

    A dict or typed adapter over ``PatchReviewState``: the state's own
    invariants come from ``PatchReviewState.from_dict``, and whether the control
    may execute is exactly whether ``PatchReviewState.advance`` allows the
    transition.  Raises ``ValueError`` for an unknown control, an empty
    ``patch_id``, a malformed state or a state for another patch, and
    ``PermissionError`` when the review is already resolved or a decision has
    no preview.
    """
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    if normalized_control not in set(PATCH_REVIEW_REQUIRED_PARTS):
        raise ValueError("Patch review control must be 'preview', 'apply', or 'reject'")
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    state = _patch_review_state_from(review_state)
    if state.patch_id != expected_patch_id:
        raise ValueError("Patch review state does not match the current patch")
    # advance() raises PermissionError exactly when the transition is not
    # allowed; the next state itself is not needed here.
    state.advance(normalized_control)


def resolve_patch_review_execution_state(
    *,
    control: str,
    patch_id: str,
    review_state: dict[str, Any] | "PatchReviewState",
) -> dict[str, Any]:
    validate_patch_review_execution_state(
        control=control,
        patch_id=patch_id,
        review_state=review_state,
    )
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    return {
        "patch_id": patch_id.strip(),
        "control": normalized_control,
        "status": PATCH_REVIEW_RESOLVED_STATUSES[normalized_control],
        "preconditions": deepcopy(PATCH_REVIEW_EXECUTION_PRECONDITIONS[normalized_control]),
    }


def advance_patch_review_state(
    *,
    patch_id: str,
    control: str,
    current_state: dict[str, Any] | PatchReviewState | None = None,
) -> dict[str, Any]:
    """Return the updated review state dict after a control executes successfully.

    For ``preview``: marks the patch as previewed.
    For ``apply`` / ``reject``: requires the current state to already be previewed,
    then marks the patch as resolved.

    Raises ``ValueError`` for unknown controls or an empty ``patch_id``.
    Raises ``PermissionError`` when preconditions are not satisfied.
    """
    if not isinstance(control, str):
        raise TypeError("control must be a string")
    if not isinstance(patch_id, str):
        raise TypeError("patch_id must be a string")
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    if normalized_control not in set(PATCH_REVIEW_REQUIRED_PARTS):
        raise ValueError(
            f"Unknown patch review control {control!r}; "
            "expected 'preview', 'apply', or 'reject'"
        )
    normalized_patch_id = patch_id.strip()
    if not normalized_patch_id:
        raise ValueError("patch_id is required")
    from exegesis_shared.models.patch_review_state import PatchReviewState

    if current_state is None:
        state_obj = PatchReviewState(patch_id=normalized_patch_id)
    elif isinstance(current_state, PatchReviewState):
        state_obj = current_state
    elif isinstance(current_state, dict):
        state_obj = PatchReviewState.from_dict(current_state)
    else:
        raise TypeError("current_state must be a dict, PatchReviewState, or None")
    # A resolved review reports that first, whichever patch it belongs to.
    if not state_obj.resolved and state_obj.patch_id != normalized_patch_id:
        raise ValueError("Patch review state does not match the current patch")
    next_state_obj = state_obj.advance(normalized_control)
    next_state: dict[str, Any] = {"patch_id": normalized_patch_id, "previewed": True}
    if next_state_obj.resolved:
        next_state["resolved"] = True
        next_state["resolved_as"] = next_state_obj.resolved_as
    return next_state


def _patch_review_state_from(
    review_state: dict[str, Any] | "PatchReviewState",
) -> "PatchReviewState":
    """Return *review_state* as a ``PatchReviewState``, checked under the contract's messages."""
    from exegesis_shared.models.patch_review_state import PatchReviewState

    if isinstance(review_state, PatchReviewState):
        return review_state
    if not isinstance(review_state, dict):
        raise ValueError("Patch review state must be an object")
    unexpected_keys = set(review_state) - _PATCH_REVIEW_EXECUTION_STATE_FIELDS
    if unexpected_keys:
        field_list = ", ".join(sorted(unexpected_keys))
        raise ValueError(f"Unsupported patch review execution state field(s): {field_list}")
    return PatchReviewState.from_dict(review_state)


def advance_patch_review_state_typed(
    *,
    patch_id: str,
    control: str,
    current_state: PatchReviewState | None = None,
) -> PatchReviewState:
    """Typed-domain bridge: advance review state using PatchReviewState in/out.

    Accepts an optional ``PatchReviewState`` as ``current_state`` and returns a new
    ``PatchReviewState`` reflecting the transition.  Delegates to
    ``advance_patch_review_state`` for all precondition and transition logic.

    Raises ``ValueError`` for unknown controls, empty ``patch_id``, or a
    ``current_state`` that is not a ``PatchReviewState``.
    Raises ``PermissionError`` when preconditions are not satisfied.
    """
    from exegesis_shared.models.patch_review_state import PatchReviewState

    if current_state is not None and not isinstance(current_state, PatchReviewState):
        raise ValueError(
            "advance_patch_review_state_typed: current_state must be a PatchReviewState or None"
        )
    raw_current = current_state.as_dict() if current_state is not None else None
    raw_next = advance_patch_review_state(
        patch_id=patch_id,
        control=control,
        current_state=raw_current,
    )
    return PatchReviewState.from_dict(raw_next)


def _validate_patch_review_execution_precondition(
    *,
    control: str,
    patch_id: str,
    review_state: dict[str, Any] | "PatchReviewState" | None,
) -> None:
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    if normalized_control not in set(PATCH_REVIEW_REQUIRED_PARTS):
        raise ValueError("Patch review control must be 'preview', 'apply', or 'reject'")
    if review_state is None:
        if PATCH_REVIEW_EXECUTION_PRECONDITIONS[normalized_control]["requires_preview"]:
            raise PermissionError("Patch review decision requires preview")
        return
    validate_patch_review_execution_state(
        control=normalized_control,
        patch_id=patch_id,
        review_state=review_state,
    )


def _validate_patch_review_control_action(
    control: str,
    action: ActionRef,
    expected_patch_id: str,
    *,
    expected_action_id: str,
) -> ActionRef:
    action = engine_authoritative_action_ref(action)
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    if action.id != expected_action_id:
        raise ValueError(f"Patch review {normalized_control} control must use {expected_action_id}")
    if action.payload.get("patch_id") != expected_patch_id:
        raise ValueError(f"Patch review {normalized_control} control must match the current patch")
    if normalized_control in {"apply", "reject"}:
        expected_confirm = {"title": PATCH_REVIEW_CONFIRMATION_TITLES[expected_action_id]}
        if action.confirm != expected_confirm or action.policy_sensitive is not True:
            raise ValueError(
                f"Patch review {normalized_control} control must be engine-authoritative and policy-gated"
            )
    return action


def materialize_patch_decision_contract(card: dict[str, Any], patch_id: str) -> dict[str, Any]:
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch decision patch_id is required")

    decisions: list[dict[str, Any]] = []
    for slot, action in enumerate(materialize_card_actions(card), start=1):
        action_id = action.get("id")
        if action_id not in PATCH_DECISION_ACTION_IDS:
            continue
        payload = action.get("payload")
        action_patch_id = payload.get("patch_id") if isinstance(payload, dict) else None
        if action_patch_id != expected_patch_id:
            continue
        decision = "apply" if action_id == "apply_patch" else "reject"
        selection = {
            "contract_version": ACTION_SELECTION_CONTRACT_VERSION,
            "selection_model": "one_based_action_slot",
            "slot": slot,
            "action_identity": canonical_action_identity_key(action),
            "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
            "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
            "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY[decision]),
            "patch_decision_contract_version": PATCH_DECISION_CONTRACT_VERSION,
            "decision_group": PATCH_REVIEW_DECISION_GROUP,
            "patch_decision": decision,
            "patch_id": expected_patch_id,
        }
        decisions.append(
            {
                "decision": decision,
                "slot": slot,
                "action_id": str(action_id),
                "action_identity": canonical_action_identity_key(action),
                "selection": selection,
            }
        )

    return {
        "contract_version": PATCH_DECISION_CONTRACT_VERSION,
        "patch_id": expected_patch_id,
        "decisions": decisions,
    }


def materialize_patch_preview_contract(card: dict[str, Any], patch_id: str) -> dict[str, Any]:
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch preview patch_id is required")

    previews: list[dict[str, Any]] = []
    for slot, action in enumerate(materialize_card_actions(card), start=1):
        if action.get("id") != "preview_patch":
            continue
        payload = action.get("payload")
        action_patch_id = payload.get("patch_id") if isinstance(payload, dict) else None
        if action_patch_id != expected_patch_id:
            continue
        selection = {
            "contract_version": ACTION_SELECTION_CONTRACT_VERSION,
            "selection_model": "one_based_action_slot",
            "slot": slot,
            "action_identity": canonical_action_identity_key(action),
            "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
            "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
            "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY["preview"]),
            "patch_preview_contract_version": PATCH_PREVIEW_CONTRACT_VERSION,
            "patch_id": expected_patch_id,
        }
        previews.append(
            {
                "slot": slot,
                "action_id": "preview_patch",
                "action_identity": canonical_action_identity_key(action),
                "selection": selection,
            }
        )

    return {
        "contract_version": PATCH_PREVIEW_CONTRACT_VERSION,
        "patch_id": expected_patch_id,
        "previews": previews,
    }


def build_patch_review_contract(card: dict[str, Any], *, patch_id: str) -> dict[str, Any]:
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")

    review: dict[str, Any] = {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": expected_patch_id,
        "flow": PATCH_REVIEW_FLOW,
        "decision_policy": PATCH_REVIEW_DECISION_POLICY,
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY),
        "preview": None,
        "decisions": [],
    }
    try:
        review["preview"] = build_patch_preview_selection(card, patch_id=expected_patch_id)
    except ValueError as exc:
        if "not available" not in str(exc):
            raise

    for decision in ("apply", "reject"):
        try:
            selection = build_patch_decision_selection(
                card,
                patch_id=expected_patch_id,
                decision=decision,
            )
        except ValueError as exc:
            if "not available" not in str(exc):
                raise
            continue
        review["decisions"].append(
            {
                "decision": decision,
                "slot": selection["slot"],
                "action_id": "apply_patch" if decision == "apply" else "reject_patch",
                "action_identity": selection["action_identity"],
                "selection": selection,
            }
        )

    if review["preview"] is None and not review["decisions"]:
        raise ValueError("Patch review is not available for the current patch")
    review["availability"] = patch_review_availability_from_contract(review)
    return review


def build_complete_patch_review_contract(card: dict[str, Any], *, patch_id: str) -> dict[str, Any]:
    review = build_patch_review_contract(card, patch_id=patch_id)
    availability = patch_review_availability_from_contract(review)
    missing = availability["missing"]
    if missing:
        raise ValueError(f"Complete patch review is missing: {', '.join(missing)}")
    return review


def patch_review_availability_from_contract(review: dict[str, Any]) -> dict[str, Any]:
    expected_patch_id = _validated_patch_review_contract_patch_id(review)

    available: list[str] = []
    if _is_available_patch_preview(review.get("preview"), expected_patch_id):
        available.append("preview")

    decision_names = _available_patch_decision_names(review.get("decisions"), expected_patch_id)
    for decision in ("apply", "reject"):
        if decision in decision_names:
            available.append(decision)

    missing = [part for part in PATCH_REVIEW_REQUIRED_PARTS if part not in set(available)]
    next_required = missing[0] if missing else None
    expected = {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": expected_patch_id,
        "flow": PATCH_REVIEW_FLOW,
        "decision_policy": PATCH_REVIEW_DECISION_POLICY,
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "required": list(PATCH_REVIEW_REQUIRED_PARTS),
        "available": available,
        "missing": missing,
        "next_required": next_required,
        "is_complete": not missing,
    }
    return expected


def _validated_patch_review_contract_patch_id(review: Any) -> str:
    """Check a patch review contract's fixed header and return its stripped patch_id."""
    if not isinstance(review, dict):
        raise ValueError("Patch review contract must be an object")
    validate_selection_fields(review, _PATCH_REVIEW_CONTRACT_FIELDS, "patch review contract")
    review_ver = review.get("contract_version")
    if review_ver != PATCH_REVIEW_CONTRACT_VERSION or isinstance(review_ver, bool):
        raise ValueError("Unsupported patch review contract version")
    patch_id = review.get("patch_id")
    if not isinstance(patch_id, str) or not patch_id.strip():
        raise ValueError("Patch review patch_id is required")
    if review.get("flow") != PATCH_REVIEW_FLOW:
        raise ValueError("Unsupported patch review flow")
    if review.get("decision_policy") != PATCH_REVIEW_DECISION_POLICY:
        raise ValueError("Unsupported patch review decision policy")
    authority = review.get("action_authority", PATCH_REVIEW_ACTION_AUTHORITY)
    if authority != PATCH_REVIEW_ACTION_AUTHORITY:
        raise ValueError("Unsupported patch review action authority")
    if review.get("demo_path_step") != PATCH_REVIEW_DEMO_PATH_STEP:
        raise ValueError("Unsupported patch review demo path step")
    if review.get("execution_policy") != PATCH_REVIEW_EXECUTION_POLICY:
        raise ValueError("Unsupported patch review execution policy")
    return patch_id.strip()


def _is_patch_review_selection_for(selection: dict[str, Any], expected_patch_id: str) -> bool:
    """The selection fields a preview and a decision selection share."""
    return (
        selection.get("contract_version") == ACTION_SELECTION_CONTRACT_VERSION
        and not isinstance(selection.get("contract_version"), bool)
        and selection.get("selection_model") == "one_based_action_slot"
        and selection.get("patch_id") == expected_patch_id
        and selection.get("action_authority") == PATCH_REVIEW_ACTION_AUTHORITY
        and selection.get("demo_path_step") == PATCH_REVIEW_DEMO_PATH_STEP
    )


def _is_available_patch_preview(preview: Any, expected_patch_id: str) -> bool:
    return (
        isinstance(preview, dict)
        and _is_patch_review_selection_for(preview, expected_patch_id)
        and preview.get("execution_policy") == PATCH_REVIEW_EXECUTION_POLICY["preview"]
        and preview.get("patch_preview_contract_version") == PATCH_PREVIEW_CONTRACT_VERSION
        and not isinstance(preview.get("patch_preview_contract_version"), bool)
    )


def _available_patch_decision_names(decisions: Any, expected_patch_id: str) -> set[str]:
    """Return the decisions whose entries are complete; reject malformed entries."""
    if not isinstance(decisions, list):
        raise ValueError("Patch review decisions must be a list")
    decision_names: set[str] = set()
    for entry in decisions:
        if not isinstance(entry, dict):
            raise ValueError("Patch review decision entry must be an object")
        validate_selection_fields(
            entry,
            _PATCH_REVIEW_DECISION_ENTRY_FIELDS,
            "patch review decision entry",
        )
        decision = str(entry.get("decision", "")).strip().lower()
        if decision in decision_names:
            raise ValueError("Patch review decision is duplicated")
        if _is_available_patch_decision_entry(entry, decision, expected_patch_id):
            decision_names.add(decision)
    return decision_names


def _is_available_patch_decision_entry(
    entry: dict[str, Any],
    decision: str,
    expected_patch_id: str,
) -> bool:
    selection = entry.get("selection")
    expected_action_id = {"apply": "apply_patch", "reject": "reject_patch"}.get(decision)
    return (
        expected_action_id is not None
        and entry.get("action_id") == expected_action_id
        and isinstance(selection, dict)
        and _is_patch_review_selection_for(selection, expected_patch_id)
        and selection.get("execution_policy") == PATCH_REVIEW_EXECUTION_POLICY[decision]
        and selection.get("decision_group", PATCH_REVIEW_DECISION_GROUP) == PATCH_REVIEW_DECISION_GROUP
        and selection.get("patch_decision") == decision
        and selection.get("patch_decision_contract_version") == PATCH_DECISION_CONTRACT_VERSION
        and not isinstance(selection.get("patch_decision_contract_version"), bool)
        and selection.get("slot") == entry.get("slot")
        and selection.get("action_identity") == entry.get("action_identity")
    )


def _validate_patch_review_availability(availability: Any, expected: dict[str, Any]) -> None:
    if not isinstance(availability, dict):
        raise ValueError("Patch review availability must be an object")
    validate_selection_fields(
        availability,
        _PATCH_REVIEW_AVAILABILITY_FIELDS,
        "patch review availability",
    )
    if availability != expected:
        raise ValueError("Patch review availability does not match the current contract")


def build_patch_review_availability(card: dict[str, Any], *, patch_id: str) -> dict[str, Any]:
    review = build_patch_review_contract(card, patch_id=patch_id)
    return patch_review_availability_from_contract(review)


def resolve_patch_review_contract(card: dict[str, Any], review: dict[str, Any], *, patch_id: str) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    if not isinstance(review, dict):
        raise ValueError("Patch review contract must be an object")
    validate_selection_fields(review, _PATCH_REVIEW_CONTRACT_FIELDS, "patch review contract")
    review_ver = review.get("contract_version")
    if review_ver != PATCH_REVIEW_CONTRACT_VERSION or isinstance(review_ver, bool):
        raise ValueError("Unsupported patch review contract version")
    if review.get("patch_id") != expected_patch_id:
        raise ValueError("Patch review contract does not match the current patch")
    if review.get("flow") != PATCH_REVIEW_FLOW:
        raise ValueError("Unsupported patch review flow")
    if review.get("decision_policy") != PATCH_REVIEW_DECISION_POLICY:
        raise ValueError("Unsupported patch review decision policy")
    authority = review.get("action_authority", PATCH_REVIEW_ACTION_AUTHORITY)
    if authority != PATCH_REVIEW_ACTION_AUTHORITY:
        raise ValueError("Unsupported patch review action authority")
    if review.get("demo_path_step") != PATCH_REVIEW_DEMO_PATH_STEP:
        raise ValueError("Unsupported patch review demo path step")
    if review.get("execution_policy") != PATCH_REVIEW_EXECUTION_POLICY:
        raise ValueError("Unsupported patch review execution policy")
    resolved: dict[str, Any] = {
        "contract_version": PATCH_REVIEW_CONTRACT_VERSION,
        "patch_id": expected_patch_id,
        "flow": PATCH_REVIEW_FLOW,
        "decision_policy": PATCH_REVIEW_DECISION_POLICY,
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY),
        "preview": None,
        "decisions": [],
    }
    preview_selection = review.get("preview")
    if preview_selection is not None:
        if not isinstance(preview_selection, dict):
            raise ValueError("Patch review preview selection must be an object")
        resolved["preview"] = resolve_patch_preview_selection(
            card,
            preview_selection,
            patch_id=expected_patch_id,
        )

    seen_decisions: set[str] = set()
    for entry in review.get("decisions", []):
        if not isinstance(entry, dict):
            raise ValueError("Patch review decision entry must be an object")
        validate_selection_fields(
            entry,
            _PATCH_REVIEW_DECISION_ENTRY_FIELDS,
            "patch review decision entry",
        )
        decision = str(entry.get("decision", "")).strip().lower()
        if decision not in {"apply", "reject"}:
            raise ValueError("Patch review decision must be 'apply' or 'reject'")
        if decision in seen_decisions:
            raise ValueError("Patch review decision is duplicated")
        selection = entry.get("selection")
        if not isinstance(selection, dict):
            raise ValueError("Patch review decision selection must be an object")
        if entry.get("slot") != selection.get("slot"):
            raise ValueError("Patch review decision slot does not match the selection")
        if entry.get("action_identity") != selection.get("action_identity"):
            raise ValueError("Patch review decision action_identity does not match the selection")
        action = resolve_patch_decision_selection(card, selection, patch_id=expected_patch_id)
        if entry.get("action_id") != action.get("id"):
            raise ValueError("Patch review decision action_id does not match the selected action")
        if PATCH_DECISION_BY_ACTION_ID[str(action["id"])] != decision:
            raise ValueError("Patch review decision does not match the selected action")
        seen_decisions.add(decision)
        resolved["decisions"].append({"decision": decision, "action": action})

    if resolved["preview"] is None and not resolved["decisions"]:
        raise ValueError("Patch review is not available for the current patch")
    expected_availability = patch_review_availability_from_contract(review)
    availability = review.get("availability")
    if availability is not None:
        _validate_patch_review_availability(availability, expected_availability)
    return resolved


def validate_patch_review_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
    capabilities: Any | None = None,
    require_complete: bool = False,
) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    if not isinstance(review, dict):
        raise ValueError("Patch review contract must be an object")
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    if capabilities is not None:
        if require_complete:
            validate_complete_patch_review_capabilities(capabilities)
        else:
            validate_action_capabilities(capabilities)
    resolve_patch_review_contract(card, review, patch_id=expected_patch_id)
    availability = patch_review_availability_from_contract(review)
    if require_complete and availability["missing"]:
        raise ValueError(f"Complete patch review is missing: {', '.join(availability['missing'])}")
    if capabilities is not None:
        supported_actions = set(capabilities.actions_supported)
        controls = patch_review_control_actions_from_contract(
            card,
            review,
            patch_id=expected_patch_id,
        )
        for control, action_payload in controls.items():
            action_id = action_payload.get("action_id")
            if not (
                capabilities.supports_action(action_id)
                if hasattr(capabilities, "supports_action")
                else (action_id in supported_actions)
            ):
                raise ValueError(f"Patch review {control} action is not supported by client")
    return availability


def patch_review_action_refs_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, ActionRef | None | dict[str, ActionRef]]:
    resolved = resolve_patch_review_contract(card, review, patch_id=patch_id)
    refs: dict[str, ActionRef | None | dict[str, ActionRef]] = {
        "preview": None,
        "decisions": {},
    }
    preview_selection = review.get("preview")
    if resolved["preview"] is not None:
        if not isinstance(preview_selection, dict):
            raise ValueError("Patch review preview selection must be an object")
        refs["preview"] = patch_preview_action_ref_from_selection(
            card,
            preview_selection,
            patch_id=patch_id,
        )

    decision_refs: dict[str, ActionRef] = {}
    review_decisions = review.get("decisions", [])
    if not isinstance(review_decisions, list):
        raise ValueError("Patch review decisions must be a list")
    for entry in review_decisions:
        if not isinstance(entry, dict):
            raise ValueError("Patch review decision entry must be an object")
        decision = str(entry.get("decision", "")).strip().lower()
        selection = entry.get("selection")
        if not isinstance(selection, dict):
            raise ValueError("Patch review decision selection must be an object")
        if decision in {item["decision"] for item in resolved["decisions"]}:
            decision_refs[decision] = patch_decision_action_ref_from_selection(
                card,
                selection,
                patch_id=patch_id,
            )
    refs["decisions"] = decision_refs
    return refs


def patch_review_control_slots_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, dict[str, Any]]:
    resolve_patch_review_contract(card, review, patch_id=patch_id)
    slots: dict[str, dict[str, Any]] = {}
    preview = review.get("preview")
    if isinstance(preview, dict):
        slots["preview"] = {
            "slot": preview["slot"],
            "action_id": "preview_patch",
            "action_identity": preview["action_identity"],
        }

    decisions = review.get("decisions", [])
    if not isinstance(decisions, list):
        raise ValueError("Patch review decisions must be a list")
    for entry in decisions:
        if not isinstance(entry, dict):
            raise ValueError("Patch review decision entry must be an object")
        decision = str(entry.get("decision", "")).strip().lower()
        if decision in {"apply", "reject"}:
            slots[decision] = {
                "slot": entry["slot"],
                "action_id": entry["action_id"],
                "action_identity": entry["action_identity"],
            }
    return slots


def patch_review_control_actions_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, dict[str, Any]]:
    slots = patch_review_control_slots_from_contract(card, review, patch_id=patch_id)
    refs = patch_review_action_refs_from_contract(card, review, patch_id=patch_id)
    preview_ref = refs["preview"]
    decision_refs = refs["decisions"]
    if not isinstance(decision_refs, dict):
        raise ValueError("Patch review decisions must be available")

    controls: dict[str, dict[str, Any]] = {}
    selection_by_control: dict[str, dict[str, Any]] = {}
    preview_selection = review.get("preview")
    if isinstance(preview_selection, dict):
        selection_by_control["preview"] = preview_selection
    review_decisions = review.get("decisions", [])
    if not isinstance(review_decisions, list):
        raise ValueError("Patch review decisions must be a list")
    for entry in review_decisions:
        if not isinstance(entry, dict):
            raise ValueError("Patch review decision entry must be an object")
        decision = str(entry.get("decision", "")).strip().lower()
        selection = entry.get("selection")
        if decision in {"apply", "reject"} and isinstance(selection, dict):
            selection_by_control[decision] = selection

    ref_by_control: dict[str, ActionRef | None] = {
        "preview": preview_ref if isinstance(preview_ref, ActionRef) else None,
        "apply": decision_refs.get("apply"),
        "reject": decision_refs.get("reject"),
    }
    for control in ("preview", "apply", "reject"):
        slot = slots.get(control)
        action_ref = ref_by_control.get(control)
        if slot is None or not isinstance(action_ref, ActionRef):
            continue
        action_ref = engine_authoritative_action_ref(action_ref)
        controls[control] = {
            **slot,
            "label": action_ref.label,
            "payload": deepcopy(action_ref.payload),
            "action_contract": action_ref.as_contract(),
            "selection": deepcopy(selection_by_control[control]),
            "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY[control]),
            "confirm": deepcopy(action_ref.confirm),
            "policy_sensitive": action_ref.policy_sensitive,
        }
    return controls


def complete_patch_review_action_refs_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, ActionRef | dict[str, ActionRef]]:
    availability = patch_review_availability_from_contract(review)
    missing = availability["missing"]
    if missing:
        raise ValueError(f"Complete patch review is missing: {', '.join(missing)}")

    refs = patch_review_action_refs_from_contract(card, review, patch_id=patch_id)
    preview_ref = refs["preview"]
    decision_refs = refs["decisions"]
    if not isinstance(preview_ref, ActionRef):
        raise ValueError("Complete patch review is missing: preview")
    if not isinstance(decision_refs, dict):
        raise ValueError("Complete patch review decisions must be available")
    missing_refs = [
        part
        for part in ("apply", "reject")
        if not isinstance(decision_refs.get(part), ActionRef)
    ]
    if missing_refs:
        raise ValueError(f"Complete patch review is missing: {', '.join(missing_refs)}")
    return {
        "preview": preview_ref,
        "decisions": {
            "apply": decision_refs["apply"],
            "reject": decision_refs["reject"],
        },
    }


def complete_patch_review_actions_from_contract(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
) -> CompletePatchReviewActions:
    refs = complete_patch_review_action_refs_from_contract(card, review, patch_id=patch_id)
    preview_ref = refs["preview"]
    decision_refs = refs["decisions"]
    if not isinstance(preview_ref, ActionRef):
        raise ValueError("Complete patch review is missing: preview")
    if not isinstance(decision_refs, dict):
        raise ValueError("Complete patch review decisions must be available")
    apply_ref = decision_refs.get("apply")
    reject_ref = decision_refs.get("reject")
    if not isinstance(apply_ref, ActionRef):
        raise ValueError("Complete patch review is missing: apply")
    if not isinstance(reject_ref, ActionRef):
        raise ValueError("Complete patch review is missing: reject")
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")
    return CompletePatchReviewActions(
        patch_id=expected_patch_id,
        preview=preview_ref,
        apply=apply_ref,
        reject=reject_ref,
    )


def complete_patch_review_actions_from_card(
    card: dict[str, Any],
    *,
    patch_id: str,
) -> CompletePatchReviewActions:
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch review patch_id is required")

    embedded_review = card.get("patch_review")
    if embedded_review is not None:
        if not isinstance(embedded_review, dict):
            raise ValueError("Patch review contract must be an object")
        review = embedded_review
    else:
        review = build_complete_patch_review_contract(card, patch_id=expected_patch_id)
    resolve_patch_review_contract(card, review, patch_id=expected_patch_id)
    actions = complete_patch_review_actions_from_contract(
        card,
        review,
        patch_id=expected_patch_id,
    )
    embedded_actions = card.get("complete_patch_review_actions")
    if embedded_actions is not None:
        if not isinstance(embedded_actions, dict):
            raise ValueError("Complete patch review actions contract must be an object")
        if embedded_actions != actions.as_contract():
            raise ValueError("Complete patch review actions do not match engine-resolved actions")
    return actions


def complete_patch_review_action_from_card(
    card: dict[str, Any],
    *,
    patch_id: str,
    control: str,
) -> ActionRef:
    actions = complete_patch_review_actions_from_card(card, patch_id=patch_id)
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    if normalized_control == "preview":
        return actions.preview
    if normalized_control == "apply":
        return actions.apply
    if normalized_control == "reject":
        return actions.reject
    raise ValueError("Patch review control must be 'preview', 'apply', or 'reject'")


def build_patch_review_selection(
    card: dict[str, Any],
    review: dict[str, Any],
    *,
    patch_id: str,
    control: str,
) -> dict[str, Any]:
    resolved = resolve_patch_review_contract(card, review, patch_id=patch_id)
    normalized_control = control.strip().lower()
    normalized_control = _ACTION_TO_CONTROL.get(normalized_control, normalized_control)
    if normalized_control == "preview":
        if resolved["preview"] is None or not isinstance(review.get("preview"), dict):
            raise ValueError("Patch review preview is not available for the current patch")
        return deepcopy(review["preview"])
    if normalized_control not in {"apply", "reject"}:
        raise ValueError("Patch review control must be 'preview', 'apply', or 'reject'")

    decisions = review.get("decisions", [])
    if not isinstance(decisions, list):
        raise ValueError("Patch review decisions must be a list")
    resolved_decisions = {
        entry["decision"]
        for entry in resolved["decisions"]
        if isinstance(entry, dict)
    }
    if normalized_control not in resolved_decisions:
        raise ValueError(f"Patch review {normalized_control} is not available for the current patch")
    for entry in decisions:
        if not isinstance(entry, dict):
            raise ValueError("Patch review decision entry must be an object")
        if entry.get("decision") == normalized_control and isinstance(entry.get("selection"), dict):
            return deepcopy(entry["selection"])
    raise ValueError(f"Patch review {normalized_control} is not available for the current patch")


def patch_review_action_ref_from_selection(
    card: dict[str, Any],
    review: dict[str, Any],
    selection: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any]:
    return patch_review_action_selection_from_selection(
        card,
        review,
        selection,
        patch_id=patch_id,
    ).as_contract()


def patch_review_action_selection_from_selection(
    card: dict[str, Any],
    review: dict[str, Any],
    selection: dict[str, Any],
    *,
    patch_id: str,
) -> PatchReviewActionSelection:
    resolved = resolve_patch_review_selection(card, review, selection, patch_id=patch_id)
    action_ref = action_ref_from_selection(card, selection)
    if action_ref.id != resolved["action"].get("id"):
        raise ValueError("Patch review selection does not match the resolved action")

    decision = resolved.get("decision") if resolved["kind"] == "decision" else None
    if resolved["kind"] == "decision":
        if decision not in {"apply", "reject"}:
            raise ValueError("Patch review decision must be 'apply' or 'reject'")
    return PatchReviewActionSelection(
        kind=resolved["kind"],
        patch_id=resolved["patch_id"],
        action=action_ref,
        decision=decision,
    )


def resolve_patch_review_selection(
    card: dict[str, Any],
    review: dict[str, Any],
    selection: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any]:
    resolved = resolve_patch_review_contract(card, review, patch_id=patch_id)
    if not isinstance(selection, dict):
        raise ValueError("Patch review selection must be an object")

    preview_selection = review.get("preview")
    if (
        isinstance(preview_selection, dict)
        and selection == preview_selection
        and resolved["preview"] is not None
    ):
        return {
            "kind": "preview",
            "patch_id": patch_id.strip(),
            "action": resolved["preview"],
        }

    review_decisions = review.get("decisions", [])
    if not isinstance(review_decisions, list):
        raise ValueError("Patch review decisions must be a list")
    resolved_decisions = {
        entry["decision"]: entry["action"]
        for entry in resolved["decisions"]
        if isinstance(entry, dict)
    }
    for entry in review_decisions:
        if not isinstance(entry, dict):
            raise ValueError("Patch review decision entry must be an object")
        decision = str(entry.get("decision", "")).strip().lower()
        if entry.get("selection") == selection and decision in resolved_decisions:
            return {
                "kind": "decision",
                "patch_id": patch_id.strip(),
                "decision": decision,
                "action": resolved_decisions[decision],
            }

    raise ValueError("Patch review selection is not part of the current review contract")


def validate_patch_review_selection_metadata(selection: dict[str, Any]) -> None:
    """Check the engine-authority, demo-step, decision-group and execution-policy fields of a patch review selection."""
    if selection.get("action_authority") != PATCH_REVIEW_ACTION_AUTHORITY:
        raise ValueError("Patch review selection must be engine-authoritative")
    if selection.get("demo_path_step") != PATCH_REVIEW_DEMO_PATH_STEP:
        raise ValueError("Patch review selection does not match the demo path step")
    execution_policy = selection.get("execution_policy")
    if not isinstance(execution_policy, dict):
        raise ValueError("Patch review selection must include execution_policy")
    patch_decision = selection.get("patch_decision")
    if patch_decision in {"apply", "reject"}:
        expected_policy = PATCH_REVIEW_EXECUTION_POLICY[patch_decision]
        if selection.get("decision_group") != PATCH_REVIEW_DECISION_GROUP:
            raise ValueError("Patch review selection decision group does not match engine policy")
    elif selection.get("patch_preview_contract_version") == PATCH_PREVIEW_CONTRACT_VERSION:
        expected_policy = PATCH_REVIEW_EXECUTION_POLICY["preview"]
    else:
        raise ValueError("Patch review selection must identify preview or decision policy")
    if execution_policy != expected_policy:
        raise ValueError("Patch review selection execution policy does not match engine policy")


def resolve_patch_decision_selection(
    card: dict[str, Any],
    selection: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any]:
    action = _resolve_card_selection_contract(
        card,
        selection,
        allowed_fields=PATCH_REVIEW_SELECTION_FIELDS,
        contract_name="patch decision selection",
    )
    if action.get("id") not in {"apply_patch", "reject_patch"}:
        raise ValueError("Action selection is not a patch decision")
    validate_selection_fields(
        selection,
        PATCH_DECISION_SELECTION_FIELDS,
        "patch decision selection",
    )
    payload = action.get("payload")
    action_patch_id = payload.get("patch_id") if isinstance(payload, dict) else None
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch decision patch_id is required")
    if selection.get("patch_id") != expected_patch_id:
        raise ValueError("Patch decision selection does not match the current patch")
    expected_decision = PATCH_DECISION_BY_ACTION_ID[str(action["id"])]
    decision_ver = selection.get("patch_decision_contract_version")
    if decision_ver != PATCH_DECISION_CONTRACT_VERSION or isinstance(decision_ver, bool):
        raise ValueError("Unsupported patch decision contract version")
    submitted_decision = selection.get("patch_decision")
    if submitted_decision not in {"apply", "reject"}:
        raise ValueError("Patch decision selection must include patch_decision")
    if submitted_decision != expected_decision:
        raise ValueError("Patch decision selection does not match the selected action")
    validate_patch_review_selection_metadata(selection)
    if action_patch_id != expected_patch_id:
        raise ValueError("Patch decision selection does not match the current patch")
    return action


def patch_decision_action_ref_from_selection(
    card: dict[str, Any],
    selection: dict[str, Any],
    *,
    patch_id: str,
) -> ActionRef:
    resolve_patch_decision_selection(card, selection, patch_id=patch_id)
    return action_ref_from_selection(card, selection)


def resolve_patch_decision_action(
    card: dict[str, Any],
    *,
    patch_id: str,
    decision: str,
) -> dict[str, Any]:
    selection = build_patch_decision_selection(card, patch_id=patch_id, decision=decision)
    expected_patch_id = patch_id.strip()
    return resolve_patch_decision_selection(card, selection, patch_id=expected_patch_id)


def resolve_patch_preview_selection(
    card: dict[str, Any],
    selection: dict[str, Any],
    *,
    patch_id: str,
) -> dict[str, Any]:
    action = _resolve_card_selection_contract(
        card,
        selection,
        allowed_fields=PATCH_REVIEW_SELECTION_FIELDS,
        contract_name="patch preview selection",
    )
    if action.get("id") != "preview_patch":
        raise ValueError("Action selection is not a patch preview")
    validate_selection_fields(
        selection,
        PATCH_PREVIEW_SELECTION_FIELDS,
        "patch preview selection",
    )
    payload = action.get("payload")
    action_patch_id = payload.get("patch_id") if isinstance(payload, dict) else None
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch preview patch_id is required")
    if selection.get("patch_id") != expected_patch_id:
        raise ValueError("Patch preview selection does not match the current patch")
    preview_ver = selection.get("patch_preview_contract_version")
    if preview_ver != PATCH_PREVIEW_CONTRACT_VERSION or isinstance(preview_ver, bool):
        raise ValueError("Unsupported patch preview contract version")
    validate_patch_review_selection_metadata(selection)
    if action_patch_id != expected_patch_id:
        raise ValueError("Patch preview selection does not match the current patch")
    return action


def patch_preview_action_ref_from_selection(
    card: dict[str, Any],
    selection: dict[str, Any],
    *,
    patch_id: str,
) -> ActionRef:
    resolve_patch_preview_selection(card, selection, patch_id=patch_id)
    return action_ref_from_selection(card, selection)


def build_patch_preview_selection(card: dict[str, Any], *, patch_id: str) -> dict[str, Any]:
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch preview patch_id is required")

    patch_preview = card.get("patch_preview")
    if not isinstance(patch_preview, dict) or patch_preview.get("patch_id") != expected_patch_id:
        patch_preview = materialize_patch_preview_contract(card, expected_patch_id)
    preview_ver = patch_preview.get("contract_version")
    if preview_ver != PATCH_PREVIEW_CONTRACT_VERSION or isinstance(preview_ver, bool):
        raise ValueError("Unsupported patch preview contract version")

    matching_entries = [
        entry for entry in patch_preview.get("previews", []) if isinstance(entry, dict)
    ]
    if len(matching_entries) != 1:
        raise ValueError("Patch preview is not available for the current patch")

    entry = matching_entries[0]
    selection = entry.get("selection")
    if isinstance(selection, dict):
        sel_ver = selection.get("contract_version")
        if sel_ver != ACTION_SELECTION_CONTRACT_VERSION or isinstance(sel_ver, bool):
            raise ValueError("Unsupported action selection contract version")
        if selection.get("selection_model") != "one_based_action_slot":
            raise ValueError("Unsupported action selection model")
        if selection.get("slot") != entry.get("slot"):
            raise ValueError("Patch preview selection does not match the current card")
        if selection.get("action_identity") != entry.get("action_identity"):
            raise ValueError("Patch preview selection does not match the current card")
        validate_patch_review_selection_metadata(selection)
        sel_preview_ver = selection.get("patch_preview_contract_version")
        if sel_preview_ver != PATCH_PREVIEW_CONTRACT_VERSION or isinstance(sel_preview_ver, bool):
            raise ValueError("Unsupported patch preview contract version")
        if selection.get("patch_id") != expected_patch_id:
            raise ValueError("Patch preview selection does not match the current patch")
        resolve_patch_preview_selection(card, selection, patch_id=expected_patch_id)
        return deepcopy(selection)
    selection = {
        "contract_version": ACTION_SELECTION_CONTRACT_VERSION,
        "selection_model": "one_based_action_slot",
        "slot": entry.get("slot"),
        "action_identity": entry.get("action_identity"),
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY["preview"]),
        "patch_preview_contract_version": PATCH_PREVIEW_CONTRACT_VERSION,
        "patch_id": expected_patch_id,
    }
    resolve_patch_preview_selection(card, selection, patch_id=expected_patch_id)
    return selection


def resolve_patch_preview_action(card: dict[str, Any], *, patch_id: str) -> dict[str, Any]:
    selection = build_patch_preview_selection(card, patch_id=patch_id)
    expected_patch_id = patch_id.strip()
    return resolve_patch_preview_selection(card, selection, patch_id=expected_patch_id)


def build_patch_decision_selection(
    card: dict[str, Any],
    *,
    patch_id: str,
    decision: str,
) -> dict[str, Any]:
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("Patch decision patch_id is required")

    normalized_decision = decision.strip().lower()
    if normalized_decision not in {"apply", "reject"}:
        raise ValueError("Patch decision must be 'apply' or 'reject'")

    patch_decision = card.get("patch_decision")
    if not isinstance(patch_decision, dict) or patch_decision.get("patch_id") != expected_patch_id:
        patch_decision = materialize_patch_decision_contract(card, expected_patch_id)
    decision_ver = patch_decision.get("contract_version")
    if decision_ver != PATCH_DECISION_CONTRACT_VERSION or isinstance(decision_ver, bool):
        raise ValueError("Unsupported patch decision contract version")

    matching_entries = [
        entry
        for entry in patch_decision.get("decisions", [])
        if isinstance(entry, dict) and entry.get("decision") == normalized_decision
    ]
    if len(matching_entries) != 1:
        raise ValueError(f"Patch decision '{normalized_decision}' is not available for the current patch")

    entry = matching_entries[0]
    selection = entry.get("selection")
    if isinstance(selection, dict):
        sel_ver = selection.get("contract_version")
        if sel_ver != ACTION_SELECTION_CONTRACT_VERSION or isinstance(sel_ver, bool):
            raise ValueError("Unsupported action selection contract version")
        if selection.get("selection_model") != "one_based_action_slot":
            raise ValueError("Unsupported action selection model")
        if selection.get("action_identity") != entry.get("action_identity"):
            raise ValueError("Patch decision selection does not match the current card")
        if selection.get("slot") != entry.get("slot"):
            raise ValueError("Patch decision selection does not match the current card")
        validate_patch_review_selection_metadata(selection)
        sel_decision_ver = selection.get("patch_decision_contract_version")
        if sel_decision_ver != PATCH_DECISION_CONTRACT_VERSION or isinstance(sel_decision_ver, bool):
            raise ValueError("Unsupported patch decision contract version")
        if selection.get("patch_decision") != normalized_decision:
            raise ValueError("Patch decision selection does not match the selected action")
        if selection.get("patch_id") != expected_patch_id:
            raise ValueError("Patch decision selection does not match the current patch")
        resolve_patch_decision_selection(card, selection, patch_id=expected_patch_id)
        return deepcopy(selection)
    selection = {
        "contract_version": ACTION_SELECTION_CONTRACT_VERSION,
        "selection_model": "one_based_action_slot",
        "slot": entry.get("slot"),
        "action_identity": entry.get("action_identity"),
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        "demo_path_step": PATCH_REVIEW_DEMO_PATH_STEP,
        "execution_policy": deepcopy(PATCH_REVIEW_EXECUTION_POLICY[normalized_decision]),
        "patch_decision_contract_version": PATCH_DECISION_CONTRACT_VERSION,
        "decision_group": PATCH_REVIEW_DECISION_GROUP,
        "patch_decision": normalized_decision,
        "patch_id": expected_patch_id,
    }
    resolve_patch_decision_selection(card, selection, patch_id=expected_patch_id)
    return selection


def build_patch_decision_from_engine_loop_outcome(
    card: dict[str, Any],
    outcome: "EngineLoopOutcome",
    *,
    decision: str,
) -> dict[str, Any]:
    """Build a typed patch decision selection from a summarized EngineLoopOutcome.

    Bridges the polling loop (which yields an EngineLoopOutcome dict) to
    ``build_patch_decision_selection`` without requiring the caller to extract
    patch_id manually.  Raises ValueError if the outcome has no patch_id (e.g.
    a retrieval-only run) or if the decision is not valid for the current state.
    """
    from exegesis_shared.models.patch_review_state import PatchReviewState

    state = PatchReviewState.from_engine_loop_outcome(outcome)
    if state is None:
        raise ValueError(
            "outcome contains no patch_id; cannot build a patch decision selection"
        )
    normalized_decision = decision.strip().lower()
    if normalized_decision not in state.available_controls():
        available = ", ".join(repr(c) for c in state.available_controls()) or "<none>"
        raise ValueError(
            f"decision {decision!r} is not available in the current patch review state; "
            f"available controls: {available}"
        )
    return build_patch_decision_selection(card, patch_id=state.patch_id, decision=normalized_decision)
