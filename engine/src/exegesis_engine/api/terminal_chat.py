from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

TERMINAL_CHAT_MODEL = "magistral-small"
DEEP_PLANNER_MODEL = "qwen3-next-instruct"

TerminalOperationKind = Literal[
    "terminal_chat",
    "terminal_query",
    "terminal_tool_orchestration",
    "terminal_outline_request",
    "terminal_synthesis_request",
]
TERMINAL_OPERATION_KINDS: tuple[TerminalOperationKind, ...] = get_args(TerminalOperationKind)
TerminalMode = Literal["normal", "hidden_planner_mode", "none"]
EscalationReason = Literal[
    "none",
    "op_kind_orchestration",
    "op_kind_outline",
    "multi_step_tools",
    "prompt_complexity",
    "section_discussion_conclusion",
]

_ARGUMENT_INTENTS = {"argument", "synthesis", "structure", "theory", "implications"}
_SECTION_TYPES_FOR_ARGUMENT_INTENTS = {"discussion", "conclusion"}
_TERMINAL_MAX_OUTPUT_TOKENS = 800


def parse_terminal_operation_kind(value: str) -> TerminalOperationKind:
    """Return *value* as a terminal operation kind, rejecting unknown kinds."""

    for kind in TERMINAL_OPERATION_KINDS:
        if kind == value:
            return kind
    raise ValueError(
        "unknown terminal operation kind; expected one of: " + ", ".join(TERMINAL_OPERATION_KINDS)
    )


@dataclass(frozen=True)
class TerminalRoutingInput:
    operation_kind: TerminalOperationKind
    sku_gb: int
    pack_contains_qwen: bool
    runtime_supports_qwen: bool
    requires_multi_step_tools: bool
    input_tokens: int
    constraints_count: int
    section_type: str | None = None
    user_intent: str | None = None


@dataclass(frozen=True)
class TerminalRoutingDecision:
    model_used: str
    escalation_applied: bool
    escalation_reason: EscalationReason
    mode_used: TerminalMode
    max_output_tokens: int


def route_terminal_model(payload: TerminalRoutingInput) -> TerminalRoutingDecision:
    """Return the deterministic terminal routing decision for ``payload``.

    ``escalation_reason`` names the rule that asked for Qwen whenever one
    did; ``escalation_applied`` says whether Qwen was available to take it.
    A decision with a reason and ``escalation_applied=False`` is an
    escalation that was wanted but stayed on Magistral, which is distinct
    from a request that asked for no escalation (reason ``"none"``).
    """
    should_escalate, reason = _should_escalate(payload)
    if should_escalate:
        if payload.sku_gb >= 256 and payload.pack_contains_qwen:
            return _decision(DEEP_PLANNER_MODEL, applied=True, reason=reason, mode="normal")
        if (
            payload.sku_gb in {128, 192}
            and payload.pack_contains_qwen
            and payload.runtime_supports_qwen
        ):
            return _decision(DEEP_PLANNER_MODEL, applied=True, reason=reason, mode="hidden_planner_mode")
    return _decision(TERMINAL_CHAT_MODEL, applied=False, reason=reason, mode="none")


def _decision(
    model_used: str,
    *,
    applied: bool,
    reason: EscalationReason,
    mode: TerminalMode,
) -> TerminalRoutingDecision:
    return TerminalRoutingDecision(
        model_used=model_used,
        escalation_applied=applied,
        escalation_reason=reason,
        mode_used=mode,
        max_output_tokens=_TERMINAL_MAX_OUTPUT_TOKENS,
    )


def _should_escalate(payload: TerminalRoutingInput) -> tuple[bool, EscalationReason]:
    if payload.operation_kind == "terminal_tool_orchestration":
        return True, "op_kind_orchestration"
    if payload.operation_kind == "terminal_outline_request":
        return True, "op_kind_outline"
    if payload.requires_multi_step_tools:
        return True, "multi_step_tools"
    if payload.input_tokens >= 600 or payload.constraints_count >= 6:
        return True, "prompt_complexity"
    if (
        _normalized_label(payload.section_type) in _SECTION_TYPES_FOR_ARGUMENT_INTENTS
        and _normalized_label(payload.user_intent) in _ARGUMENT_INTENTS
    ):
        return True, "section_discussion_conclusion"
    return False, "none"


def _normalized_label(value: str | None) -> str:
    return (value or "").strip().lower()
