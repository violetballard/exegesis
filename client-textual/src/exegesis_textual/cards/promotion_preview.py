"""Inert rendering of the fixed, content-free promotion blueprint grammar."""
from __future__ import annotations

import json

from rich.table import Table
from rich.text import Text
from textual.containers import Grid, Vertical
from textual.widgets import Button, ProgressBar
from exegesis_textual.widgets.presentation import ViewMarkdown as Markdown, ViewStatic as Static
from exegesis_shared.contracts.cards import validate_bounded_primitive_blocks
from exegesis_shared.contracts.stream_events import CONTEXT_BASKET_ACTION_IDS
from exegesis_shared.models.a2ui_review_preview import (
    PLACEHOLDER_BLOCK_TYPES,
    extract_preview_shape,
    placeholder_block,
    resolve_preview,
)

# The content-free placeholder block of each type, as the shared grammar defines it.
BLOCKS = {kind: placeholder_block(kind) for kind in sorted(PLACEHOLDER_BLOCK_TYPES)}


def preview_shape(blueprint):
    """Validate fixed placeholders, then retain only immutable layout topology."""
    return extract_preview_shape(blueprint)


def _validate_primitive_blocks(blocks):
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 100:
        raise ValueError("PrimitiveBlocks requires between 1 and 100 blocks")
    try:
        snapshot = json.loads(json.dumps(blocks, allow_nan=False))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("PrimitiveBlocks requires JSON-valid primitive blocks") from exc
    if type(snapshot) is not list or any(type(block) is not dict for block in snapshot):
        raise ValueError("Primitive block must be an object")
    validate_bounded_primitive_blocks(snapshot)
    return snapshot


def _is_valid_preview_shape(shape) -> bool:
    if type(shape) is not tuple or not 1 <= len(shape) <= 100:
        return False
    for entry in shape:
        if type(entry) is not tuple or len(entry) != 2:
            return False
        block_types, action_count = entry
        if (
            type(block_types) is not tuple
            or not 1 <= len(block_types) <= 100
            or any(type(block_type) is not str or block_type not in BLOCKS for block_type in block_types)
            or type(action_count) is not int
            or not 0 <= action_count <= 100
        ):
            return False
    return True


def _cell(value):
    return Text("" if value is None else str(value))


def _key_value_widgets(block):
    table = Table.grid(padding=(0, 2))
    for item in block["items"]:
        table.add_row(_cell(item["key"]), _cell(item.get("value")))
    yield Static(table)


def _table_widgets(block):
    table = Table()
    for column in block["columns"]:
        table.add_column(Text(str(column)))
    for row in block["rows"]:
        table.add_row(*(_cell(value) for value in row))
    yield Static(table)


def _progress_widgets(block):
    yield Static(f"{block['title']}: {block['status_text']}", markup=False)
    percentage = block.get("percentage")
    progress = ProgressBar(total=100, show_eta=False, show_percentage=percentage is not None)
    if percentage is not None:
        progress.update(progress=percentage)
    yield progress


def _list_text(block):
    return "\n".join(str(item["label"] if isinstance(item, dict) else item) for item in block["items"])


_BLOCK_WIDGETS = {
    "MarkdownBlock": lambda block: (Markdown(block["markdown"], open_links=False),),
    "KeyValueBlock": _key_value_widgets,
    "TableBlock": _table_widgets,
    "ProgressBlock": _progress_widgets,
    "ListBlock": lambda block: (Static(_list_text(block), markup=False),),
    "AlertBlock": lambda block: (Static(block["message"], markup=False),),
    "CodeBlock": lambda block: (Static(block["code"], markup=False),),
}
_HIDDEN_TEXT = {"MarkdownBlock": "[Content hidden]", "ListBlock": "- [List item hidden]",
                "AlertBlock": "[Notice hidden]", "CodeBlock": "[Code hidden]"}


def _placeholder_widget(block_type):
    """A content-free stand-in for one v1 placeholder block."""
    if block_type == "KeyValueBlock":
        table = Table.grid(padding=(0, 2))
        table.add_row(Text("[Label]"), Text("[Value hidden]"))
        return Static(table)
    if block_type == "TableBlock":
        table = Table()
        table.add_column(Text("[Column]"))
        table.add_row(Text("[Cell hidden]"))
        return Static(table)
    if block_type == "ProgressBlock":
        return ProgressBar(total=100, show_eta=False, show_percentage=False)
    return Static(_HIDDEN_TEXT[block_type], markup=False)


# Inert stand-ins look like the real control: red rejects, yellow runs an operation (basket and
# context changes included), blue changes nothing. Placeholder actions name no action and stay blue.
_REJECT_PREVIEW_ACTION_IDS = frozenset({"reject_patch"})
_OPERATION_PREVIEW_ACTION_IDS = CONTEXT_BASKET_ACTION_IDS | frozenset({
    "apply_patch", "export_document", "save_to_project", "compact", "rebuild", "restore_raw", "pin", "unpin",
})


def _preview_action_classes(action_id):
    if action_id in _REJECT_PREVIEW_ACTION_IDS:
        return "compact-action-error"
    if action_id in _OPERATION_PREVIEW_ACTION_IDS:
        return "compact-action-warning"
    return "compact-action-primary"


def _inert_actions(actions):
    if actions:
        with Grid(classes="promotion-preview-actions"):
            for label, action_id in actions:
                yield Button(Text(label), disabled=True, classes=_preview_action_classes(action_id))


def _compose_review_card(view):
    with Vertical(classes="promotion-preview-card") as card:
        card.border_title = Text(view["title"])
        yield PrimitiveBlocks(view["blocks"])
        yield from _inert_actions([(action["label"], action["id"]) for action in view["actions"]])


def _compose_v1_placeholder_card(block_types, action_count):
    with Vertical(classes="promotion-preview-card") as card:
        card.border_title = Text("View Preview")
        yield Static("[View title]", classes="promotion-preview-title", markup=False)
        yield Static("[View description]", markup=False)
        for block_type in block_types:
            yield _placeholder_widget(block_type)
        yield from _inert_actions([(f"Action {index + 1}", None) for index in range(action_count)])


def _unavailable_notice():
    return Static("Preview unavailable. No project content is displayed.", markup=False)


class PrimitiveBlocks(Vertical):
    """Render already-validated display primitives, without executing actions."""
    DEFAULT_CSS = "PrimitiveBlocks { height: auto; } PrimitiveBlocks Static, PrimitiveBlocks Markdown { height: auto; }"

    def __init__(self, blocks):
        self.blocks = _validate_primitive_blocks(blocks)
        super().__init__()

    def compose(self):
        blocks = _validate_primitive_blocks(self.blocks)
        self.blocks = blocks
        for block in blocks:
            build = _BLOCK_WIDGETS.get(block["type"])
            if build is None:
                raise ValueError(f"Unsupported primitive block: {block['type']}")
            yield from build(block)

    def on_markdown_link_clicked(self, event) -> None:
        event.stop()
        event.prevent_default()

    def on_button_pressed(self, event) -> None:
        event.stop()
        event.prevent_default()


class PromotionPreview(Vertical):
    def __init__(self, blueprint):
        self.review, self.shape = resolve_preview(blueprint)
        super().__init__(classes="promotion-preview")

    def compose(self):
        if not _is_valid_preview_shape(self.shape):
            yield _unavailable_notice()
            return
        if self.review is None:
            for block_types, action_count in self.shape:
                yield from _compose_v1_placeholder_card(block_types, action_count)
            return
        review, shape = resolve_preview(self.review)
        if review is None or shape != self.shape:
            yield _unavailable_notice()
            return
        for view in review["cards"]:
            yield from _compose_review_card(view)

    def on_click(self, event):
        event.stop()

    def on_button_pressed(self, event):
        event.stop()
        event.prevent_default()

    def on_markdown_link_clicked(self, event):
        event.stop()
        event.prevent_default()
