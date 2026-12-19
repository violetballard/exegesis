"""The engine-loop outcome type and its validation.

``validate_engine_loop_outcome`` checks an outcome received across a
serialization boundary.  It lives beside the type, with no dependency on the
shared contracts, so ``models.patch_review_state`` can use it without
importing ``exegesis_shared.contracts``.  ``contracts.engine_loop`` and
``contracts.events`` re-export it.
"""

from __future__ import annotations

from typing import Any, List, Optional

try:
    from typing import Literal, TypedDict
except ImportError:
    from typing_extensions import Literal, TypedDict  # type: ignore[assignment]


class ContextBasketOutcome(TypedDict):
    """Resolved context/basket action outcome from an engine-loop event sequence."""

    action_id: str
    status: str
    sequence: int


class EngineLoopOutcome(TypedDict):
    """Typed summary of an engine-loop event sequence.

    Returned by ``summarize_engine_loop_sequence_outcome``.
    Stable interface for CLI fallback and future Textual client consumers.

    ``status`` values:
    - ``"pending"`` – no events yet (empty sequence).
    - ``"waiting_for_action"`` – engine published a card and is awaiting user action.
    - ``"waiting_for_resolution"`` – an action is in-flight (selected but not resolved).
    - ``"complete"`` – terminal state; no action is in-flight and any patch is resolved.
    """

    run_id: Optional[str]
    patch_id: Optional[str]
    patch_outcome: Optional[str]
    inflight_action_id: Optional[str]
    event_count: int
    last_sequence: Optional[int]
    context_basket_outcomes: List[ContextBasketOutcome]
    status: Literal["pending", "waiting_for_action", "waiting_for_resolution", "complete"]


def _compute_engine_loop_status(
    *,
    inflight_action_id: "str | None",
    patch_id: "str | None",
    patch_outcome: "str | None",
) -> Literal["waiting_for_action", "waiting_for_resolution", "complete"]:
    """Derive a human-readable status string from engine-loop outcome fields."""
    if inflight_action_id is not None:
        return "waiting_for_resolution"
    if patch_id is not None and patch_outcome not in {"applied", "rejected"}:
        return "waiting_for_action"
    return "complete"


_VALID_PATCH_OUTCOMES: frozenset[str | None] = frozenset(
    {None, "previewed", "applied", "rejected"}
)
_VALID_LOOP_STATUSES: frozenset[str] = frozenset(
    {"pending", "waiting_for_action", "waiting_for_resolution", "complete"}
)
_ENGINE_LOOP_OUTCOME_FIELDS: frozenset[str] = frozenset(
    {
        "run_id",
        "patch_id",
        "patch_outcome",
        "inflight_action_id",
        "event_count",
        "last_sequence",
        "context_basket_outcomes",
        "status",
    }
)


def validate_engine_loop_outcome(outcome: "dict[str, Any]") -> None:
    """Validate that *outcome* is a well-formed EngineLoopOutcome dict.

    Useful when an outcome is received across a serialization boundary (e.g. from
    a queue, IPC, or cache) rather than produced directly by
    ``summarize_engine_loop_sequence_outcome``.

    Accepts both plain dicts and EngineLoopOutcome TypedDict instances (TypedDict
    is a dict subtype). All access is via .get() so the typed interface is not
    required; callers should pass a deserialized dict at a serialization boundary.

    Raises ``ValueError`` with a descriptive message on any contract violation.
    Does not mutate the input.  Checks run in a fixed order (shape and fields,
    event_count, identifier strings, patch_outcome, last_sequence,
    context_basket_outcomes, status), so the first violation reported does not
    depend on how many faults the outcome has.
    """
    if not isinstance(outcome, dict):
        raise ValueError(
            f"EngineLoopOutcome must be a dict, got {type(outcome).__name__!r}"
        )
    unexpected_fields = set(outcome) - _ENGINE_LOOP_OUTCOME_FIELDS
    if unexpected_fields:
        field_list = ", ".join(sorted(unexpected_fields))
        raise ValueError(f"Unsupported EngineLoopOutcome field(s): {field_list}")
    event_count = outcome.get("event_count")
    if not isinstance(event_count, int) or isinstance(event_count, bool) or event_count < 0:
        raise ValueError(
            f"EngineLoopOutcome.event_count must be a non-negative int, got {event_count!r}"
        )
    _validate_outcome_identifier_strings(outcome)
    patch_id = outcome.get("patch_id")
    inflight_action_id = outcome.get("inflight_action_id")
    patch_outcome = outcome.get("patch_outcome")
    _validate_outcome_patch_outcome(patch_outcome, patch_id, inflight_action_id)
    last_sequence = outcome.get("last_sequence")
    if last_sequence is not None and (not isinstance(last_sequence, int) or isinstance(last_sequence, bool) or last_sequence < 1):
        raise ValueError(
            f"EngineLoopOutcome.last_sequence must be a positive int or None, got {last_sequence!r}"
        )
    cbo = outcome.get("context_basket_outcomes")
    if cbo is not None:
        _validate_outcome_context_basket_outcomes(cbo)
    status = outcome.get("status")
    if status is not None:
        _validate_outcome_status(
            status,
            event_count=event_count,
            patch_id=patch_id,
            patch_outcome=patch_outcome,
            inflight_action_id=inflight_action_id,
        )


def _validate_outcome_identifier_strings(outcome: "dict[str, Any]") -> None:
    """Every identifier field is a string or None; present ids are normalized."""
    for field in ("run_id", "patch_id", "patch_outcome", "inflight_action_id"):
        val = outcome.get(field)
        if val is not None and not isinstance(val, str):
            raise ValueError(
                f"EngineLoopOutcome.{field} must be a string or None, got {type(val).__name__!r}"
            )
    for field in ("run_id", "patch_id", "inflight_action_id"):
        val = outcome.get(field)
        if isinstance(val, str):
            if not val.strip():
                raise ValueError(f"EngineLoopOutcome.{field} must be non-empty when present")
            if val != val.strip():
                raise ValueError(f"EngineLoopOutcome.{field} must be normalized")


def _validate_outcome_patch_outcome(
    patch_outcome: Any,
    patch_id: Any,
    inflight_action_id: Any,
) -> None:
    if patch_outcome not in _VALID_PATCH_OUTCOMES:
        raise ValueError(
            f"EngineLoopOutcome.patch_outcome {patch_outcome!r} is not a recognised value; "
            f"expected one of {sorted(str(v) for v in _VALID_PATCH_OUTCOMES if v is not None)!r} "
            "or None"
        )
    if patch_outcome is not None and patch_id is None:
        raise ValueError(
            "EngineLoopOutcome.patch_outcome cannot be set when patch_id is missing"
        )
    if patch_outcome in {"applied", "rejected"} and inflight_action_id is not None:
        raise ValueError(
            "EngineLoopOutcome cannot have an in-flight action after a terminal patch_outcome"
        )


def _validate_outcome_context_basket_outcomes(cbo: Any) -> None:
    if not isinstance(cbo, list):
        raise ValueError(
            f"EngineLoopOutcome.context_basket_outcomes must be a list, got {type(cbo).__name__!r}"
        )
    for i, entry in enumerate(cbo):
        _validate_outcome_context_basket_entry(i, entry)


def _validate_outcome_context_basket_entry(i: int, entry: Any) -> None:
    if not isinstance(entry, dict):
        raise ValueError(
            f"EngineLoopOutcome.context_basket_outcomes[{i}] must be a dict"
        )
    unexpected_entry_fields = set(entry) - {"action_id", "status", "sequence"}
    if unexpected_entry_fields:
        field_list = ", ".join(sorted(unexpected_entry_fields))
        raise ValueError(
            f"Unsupported EngineLoopOutcome.context_basket_outcomes[{i}] field(s): {field_list}"
        )
    for key in ("action_id", "status"):
        v = entry.get(key)
        if not isinstance(v, str) or not v.strip():
            raise ValueError(
                f"EngineLoopOutcome.context_basket_outcomes[{i}].{key} must be a non-empty string"
            )
        if v != v.strip():
            raise ValueError(
                f"EngineLoopOutcome.context_basket_outcomes[{i}].{key} must be normalized"
            )
    seq = entry.get("sequence")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise ValueError(
            f"EngineLoopOutcome.context_basket_outcomes[{i}].sequence must be a positive int"
        )


def _validate_outcome_status(
    status: Any,
    *,
    event_count: int,
    patch_id: Any,
    patch_outcome: Any,
    inflight_action_id: Any,
) -> None:
    """A present status is a known value that agrees with the other fields."""
    if status not in _VALID_LOOP_STATUSES:
        raise ValueError(
            f"EngineLoopOutcome.status {status!r} is not a recognised value; "
            f"expected one of {sorted(_VALID_LOOP_STATUSES)!r}"
        )
    expected_status = (
        "pending"
        if event_count == 0
        else _compute_engine_loop_status(
            inflight_action_id=inflight_action_id,
            patch_id=patch_id,
            patch_outcome=patch_outcome,
        )
    )
    if status != expected_status:
        raise ValueError(
            f"EngineLoopOutcome.status {status!r} is inconsistent with "
            f"patch_id={patch_id!r}, patch_outcome={patch_outcome!r}, "
            f"inflight_action_id={inflight_action_id!r}; expected {expected_status!r}"
        )
