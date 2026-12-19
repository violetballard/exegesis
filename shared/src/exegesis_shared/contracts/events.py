"""Public A2UI stream-event and engine-loop contract.

Re-exports ``contracts.stream_events`` (wire-event builders and per-event
validation) and ``contracts.engine_loop`` (sequence analysis, outcome
validation and next-action hint execution) under one import path.
"""

from __future__ import annotations

from exegesis_shared.contracts.engine_loop import (
    action_ref_from_next_action_hint,
    engine_loop_outcome_next_action_hints,
    execute_patch_review_from_hint_with_policy_gate_and_advance_state,
    execute_patch_review_from_hint_with_policy_gate_and_advance_state_typed,
    is_engine_loop_outcome_terminal,
    summarize_engine_loop_sequence_outcome,
    validate_engine_loop_event_sequence,
    validate_engine_loop_outcome,
)
from exegesis_shared.contracts.stream_events import (
    A2UI_EVENT_CONTRACT_VERSION,
    A2UI_STREAM_EVENT_TYPES,
    A2UI_V1_PROTOCOL_VERSION,
    CONTEXT_BASKET_ACTION_IDS,
    build_action_resolved_event,
    build_action_resolved_event_from_selection,
    build_action_selected_event,
    build_action_selected_event_from_selection,
    build_card_published_event,
    build_complete_patch_review_action_resolved_event,
    build_complete_patch_review_action_resolved_event_from_outcome,
    build_complete_patch_review_action_selected_event,
    build_patch_review_action_resolved_event_from_outcome,
    build_patch_review_action_selected_event,
    stream_event_key,
    validate_stream_event,
)

__all__ = [
    "A2UI_EVENT_CONTRACT_VERSION",
    "A2UI_STREAM_EVENT_TYPES",
    "A2UI_V1_PROTOCOL_VERSION",
    "CONTEXT_BASKET_ACTION_IDS",
    "action_ref_from_next_action_hint",
    "build_action_resolved_event",
    "build_action_resolved_event_from_selection",
    "build_action_selected_event",
    "build_action_selected_event_from_selection",
    "build_card_published_event",
    "build_complete_patch_review_action_resolved_event",
    "build_complete_patch_review_action_resolved_event_from_outcome",
    "build_complete_patch_review_action_selected_event",
    "build_patch_review_action_resolved_event_from_outcome",
    "build_patch_review_action_selected_event",
    "engine_loop_outcome_next_action_hints",
    "execute_patch_review_from_hint_with_policy_gate_and_advance_state",
    "execute_patch_review_from_hint_with_policy_gate_and_advance_state_typed",
    "is_engine_loop_outcome_terminal",
    "stream_event_key",
    "summarize_engine_loop_sequence_outcome",
    "validate_engine_loop_event_sequence",
    "validate_engine_loop_outcome",
    "validate_stream_event",
]
