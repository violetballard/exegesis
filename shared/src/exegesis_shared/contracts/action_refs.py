"""Core action contract: ``ActionRef``, the allowed-action vocabulary and payload schemas,
canonical action ordering, card action selection and the policy-gated executor.

Every name here is re-exported from ``exegesis_shared.contracts.actions``.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
import json
from typing import Any, Callable, Protocol

ACTION_SELECTION_CONTRACT_VERSION = 1

ALLOWED_ACTION_IDS: tuple[str, ...] = (
    "preview_patch",
    "apply_patch",
    "reject_patch",
    "open_section",
    "open_corpus_item",
    "promote_to_basket",
    "pin_to_context_set",
    "create_context_set",
    "gather_context",
    "run_agent",
    "refresh_license",
    "export_document",
    "copy_to_clipboard",
    "compact",
    "expand",
    "rebuild",
    "pin",
    "unpin",
    "restore_raw",
    "save_to_project",
)
PATCH_DECISION_ACTION_IDS: tuple[str, ...] = ("apply_patch", "reject_patch")

PATCH_REVIEW_ACTION_AUTHORITY = "engine_revalidated"

PATCH_REVIEW_CONFIRMATION_TITLES: dict[str, str] = {
    "apply_patch": "Apply patch?",
    "reject_patch": "Reject patch?",
}

ENGINE_NORMALIZED_ACTION_PAYLOAD_FIELDS: dict[str, tuple[str, ...]] = {
    "preview_patch": ("patch_id",),
    "apply_patch": ("patch_id",),
    "reject_patch": ("patch_id",),
    "open_section": ("section_id",),
    "open_corpus_item": ("item_id",),
    "promote_to_basket": ("item_id",),
    "pin_to_context_set": ("item_id", "context_set_id"),
    "create_context_set": ("name",),
    "gather_context": ("basket_id", "context_set_id"),
    "run_agent": ("operation",),
    "export_document": ("format",),
    "compact": ("target_budget", "protected_entry_ids"),
    "expand": ("compaction_id",),
    "rebuild": ("compaction_id",),
    "pin": ("entry_id",),
    "unpin": ("entry_id",),
    "restore_raw": ("compaction_id",),
    "save_to_project": ("card_id",),
}

CANONICAL_ACTION_ORDER: tuple[str, ...] = (
    "preview_patch",
    "apply_patch",
    "reject_patch",
    "open_section",
    "open_corpus_item",
    "promote_to_basket",
    "pin_to_context_set",
    "create_context_set",
    "gather_context",
    "copy_to_clipboard",
    "export_document",
    "refresh_license",
    "run_agent",
    "compact",
    "expand",
    "rebuild",
    "pin",
    "unpin",
    "restore_raw",
    "save_to_project",
)
CANONICAL_ACTION_PRIORITY: dict[str, int] = {
    action_id: index for index, action_id in enumerate(CANONICAL_ACTION_ORDER)
}
_ALLOWED_ACTION_SET = set(ALLOWED_ACTION_IDS)
POLICY_SENSITIVE_ACTION_IDS: tuple[str, ...] = (
    "apply_patch",
    "reject_patch",
    "run_agent",
    "refresh_license",
    "export_document",
    "save_to_project",
)
_POLICY_SENSITIVE_ACTION_SET = set(POLICY_SENSITIVE_ACTION_IDS)
if set(CANONICAL_ACTION_ORDER) != _ALLOWED_ACTION_SET:
    raise RuntimeError("A2UI canonical action order must match allowed action IDs")

_ACTION_SCHEMAS: dict[str, dict[str, type]] = {
    "preview_patch": {"patch_id": str},
    "apply_patch": {"patch_id": str},
    "reject_patch": {"patch_id": str},
    "open_section": {"section_id": str},
    "open_corpus_item": {"item_id": str},
    "promote_to_basket": {"item_id": str},
    "pin_to_context_set": {"item_id": str, "context_set_id": str},
    "create_context_set": {"name": str},
    "gather_context": {"basket_id": str, "context_set_id": str},
    "run_agent": {"operation": str},
    "refresh_license": {},
    "export_document": {"format": str},
    "copy_to_clipboard": {"text": str},
    "compact": {"target_budget": int, "protected_entry_ids": list},
    "expand": {"compaction_id": str},
    "rebuild": {"compaction_id": str},
    "pin": {"entry_id": str},
    "unpin": {"entry_id": str},
    "restore_raw": {"compaction_id": str},
    "save_to_project": {"card_id": str},
}
_ACTION_REF_FIELDS: frozenset[str] = frozenset(
    {"id", "label", "payload", "confirm", "policy_sensitive"}
)
ACTION_SELECTION_FIELDS: frozenset[str] = frozenset(
    {"contract_version", "selection_model", "slot", "action_identity"}
)
PATCH_PREVIEW_SELECTION_FIELDS: frozenset[str] = ACTION_SELECTION_FIELDS | frozenset(
    {
        "action_authority",
        "demo_path_step",
        "execution_policy",
        "patch_preview_contract_version",
        "patch_id",
    }
)
PATCH_DECISION_SELECTION_FIELDS: frozenset[str] = ACTION_SELECTION_FIELDS | frozenset(
    {
        "action_authority",
        "demo_path_step",
        "execution_policy",
        "patch_decision_contract_version",
        "decision_group",
        "patch_decision",
        "patch_id",
    }
)
PATCH_REVIEW_SELECTION_FIELDS: frozenset[str] = (
    PATCH_PREVIEW_SELECTION_FIELDS | PATCH_DECISION_SELECTION_FIELDS
)


@dataclass(frozen=True)
class ActionRef:
    id: str
    label: str
    payload: dict[str, Any]
    confirm: dict[str, str] | None = None
    policy_sensitive: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("ActionRef.id must be a non-empty string")
        if self.id != self.id.strip():
            raise ValueError("ActionRef.id must be normalized")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("ActionRef.label must be a non-empty string")
        if not isinstance(self.payload, dict):
            raise ValueError("ActionRef.payload must be a dict")
        for key in self.payload:
            if not isinstance(key, str) or not key.strip():
                raise ValueError("Payload field names must be non-empty strings")
            if key != key.strip():
                raise ValueError("ActionRef.payload keys must be normalized")
        if self.confirm is not None:
            if not isinstance(self.confirm, dict):
                raise ValueError("ActionRef.confirm must be a dict or None")
            if "title" not in self.confirm:
                raise ValueError("ActionRef.confirm must contain key 'title'")
            for k, v in self.confirm.items():
                if not isinstance(k, str) or not k.strip():
                    raise ValueError("ActionRef.confirm keys must be non-empty strings")
                if k != k.strip():
                    raise ValueError("ActionRef.confirm keys must be normalized")
                if not isinstance(v, str) or not v.strip():
                    raise ValueError("ActionRef.confirm values must be non-empty strings")
                if v != v.strip():
                    raise ValueError("ActionRef.confirm values must be normalized")
        if not isinstance(self.policy_sensitive, bool):
            raise ValueError("ActionRef.policy_sensitive must be a bool")
        validate_action_ref(self.as_contract(), normalize_label_payload=False)

    def as_contract(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "label": self.label,
            "payload": deepcopy(self.payload),
        }
        if self.confirm is not None:
            payload["confirm"] = deepcopy(self.confirm)
        if self.policy_sensitive:
            payload["policy_sensitive"] = True
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionRef:
        """Construct an ActionRef from a dictionary representation."""
        if not isinstance(data, dict):
            raise ValueError("ActionRef data must be a dict")
        unexpected_keys = set(data) - {"id", "label", "payload", "confirm", "policy_sensitive"}
        if unexpected_keys:
            field_list = ", ".join(sorted(unexpected_keys))
            raise ValueError(f"Unsupported ActionRef field(s): {field_list}")
        for key in ("id", "label", "payload"):
            if key not in data:
                raise ValueError(f"ActionRef data missing required key: {key}")
        confirm = data.get("confirm")
        if confirm is not None:
            if isinstance(confirm, dict):
                confirm = dict(confirm)
        return cls(
            id=data["id"],
            label=data["label"],
            payload=dict(data["payload"]),
            confirm=confirm,
            policy_sensitive=data.get("policy_sensitive", False),
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the dictionary representation of this action reference."""
        return self.as_contract()


class PolicyGate(Protocol):
    def allow_action(self, action_id: str, payload: dict[str, Any], *, policy_sensitive: bool) -> bool:
        ...


def validate_action_capabilities(capabilities: Any) -> None:
    actions_supported = getattr(capabilities, "actions_supported", None)
    if not isinstance(actions_supported, tuple):
        raise ValueError("actions_supported must be a tuple")
    seen: set[str] = set()
    for action_id in actions_supported:
        if not isinstance(action_id, str) or not action_id.strip():
            raise ValueError("actions_supported entries must be non-empty strings")
        normalized = action_id.strip()
        if action_id != normalized:
            raise ValueError(f"actions_supported entries must be normalized: {normalized}")
        if action_id not in _ALLOWED_ACTION_SET:
            raise ValueError(f"Unknown action in capabilities: {action_id}")
        if action_id in seen:
            raise ValueError(f"actions_supported entries must be unique: {action_id}")
        seen.add(action_id)


def canonical_action_key(action: dict[str, Any]) -> str:
    return json.dumps(action, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def canonical_action_identity_key(action: dict[str, Any]) -> str:
    identity = {
        "confirm": action.get("confirm"),
        "id": action.get("id"),
        "payload": action.get("payload"),
        "policy_sensitive": action.get("policy_sensitive", False),
    }
    return json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def action_priority(action: dict[str, Any]) -> tuple[int, str, str, str]:
    action_id = str(action.get("id", ""))
    priority = CANONICAL_ACTION_PRIORITY.get(action_id, len(CANONICAL_ACTION_ORDER))
    return (priority, action_id, canonical_action_identity_key(action), canonical_action_key(action))


def action_ref_is_valid(action: Any, *, normalize_label_payload: bool = True) -> bool:
    """Return whether ``action`` passes ``validate_action_ref``.

    Card materialization drops invalid action refs instead of failing the whole
    card; this predicate is the single place that turns the validation error
    into that drop decision.
    """
    try:
        validate_action_ref(action, normalize_label_payload=normalize_label_payload)
    except ValueError:
        return False
    return True


def canonicalize_action_order(actions: list[Any]) -> list[dict[str, Any]]:
    valid_actions = [
        action for action in actions if action_ref_is_valid(action, normalize_label_payload=False)
    ]
    return [deepcopy(action) for action in sorted(valid_actions, key=action_priority)]


def materialize_card_actions(card: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    raw_actions = card.get("actions", [])
    if not isinstance(raw_actions, list):
        return []

    by_identity: dict[str, dict[str, Any]] = {}
    for action in raw_actions:
        if not action_ref_is_valid(action, normalize_label_payload=False):
            continue
        action = _materialize_engine_authoritative_action(action)
        identity_key = canonical_action_identity_key(action)
        current = by_identity.get(identity_key)
        if current is None or canonical_action_key(action) < canonical_action_key(current):
            by_identity[identity_key] = deepcopy(action)
    return canonicalize_action_order(list(by_identity.values()))


def _materialize_engine_authoritative_action(action: dict[str, Any]) -> dict[str, Any]:
    confirm = action.get("confirm")
    action_ref = ActionRef(
        id=str(action["id"]),
        label=str(action["label"]),
        payload=deepcopy(action["payload"]),
        confirm=deepcopy(confirm) if isinstance(confirm, dict) else None,
        policy_sensitive=action.get("policy_sensitive", False),
    )
    return engine_authoritative_action_ref(action_ref).as_contract()


def materialize_action_selection_contract(card: dict[str, Any]) -> dict[str, Any]:
    return {
        "contract_version": ACTION_SELECTION_CONTRACT_VERSION,
        "selection_model": "one_based_action_slot",
        "order": [
            {
                "slot": slot,
                "action_id": str(action["id"]),
                "action_identity": canonical_action_identity_key(action),
            }
            for slot, action in enumerate(materialize_card_actions(card), start=1)
        ],
    }


def resolve_card_selection(card: dict[str, Any], selected_action_id: str) -> dict[str, Any]:
    actions = materialize_card_actions(card)
    matches = [action for action in actions if action.get("id") == selected_action_id]
    if len(matches) == 1:
        action = matches[0]
        validate_action_ref(action)
        return action
    if len(matches) > 1:
        raise ValueError(
            f"Action '{selected_action_id}' is ambiguous on card. "
            "Use one-based action selection for duplicate action IDs."
        )
    action_ids = [a.get("id", "<unknown>") for a in actions]
    raise ValueError(f"Action '{selected_action_id}' not found on card. Available: {action_ids}")


def resolve_card_selection_by_index(card: dict[str, Any], selected_action_index: int) -> dict[str, Any]:
    if not isinstance(selected_action_index, int) or isinstance(selected_action_index, bool):
        raise TypeError("Action selection index must be an integer")
    if selected_action_index < 1:
        raise ValueError("Action selection index must be one-based")

    action_sequence = materialize_card_actions(card)
    try:
        action = action_sequence[selected_action_index - 1]
    except IndexError as exc:
        raise ValueError(
            f"Action selection index {selected_action_index} not found. "
            f"Available range: 1..{len(action_sequence)}"
        ) from exc
    validate_action_ref(action)
    return action


def resolve_card_selection_contract(card: dict[str, Any], selection: dict[str, Any]) -> dict[str, Any]:
    return _resolve_card_selection_contract(
        card,
        selection,
        allowed_fields=ACTION_SELECTION_FIELDS,
        contract_name="action selection",
    )


def resolve_card_selection_execution(
    card: dict[str, Any],
    selection: dict[str, Any],
    *,
    capabilities: Any,
) -> dict[str, Any]:
    validate_action_capabilities(capabilities)
    action = resolve_card_selection_contract(card, selection)
    action_ref = engine_authoritative_action_ref(_action_ref_from_contract(action))
    if not (
        capabilities.supports_action(action_ref.id)
        if hasattr(capabilities, "supports_action")
        else (action_ref.id in set(capabilities.actions_supported))
    ):
        raise ValueError("Action not supported by client")
    return {
        "selection": deepcopy(selection),
        "action_contract": action_ref.as_contract(),
        "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        "execution_policy": {
            "policy_gate": "required" if action_ref.policy_sensitive else "optional",
            "requires_confirmation": action_ref.confirm is not None,
            "action_authority": PATCH_REVIEW_ACTION_AUTHORITY,
        },
    }


def validate_selection_fields(
    selection: dict[str, Any],
    allowed_fields: frozenset[str],
    contract_name: str,
) -> None:
    """Reject any selection field outside ``allowed_fields``."""
    unexpected_fields = set(selection) - allowed_fields
    if unexpected_fields:
        field_list = ", ".join(sorted(unexpected_fields))
        raise ValueError(f"Unsupported {contract_name} field(s): {field_list}")


def action_ref_from_selection(card: dict[str, Any], selection: dict[str, Any]) -> ActionRef:
    allowed_fields = (
        PATCH_REVIEW_SELECTION_FIELDS
        if {
            "action_authority",
            "demo_path_step",
            "patch_id",
        }.issubset(selection)
        else ACTION_SELECTION_FIELDS
    )
    action = _resolve_card_selection_contract(
        card,
        selection,
        allowed_fields=allowed_fields,
        contract_name="action selection",
    )
    validate_action_ref(action)
    confirm = action.get("confirm")
    if isinstance(confirm, dict):
        confirm = deepcopy(confirm)
    return ActionRef(
        id=str(action["id"]),
        label=str(action["label"]).strip(),
        payload=deepcopy(action["payload"]),
        confirm=confirm,
        policy_sensitive=action.get("policy_sensitive", False),
    )


def _resolve_card_selection_contract(
    card: dict[str, Any],
    selection: dict[str, Any],
    *,
    allowed_fields: frozenset[str] | set[str],
    contract_name: str,
) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    if not isinstance(selection, dict):
        raise ValueError("Action selection must be an object")
    validate_selection_fields(selection, frozenset(allowed_fields), contract_name)
    contract_ver = selection.get("contract_version")
    if contract_ver != ACTION_SELECTION_CONTRACT_VERSION or isinstance(contract_ver, bool):
        raise ValueError("Unsupported action selection contract version")
    if selection.get("selection_model") != "one_based_action_slot":
        raise ValueError("Unsupported action selection model")

    slot = selection.get("slot")
    action = resolve_card_selection_by_index(card, slot)
    expected_identity = canonical_action_identity_key(action)
    submitted_identity = selection.get("action_identity")
    if submitted_identity != expected_identity:
        raise ValueError("Action selection identity does not match the current card")
    return action


def validate_action_ref(
    action: Any,
    *,
    normalize_check: bool = True,
    normalize_label_payload: bool = True,
) -> None:
    if not isinstance(action, dict):
        raise ValueError("ActionRef must be an object")
    unexpected_fields = set(action) - _ACTION_REF_FIELDS
    if unexpected_fields:
        field_list = ", ".join(sorted(unexpected_fields))
        raise ValueError(f"Unsupported action field(s): {field_list}")
    action_id = action.get("id")
    if not isinstance(action_id, str) or not action_id.strip():
        raise ValueError("Action id is required")
    if action_id != action_id.strip():
        raise ValueError("Action id must be normalized")
    if action_id not in _ALLOWED_ACTION_SET:
        raise ValueError(f"Unsupported action id: {action_id}")
    label = action.get("label")
    if not isinstance(label, str) or not label.strip():
        raise ValueError("Action label is required")
    if normalize_check and normalize_label_payload and label != label.strip():
        raise ValueError("Action label must be normalized")
    payload = action.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("Action payload must be an object")
    _validate_action_payload(action_id, payload, normalize_check=(normalize_check and normalize_label_payload))
    confirm = action.get("confirm")
    if confirm is not None:
        if not isinstance(confirm, dict):
            raise ValueError("Action confirm must be an object")
        if "title" not in confirm:
            raise ValueError("Action confirm object must contain 'title'")
        unexpected_confirm_fields = set(confirm) - {"title"}
        if unexpected_confirm_fields:
            field_list = ", ".join(sorted(unexpected_confirm_fields))
            raise ValueError(f"Unsupported action confirm field(s): {field_list}")
        for key, value in confirm.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("Action confirm keys must be non-empty strings")
            if normalize_check and key != key.strip():
                raise ValueError("Action confirm keys must be normalized")
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Action confirm values must be non-empty strings")
            if normalize_check and value != value.strip():
                raise ValueError("Action confirm values must be normalized")
    policy_sensitive = action.get("policy_sensitive", False)
    if not isinstance(policy_sensitive, bool):
        raise ValueError("Action policy_sensitive must be a boolean")


def _action_ref_from_contract(action: dict[str, Any]) -> ActionRef:
    validate_action_ref(action)
    return ActionRef.from_dict(action)



def execute_action_with_policy_gate(
    *,
    action: ActionRef,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    validate_action_capabilities(capabilities)
    action = engine_authoritative_action_ref(action)
    validate_action_ref(action.as_contract())
    if action.id not in _ALLOWED_ACTION_SET:
        raise ValueError("Unknown action id")
    if not (
        capabilities.supports_action(action.id)
        if hasattr(capabilities, "supports_action")
        else (action.id in set(capabilities.actions_supported))
    ):
        raise ValueError("Action not supported by client")
    policy_sensitive = action.policy_sensitive or is_policy_sensitive_action(action.id)
    if policy_sensitive != action.policy_sensitive:
        action = replace(action, policy_sensitive=policy_sensitive)
        validate_action_ref(action.as_contract())
    policy_decision = policy_gate.allow_action(
        action.id,
        action.payload,
        policy_sensitive=policy_sensitive,
    )
    if not isinstance(policy_decision, bool):
        raise ValueError("PolicyGate allow_action must return bool")
    if not policy_decision:
        raise PermissionError("PolicyGate blocked action")
    return executor(action)


def execute_card_selection_with_policy_gate(
    *,
    card: dict[str, Any],
    selection: dict[str, Any],
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    execution = resolve_card_selection_execution(card, selection, capabilities=capabilities)
    return execute_action_with_policy_gate(
        action=_action_ref_from_contract(execution["action_contract"]),
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def engine_authoritative_action_ref(action: ActionRef) -> ActionRef:
    validate_action_ref(action.as_contract(), normalize_label_payload=False)
    normalized_label = action.label.strip()
    if normalized_label != action.label:
        action = replace(action, label=normalized_label)
        validate_action_ref(action.as_contract(), normalize_label_payload=False)
    normalized_fields = ENGINE_NORMALIZED_ACTION_PAYLOAD_FIELDS.get(action.id, ())
    if normalized_fields:
        normalized_payload = dict(action.payload)
        changed = False
        for field_name in normalized_fields:
            value = normalized_payload.get(field_name)
            if isinstance(value, str):
                normalized_value = value.strip()
                if normalized_value != value:
                    normalized_payload[field_name] = normalized_value
                    changed = True
        if changed:
            action = replace(action, payload=normalized_payload)
            validate_action_ref(action.as_contract(), normalize_label_payload=False)
    if action.id == "preview_patch":
        if action.confirm is not None or action.policy_sensitive:
            return replace(action, confirm=None, policy_sensitive=False)
    if action.id in PATCH_DECISION_ACTION_IDS:
        confirm = {"title": PATCH_REVIEW_CONFIRMATION_TITLES[action.id]}
        if action.confirm != confirm or not action.policy_sensitive:
            return replace(action, confirm=confirm, policy_sensitive=True)
        return action
    if is_policy_sensitive_action(action.id):
        if action.confirm is not None or not action.policy_sensitive:
            return replace(action, confirm=None, policy_sensitive=True)
        return action
    if action.confirm is not None or action.policy_sensitive:
        return replace(action, confirm=None, policy_sensitive=False)
    return action


def validate_engine_authoritative_action_ref(action: ActionRef) -> None:
    """Require an action to already match the engine-authoritative contract."""
    validate_action_ref(action.as_contract(), normalize_label_payload=False)
    normalized = engine_authoritative_action_ref(action)
    if normalized.as_contract() != action.as_contract():
        raise ValueError("ActionRef must match engine-authoritative action contract")


def is_policy_sensitive_action(action_id: str) -> bool:
    return action_id in _POLICY_SENSITIVE_ACTION_SET


def _validate_action_payload(action_id: str, payload: dict[str, Any], *, normalize_check: bool = True) -> None:
    schema = _ACTION_SCHEMAS.get(action_id)
    if schema is None:
        raise ValueError(f"Unsupported action id: {action_id}")
    for key in payload:
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"Payload field names must be non-empty strings for action '{action_id}'")
        if key != key.strip():
            raise ValueError(f"Payload field names must be normalized for action '{action_id}'")
    unexpected_fields = set(payload) - set(schema)
    if unexpected_fields:
        field_list = ", ".join(sorted(unexpected_fields))
        raise ValueError(f"Unsupported payload field(s) for action '{action_id}': {field_list}")
    for key, value_type in schema.items():
        if key not in payload:
            raise ValueError(f"Missing payload field '{key}' for action '{action_id}'")
        val = payload[key]
        if not isinstance(val, value_type) or (value_type is int and isinstance(val, bool)):
            raise ValueError(f"Payload field '{key}' must be of type {value_type.__name__}")
        if value_type is str:
            if not val.strip():
                raise ValueError(f"Payload field '{key}' is required for action '{action_id}'")
            if normalize_check and val != val.strip():
                raise ValueError(f"Payload field '{key}' must be normalized for action '{action_id}'")
        elif key == "protected_entry_ids":
            if not isinstance(val, list):
                raise ValueError("Payload field 'protected_entry_ids' must be a list")
            for item in val:
                if not isinstance(item, str):
                    raise ValueError("Payload field 'protected_entry_ids' must be a list of strings")
                if not item.strip():
                    raise ValueError("Payload field 'protected_entry_ids' cannot contain empty strings")
                if normalize_check and item != item.strip():
                    raise ValueError("Payload field 'protected_entry_ids' strings must be normalized")
