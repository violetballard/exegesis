"""Plain-text rendering of A2UI cards for the command line.

``render_terminal_card`` is the CLI fallback renderer. It materializes a card
through the shared contract and builds its text from four parts, each
returning lines: the card-type context, the blocks, the patch review (or the
partial patch decision when no review is available) and the numbered action
lines. All of a card's text leaves through one place, the return of
``render_terminal_card``, where terminal control characters are escaped.

``exegesis_engine.api.a2ui`` re-exports these names; callers keep importing
the renderer from there.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from exegesis_shared.contracts.actions import (
    PATCH_REVIEW_DECISION_GROUP,
    materialize_cli_fallback_card,
    patch_review_cli_command_lookup_from_contract,
    patch_review_cli_control_map_from_contract,
    patch_review_control_summary_from_contract,
    patch_review_decision_cli_command_lookup_from_contract,
    patch_review_decision_controls_from_contract,
    patch_review_next_control_from_contract,
)
from exegesis_shared.contracts.cards import (
    BASKET_CARD_TYPE,
    COMPACTION_BLOCK_CARD_TYPE,
    CONTEXT_BUDGET_CARD_TYPE,
    CONTEXT_SET_CARD_TYPE,
    GENERIC_CARD_TYPE,
    PROPOSED_EDIT_CARD_TYPE,
    RECOVERED_NOTEBOOK_CONTEXT_CARD_TYPE,
    RETRIEVAL_RESULTS_CARD_TYPE,
    UNKNOWN_CARD_TYPE,
)

# Every C0 control character except tab and newline, DEL, and every C1
# control character. A terminal can act on these (retitle the window, write
# the clipboard through OSC 52, erase and redraw lines), so card text must not
# carry them to the screen as they are.
_TERMINAL_CONTROL_CHARACTERS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _escape_terminal_control_characters(text: str) -> str:
    """Show terminal control characters as visible ``\\xNN`` escapes.

    Newline and tab stay so multi-line markdown and code keep their layout;
    a CRLF line ending is read as a newline.
    """
    return _TERMINAL_CONTROL_CHARACTERS.sub(
        lambda match: f"\\x{ord(match.group()):02x}",
        text.replace("\r\n", "\n"),
    )


def _require_card_mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{name} must be a dictionary")
    return value


def materialize_terminal_card(card: dict[str, Any]) -> dict[str, Any]:
    """Materialize the A2UI card shape consumed by CLI fallback renderers."""
    return materialize_cli_fallback_card(_require_card_mapping(card, "card"))


def render_terminal_card(card: dict[str, Any]) -> str:
    """Render a materialized A2UI card into a human-readable CLI string.

    Formats the card metadata, blocks, and actions into a fallback string representation
    suitable for display on CLI/terminal interfaces.
    """
    card = _require_card_mapping(card, "card")
    materialized = materialize_terminal_card(card)
    title = str(materialized.get("title", "<untitled>"))
    card_type = str(materialized.get("type", "Card"))
    lines = [f"[{card_type}] {title}"]
    lines.extend(_render_terminal_card_type_context(materialized))
    lines.extend(_render_block_lines(materialized.get("blocks", [])))
    review = materialized.get("patch_review")
    patch_id = materialized.get("patch_id")
    if isinstance(review, dict) and isinstance(patch_id, str) and patch_id.strip():
        lines.extend(_render_patch_review_lines(materialized, review, patch_id))
    elif isinstance(patch_id, str) and patch_id.strip():
        lines.extend(_render_partial_patch_decision_lines(materialized))
    lines.extend(_render_action_lines(materialized.get("actions", [])))
    return _escape_terminal_control_characters("\n".join(lines))


# Card-type context ---------------------------------------------------------


def _stripped_text(value: Any) -> str | None:
    """Return ``value`` stripped when it is text with content, else None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _entry_line(title: Any, parts: list[str]) -> str:
    return f"  - {title}: {'; '.join(parts)}" if parts else f"  - {title}"


def _present_value_lines(materialized: dict[str, Any], fields: tuple[tuple[str, str], ...]) -> list[str]:
    """One ``label: value`` line for each field whose value is present."""
    lines: list[str] = []
    for label, key in fields:
        value = materialized.get(key)
        if value is not None:
            lines.append(f"{label}: {value}")
    return lines


def _retrieval_results_context(materialized: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    query = _stripped_text(materialized.get("query"))
    if query is not None:
        lines.append(f"Query: {query}")
    results = materialized.get("results")
    if isinstance(results, list):
        lines.append(f"Results: {len(results)}")
        for result in results:
            if not isinstance(result, dict):
                continue
            parts: list[str] = []
            snippet = _stripped_text(result.get("snippet", ""))
            if snippet is not None:
                parts.append(snippet)
            score = result.get("score")
            if score is not None:
                parts.append(f"score={score}")
            source_ref = _stripped_text(result.get("source_ref"))
            if source_ref is not None:
                parts.append(f"ref={source_ref}")
            lines.append(_entry_line(result.get("title", result.get("item_id", "")), parts))
    return lines


def _recovered_notebook_context(materialized: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    query = _stripped_text(materialized.get("query"))
    if query is not None:
        lines.append(f"Query: {query}")
    lines.extend(_present_value_lines(materialized, (("Entries", "entry_count"),)))
    entries = materialized.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            parts: list[str] = []
            snippet = _stripped_text(entry.get("snippet", ""))
            if snippet is not None:
                parts.append(snippet)
            timestamp = _stripped_text(entry.get("timestamp"))
            if timestamp is not None:
                parts.append(f"timestamp={timestamp}")
            entry_id = entry.get("entry_id", "")
            lines.append(_entry_line(entry.get("title", entry_id), parts))
    return lines


def _titled_item_list_context(id_key: str, id_label: str, count_label: str) -> Callable[[dict[str, Any]], list[str]]:
    """Context for a card that names one collection and lists its items."""

    def render(materialized: dict[str, Any]) -> list[str]:
        lines: list[str] = []
        identifier = _stripped_text(materialized.get(id_key))
        if identifier is not None:
            lines.append(f"{id_label}: {identifier}")
        items = materialized.get("items")
        if isinstance(items, list):
            lines.append(f"{count_label}: {len(items)}")
            for item in items:
                if isinstance(item, dict):
                    lines.append(f"  - {item.get('title', item.get('item_id', ''))}")
        return lines

    return render


def _context_budget_context(materialized: dict[str, Any]) -> list[str]:
    return _present_value_lines(
        materialized,
        (
            ("Max budget", "max_budget"),
            ("Current usage", "current_usage"),
            ("Compacted", "is_compacted"),
        ),
    )


def _compaction_block_context(materialized: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    compaction_id = _stripped_text(materialized.get("compaction_id"))
    if compaction_id is not None:
        lines.append(f"Compaction: {compaction_id}")
    start = materialized.get("source_time_start")
    end = materialized.get("source_time_end")
    if isinstance(start, str) and isinstance(end, str):
        lines.append(f"Source time: {start.strip()} to {end.strip()}")
    lines.extend(
        _present_value_lines(
            materialized,
            (
                ("Original tokens", "original_tokens"),
                ("Compacted tokens", "compacted_tokens"),
                ("Compression ratio", "compression_ratio"),
            ),
        )
    )
    return lines


def _patch_card_context(materialized: dict[str, Any]) -> list[str]:
    patch_id = _stripped_text(materialized.get("patch_id"))
    return [f"Patch: {patch_id}"] if patch_id is not None else []


_CARD_TYPE_CONTEXT: dict[str, Callable[[dict[str, Any]], list[str]]] = {
    RETRIEVAL_RESULTS_CARD_TYPE: _retrieval_results_context,
    BASKET_CARD_TYPE: _titled_item_list_context("basket_id", "Basket", "Items"),
    CONTEXT_SET_CARD_TYPE: _titled_item_list_context("context_set_id", "Context set", "Pinned items"),
    CONTEXT_BUDGET_CARD_TYPE: _context_budget_context,
    COMPACTION_BLOCK_CARD_TYPE: _compaction_block_context,
    RECOVERED_NOTEBOOK_CONTEXT_CARD_TYPE: _recovered_notebook_context,
    GENERIC_CARD_TYPE: _patch_card_context,
    PROPOSED_EDIT_CARD_TYPE: _patch_card_context,
    UNKNOWN_CARD_TYPE: _patch_card_context,
}


def _render_terminal_card_type_context(materialized: dict[str, Any]) -> list[str]:
    """Render card-type-specific context fields for CLI fallback display."""
    materialized = _require_card_mapping(materialized, "materialized")
    render = _CARD_TYPE_CONTEXT.get(materialized.get("type"))
    return render(materialized) if render is not None else []


# Blocks --------------------------------------------------------------------


def _markdown_block_lines(block: dict[str, Any]) -> list[str]:
    return [str(block.get("markdown", ""))]


def _alert_block_lines(block: dict[str, Any]) -> list[str]:
    # A card may reach this renderer unvalidated; a severity that
    # is not text is shown as the default rather than raising.
    severity = block.get("severity", "info")
    if not isinstance(severity, str):
        severity = "info"
    return [f"{severity.upper()}: {block.get('message', '')}"]


def _code_block_lines(block: dict[str, Any]) -> list[str]:
    return [str(block.get("code", ""))]


def _progress_block_lines(block: dict[str, Any]) -> list[str]:
    return [f"{block.get('title', 'progress')}: {block.get('status_text', '')}"]


def _key_value_block_lines(block: dict[str, Any]) -> list[str]:
    items = block.get("items", [])
    if not isinstance(items, list):
        return []
    return [
        f"- {item.get('key', '')}: {item.get('value', '')}"
        for item in items
        if isinstance(item, dict)
    ]


def _list_block_lines(block: dict[str, Any]) -> list[str]:
    items = block.get("items", [])
    if not isinstance(items, list):
        return []
    lines: list[str] = []
    for item in items:
        if isinstance(item, str):
            lines.append(f"- {item}")
        elif isinstance(item, dict):
            lines.append(f"- {item.get('label', '')}")
    return lines


def _table_block_lines(block: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    columns = block.get("columns", [])
    rows = block.get("rows", [])
    if isinstance(columns, list):
        lines.append(" | ".join(str(value) for value in columns))
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, list):
                lines.append(" | ".join(str(value) for value in row))
    return lines


_BLOCK_RENDERERS: dict[str, Callable[[dict[str, Any]], list[str]]] = {
    "MarkdownBlock": _markdown_block_lines,
    "AlertBlock": _alert_block_lines,
    "CodeBlock": _code_block_lines,
    "ProgressBlock": _progress_block_lines,
    "KeyValueBlock": _key_value_block_lines,
    "ListBlock": _list_block_lines,
    "TableBlock": _table_block_lines,
}


def _render_block_lines(blocks: Any) -> list[str]:
    if not isinstance(blocks, list):
        return []
    lines: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        render = _BLOCK_RENDERERS.get(block_type) if isinstance(block_type, str) else None
        if render is not None:
            lines.extend(render(block))
    return lines


# Patch review --------------------------------------------------------------


def _render_patch_review_lines(materialized: dict[str, Any], review: dict[str, Any], patch_id: str) -> list[str]:
    summary = patch_review_control_summary_from_contract(
        materialized,
        review,
        patch_id=patch_id,
    )
    lines = [
        f"Patch review flow: {summary['flow']}",
        f"Patch review decision policy: {summary['decision_policy']}",
        f"Patch review decision group: {PATCH_REVIEW_DECISION_GROUP}",
        f"Patch review action authority: {summary['action_authority']}",
        f"Patch review demo path step: {summary['demo_path_step']}",
        "Patch review status: " f"{'complete' if summary['is_complete'] else 'incomplete'}",
    ]
    ordered_controls = [
        f"{entry['control']}={entry['slot']}"
        for entry in summary["order"]
        if isinstance(entry, dict) and "control" in entry and "slot" in entry
    ]
    if ordered_controls:
        lines.append(f"Patch review controls: {', '.join(ordered_controls)}")
        lines.extend(_patch_review_command_lines(materialized, review, patch_id))
        lines.extend(_patch_review_next_control_lines(materialized, review, patch_id))
        lines.extend(_patch_review_decision_lines(materialized, review, patch_id))
        gated_controls = [
            entry["control"]
            for entry in summary["order"]
            if isinstance(entry, dict)
            and entry.get("execution_policy", {}).get("policy_gate") == "required"
        ]
        if gated_controls:
            lines.append(f"Policy-gated patch controls: {', '.join(gated_controls)}")
    control_plan = [
        _format_patch_review_control_plan_entry(entry)
        for entry in summary["control_plan"]
        if isinstance(entry, dict)
    ]
    if control_plan:
        lines.append(f"Patch review control plan: {', '.join(control_plan)}")
    lines.extend(_patch_review_missing_lines(summary))
    lines.extend(_complete_patch_review_action_lines(materialized))
    return lines


def _patch_review_command_lines(materialized: dict[str, Any], review: dict[str, Any], patch_id: str) -> list[str]:
    lines: list[str] = []
    cli_controls = patch_review_cli_control_map_from_contract(
        materialized,
        review,
        patch_id=patch_id,
    )
    command_map = [
        _format_patch_review_cli_command_entry(entry)
        for entry in cli_controls["controls"]
        if isinstance(entry, dict)
    ]
    if command_map:
        lines.append(f"Patch review CLI commands: {', '.join(command_map)}")
    alias_map = [
        _format_patch_review_cli_alias_entry(entry)
        for entry in cli_controls["controls"]
        if isinstance(entry, dict)
    ]
    if alias_map:
        lines.append(f"Patch review CLI aliases: {', '.join(alias_map)}")
    command_lookup = patch_review_cli_command_lookup_from_contract(
        materialized,
        review,
        patch_id=patch_id,
    )
    if command_lookup["commands"]:
        lookup_map = [
            f"{command}->{entry['control']}"
            for command, entry in sorted(command_lookup["commands"].items())
            if isinstance(entry, dict)
        ]
        lines.append(f"Patch review CLI command lookup: {', '.join(lookup_map)}")
    return lines


def _patch_review_next_control_lines(materialized: dict[str, Any], review: dict[str, Any], patch_id: str) -> list[str]:
    next_control = patch_review_next_control_from_contract(
        materialized,
        review,
        patch_id=patch_id,
    )
    if not isinstance(next_control, dict):
        return []
    next_label = next_control["control"]
    next_command = next_control.get("command")
    if isinstance(next_command, str) and next_command:
        return [f"Patch review next control: {next_label}={next_command}"]
    return [f"Patch review next control: {next_label}=missing"]


def _patch_review_decision_lines(materialized: dict[str, Any], review: dict[str, Any], patch_id: str) -> list[str]:
    decision_controls = patch_review_decision_controls_from_contract(
        materialized,
        review,
        patch_id=patch_id,
    )
    decision_command_map = [
        _format_patch_review_cli_command_entry(entry)
        for entry in decision_controls["controls"]
        if isinstance(entry, dict)
    ]
    if not decision_command_map:
        return []
    lines = [f"Patch review decision controls: {', '.join(decision_command_map)}"]
    decision_lookup = patch_review_decision_cli_command_lookup_from_contract(
        materialized,
        review,
        patch_id=patch_id,
    )
    decision_lookup_map = [
        f"{command}->{entry['control']}"
        for command, entry in sorted(decision_lookup["commands"].items())
        if isinstance(entry, dict)
    ]
    if decision_lookup_map:
        lines.append(f"Patch review decision command lookup: {', '.join(decision_lookup_map)}")
    return lines


def _patch_review_missing_lines(summary: dict[str, Any]) -> list[str]:
    if not summary["missing"]:
        return []
    lines = [f"Patch review missing controls: {', '.join(summary['missing'])}"]
    next_required = summary.get("next_required")
    if isinstance(next_required, str) and next_required:
        lines.append(f"Patch review next required control: {next_required}")
        aliases = summary.get("next_required_command_aliases", [])
        if isinstance(aliases, list) and aliases:
            lines.append(
                "Patch review next required CLI aliases: "
                f"{'/'.join(str(alias) for alias in aliases)}"
            )
    return lines


def _complete_patch_review_action_lines(materialized: dict[str, Any]) -> list[str]:
    complete_actions = materialized.get("complete_patch_review_actions")
    if not isinstance(complete_actions, dict):
        return []
    preview_action = complete_actions.get("preview", {})
    decisions = complete_actions.get("decisions", {})
    apply_action = decisions.get("apply", {}) if isinstance(decisions, dict) else {}
    reject_action = decisions.get("reject", {}) if isinstance(decisions, dict) else {}
    complete_labels = []
    if isinstance(preview_action, dict) and preview_action.get("id"):
        complete_labels.append(f"preview={preview_action['id']}")
    if isinstance(apply_action, dict) and apply_action.get("id"):
        complete_labels.append(f"apply={apply_action['id']}")
    if isinstance(reject_action, dict) and reject_action.get("id"):
        complete_labels.append(f"reject={reject_action['id']}")
    if not complete_labels:
        return []
    return [f"Complete patch review actions: {', '.join(complete_labels)}"]


def _render_partial_patch_decision_lines(materialized: dict[str, Any]) -> list[str]:
    decision = materialized.get("patch_decision")
    decisions = decision.get("decisions") if isinstance(decision, dict) else None
    if not isinstance(decisions, list):
        return []
    decision_controls = [
        f"{entry['decision']}={entry['slot']}"
        for entry in decisions
        if isinstance(entry, dict) and "decision" in entry and "slot" in entry
    ]
    if not decision_controls:
        return []
    return [f"Partial patch decision actions: {', '.join(decision_controls)} (preview missing)"]


def _format_patch_review_control_plan_entry(entry: dict[str, Any]) -> str:
    if not isinstance(entry, dict):
        raise TypeError("entry must be a dictionary")
    control = str(entry.get("control", "control"))
    status = str(entry.get("status", "missing"))
    if status != "available":
        return f"{control}=missing"
    parts = [f"{control}=available"]
    slot = entry.get("slot")
    if isinstance(slot, int) and not isinstance(slot, bool):
        parts.append(f"slot {slot}")
    aliases = entry.get("command_aliases")
    if isinstance(aliases, list) and aliases:
        parts.append(f"aliases {'/'.join(str(alias) for alias in aliases)}")
    policy = entry.get("execution_policy")
    if isinstance(policy, dict):
        if policy.get("requires_confirmation"):
            parts.append("confirm")
        if policy.get("requires_preview"):
            parts.append("requires-preview")
        if policy.get("policy_gate") == "required":
            parts.append("policy-gated")
    return f"{parts[0]}({', '.join(parts[1:])})" if len(parts) > 1 else parts[0]


def _format_patch_review_cli_command_entry(entry: dict[str, Any]) -> str:
    if not isinstance(entry, dict):
        raise TypeError("entry must be a dictionary")
    control = str(entry.get("control", "control"))
    command = str(entry.get("command", ""))
    return f"{control}={command}"


def _format_patch_review_cli_alias_entry(entry: dict[str, Any]) -> str:
    if not isinstance(entry, dict):
        raise TypeError("entry must be a dictionary")
    control = str(entry.get("control", "control"))
    aliases = entry.get("command_aliases", [])
    if not isinstance(aliases, list) or not aliases:
        return f"{control}=none"
    return f"{control}={'/'.join(str(alias) for alias in aliases)}"


# Actions -------------------------------------------------------------------


def _render_action_lines(actions: Any) -> list[str]:
    if not isinstance(actions, list):
        return []
    lines: list[str] = []
    for slot, action in enumerate(actions, start=1):
        if not isinstance(action, dict):
            continue
        label = str(action.get("label", action.get("id", "action")))
        confirm = action.get("confirm")
        if isinstance(confirm, dict):
            confirm_title = _stripped_text(confirm.get("title"))
            if confirm_title is not None:
                label = f"{label} [confirm: {confirm_title}]"
        lines.append(f"* {slot}. {label}")
    return lines
