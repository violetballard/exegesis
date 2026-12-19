"""Legacy formatting exports retained for callers of the A2UI facade.

The status formatters return the supplied IDs and statuses verbatim. Use
``terminal_cards.render_terminal_card`` for product terminal card output.
"""
from __future__ import annotations

from typing import Any

from exegesis_shared.contracts.cards import (
    A2UICapabilities,
    studio_materialize_card as _shared_studio_materialize_card,
)
from exegesis_shared.contracts.events import (
    engine_loop_outcome_next_action_hints,
    is_engine_loop_outcome_terminal,
)
from exegesis_shared.models.patch_review_state import PatchReviewState

from exegesis_engine.api.terminal_cards import _require_card_mapping, materialize_terminal_card


def studio_materialize_card(payload: dict[str, Any], capabilities: A2UICapabilities) -> dict[str, Any]:
    """Materialize a card shape for the Studio UI matching capabilities.

    Prepares the card payload under the given capabilities and then
    formats it for the terminal renderer.
    """
    payload = _require_card_mapping(payload, "payload")
    if not isinstance(capabilities, A2UICapabilities):
        raise TypeError("capabilities must be an instance of A2UICapabilities")
    return materialize_terminal_card(_shared_studio_materialize_card(payload, capabilities))


def render_patch_review_session_state(state: "PatchReviewState | dict[str, Any]") -> str:
    """Render a PatchReviewState as CLI-displayable session progress text.

    Accepts either a PatchReviewState instance or the dict produced by
    advance_patch_review_state.  Shows session progress (pending / previewed /
    resolved) and the next available controls, distinct from the contract-level
    completeness shown by render_terminal_card.
    """
    if not isinstance(state, (dict, PatchReviewState)):
        raise TypeError("state must be a PatchReviewState or a dictionary")
    if isinstance(state, dict):
        state = PatchReviewState.from_dict(state)
    lines: list[str] = [f"Patch review session: {state.patch_id}"]
    if state.is_pending():
        lines.append("Session status: pending")
        lines.append("Next: preview")
    elif state.is_previewed():
        lines.append("Session status: previewed")
        lines.append("Next: apply or reject")
    elif state.is_resolved():
        lines.append("Session status: resolved")
        decision = state.resolved_control()
        if decision is not None:
            lines.append(f"Decision: {decision}")
    available_ids = state.available_action_ids()
    if available_ids:
        lines.append(f"Available actions: {', '.join(available_ids)}")
    return "\n".join(lines)


def render_engine_loop_outcome(outcome: dict[str, Any]) -> str:
    """Render a typed engine loop sequence outcome as CLI-displayable text.

    Accepts the dict returned by summarize_engine_loop_sequence_outcome
    and formats it for the CLI fallback surface without re-validating the
    sequence.  Raises TypeError when ``outcome`` or one of its
    ``context_basket_outcomes`` entries is not a dictionary.
    """
    if not isinstance(outcome, dict):
        raise TypeError("outcome must be a dictionary")
    lines: list[str] = []
    run_id = outcome.get("run_id")
    patch_id = outcome.get("patch_id")
    patch_outcome = outcome.get("patch_outcome")
    inflight_action_id = outcome.get("inflight_action_id")
    event_count = outcome.get("event_count", 0)
    last_sequence = outcome.get("last_sequence")

    if run_id is not None:
        lines.append(f"Engine run: {run_id}")
    lines.append(f"Events processed: {event_count}")
    if last_sequence is not None:
        lines.append(f"Last sequence: {last_sequence}")
    if patch_id is not None:
        lines.append(f"Patch: {patch_id}")
    if patch_outcome is not None:
        lines.append(f"Patch outcome: {patch_outcome}")
    elif patch_id is not None:
        lines.append("Patch outcome: pending")
    if inflight_action_id is not None:
        lines.append(f"In-flight action: {inflight_action_id}")
    next_hints = engine_loop_outcome_next_action_hints(outcome)
    if next_hints:
        hint_labels = [h.get("label", h["action_id"]).lower() for h in next_hints]
        lines.append("Next: " + " or ".join(hint_labels))
    context_basket_outcomes = outcome.get("context_basket_outcomes") or []
    for entry in context_basket_outcomes:
        if not isinstance(entry, dict):
            raise TypeError("context_basket_outcomes entries must be dictionaries")
        action_id = entry.get("action_id", "")
        entry_status = entry.get("status", "")
        seq = entry.get("sequence")
        seq_label = f" (seq {seq})" if seq is not None else ""
        lines.append(f"Context/basket action: {action_id} -> {entry_status}{seq_label}")
    outcome_status = outcome.get("status")
    if outcome_status is not None:
        lines.append(f"Status: {outcome_status}")
    if is_engine_loop_outcome_terminal(outcome):
        lines.append("Run: complete")
    return "\n".join(lines)
