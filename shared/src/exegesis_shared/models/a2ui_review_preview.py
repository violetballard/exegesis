"""Versioned review projections: approved UI vocabulary, never research values.

Version 1 previews use a fixed, content-free placeholder grammar; version 2
previews are rebuilt from approved UI labels. Both grammars live here so the
engine export boundary and the client renderer share one definition.
"""
from __future__ import annotations

import json

from exegesis_shared.contracts.actions import ALLOWED_ACTION_IDS

UI_LABELS = frozenset({"Context Overview", "Context", "Sources", "Source", "Included", "Word count", "Status", "Length", "Feedback", "Original", "Proposed", "Summary", "Details"})
ACTION_LABELS = {
    "preview_patch": "Preview", "apply_patch": "Apply", "reject_patch": "Reject", "open_section": "Open Section",
    "open_corpus_item": "Open Source", "promote_to_basket": "Add to Basket", "pin_to_context_set": "Pin to Context",
    "create_context_set": "Create Context", "gather_context": "Gather Context", "run_agent": "Run Assistant",
    "refresh_license": "Refresh License", "export_document": "Export Document", "copy_to_clipboard": "Copy",
    "compact": "Compact", "expand": "Expand", "rebuild": "Rebuild", "pin": "Pin", "unpin": "Unpin",
    "restore_raw": "Restore Original", "save_to_project": "Save to Project",
}


# The earlier, content-free preview grammar (no preview_version): each block
# type has exactly one placeholder block. The lifecycle service writes these,
# the command export accepts only these, and the client renders only these.
# Kept as JSON text so no caller can change the grammar through a shared dict.
_PLACEHOLDER_BLOCKS_JSON = {
    block["type"]: json.dumps(block, sort_keys=True)
    for block in (
        {"type": "MarkdownBlock", "markdown": "[PLACEHOLDER_CONTENT]"},
        {"type": "KeyValueBlock", "items": [{"key": "[PLACEHOLDER_KEY]", "value": "[PLACEHOLDER_VALUE]"}]},
        {"type": "ListBlock", "items": ["[PLACEHOLDER_ITEM]"]},
        {"type": "TableBlock", "columns": ["[PLACEHOLDER_HEADER]"], "rows": [["[PLACEHOLDER_CELL]"]]},
        {"type": "AlertBlock", "severity": "info", "message": "[PLACEHOLDER_MESSAGE]"},
        {"type": "ProgressBlock", "title": "[PLACEHOLDER_TITLE]", "status_text": "[PLACEHOLDER_STATUS]", "percentage": 0.0},
        {"type": "CodeBlock", "language": "text", "code": "[PLACEHOLDER_CODE]"},
    )
}
PLACEHOLDER_BLOCK_TYPES = frozenset(_PLACEHOLDER_BLOCKS_JSON)


def placeholder_block(kind):
    """A new copy of the placeholder block for ``kind`` (a key of PLACEHOLDER_BLOCK_TYPES)."""
    return json.loads(_PLACEHOLDER_BLOCKS_JSON[kind])


def _has_exact_keys(value, keys):
    return (type(value) is dict and len(value) == len(keys)
            and all(type(key) is str and key in keys for key in value))


def _matches_json_literal(value, literal):
    if type(value) is not type(literal):
        return False
    if type(literal) is dict:
        return _has_exact_keys(value, literal) and all(
            _matches_json_literal(value[key], item) for key, item in literal.items())
    if type(literal) is list:
        return len(value) == len(literal) and all(
            _matches_json_literal(item, expected) for item, expected in zip(value, literal))
    if type(literal) is float:
        return repr(value) == repr(literal)
    return value == literal


def is_placeholder_block(value):
    """Check every field against one exact placeholder block."""
    if type(value) is not dict or any(type(key) is not str for key in value):
        return False
    kind = value.get("type")
    return (type(kind) is str and kind in _V1_PLACEHOLDER_BLOCK_VALUES
            and _matches_json_literal(value, _V1_PLACEHOLDER_BLOCK_VALUES[kind]))


V1_PLACEHOLDER_TITLE = "[PLACEHOLDER_TITLE]"
V1_PLACEHOLDER_SUBTITLE = "[PLACEHOLDER_SUBTITLE]"
V1_PLACEHOLDER_ACTION_LABEL = "[PLACEHOLDER_ACTION]"
V1_PREVIEW_CARD_TYPES = ("GenericCard", "UnknownCard")
_MAX_PREVIEW_ENTRIES = 100
_V1_PLACEHOLDER_BLOCK_VALUES = {kind: placeholder_block(kind) for kind in PLACEHOLDER_BLOCK_TYPES}


def v1_default_placeholder_blocks():
    """The placeholder topology used when a candidate exposes no usable blocks."""
    return [placeholder_block("MarkdownBlock"), placeholder_block("KeyValueBlock")]


def v1_placeholder_action(index):
    return {"id": f"placeholder_action_{index}", "label": V1_PLACEHOLDER_ACTION_LABEL}


def _check_action_label_parity(labels, allowed_action_ids):
    """Every allowed action needs an approved review label, and only those."""
    missing = sorted(set(allowed_action_ids) - set(labels))
    unknown = sorted(set(labels) - set(allowed_action_ids))
    if missing or unknown:
        raise RuntimeError(
            f"Review action labels out of sync with allowed actions: missing={missing} unknown={unknown}"
        )


_check_action_label_parity(ACTION_LABELS, ALLOWED_ACTION_IDS)


def _label(value, fallback):
    return next((label for label in UI_LABELS if type(value) is str and value == label), fallback)


def _review_field_items(items):
    keys = [_label(item.get("key"), None) for item in items[:_MAX_PREVIEW_ENTRIES]]
    # Primitive blocks require unique keys, so number multiple withheld fields.
    number_placeholders = keys.count(None) > 1
    return [
        {
            "key": key or (f"[Field {position}]" if number_placeholders else "[Field]"),
            "value": "[Value removed]",
        }
        for position, key in enumerate(keys, start=1)
    ]


def _block(block):
    kind = block.get("type")
    if kind == "MarkdownBlock":
        return {"type": kind, "markdown": "[Project text removed]"}
    if kind == "KeyValueBlock":
        return {"type": kind, "items": _review_field_items(block["items"])}
    if kind == "TableBlock":
        columns = [_label(column, "[Column]") for column in block["columns"][:100]]
        return {"type": kind, "columns": columns, "rows": [["[Value removed]" for _ in columns]]}
    if kind == "ListBlock":
        return {"type": kind, "items": ["[Project value removed]"]}
    if kind == "AlertBlock":
        return {"type": kind, "severity": "info", "message": "[Notice text removed]"}
    if kind == "ProgressBlock":
        return {"type": kind, "title": "Progress", "status_text": "[Status removed]", "percentage": 0.0}
    if kind == "CodeBlock":
        return {"type": kind, "language": "text", "code": "[Code removed]"}
    raise ValueError("Unsupported review component")


def _card(title, blocks, actions):
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 100 or not isinstance(actions, list) or len(actions) > 100:
        raise ValueError("Review layout exceeds supported bounds")
    controls = []
    for action in actions:
        action_id = action.get("id")
        if type(action_id) is not str or action_id not in ACTION_LABELS:
            raise ValueError("Unsupported review action")
        controls.append({"id": action_id, "label": ACTION_LABELS[action_id]})
    return {"type": "GenericCard", "title": _label(title, controls[0]["label"] if controls else "Generated View"),
            "blocks": [_block(block) for block in blocks], "actions": controls}


def build_review_preview(title, blocks, actions):
    return {"a2ui_version": 1, "preview_version": 2, "cards": [_card(title, blocks, actions)]}


def _is_exact_int(value, expected):
    return type(value) is int and value == expected


def _is_valid_preview_snapshot_envelope(snapshot):
    return (
        type(snapshot) is dict
        and set(snapshot) == {"a2ui_version", "preview_version", "cards"}
        and _is_exact_int(snapshot["a2ui_version"], 1)
        and _is_exact_int(snapshot["preview_version"], 2)
        and type(snapshot["cards"]) is list
        and 1 <= len(snapshot["cards"]) <= 100
    )


def canonical_review_preview(value):
    """Snapshot JSON, rebuild from approved literals, and require an exact match."""
    if type(value) is not dict or not _is_exact_int(value.get("preview_version"), 2):
        return None
    try:
        encoded = json.dumps(value, sort_keys=True, allow_nan=False)
        if len(encoded) > 524288:
            return None
        snapshot = json.loads(encoded)
        if not _is_valid_preview_snapshot_envelope(snapshot):
            return None
        rebuilt = {"a2ui_version": 1, "preview_version": 2,
                   "cards": [_card(card["title"], card["blocks"], card["actions"]) for card in snapshot["cards"]]}
        return rebuilt if json.dumps(rebuilt, sort_keys=True, allow_nan=False) == encoded else None
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return None


def _is_valid_v1_preview_envelope(blueprint) -> bool:
    return (_has_exact_keys(blueprint, {"a2ui_version", "cards"})
            and _is_exact_int(blueprint["a2ui_version"], 1)
            and type(blueprint["cards"]) is list and 1 <= len(blueprint["cards"]) <= _MAX_PREVIEW_ENTRIES)


def _is_valid_v1_preview_actions(actions, *, first_card: bool) -> bool:
    return (type(actions) is list and len(actions) <= (_MAX_PREVIEW_ENTRIES if first_card else 0)
            and all(_matches_json_literal(action, v1_placeholder_action(index))
                    for index, action in enumerate(actions)))


def _is_valid_v1_preview_card(card, *, first_card: bool) -> bool:
    if not _has_exact_keys(card, {"type", "title", "subtitle", "blocks", "actions"}):
        return False
    blocks = card["blocks"]
    return (type(card["type"]) is str and card["type"] in V1_PREVIEW_CARD_TYPES
            and _matches_json_literal(card["title"], V1_PLACEHOLDER_TITLE)
            and _matches_json_literal(card["subtitle"], V1_PLACEHOLDER_SUBTITLE)
            and type(blocks) is list and 1 <= len(blocks) <= _MAX_PREVIEW_ENTRIES
            and all(is_placeholder_block(block) for block in blocks)
            and _is_valid_v1_preview_actions(card["actions"], first_card=first_card))


def review_preview_shape(review):
    """Layout topology of an already-validated preview: block types and action count per card."""
    return tuple((tuple(block["type"] for block in card["blocks"]), len(card["actions"])) for card in review["cards"])


def v1_preview_shape(blueprint):
    """Topology of an exact v1 placeholder blueprint, or () when anything deviates from the grammar."""
    if not _is_valid_v1_preview_envelope(blueprint) or not all(
        _is_valid_v1_preview_card(card, first_card=index == 0)
        for index, card in enumerate(blueprint["cards"])
    ):
        return ()
    return review_preview_shape(blueprint)


def resolve_preview(blueprint):
    """Validate once, returning the canonical v2 review (or None) and the layout topology it permits."""
    review = canonical_review_preview(blueprint)
    return review, (review_preview_shape(review) if review is not None else v1_preview_shape(blueprint))


def extract_preview_shape(blueprint):
    """Validate a v2 review or v1 placeholder blueprint, keeping only immutable layout topology."""
    return resolve_preview(blueprint)[1]
