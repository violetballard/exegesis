"""A2UI capability negotiation: ``A2UICapabilities``, the session store, capability
validation, and the patch-review and demo-path capability checks.

Every name here is re-exported from ``exegesis_shared.contracts.cards``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from exegesis_shared.contracts.action_refs import (
    ALLOWED_ACTION_IDS,
)
from exegesis_shared.contracts.card_schemas import (
    BASKET_CARD_TYPE,
    CONTEXT_SET_CARD_TYPE,
    GENERIC_CARD_TYPE,
    PROPOSED_EDIT_CARD_TYPE,
    REQUIRED_PRIMITIVE_BLOCKS,
    RETRIEVAL_RESULTS_CARD_TYPE,
    _PRIMITIVE_BLOCK_SET,
)
from exegesis_shared.contracts.patch_review import (
    validate_complete_patch_review_capabilities,
)
from exegesis_shared.contracts.patch_review_cli import (
    resolve_complete_patch_review_cli_command_execution,
    resolve_complete_patch_review_control_execution,
    resolve_complete_patch_review_decision_cli_command_execution,
)

A2UI_VERSION = 1
A2UI_V1_PROTOCOL_VERSION = 1

# Capability set required for v1.0 compatibility
MINIMUM_V1_CAPABILITIES = {
    "a2ui_version": A2UI_V1_PROTOCOL_VERSION,
    "client_name": "Exegesis-Core",
    "cards_supported": (
        GENERIC_CARD_TYPE,
        PROPOSED_EDIT_CARD_TYPE,
    ),
    "primitive_blocks_supported": REQUIRED_PRIMITIVE_BLOCKS,
    "actions_supported": (
        "preview_patch",
        "apply_patch",
        "reject_patch",
    ),
    "max_payload_bytes": 1024 * 512,
    "supports_streaming": False,
}

_ALLOWED_ACTION_SET = set(ALLOWED_ACTION_IDS)

DEMO_CONTEXT_CARD_TYPES: tuple[str, ...] = (
    RETRIEVAL_RESULTS_CARD_TYPE,
    BASKET_CARD_TYPE,
    CONTEXT_SET_CARD_TYPE,
)
DEMO_CONTEXT_ACTION_IDS: tuple[str, ...] = (
    "open_corpus_item",
    "promote_to_basket",
    "pin_to_context_set",
    "create_context_set",
    "gather_context",
)


@dataclass(frozen=True)
class A2UICapabilities:
    a2ui_version: int
    client_name: str
    cards_supported: tuple[str, ...]
    primitive_blocks_supported: tuple[str, ...]
    actions_supported: tuple[str, ...]
    max_payload_bytes: int
    supports_streaming: bool

    def supports_card(self, card_type: str) -> bool:
        """Return True if the client supports the given card type."""
        try:
            return str(card_type).strip() in self.cards_supported
        except (ValueError, TypeError, AttributeError):
            return False

    def supports_block(self, block_type: str) -> bool:
        """Return True if the client supports the given primitive block type."""
        try:
            return str(block_type).strip() in self.primitive_blocks_supported
        except (ValueError, TypeError, AttributeError):
            return False

    def supports_action(self, action_id: str) -> bool:
        """Return True if the client supports the given action ID."""
        try:
            return str(action_id).strip() in self.actions_supported
        except (ValueError, TypeError, AttributeError):
            return False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> A2UICapabilities:
        """Construct an A2UICapabilities from a dictionary representation."""
        if not isinstance(data, dict):
            raise ValueError("A2UICapabilities data must be a dict")
        unexpected_keys = set(data) - {
            "a2ui_version",
            "client_name",
            "cards_supported",
            "primitive_blocks_supported",
            "actions_supported",
            "max_payload_bytes",
            "supports_streaming",
        }
        if unexpected_keys:
            field_list = ", ".join(sorted(unexpected_keys))
            raise ValueError(f"Unsupported A2UICapabilities field(s): {field_list}")
        for key in (
            "a2ui_version",
            "client_name",
            "cards_supported",
            "primitive_blocks_supported",
            "actions_supported",
            "max_payload_bytes",
            "supports_streaming",
        ):
            if key not in data:
                raise ValueError(f"A2UICapabilities data missing required key: {key}")

        cards_sup = data["cards_supported"]
        if not isinstance(cards_sup, (list, tuple)):
            raise ValueError("A2UICapabilities.cards_supported must be a list or tuple")
        blocks_sup = data["primitive_blocks_supported"]
        if not isinstance(blocks_sup, (list, tuple)):
            raise ValueError("A2UICapabilities.primitive_blocks_supported must be a list or tuple")
        actions_sup = data["actions_supported"]
        if not isinstance(actions_sup, (list, tuple)):
            raise ValueError("A2UICapabilities.actions_supported must be a list or tuple")

        return cls(
            a2ui_version=data["a2ui_version"],
            client_name=data["client_name"],
            cards_supported=tuple(cards_sup),
            primitive_blocks_supported=tuple(blocks_sup),
            actions_supported=tuple(actions_sup),
            max_payload_bytes=data["max_payload_bytes"],
            supports_streaming=bool(data["supports_streaming"]),
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the dictionary representation of these capabilities."""
        return {
            "a2ui_version": self.a2ui_version,
            "client_name": self.client_name,
            "cards_supported": list(self.cards_supported),
            "primitive_blocks_supported": list(self.primitive_blocks_supported),
            "actions_supported": list(self.actions_supported),
            "max_payload_bytes": self.max_payload_bytes,
            "supports_streaming": self.supports_streaming,
        }



class A2UISessionStore:
    def __init__(self) -> None:
        self._by_session: dict[str, A2UICapabilities] = {}

    def register(self, session_id: str, capabilities: A2UICapabilities) -> None:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id is required")
        if session_id != session_id.strip():
            raise ValueError("session_id must be normalized")
        validate_capabilities(capabilities)
        self._by_session[session_id] = capabilities

    def get(self, session_id: str) -> A2UICapabilities:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id is required")
        if session_id != session_id.strip():
            raise ValueError("session_id must be normalized")
        if session_id not in self._by_session:
            raise KeyError(f"Unknown session: {session_id}")
        return self._by_session[session_id]

    def unregister(self, session_id: str) -> None:
        """Release a session's capabilities when the session ends.

        Silently ignores unknown session IDs so callers can call this
        unconditionally in cleanup paths without guarding against double-release.
        """
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id is required")
        if session_id != session_id.strip():
            raise ValueError("session_id must be normalized")
        self._by_session.pop(session_id, None)

    def active_sessions(self) -> frozenset[str]:
        """Return the set of currently registered session IDs."""
        return frozenset(self._by_session)


def _coerce_capabilities(capabilities: A2UICapabilities | dict[str, Any]) -> A2UICapabilities:
    if isinstance(capabilities, A2UICapabilities):
        return capabilities
    if isinstance(capabilities, dict):
        return A2UICapabilities.from_dict(capabilities)
    raise ValueError("capabilities must be an A2UICapabilities instance")


def validate_capabilities(capabilities: A2UICapabilities | dict[str, Any]) -> None:
    capabilities = _coerce_capabilities(capabilities)
    if not isinstance(capabilities.a2ui_version, int) or isinstance(capabilities.a2ui_version, bool):
        raise ValueError("a2ui_version must be a positive integer")
    if capabilities.a2ui_version != A2UI_VERSION:
        raise ValueError("Unsupported a2ui version")
    if not isinstance(capabilities.client_name, str) or not capabilities.client_name.strip():
        raise ValueError("client_name is required")
    if capabilities.client_name != capabilities.client_name.strip():
        raise ValueError("client_name must be normalized")
    if not isinstance(capabilities.max_payload_bytes, int) or isinstance(capabilities.max_payload_bytes, bool):
        raise ValueError("max_payload_bytes must be a positive integer")
    if capabilities.max_payload_bytes <= 0:
        raise ValueError("max_payload_bytes must be positive")
    _validate_capability_names(capabilities.cards_supported, "cards_supported")
    _validate_capability_names(capabilities.primitive_blocks_supported, "primitive_blocks_supported")
    _validate_capability_names(capabilities.actions_supported, "actions_supported")
    if not isinstance(capabilities.supports_streaming, bool):
        raise ValueError("supports_streaming must be a boolean")
    if not _PRIMITIVE_BLOCK_SET.issubset(set(capabilities.primitive_blocks_supported)):
        raise ValueError("Missing required primitive block support")
    for action_id in capabilities.actions_supported:
        if action_id not in _ALLOWED_ACTION_SET:
            raise ValueError(f"Unknown action in capabilities: {action_id}")


def negotiate_capabilities(
    client_capabilities: A2UICapabilities | dict[str, Any],
    engine_capabilities: A2UICapabilities | dict[str, Any],
) -> A2UICapabilities:
    client = _coerce_capabilities(client_capabilities)
    engine = _coerce_capabilities(engine_capabilities)
    validate_capabilities(client)
    validate_capabilities(engine)

    negotiated = A2UICapabilities(
        a2ui_version=client.a2ui_version,
        client_name=client.client_name,
        cards_supported=tuple(sorted(set(client.cards_supported) & set(engine.cards_supported))),
        primitive_blocks_supported=tuple(
            sorted(set(client.primitive_blocks_supported) & set(engine.primitive_blocks_supported))
        ),
        actions_supported=tuple(sorted(set(client.actions_supported) & set(engine.actions_supported))),
        max_payload_bytes=min(client.max_payload_bytes, engine.max_payload_bytes),
        supports_streaming=client.supports_streaming and engine.supports_streaming,
    )
    validate_capabilities(negotiated)
    return negotiated


def validate_complete_patch_review_card_capabilities(capabilities: A2UICapabilities) -> None:
    validate_capabilities(capabilities)
    if not capabilities.supports_card(PROPOSED_EDIT_CARD_TYPE):
        raise ValueError("Complete patch review requires ProposedEditCard support")
    validate_complete_patch_review_capabilities(capabilities)


def resolve_complete_patch_review_card_control_execution(
    card: dict[str, Any],
    *,
    patch_id: str,
    control: str,
    capabilities: A2UICapabilities,
) -> dict[str, Any]:
    validate_complete_patch_review_card_capabilities(capabilities)
    return resolve_complete_patch_review_control_execution(
        card,
        patch_id=patch_id,
        control=control,
        capabilities=capabilities,
    )


def resolve_complete_patch_review_card_cli_command_execution(
    card: dict[str, Any],
    *,
    patch_id: str,
    command: str,
    capabilities: A2UICapabilities,
) -> dict[str, Any]:
    validate_complete_patch_review_card_capabilities(capabilities)
    return resolve_complete_patch_review_cli_command_execution(
        card,
        patch_id=patch_id,
        command=command,
        capabilities=capabilities,
    )


def resolve_complete_patch_review_card_decision_cli_command_execution(
    card: dict[str, Any],
    *,
    patch_id: str,
    command: str,
    capabilities: A2UICapabilities,
) -> dict[str, Any]:
    validate_complete_patch_review_card_capabilities(capabilities)
    return resolve_complete_patch_review_decision_cli_command_execution(
        card,
        patch_id=patch_id,
        command=command,
        capabilities=capabilities,
    )


def validate_demo_context_card_capabilities(capabilities: A2UICapabilities) -> None:
    validate_capabilities(capabilities)
    missing_cards = [
        card_type
        for card_type in DEMO_CONTEXT_CARD_TYPES
        if not capabilities.supports_card(card_type)
    ]
    if missing_cards:
        raise ValueError(
            "Demo context flow requires card support: "
            + ", ".join(missing_cards)
        )
    missing_actions = [
        action_id
        for action_id in DEMO_CONTEXT_ACTION_IDS
        if not capabilities.supports_action(action_id)
    ]
    if missing_actions:
        raise ValueError(
            "Demo context flow requires action support: "
            + ", ".join(missing_actions)
        )


def validate_engine_demo_path_capabilities(capabilities: A2UICapabilities) -> None:
    validate_demo_context_card_capabilities(capabilities)
    validate_complete_patch_review_card_capabilities(capabilities)


def supports_engine_demo_path(capabilities: A2UICapabilities) -> bool:
    """Return True if capabilities support the complete engine demo path.

    Checks if retrieval, basket, context cards, and complete patch review actions are supported.
    """
    try:
        validate_engine_demo_path_capabilities(capabilities)
        return True
    except ValueError:
        return False


def _validate_capability_names(values: Any, field_name: str) -> None:
    if not isinstance(values, tuple):
        raise ValueError(f"{field_name} must be a tuple")
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field_name} entries must be non-empty strings")
        normalized = value.strip()
        if value != normalized:
            raise ValueError(f"{field_name} entries must be normalized: {normalized}")
        if normalized in seen:
            raise ValueError(f"{field_name} entries must be unique: {normalized}")
        seen.add(normalized)
