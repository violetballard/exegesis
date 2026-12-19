"""Demo-scaffold command runners kept from Milestones 3 and 4.

None of these touches an encrypted SQLite project:

- ``run_diff_preview_command``, ``run_patch_apply_command`` and
  ``run_patch_reject_command`` preview or resolve an in-memory text pair and
  fall back to fixed sample prose when ``original`` or ``proposed`` is
  omitted.
- ``run_terminal_command`` renders an in-memory model-routing decision card
  without contacting a model or a project store.

They stay importable from ``exegesis_engine.api.runtime_commands`` and
``exegesis_engine.api`` because the CLI and the migration and dispatch
tests still call them; they are kept here, apart from the M5A trust-substrate
commands, until those callers are retired.
"""

from __future__ import annotations

from exegesis_engine.api.a2ui import render_terminal_card
from exegesis_engine.api.commands.command_output import write_command_output
from exegesis_engine.api.commands.diff_preview import (
    DiffPreviewInput,
    PatchApplyInput,
    PatchRejectInput,
    run_diff_preview,
    run_patch_apply,
    run_patch_reject,
)
from exegesis_engine.api.terminal_chat import TerminalRoutingInput, parse_terminal_operation_kind, route_terminal_model

__all__ = [
    "run_diff_preview_command",
    "run_patch_apply_command",
    "run_patch_reject_command",
    "run_terminal_command",
]


def run_diff_preview_command(
    *,
    original: str | None,
    proposed: str | None,
    action: str = "preview",
) -> int:
    before = original if original is not None else "The first draft paragraph.\n"
    after = proposed if proposed is not None else "The revised draft paragraph with evidence.\n"
    if action == "apply":
        write_command_output(run_patch_apply(PatchApplyInput(original=before, proposed=after)))
        return 0
    if action == "reject":
        write_command_output(run_patch_reject(PatchRejectInput(original=before, proposed=after)))
        return 0
    if action != "preview":
        raise ValueError("diff-preview action must be one of: preview, apply, reject")
    print(run_diff_preview(DiffPreviewInput(original=before, proposed=after)))
    return 0


def run_patch_apply_command(*, original: str | None, proposed: str | None) -> int:
    return run_diff_preview_command(original=original, proposed=proposed, action="apply")


def run_patch_reject_command(*, original: str | None, proposed: str | None) -> int:
    return run_diff_preview_command(original=original, proposed=proposed, action="reject")


def run_terminal_command(
    *,
    operation_kind: str | None,
    message: str | None,
    section_type: str | None,
    user_intent: str | None,
    input_tokens: int,
    constraints_count: int,
    requires_multi_step_tools: bool,
    sku_gb: int,
    qwen_available: bool,
    runtime_supports_qwen: bool,
) -> int:
    kind = parse_terminal_operation_kind(operation_kind if operation_kind is not None else "terminal_chat")
    decision = route_terminal_model(
        TerminalRoutingInput(
            operation_kind=kind,
            sku_gb=sku_gb,
            pack_contains_qwen=qwen_available,
            runtime_supports_qwen=runtime_supports_qwen,
            requires_multi_step_tools=requires_multi_step_tools,
            input_tokens=input_tokens,
            constraints_count=constraints_count,
            section_type=section_type,
            user_intent=user_intent,
        )
    )
    card = {
        "type": "GenericCard",
        "title": "Terminal routing decision",
        "blocks": [
            {
                "type": "KeyValueBlock",
                "items": [
                    {"key": "operation_kind", "value": kind},
                    {"key": "model_used", "value": decision.model_used},
                    {"key": "escalation_applied", "value": str(decision.escalation_applied)},
                    {"key": "escalation_reason", "value": decision.escalation_reason},
                    {"key": "mode_used", "value": decision.mode_used},
                    {"key": "max_output_tokens", "value": str(decision.max_output_tokens)},
                ],
            },
            {"type": "MarkdownBlock", "markdown": f"Input: {message or '<empty>'}"},
        ],
    }
    print(render_terminal_card(card))
    return 0
