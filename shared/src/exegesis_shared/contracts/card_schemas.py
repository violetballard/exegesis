"""A2UI card schemas: card and primitive-block type vocabularies, the card builders, and
the card and primitive-block validators.

Every name here is re-exported from ``exegesis_shared.contracts.cards``.
"""

from __future__ import annotations

from typing import Any, Callable

from exegesis_shared.contracts.action_refs import (
    materialize_action_selection_contract,
    validate_action_ref,
)

GENERIC_CARD_TYPE = "GenericCard"
UNKNOWN_CARD_TYPE = "UnknownCard"
PROPOSED_EDIT_CARD_TYPE = "ProposedEditCard"
RETRIEVAL_RESULTS_CARD_TYPE = "RetrievalResultsCard"
BASKET_CARD_TYPE = "BasketCard"
CONTEXT_SET_CARD_TYPE = "ContextSetCard"
CONTEXT_BUDGET_CARD_TYPE = "ContextBudgetCard"
COMPACTION_BLOCK_CARD_TYPE = "CompactionBlockCard"
RECOVERED_NOTEBOOK_CONTEXT_CARD_TYPE = "RecoveredNotebookContextCard"
KNOWN_CARD_TYPES: tuple[str, ...] = (
    GENERIC_CARD_TYPE,
    PROPOSED_EDIT_CARD_TYPE,
    RETRIEVAL_RESULTS_CARD_TYPE,
    BASKET_CARD_TYPE,
    CONTEXT_SET_CARD_TYPE,
    CONTEXT_BUDGET_CARD_TYPE,
    COMPACTION_BLOCK_CARD_TYPE,
    RECOVERED_NOTEBOOK_CONTEXT_CARD_TYPE,
)

REQUIRED_PRIMITIVE_BLOCKS: tuple[str, ...] = (
    "MarkdownBlock",
    "KeyValueBlock",
    "ListBlock",
    "TableBlock",
    "AlertBlock",
    "ProgressBlock",
    "CodeBlock",
)

_PRIMITIVE_BLOCK_SET = set(REQUIRED_PRIMITIVE_BLOCKS)

_PRIMITIVE_BLOCK_REQUIRED_FIELDS: dict[str, dict[str, type | tuple[type, ...]]] = {
    "MarkdownBlock": {"markdown": str},
    "KeyValueBlock": {"items": list},
    "ListBlock": {"items": list},
    "TableBlock": {"columns": list, "rows": list},
    "AlertBlock": {"message": str},
    "ProgressBlock": {"title": str, "status_text": str},
    "CodeBlock": {"language": str, "code": str},
}
_ALLOWED_BLOCK_FIELDS: dict[str, frozenset[str]] = {
    "MarkdownBlock": frozenset({"type", "markdown"}),
    "KeyValueBlock": frozenset({"type", "items"}),
    "ListBlock": frozenset({"type", "items"}),
    "TableBlock": frozenset({"type", "columns", "rows"}),
    "AlertBlock": frozenset({"type", "message", "severity"}),
    "ProgressBlock": frozenset({"type", "title", "status_text", "percentage"}),
    "CodeBlock": frozenset({"type", "language", "code", "collapsed"}),
}
_RETRIEVAL_RESULTS_CARD_FIELDS = frozenset({"type", "title", "query", "results", "actions", "action_selection"})
_BASKET_CARD_FIELDS = frozenset(
    {"type", "title", "basket_id", "items", "actions", "action_selection"}
)
_CONTEXT_SET_CARD_FIELDS = frozenset(
    {"type", "title", "context_set_id", "items", "actions", "action_selection"}
)
_PROPOSED_EDIT_CARD_FIELDS = frozenset(
    {
        "type",
        "title",
        "patch_id",
        "blocks",
        "actions",
        "action_selection",
        "patch_preview",
        "patch_decision",
        "patch_review",
        "patch_review_controls",
        "complete_patch_review_actions",
    }
)
_GENERIC_CARD_FIELDS = frozenset(
    {
        "type",
        "title",
        "subtitle",
        "blocks",
        "actions",
        "action_selection",
        "debug",
        "patch_id",
        "patch_preview",
        "patch_decision",
        "patch_review",
        "patch_review_controls",
        "complete_patch_review_actions",
    }
)
_CONTEXT_BUDGET_CARD_FIELDS = frozenset(
    {"type", "title", "max_budget", "current_usage", "is_compacted", "actions", "action_selection"}
)
_COMPACTION_BLOCK_CARD_FIELDS = frozenset(
    {
        "type",
        "title",
        "compaction_id",
        "source_time_start",
        "source_time_end",
        "original_tokens",
        "compacted_tokens",
        "compression_ratio",
        "actions",
        "action_selection",
    }
)
_RECOVERED_NOTEBOOK_CONTEXT_CARD_FIELDS = frozenset(
    {"type", "title", "entry_count", "query", "entries", "actions", "action_selection"}
)
_UNKNOWN_CARD_FIELDS = frozenset(
    {
        "type",
        "title",
        "blocks",
        "actions",
        "patch_id",
        "action_selection",
        "patch_preview",
        "patch_decision",
        "patch_review",
        "patch_review_controls",
        "complete_patch_review_actions",
    }
)

MAX_DISPLAY_COLLECTION_ENTRIES = 100


def validate_bounded_primitive_blocks(blocks: Any) -> None:
    """Validate blocks for display, including the collection bounds renderers support.

    Requires 1..100 blocks, 1..100 KeyValueBlock/ListBlock items, 1..100
    TableBlock columns and at most 100 TableBlock rows, so an oversized view is
    refused before a presenter is constructed rather than while it renders.
    """
    limit = MAX_DISPLAY_COLLECTION_ENTRIES
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= limit:
        raise ValueError(f"PrimitiveBlocks requires between 1 and {limit} blocks")
    for block in blocks:
        validate_primitive_block(block)
        kind = block["type"]
        if kind in {"KeyValueBlock", "ListBlock"} and not 1 <= len(block["items"]) <= limit:
            raise ValueError(f"{kind} items must contain between 1 and {limit} entries")
        if kind == "TableBlock" and (not 1 <= len(block["columns"]) <= limit or len(block["rows"]) > limit):
            raise ValueError("TableBlock columns and rows exceed supported bounds")


def validate_unknown_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    _validate_card_fields(card, UNKNOWN_CARD_TYPE, _UNKNOWN_CARD_FIELDS)
    if card.get("type") != UNKNOWN_CARD_TYPE:
        raise ValueError("Card type must be UnknownCard")
    title = card.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("UnknownCard title is required")
    if title != title.strip():
        raise ValueError("UnknownCard title must be normalized")
    if "patch_id" in card:
        patch_id = card["patch_id"]
        if not isinstance(patch_id, str) or not patch_id.strip():
            raise ValueError("UnknownCard patch_id must be a non-empty string")
        if patch_id != patch_id.strip():
            raise ValueError("UnknownCard patch_id must be normalized")
    blocks = card.get("blocks")
    if blocks is not None:
        if not isinstance(blocks, list):
            raise ValueError("UnknownCard blocks must be a list")
        for block in blocks:
            validate_primitive_block(block)
    actions = card.get("actions", [])
    if not isinstance(actions, list):
        raise ValueError("UnknownCard actions must be a list")
    if strict_actions:
        for action in actions:
            validate_action_ref(action)
    _validate_optional_action_selection(card, strict_actions=strict_actions)


def validate_generic_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    _validate_card_fields(card, GENERIC_CARD_TYPE, _GENERIC_CARD_FIELDS)
    if card.get("type") != GENERIC_CARD_TYPE:
        raise ValueError("Card type must be GenericCard")
    title = card.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("GenericCard title is required")
    if title != title.strip():
        raise ValueError("GenericCard title must be normalized")
    if "subtitle" in card:
        subtitle = card["subtitle"]
        if not isinstance(subtitle, str) or not subtitle.strip():
            raise ValueError("GenericCard subtitle must be a non-empty string")
        if subtitle != subtitle.strip():
            raise ValueError("GenericCard subtitle must be normalized")
    if "patch_id" in card:
        patch_id = card["patch_id"]
        if not isinstance(patch_id, str) or not patch_id.strip():
            raise ValueError("GenericCard patch_id must be a non-empty string")
        if patch_id != patch_id.strip():
            raise ValueError("GenericCard patch_id must be normalized")
    blocks = card.get("blocks")
    if not isinstance(blocks, list):
        raise ValueError("GenericCard blocks must be a list")
    if not blocks:
        raise ValueError("GenericCard blocks must not be empty")
    for block in blocks:
        validate_primitive_block(block)
    actions = card.get("actions", [])
    if not isinstance(actions, list):
        raise ValueError("GenericCard actions must be a list")
    if strict_actions:
        for action in actions:
            validate_action_ref(action)
    _validate_optional_action_selection(card, strict_actions=strict_actions)


def build_generic_card(
    *,
    title: str,
    blocks: list[dict[str, Any]],
    subtitle: str | None = None,
    actions: list[dict[str, Any]] | None = None,
    debug: Any = None,
) -> dict[str, Any]:
    """Construct and validate a GenericCard from engine-provided content blocks.

    Provides a typed builder symmetrical with ``build_retrieval_results_card``,
    ``build_basket_card``, ``build_context_set_card``, and ``build_proposed_edit_card``
    so that engine code and the future Textual client have a single authoritative
    construction path for GenericCard payloads.

    ``blocks`` must be a non-empty list of validated primitive block dicts
    (e.g. ``{"type": "MarkdownBlock", "markdown": "..."}``).
    Raises ValueError if the constructed card fails validation.
    """
    card: dict[str, Any] = {
        "type": GENERIC_CARD_TYPE,
        "title": title,
        "blocks": list(blocks),
    }
    if subtitle is not None:
        card["subtitle"] = subtitle
    if actions is not None:
        card["actions"] = list(actions)
    if debug is not None:
        card["debug"] = debug
    validate_generic_card(card)
    return card


def build_retrieval_results_card(
    *,
    title: str,
    query: str,
    results: list[dict[str, Any]],
    actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Construct and validate a RetrievalResultsCard from engine-provided FTS results.

    Each result must have at minimum ``item_id``, ``title``, and ``snippet``.
    Optional fields ``score`` (int or float) and ``source_ref`` (str) are forwarded as-is.
    Raises ValueError if the constructed card fails validation.
    """
    card: dict[str, Any] = {
        "type": RETRIEVAL_RESULTS_CARD_TYPE,
        "title": title,
        "query": query,
        "results": list(results),
    }
    if actions is not None:
        card["actions"] = list(actions)
    validate_retrieval_results_card(card)
    return card


def build_basket_card(
    *,
    title: str,
    items: list[dict[str, Any]],
    basket_id: str | None = None,
    actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Construct and validate a BasketCard from engine-provided basket items.

    Each item must have at minimum ``item_id`` and ``title``.
    Raises ValueError if the constructed card fails validation.
    """
    card: dict[str, Any] = {
        "type": BASKET_CARD_TYPE,
        "title": title,
        "items": list(items),
    }
    if basket_id is not None:
        card["basket_id"] = basket_id
    if actions is not None:
        card["actions"] = list(actions)
    validate_basket_card(card)
    return card


def build_context_set_card(
    *,
    title: str,
    context_set_id: str,
    items: list[dict[str, Any]],
    actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Construct and validate a ContextSetCard from engine-provided context items.

    Each item must have at minimum ``item_id`` and ``title``.
    Raises ValueError if the constructed card fails validation.
    """
    card: dict[str, Any] = {
        "type": CONTEXT_SET_CARD_TYPE,
        "title": title,
        "context_set_id": context_set_id,
        "items": list(items),
    }
    if actions is not None:
        card["actions"] = list(actions)
    validate_context_set_card(card)
    return card


def build_proposed_edit_card(
    *,
    patch_id: str,
    title: str,
    blocks: list[dict[str, Any]],
    actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Construct and validate a ProposedEditCard from engine-provided patch data.

    Canonical patch-review actions (preview, apply, reject) are always injected
    by materialize_proposed_edit_card; callers should pass raw engine actions here
    and let the materializer canonicalize the action set before rendering.
    Raises ValueError if the constructed card fails validation.
    """
    if not isinstance(patch_id, str) or patch_id != patch_id.strip():
        raise ValueError("ProposedEditCard patch_id must be normalized (no leading/trailing whitespace)")
    card: dict[str, Any] = {
        "type": PROPOSED_EDIT_CARD_TYPE,
        "patch_id": patch_id,
        "title": title,
        "blocks": list(blocks),
    }
    if actions is not None:
        card["actions"] = list(actions)
    validate_proposed_edit_card(card, strict_actions=False)
    return card


def validate_proposed_edit_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    _validate_card_fields(card, PROPOSED_EDIT_CARD_TYPE, _PROPOSED_EDIT_CARD_FIELDS)
    if card.get("type") != PROPOSED_EDIT_CARD_TYPE:
        raise ValueError("Card type must be ProposedEditCard")
    patch_id = card.get("patch_id")
    if not isinstance(patch_id, str) or not patch_id.strip():
        raise ValueError("ProposedEditCard patch_id is required")
    if strict_actions:
        _validate_card_identifier(patch_id, "patch_id", PROPOSED_EDIT_CARD_TYPE)
    title = card.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("ProposedEditCard title is required")
    if title != title.strip():
        raise ValueError("ProposedEditCard title must be normalized")
    blocks = card.get("blocks")
    if not isinstance(blocks, list):
        raise ValueError("ProposedEditCard blocks must be a list")
    if not blocks:
        raise ValueError("ProposedEditCard blocks must not be empty")
    for block in blocks:
        validate_primitive_block(block)
    actions = card.get("actions", [])
    if not isinstance(actions, list):
        raise ValueError("ProposedEditCard actions must be a list")
    expected_patch_id = patch_id.strip()
    for action in actions:
        if not isinstance(action, dict):
            if strict_actions:
                validate_action_ref(action)
            continue
        action_id = action.get("id")
        if action_id in {"preview_patch", "apply_patch", "reject_patch"}:
            payload = action.get("payload")
            action_patch_id = payload.get("patch_id") if isinstance(payload, dict) else None
            if not isinstance(action_patch_id, str) or action_patch_id.strip() != expected_patch_id:
                raise ValueError(f"{action_id} payload patch_id must match ProposedEditCard patch_id")
        if strict_actions:
            validate_action_ref(action)
    _validate_optional_action_selection(card, strict_actions=strict_actions)


def validate_known_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    card_type = str(card.get("type", "")).strip()
    validator = _VALIDATORS_BY_CARD_TYPE.get(card_type)
    if validator is None:
        raise ValueError(f"Unsupported known A2UI card type: {card_type}")
    validator(card, strict_actions=strict_actions)



def validate_retrieval_results_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    _validate_card_fields(card, RETRIEVAL_RESULTS_CARD_TYPE, _RETRIEVAL_RESULTS_CARD_FIELDS)
    _validate_card_title(card, RETRIEVAL_RESULTS_CARD_TYPE)
    query = card.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("RetrievalResultsCard query is required")
    if query != query.strip():
        raise ValueError("RetrievalResultsCard query must be normalized")
    results = card.get("results")
    if not isinstance(results, list):
        raise ValueError("RetrievalResultsCard results must be a list")
    for result in results:
        _validate_typed_mapping(
            result,
            "RetrievalResultsCard result",
            required_fields={"item_id": str, "title": str, "snippet": str},
            optional_fields={"score": (int, float), "source_ref": str},
        )
        _validate_item_identifier(result, "RetrievalResultsCard result")
        _validate_item_title(result, "RetrievalResultsCard result")
        if "source_ref" in result:
            source_ref = result["source_ref"]
            if source_ref != source_ref.strip():
                raise ValueError("RetrievalResultsCard result source_ref must be normalized")
    _validate_unique_item_ids(results, "RetrievalResultsCard result")
    _validate_optional_card_actions(card, strict_actions=strict_actions)
    _validate_item_scoped_actions(card, results, "RetrievalResultsCard result")


def validate_basket_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    _validate_card_fields(card, BASKET_CARD_TYPE, _BASKET_CARD_FIELDS)
    _validate_card_title(card, BASKET_CARD_TYPE)
    _validate_optional_card_identifier(card, "basket_id", BASKET_CARD_TYPE)
    items = card.get("items")
    if not isinstance(items, list):
        raise ValueError("BasketCard items must be a list")
    for item in items:
        _validate_typed_mapping(
            item,
            "BasketCard item",
            required_fields={"item_id": str, "title": str},
        )
        _validate_item_identifier(item, "BasketCard item")
        _validate_item_title(item, "BasketCard item")
    _validate_unique_item_ids(items, "BasketCard item")
    _validate_optional_card_actions(card, strict_actions=strict_actions)
    _validate_item_scoped_actions(card, items, "BasketCard item")
    _validate_basket_scoped_actions(card)


def validate_context_set_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    _validate_card_fields(card, CONTEXT_SET_CARD_TYPE, _CONTEXT_SET_CARD_FIELDS)
    _validate_card_title(card, CONTEXT_SET_CARD_TYPE)
    context_set_id = card.get("context_set_id")
    if not isinstance(context_set_id, str) or not context_set_id.strip():
        raise ValueError("ContextSetCard context_set_id is required")
    _validate_card_identifier(context_set_id, "context_set_id", CONTEXT_SET_CARD_TYPE)
    items = card.get("items")
    if not isinstance(items, list):
        raise ValueError("ContextSetCard items must be a list")
    for item in items:
        _validate_typed_mapping(
            item,
            "ContextSetCard item",
            required_fields={"item_id": str, "title": str},
        )
        _validate_item_identifier(item, "ContextSetCard item")
        _validate_item_title(item, "ContextSetCard item")
    _validate_unique_item_ids(items, "ContextSetCard item")
    _validate_optional_card_actions(card, strict_actions=strict_actions)
    _validate_item_scoped_actions(card, items, "ContextSetCard item")
    _validate_context_set_scoped_actions(card, context_set_id.strip())


def _validate_key_value_block(block: dict[str, Any]) -> None:
    items = block["items"]
    seen_keys = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"KeyValueBlock item at index {idx} must be an object")
        if "key" not in item:
            raise ValueError(f"KeyValueBlock item at index {idx} must contain 'key'")
        key = item["key"]
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"KeyValueBlock item at index {idx} 'key' must be a non-empty string")
        if key != key.strip():
            raise ValueError(f"KeyValueBlock item at index {idx} 'key' must be normalized")
        normalized_key = key.strip()
        if normalized_key in seen_keys:
            raise ValueError(f"KeyValueBlock contains duplicate key: {normalized_key}")
        seen_keys.add(normalized_key)
        if "value" in item:
            val = item["value"]
            if not isinstance(val, (str, int, float, bool, type(None))):
                raise ValueError(f"KeyValueBlock item at index {idx} 'value' must be primitive or null")
        unexpected_item_fields = set(item) - {"key", "value"}
        if unexpected_item_fields:
            field_list = ", ".join(sorted(str(k) for k in unexpected_item_fields))
            raise ValueError(f"Unsupported KeyValueBlock item field(s) at index {idx}: {field_list}")


def _validate_list_block(block: dict[str, Any]) -> None:
    items = block["items"]
    for idx, item in enumerate(items):
        if not isinstance(item, (str, dict)):
            raise ValueError(f"ListBlock item at index {idx} must be a string or object")
        if isinstance(item, dict):
            if "label" not in item:
                raise ValueError(f"ListBlock object item at index {idx} must contain 'label'")
            label = item["label"]
            if not isinstance(label, str) or not label.strip():
                raise ValueError(f"ListBlock object item at index {idx} 'label' must be a non-empty string")
            if label != label.strip():
                raise ValueError(f"ListBlock object item at index {idx} 'label' must be normalized")
            unexpected_item_fields = set(item) - {"label"}
            if unexpected_item_fields:
                field_list = ", ".join(sorted(str(k) for k in unexpected_item_fields))
                raise ValueError(f"Unsupported ListBlock item field(s) at index {idx}: {field_list}")
        else:
            if not item.strip():
                raise ValueError(f"ListBlock item at index {idx} must be a non-empty string")
            if item != item.strip():
                raise ValueError(f"ListBlock item at index {idx} must be normalized")


def _validate_table_block(block: dict[str, Any]) -> None:
    columns = block["columns"]
    if not columns:
        raise ValueError("TableBlock columns list cannot be empty")
    for idx, col in enumerate(columns):
        if not isinstance(col, (str, int, float, bool)):
            raise ValueError(f"TableBlock column at index {idx} must be a primitive value")
        if isinstance(col, str):
            if not col.strip():
                raise ValueError(f"TableBlock column at index {idx} must be a non-empty string")
            if col != col.strip():
                raise ValueError(f"TableBlock column at index {idx} must be normalized")
    rows = block["rows"]
    for r_idx, row in enumerate(rows):
        if not isinstance(row, list):
            raise ValueError(f"TableBlock row at index {r_idx} must be a list")
        if len(row) != len(columns):
            raise ValueError(f"TableBlock row at index {r_idx} length {len(row)} must match columns length {len(columns)}")
        for c_idx, val in enumerate(row):
            if not isinstance(val, (str, int, float, bool, type(None))):
                raise ValueError(f"TableBlock row {r_idx} value at index {c_idx} must be primitive or null")
            if isinstance(val, str):
                if val != val.strip():
                    raise ValueError(f"TableBlock row {r_idx} value at index {c_idx} must be normalized")


def _validate_alert_block(block: dict[str, Any]) -> None:
    message = block["message"]
    if message != message.strip():
        raise ValueError("AlertBlock field 'message' must be normalized")
    if "severity" in block:
        severity = block["severity"]
        if not isinstance(severity, str) or not severity.strip():
            raise ValueError("AlertBlock field 'severity' must be a non-empty string")
        if severity != severity.strip():
            raise ValueError("AlertBlock field 'severity' must be normalized")
        if severity not in {"info", "warning", "error", "success"}:
            raise ValueError("AlertBlock field 'severity' must be one of 'info', 'warning', 'error', 'success'")


def _validate_progress_block(block: dict[str, Any]) -> None:
    title = block["title"]
    if title != title.strip():
        raise ValueError("ProgressBlock field 'title' must be normalized")
    status_text = block["status_text"]
    if status_text != status_text.strip():
        raise ValueError("ProgressBlock field 'status_text' must be normalized")
    if "percentage" in block:
        percentage = block["percentage"]
        if isinstance(percentage, bool) or not isinstance(percentage, (int, float)):
            raise ValueError("ProgressBlock field 'percentage' must be an integer or float")
        if not (0.0 <= percentage <= 100.0):
            raise ValueError("ProgressBlock field 'percentage' must be between 0.0 and 100.0")


def _validate_code_block(block: dict[str, Any]) -> None:
    language = block["language"]
    if language != language.strip():
        raise ValueError("CodeBlock field 'language' must be normalized")
    if "collapsed" in block:
        collapsed = block["collapsed"]
        if not isinstance(collapsed, bool):
            raise ValueError("CodeBlock field 'collapsed' must be a boolean")


# Per-type structural checks that run after the shared type/field gate in
# validate_primitive_block. Block types without an entry need only that gate.
_BLOCK_VALIDATORS_BY_TYPE: dict[str, Callable[[dict[str, Any]], None]] = {
    "KeyValueBlock": _validate_key_value_block,
    "ListBlock": _validate_list_block,
    "TableBlock": _validate_table_block,
    "AlertBlock": _validate_alert_block,
    "ProgressBlock": _validate_progress_block,
    "CodeBlock": _validate_code_block,
}


def validate_primitive_block(block: Any) -> None:
    if not isinstance(block, dict):
        raise ValueError("Primitive block must be an object")
    block_type = str(block.get("type", ""))
    if block_type not in _PRIMITIVE_BLOCK_SET:
        raise ValueError(f"Unsupported primitive block: {block_type}")
    required_fields = _PRIMITIVE_BLOCK_REQUIRED_FIELDS[block_type]
    allowed_fields = _ALLOWED_BLOCK_FIELDS[block_type]
    unexpected_fields = set(block) - allowed_fields
    if unexpected_fields:
        field_list = ", ".join(sorted(unexpected_fields))
        raise ValueError(f"Unsupported field(s) for primitive block '{block_type}': {field_list}")
    for field_name, field_type in required_fields.items():
        if field_name not in block:
            raise ValueError(f"{block_type} requires '{field_name}'")
        value = block[field_name]
        if not isinstance(value, field_type):
            if isinstance(field_type, tuple):
                type_names = " or ".join(value_type.__name__ for value_type in field_type)
            else:
                type_names = field_type.__name__
            raise ValueError(f"{block_type} field '{field_name}' must be {type_names}")
        if field_type is str and not value.strip():
            raise ValueError(f"{block_type} field '{field_name}' is required")

    block_validator = _BLOCK_VALIDATORS_BY_TYPE.get(block_type)
    if block_validator is not None:
        block_validator(block)


def _validate_card_title(card: dict[str, Any], card_type: str) -> None:
    if card.get("type") != card_type:
        raise ValueError(f"Card type must be {card_type}")
    title = card.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError(f"{card_type} title is required")
    if title != title.strip():
        raise ValueError(f"{card_type} title must be normalized")


def _validate_card_fields(card: dict[str, Any], card_type: str, allowed_fields: frozenset[str]) -> None:
    if not isinstance(card, dict):
        raise ValueError(f"{card_type} must be a dictionary")
    unexpected_fields = set(card) - allowed_fields
    if unexpected_fields:
        field_list = ", ".join(sorted(unexpected_fields))
        raise ValueError(f"Unsupported {card_type} field(s): {field_list}")



def _validate_optional_card_identifier(card: dict[str, Any], field_name: str, card_type: str) -> None:
    if field_name not in card:
        return
    value = card[field_name]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{card_type} {field_name} is required")
    _validate_card_identifier(value, field_name, card_type)


def _validate_card_identifier(value: str, field_name: str, card_type: str) -> None:
    if value != value.strip():
        raise ValueError(f"{card_type} {field_name} must be normalized")


def _validate_typed_mapping(
    value: Any,
    label: str,
    *,
    required_fields: dict[str, type],
    optional_fields: dict[str, type | tuple[type, ...]] | None = None,
) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    allowed = set(required_fields) | set(optional_fields or {})
    unexpected_fields = set(value) - allowed
    if unexpected_fields:
        field_list = ", ".join(sorted(unexpected_fields))
        raise ValueError(f"Unsupported {label} field(s): {field_list}")
    for field_name, field_type in required_fields.items():
        field_value = value.get(field_name)
        allowed_types = field_type if isinstance(field_type, tuple) else (field_type,)
        if isinstance(field_value, bool) and bool not in allowed_types:
            raise ValueError(f"{label} field '{field_name}' must be {field_type.__name__}")
        if not isinstance(field_value, field_type):
            raise ValueError(f"{label} field '{field_name}' must be {field_type.__name__}")
        if field_type is str and not field_value.strip():
            raise ValueError(f"{label} field '{field_name}' is required")
    for field_name, field_type in (optional_fields or {}).items():
        if field_name not in value:
            continue
        field_value = value[field_name]
        allowed_types = field_type if isinstance(field_type, tuple) else (field_type,)
        type_name = field_type.__name__ if isinstance(field_type, type) else " or ".join(t.__name__ for t in field_type)
        if isinstance(field_value, bool) and bool not in allowed_types:
            raise ValueError(f"{label} optional field '{field_name}' must be {type_name}")
        if not isinstance(field_value, field_type):
            raise ValueError(f"{label} optional field '{field_name}' must be {type_name}")



def _validate_unique_item_ids(items: list[Any], item_label: str) -> None:
    seen_item_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = item.get("item_id")
        if not isinstance(item_id, str):
            continue
        normalized_item_id = item_id.strip()
        if normalized_item_id in seen_item_ids:
            raise ValueError(f"{item_label} item_id entries must be unique: {normalized_item_id}")
        seen_item_ids.add(normalized_item_id)


def _validate_item_identifier(item: dict[str, Any], item_label: str) -> None:
    item_id = item["item_id"]
    if item_id != item_id.strip():
        raise ValueError(f"{item_label} item_id must be normalized")


def _validate_item_title(item: dict[str, Any], item_label: str) -> None:
    title = item["title"]
    if title != title.strip():
        raise ValueError(f"{item_label} title must be normalized")


def _validate_optional_card_actions(card: dict[str, Any], *, strict_actions: bool) -> None:
    actions = card.get("actions", [])
    if not isinstance(actions, list):
        raise ValueError(f"{card.get('type')} actions must be a list")
    if strict_actions:
        for action in actions:
            validate_action_ref(action)
    _validate_optional_action_selection(card, strict_actions=strict_actions)


def _validate_optional_action_selection(card: dict[str, Any], *, strict_actions: bool) -> None:
    if not strict_actions or "action_selection" not in card:
        return
    selection = card["action_selection"]
    if not isinstance(selection, dict):
        raise ValueError(f"{card.get('type')} action_selection must be an object")
    expected = materialize_action_selection_contract(card)
    if selection != expected:
        raise ValueError(f"{card.get('type')} action_selection must match materialized actions")


def _validate_item_scoped_actions(card: dict[str, Any], items: list[Any], item_label: str) -> None:
    known_item_ids = {
        item["item_id"].strip()
        for item in items
        if isinstance(item, dict) and isinstance(item.get("item_id"), str) and item["item_id"].strip()
    }
    for action in card.get("actions", []):
        if not isinstance(action, dict):
            continue
        action_id = action.get("id")
        if action_id not in {"open_corpus_item", "promote_to_basket", "pin_to_context_set"}:
            continue
        payload = action.get("payload")
        item_id = payload.get("item_id") if isinstance(payload, dict) else None
        if not isinstance(item_id, str) or not item_id.strip():
            continue
        if item_id.strip() not in known_item_ids:
            raise ValueError(f"{action_id} item_id must reference a {item_label}")


def _validate_basket_scoped_actions(card: dict[str, Any]) -> None:
    basket_id = card.get("basket_id")
    for action in card.get("actions", []):
        if not isinstance(action, dict) or action.get("id") != "gather_context":
            continue
        payload = action.get("payload")
        action_basket_id = payload.get("basket_id") if isinstance(payload, dict) else None
        if not isinstance(action_basket_id, str) or not action_basket_id.strip():
            continue
        if not isinstance(basket_id, str) or not basket_id.strip():
            raise ValueError("gather_context requires BasketCard basket_id")
        if action_basket_id.strip() != basket_id.strip():
            raise ValueError("gather_context basket_id must match BasketCard basket_id")


def _validate_context_set_scoped_actions(card: dict[str, Any], context_set_id: str) -> None:
    for action in card.get("actions", []):
        if not isinstance(action, dict) or action.get("id") != "pin_to_context_set":
            continue
        payload = action.get("payload")
        action_context_set_id = payload.get("context_set_id") if isinstance(payload, dict) else None
        if not isinstance(action_context_set_id, str) or not action_context_set_id.strip():
            continue
        if action_context_set_id.strip() != context_set_id:
            raise ValueError("pin_to_context_set context_set_id must match ContextSetCard context_set_id")


def validate_context_budget_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    _validate_card_fields(card, CONTEXT_BUDGET_CARD_TYPE, _CONTEXT_BUDGET_CARD_FIELDS)
    _validate_card_title(card, CONTEXT_BUDGET_CARD_TYPE)
    max_budget = card.get("max_budget")
    current_usage = card.get("current_usage")
    is_compacted = card.get("is_compacted")

    if not isinstance(max_budget, int) or isinstance(max_budget, bool) or max_budget < 0:
        raise ValueError("ContextBudgetCard max_budget must be a non-negative integer")
    if not isinstance(current_usage, int) or isinstance(current_usage, bool) or current_usage < 0:
        raise ValueError("ContextBudgetCard current_usage must be a non-negative integer")
    if not isinstance(is_compacted, bool):
        raise ValueError("ContextBudgetCard is_compacted must be a boolean")

    _validate_optional_card_actions(card, strict_actions=strict_actions)


def validate_compaction_block_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    _validate_card_fields(card, COMPACTION_BLOCK_CARD_TYPE, _COMPACTION_BLOCK_CARD_FIELDS)
    _validate_card_title(card, COMPACTION_BLOCK_CARD_TYPE)

    compaction_id = card.get("compaction_id")
    if not isinstance(compaction_id, str) or not compaction_id.strip():
        raise ValueError("CompactionBlockCard compaction_id is required")
    _validate_card_identifier(compaction_id, "compaction_id", COMPACTION_BLOCK_CARD_TYPE)

    source_time_start = card.get("source_time_start")
    source_time_end = card.get("source_time_end")
    if not isinstance(source_time_start, str) or not source_time_start.strip():
        raise ValueError("CompactionBlockCard source_time_start is required")
    if not isinstance(source_time_end, str) or not source_time_end.strip():
        raise ValueError("CompactionBlockCard source_time_end is required")

    original_tokens = card.get("original_tokens")
    compacted_tokens = card.get("compacted_tokens")
    compression_ratio = card.get("compression_ratio")

    if not isinstance(original_tokens, int) or isinstance(original_tokens, bool) or original_tokens < 0:
        raise ValueError("CompactionBlockCard original_tokens must be a non-negative integer")
    if not isinstance(compacted_tokens, int) or isinstance(compacted_tokens, bool) or compacted_tokens < 0:
        raise ValueError("CompactionBlockCard compacted_tokens must be a non-negative integer")
    if not isinstance(compression_ratio, (int, float)) or isinstance(compression_ratio, bool) or compression_ratio < 0.0:
        raise ValueError("CompactionBlockCard compression_ratio must be a non-negative number")

    _validate_optional_card_actions(card, strict_actions=strict_actions)


def _validate_entry_scoped_actions(card: dict[str, Any], entries: list[Any], entry_label: str) -> None:
    known_entry_ids = {
        entry["entry_id"].strip()
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("entry_id"), str) and entry["entry_id"].strip()
    }
    for action in card.get("actions", []):
        if not isinstance(action, dict):
            continue
        action_id = action.get("id")
        if action_id not in {"pin", "unpin"}:
            continue
        payload = action.get("payload")
        entry_id = payload.get("entry_id") if isinstance(payload, dict) else None
        if not isinstance(entry_id, str) or not entry_id.strip():
            continue
        if entry_id.strip() not in known_entry_ids:
            raise ValueError(f"{action_id} entry_id must reference a {entry_label}")


def validate_recovered_notebook_context_card(card: dict[str, Any], *, strict_actions: bool = True) -> None:
    _validate_card_fields(card, RECOVERED_NOTEBOOK_CONTEXT_CARD_TYPE, _RECOVERED_NOTEBOOK_CONTEXT_CARD_FIELDS)
    _validate_card_title(card, RECOVERED_NOTEBOOK_CONTEXT_CARD_TYPE)

    entry_count = card.get("entry_count")
    if not isinstance(entry_count, int) or isinstance(entry_count, bool) or entry_count < 0:
        raise ValueError("RecoveredNotebookContextCard entry_count must be a non-negative integer")

    query = card.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("RecoveredNotebookContextCard query is required")
    if query != query.strip():
        raise ValueError("RecoveredNotebookContextCard query must be normalized")

    entries = card.get("entries")
    if not isinstance(entries, list):
        raise ValueError("RecoveredNotebookContextCard entries must be a list")

    if entry_count != len(entries):
        raise ValueError("RecoveredNotebookContextCard entry_count must match the number of entries")

    seen_entry_ids = set()
    for entry in entries:
        _validate_typed_mapping(
            entry,
            "RecoveredNotebookContextCard entry",
            required_fields={"entry_id": str, "title": str},
            optional_fields={"timestamp": str, "snippet": str},
        )
        entry_id = entry["entry_id"]
        if entry_id != entry_id.strip():
            raise ValueError("RecoveredNotebookContextCard entry entry_id must be normalized")
        normalized_entry_id = entry_id.strip()
        if normalized_entry_id in seen_entry_ids:
            raise ValueError(f"RecoveredNotebookContextCard entry entry_id entries must be unique: {normalized_entry_id}")
        seen_entry_ids.add(normalized_entry_id)

        title = entry["title"]
        if title != title.strip():
            raise ValueError("RecoveredNotebookContextCard entry title must be normalized")

    _validate_optional_card_actions(card, strict_actions=strict_actions)
    _validate_entry_scoped_actions(card, entries, "RecoveredNotebookContextCard entry")


_VALIDATORS_BY_CARD_TYPE = {
    GENERIC_CARD_TYPE: validate_generic_card,
    PROPOSED_EDIT_CARD_TYPE: validate_proposed_edit_card,
    RETRIEVAL_RESULTS_CARD_TYPE: validate_retrieval_results_card,
    BASKET_CARD_TYPE: validate_basket_card,
    CONTEXT_SET_CARD_TYPE: validate_context_set_card,
    CONTEXT_BUDGET_CARD_TYPE: validate_context_budget_card,
    COMPACTION_BLOCK_CARD_TYPE: validate_compaction_block_card,
    RECOVERED_NOTEBOOK_CONTEXT_CARD_TYPE: validate_recovered_notebook_context_card,
}
