"""Typed card-item action entry points.

Each entry point validates that the caller names a real item (or identifier)
on a specific card type, builds the canonical ``ActionRef`` for that action and
hands it to :func:`execute_action_with_policy_gate`, which stays the single
authority for capability, payload and policy checks.

All public names are re-exported from ``exegesis_shared.contracts.actions`` and
``exegesis_shared.contracts``.
"""

from __future__ import annotations

from typing import Any, Callable

from exegesis_shared.contracts.action_refs import (
    ActionRef,
    PolicyGate,
    execute_action_with_policy_gate,
)

# Card type -> the list field whose entries carry ``item_id``.
_CARD_ITEM_COLLECTIONS: dict[str, str] = {
    "RetrievalResultsCard": "results",
    "ContextSetCard": "items",
}

# Label each typed entry point gives the action it builds.
_CARD_ITEM_ACTION_LABELS: dict[str, str] = {
    "promote_to_basket": "Add to basket",
    "open_corpus_item": "Open",
    "pin_to_context_set": "Pin to context",
    "gather_context": "Gather context",
    "create_context_set": "Create context set",
}


def _require_card(card: Any, card_type: str, entry_point: str) -> None:
    if not isinstance(card, dict) or card.get("type") != card_type:
        raise ValueError(f"{entry_point} requires a {card_type}")


def _require_normalized_argument(value: Any, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    if value != value.strip():
        raise ValueError(f"{field_name} must be normalized")


def _require_card_identifier(card: dict[str, Any], field_name: str, action_id: str) -> str:
    value = card.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{card['type']} must have a non-empty {field_name} for {action_id}")
    if value != value.strip():
        raise ValueError(f"{field_name} must be normalized")
    return value


def _require_card_item(card: dict[str, Any], item_id: str) -> None:
    card_type = card["type"]
    collection = _CARD_ITEM_COLLECTIONS[card_type]
    item_ids = {entry.get("item_id") for entry in card.get(collection, []) if isinstance(entry, dict)}
    if item_id not in item_ids:
        raise ValueError(f"item_id '{item_id}' not found in {card_type} {collection}")


def _execute_card_item_action_with_policy_gate(
    *,
    action_id: str,
    payload: dict[str, Any],
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    action = ActionRef(
        id=action_id,
        label=_CARD_ITEM_ACTION_LABELS[action_id],
        payload=payload,
        confirm=None,
        policy_sensitive=False,
    )
    return execute_action_with_policy_gate(
        action=action,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def _execute_item_action_on_card(
    *,
    entry_point: str,
    card_type: str,
    action_id: str,
    card: Any,
    item_id: Any,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    _require_card(card, card_type, entry_point)
    _require_normalized_argument(item_id, "item_id")
    _require_card_item(card, item_id)
    return _execute_card_item_action_with_policy_gate(
        action_id=action_id,
        payload={"item_id": item_id},
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_retrieval_promote_with_policy_gate(
    *,
    card: dict[str, Any],
    item_id: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Typed entry point for promote_to_basket from a RetrievalResultsCard."""
    return _execute_item_action_on_card(
        entry_point="execute_retrieval_promote_with_policy_gate",
        card_type="RetrievalResultsCard",
        action_id="promote_to_basket",
        card=card,
        item_id=item_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_retrieval_open_corpus_item_with_policy_gate(
    *,
    card: dict[str, Any],
    item_id: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Typed entry point for open_corpus_item from a RetrievalResultsCard."""
    return _execute_item_action_on_card(
        entry_point="execute_retrieval_open_corpus_item_with_policy_gate",
        card_type="RetrievalResultsCard",
        action_id="open_corpus_item",
        card=card,
        item_id=item_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_retrieval_pin_to_context_set_with_policy_gate(
    *,
    card: dict[str, Any],
    item_id: str,
    context_set_id: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Typed entry point for pin_to_context_set from a RetrievalResultsCard."""
    _require_card(card, "RetrievalResultsCard", "execute_retrieval_pin_to_context_set_with_policy_gate")
    _require_normalized_argument(item_id, "item_id")
    _require_normalized_argument(context_set_id, "context_set_id")
    _require_card_item(card, item_id)
    return _execute_card_item_action_with_policy_gate(
        action_id="pin_to_context_set",
        payload={"item_id": item_id, "context_set_id": context_set_id},
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_basket_gather_context_with_policy_gate(
    *,
    card: dict[str, Any],
    context_set_id: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Typed entry point for gather_context from a BasketCard."""
    _require_card(card, "BasketCard", "execute_basket_gather_context_with_policy_gate")
    basket_id = _require_card_identifier(card, "basket_id", "gather_context")
    _require_normalized_argument(context_set_id, "context_set_id")
    return _execute_card_item_action_with_policy_gate(
        action_id="gather_context",
        payload={"basket_id": basket_id, "context_set_id": context_set_id},
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_basket_create_context_set_with_policy_gate(
    *,
    card: dict[str, Any],
    name: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Typed entry point for create_context_set from a BasketCard."""
    _require_card(card, "BasketCard", "execute_basket_create_context_set_with_policy_gate")
    _require_normalized_argument(name, "name")
    return _execute_card_item_action_with_policy_gate(
        action_id="create_context_set",
        payload={"name": name},
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_context_set_pin_with_policy_gate(
    *,
    card: dict[str, Any],
    item_id: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Typed entry point for pin_to_context_set from a ContextSetCard."""
    _require_card(card, "ContextSetCard", "execute_context_set_pin_with_policy_gate")
    context_set_id = _require_card_identifier(card, "context_set_id", "pin_to_context_set")
    _require_normalized_argument(item_id, "item_id")
    _require_card_item(card, item_id)
    return _execute_card_item_action_with_policy_gate(
        action_id="pin_to_context_set",
        payload={"item_id": item_id, "context_set_id": context_set_id},
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_context_set_open_corpus_item_with_policy_gate(
    *,
    card: dict[str, Any],
    item_id: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Typed entry point for open_corpus_item from a ContextSetCard."""
    return _execute_item_action_on_card(
        entry_point="execute_context_set_open_corpus_item_with_policy_gate",
        card_type="ContextSetCard",
        action_id="open_corpus_item",
        card=card,
        item_id=item_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_context_set_promote_to_basket_with_policy_gate(
    *,
    card: dict[str, Any],
    item_id: str,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Typed entry point for promote_to_basket from a ContextSetCard."""
    return _execute_item_action_on_card(
        entry_point="execute_context_set_promote_to_basket_with_policy_gate",
        card_type="ContextSetCard",
        action_id="promote_to_basket",
        card=card,
        item_id=item_id,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


__all__ = [
    "execute_basket_create_context_set_with_policy_gate",
    "execute_basket_gather_context_with_policy_gate",
    "execute_context_set_open_corpus_item_with_policy_gate",
    "execute_context_set_pin_with_policy_gate",
    "execute_context_set_promote_to_basket_with_policy_gate",
    "execute_retrieval_open_corpus_item_with_policy_gate",
    "execute_retrieval_pin_to_context_set_with_policy_gate",
    "execute_retrieval_promote_with_policy_gate",
]
