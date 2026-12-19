"""Engine-loop analysis over A2UI stream events.

Validates a run's event sequence as a whole, summarizes it into an
``EngineLoopOutcome``, and turns outcomes into next-action hints and
policy-gated patch review execution.  Per-event wire validation lives in
``contracts.stream_events``; validating an outcome received across a
serialization boundary (``validate_engine_loop_outcome``, re-exported here)
lives with the outcome type in ``models.engine_loop_outcome``.
"""

from __future__ import annotations

from copy import deepcopy
import json
from typing import Any, Callable

from exegesis_shared.contracts.actions import (
    ActionRef,
    PolicyGate,
    advance_patch_review_state,
    advance_patch_review_state_typed,
    execute_action_with_policy_gate,
    is_policy_sensitive_action,
)
from exegesis_shared.contracts.cards import A2UICapabilities, PROPOSED_EDIT_CARD_TYPE
from exegesis_shared.contracts.stream_events import (
    CONTEXT_BASKET_ACTION_IDS,
    validate_stream_event,
)
from exegesis_shared.models.engine_loop_outcome import (
    ContextBasketOutcome,
    EngineLoopOutcome,
    _ENGINE_LOOP_OUTCOME_FIELDS,
    _VALID_LOOP_STATUSES,
    _VALID_PATCH_OUTCOMES,
    _compute_engine_loop_status,
    validate_engine_loop_outcome,
)
from exegesis_shared.models.patch_review_state import PatchReviewState

_PATCH_REVIEW_ACTION_IDS: frozenset[str] = frozenset(
    {"preview_patch", "apply_patch", "reject_patch"}
)
_PATCH_DECISION_ACTION_IDS: frozenset[str] = frozenset({"apply_patch", "reject_patch"})


def validate_engine_loop_event_sequence(
    events: list[dict[str, Any]],
    capabilities: A2UICapabilities | None = None,
) -> None:
    """Validate a sequence of engine-loop stream events for cross-event consistency.

    Each event must individually pass ``validate_stream_event``.  In addition,
    checked and reported in this order:

    - All events must share the same ``run_id``.
    - Sequences must be strictly monotonically increasing integers.
    - All ``event_id`` values must be unique within the sequence.
    - All patch review events (a ``card_published`` ProposedEditCard and the
      ``preview_patch`` / ``apply_patch`` / ``reject_patch`` actions) must
      reference the same ``patch_id``.
    - No patch review action may follow an ``apply_patch`` or ``reject_patch``
      resolved as ``applied`` or ``rejected``.
    - ``apply_patch`` / ``reject_patch`` may only be selected after
      ``preview_patch`` has been resolved as ``previewed``.
    - At most one action is in flight: after an ``action_selected``, the next
      ``action_selected`` must wait for an ``action_resolved``, and that
      ``action_resolved`` must carry the same ``action_id``.
      ``card_published`` events may appear anywhere, including between a
      selected action and its resolution.  An ``action_resolved`` with no
      action in flight is accepted, so a sequence may begin mid-run.

    Raises ``ValueError`` on any violation.  Designed for engine-loop logging,
    test assertions, and CLI fallback pre-submission checks.
    """
    _analyze_engine_loop_sequence(events, capabilities)


def summarize_engine_loop_sequence_outcome(
    events: list[dict[str, Any]],
    capabilities: A2UICapabilities | None = None,
) -> EngineLoopOutcome:
    """Validate a sequence of engine-loop events and return a typed outcome summary.

    Runs the same validation as ``validate_engine_loop_event_sequence`` and
    additionally extracts the observable outcome of the sequence for use by
    the CLI fallback and engine consumers without re-scanning events.

    Returns a dict with the following keys:

    - ``run_id`` (str | None): the shared run_id for the sequence, or None if empty.
    - ``patch_id`` (str | None): the patch_id observed in the sequence, or None.
    - ``patch_outcome`` (str | None): ``"previewed"``, ``"applied"`` or
      ``"rejected"`` from the last patch review action resolved with one of
      those statuses (a later resolution replaces an earlier one), or None if
      there is none.
    - ``inflight_action_id`` (str | None): the action_id of the most recently
      selected action that has not yet been resolved, or None.
    - ``event_count`` (int): the number of events in the sequence.
    - ``last_sequence`` (int | None): the sequence number of the last event, or None.
    - ``context_basket_outcomes`` (list[dict]): resolved context/basket action
      outcomes in sequence order.  Each entry has ``action_id`` (str),
      ``status`` (str), and ``sequence`` (int).
    - ``status`` (str): ``"pending"`` for an empty sequence;
      ``"waiting_for_resolution"`` while an action is in flight;
      ``"waiting_for_action"`` when a patch was observed but not yet applied
      or rejected; otherwise ``"complete"``.

    Raises ``ValueError`` on any validation violation.
    """
    return _analyze_engine_loop_sequence(events, capabilities)


def _normalized_patch_id(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _extract_patch_id_from_event(event: dict[str, Any]) -> str | None:
    """Return the patch_id a stream event refers to, or None.

    A ``card_published`` event carrying a ProposedEditCard names its patch on
    the card.  A patch review action event names it in ``selection.patch_id``
    or, failing that, inside the JSON ``action_identity`` of its selection.
    """
    if event.get("event_type") == "card_published":
        card = event.get("card")
        if isinstance(card, dict) and card.get("type") == PROPOSED_EDIT_CARD_TYPE:
            return _normalized_patch_id(card.get("patch_id"))
        return None
    if event.get("action_id") not in _PATCH_REVIEW_ACTION_IDS:
        return None
    selection = event.get("selection")
    if not isinstance(selection, dict):
        return None
    top_level_patch_id = _normalized_patch_id(selection.get("patch_id"))
    if top_level_patch_id is not None:
        return top_level_patch_id
    action_identity = selection.get("action_identity")
    if not isinstance(action_identity, str):
        return None
    try:
        identity = json.loads(action_identity)
    except ValueError:
        return None
    if not isinstance(identity, dict):
        return None
    return _normalized_patch_id(identity.get("patch_id"))


def _analyze_engine_loop_sequence(
    events: list[dict[str, Any]],
    capabilities: A2UICapabilities | None,
) -> EngineLoopOutcome:
    """Validate *events* in one pass and return the outcome they describe.

    Every event is validated individually first.  Cross-event violations are
    recorded during the same pass and raised afterwards in a fixed order, so
    the reported error does not depend on where in the sequence each fault
    sits: run_id consistency, monotonic sequence, unique event_id, a single
    patch_id, no patch review action after a terminal decision,
    preview-before-decision, then in-flight action pairing.
    """
    if not isinstance(events, list):
        raise ValueError("events must be a list")
    if not events:
        return {
            "run_id": None,
            "patch_id": None,
            "patch_outcome": None,
            "inflight_action_id": None,
            "event_count": 0,
            "last_sequence": None,
            "context_basket_outcomes": [],
            "status": "pending",
        }

    scan = _EngineLoopSequenceScan()
    for position, event in enumerate(events):
        validate_stream_event(event, capabilities)
        scan.observe(position, event)
    scan.raise_first_violation()
    return scan.outcome(events)


class _EngineLoopSequenceScan:
    """Cross-event state for one pass over individually valid stream events.

    Each ``_observe_*`` method tracks one invariant and records only the
    first violation of it; ``raise_first_violation`` reports them in the
    fixed order documented on ``_analyze_engine_loop_sequence``.
    """

    def __init__(self) -> None:
        self.run_ids: set[str] = set()
        self.seen_event_ids: set[str] = set()
        self.duplicate_event_id: str | None = None
        self.sequence_violation: str | None = None
        self.previous_sequence: int | None = None
        # patch_id -> sequence where it was first seen.  Mixing patch_ids (e.g.
        # preview for patch-1 then apply for patch-2) is incoherent and indicates
        # a stale or misrouted event.
        self.observed_patch_ids: dict[str, int] = {}
        self.terminal_decision_event: dict[str, Any] | None = None
        self.post_terminal_violation: str | None = None
        # apply_patch or reject_patch may only be selected after preview_patch
        # has been resolved with status "previewed".
        self.preview_resolved = False
        self.decision_violation: str | None = None
        # In-flight action_selected tracking across card_published interleaving.
        # A card_published is allowed anywhere (the engine may publish a new card
        # immediately after resolving one action and before the next action is
        # dispatched, or even between a selected and its resolved in erroneous
        # replays).
        #
        # Invariants enforced here:
        #   1. An action_resolved that follows an in-flight action_selected must
        #      carry the same action_id — even if card_published events appear
        #      between them.  An action_resolved with nothing in flight is not an
        #      error (the sequence may be a tail that starts mid-run).
        #   2. A second action_selected must not appear while another is in-flight —
        #      card_published events between two action_selected events do not
        #      constitute a valid resolution.
        self.inflight_selected: dict[str, Any] | None = None
        self.inflight_violation: str | None = None
        self.patch_outcome: str | None = None
        self.context_basket_outcomes: list[ContextBasketOutcome] = []

    def observe(self, position: int, event: dict[str, Any]) -> None:
        event_type = event["event_type"]
        action_id = event.get("action_id")
        status = event.get("status")
        sequence = event["sequence"]

        self.run_ids.add(event["run_id"])
        self._observe_sequence(position, sequence)
        self._observe_event_id(event["event_id"])
        self._observe_patch_id(event, sequence)
        self._observe_terminal_decision(event, event_type, action_id, status, sequence)
        self._observe_preview_gate(event_type, action_id, status, sequence)
        self._observe_inflight(event, event_type, action_id, sequence)
        self._observe_resolution(event_type, action_id, status, sequence)

    def _observe_sequence(self, position: int, sequence: int) -> None:
        previous_sequence = self.previous_sequence
        if self.sequence_violation is None and previous_sequence is not None and sequence <= previous_sequence:
            self.sequence_violation = (
                f"Event sequences must be strictly monotonically increasing; "
                f"sequence {sequence} at position {position} is not greater than "
                f"{previous_sequence} at position {position - 1}"
            )
        self.previous_sequence = sequence

    def _observe_event_id(self, event_id: str) -> None:
        if self.duplicate_event_id is None and event_id in self.seen_event_ids:
            self.duplicate_event_id = event_id
        self.seen_event_ids.add(event_id)

    def _observe_patch_id(self, event: dict[str, Any], sequence: int) -> None:
        patch_id = _extract_patch_id_from_event(event)
        if patch_id is not None and patch_id not in self.observed_patch_ids:
            self.observed_patch_ids[patch_id] = sequence

    def _observe_terminal_decision(
        self,
        event: dict[str, Any],
        event_type: str,
        action_id: Any,
        status: Any,
        sequence: int,
    ) -> None:
        terminal_decision_event = self.terminal_decision_event
        if terminal_decision_event is not None:
            if self.post_terminal_violation is None and action_id in _PATCH_REVIEW_ACTION_IDS:
                self.post_terminal_violation = (
                    f"Patch review action {action_id!r} at sequence "
                    f"{sequence} appears after a terminal patch decision was "
                    f"resolved at sequence {terminal_decision_event['sequence']}"
                )
            return
        if (
            event_type == "action_resolved"
            and action_id in _PATCH_DECISION_ACTION_IDS
            and status in {"applied", "rejected"}
        ):
            self.terminal_decision_event = event

    def _observe_preview_gate(self, event_type: str, action_id: Any, status: Any, sequence: int) -> None:
        if event_type == "action_resolved" and action_id == "preview_patch" and status == "previewed":
            self.preview_resolved = True
        elif (
            self.decision_violation is None
            and event_type == "action_selected"
            and action_id in _PATCH_DECISION_ACTION_IDS
            and not self.preview_resolved
        ):
            self.decision_violation = (
                f"Patch decision action {action_id!r} at sequence "
                f"{sequence} was selected before preview_patch was resolved; "
                f"preview must complete before a patch decision can be made"
            )

    def _observe_inflight(self, event: dict[str, Any], event_type: str, action_id: Any, sequence: int) -> None:
        inflight_selected = self.inflight_selected
        if event_type == "action_selected":
            if self.inflight_violation is None and inflight_selected is not None:
                self.inflight_violation = (
                    f"action_selected event at sequence {sequence} was "
                    f"dispatched while action {inflight_selected.get('action_id')!r} "
                    f"selected at sequence {inflight_selected['sequence']} was still "
                    f"in-flight; an action_resolved must separate each dispatched action"
                )
            self.inflight_selected = event
        elif event_type == "action_resolved":
            if (
                self.inflight_violation is None
                and inflight_selected is not None
                and inflight_selected.get("action_id") != action_id
            ):
                self.inflight_violation = (
                    f"action_selected event at sequence {inflight_selected['sequence']} "
                    f"has action_id {inflight_selected.get('action_id')!r} but the "
                    f"following action_resolved at sequence {sequence} has "
                    f"action_id {action_id!r}"
                )
            self.inflight_selected = None

    def _observe_resolution(self, event_type: str, action_id: Any, status: Any, sequence: int) -> None:
        if event_type != "action_resolved" or not isinstance(status, str):
            return
        if action_id in _PATCH_REVIEW_ACTION_IDS and status in {"previewed", "applied", "rejected"}:
            # A later resolution overrides an earlier one: a preview
            # followed by a terminal decision ends as the decision.
            self.patch_outcome = status
        if action_id in CONTEXT_BASKET_ACTION_IDS:
            self.context_basket_outcomes.append(
                {"action_id": action_id, "status": status, "sequence": sequence}
            )

    def raise_first_violation(self) -> None:
        if len(self.run_ids) > 1:
            raise ValueError(
                f"All events in a loop sequence must share the same run_id; "
                f"found {len(self.run_ids)} distinct run_ids"
            )
        if self.sequence_violation is not None:
            raise ValueError(self.sequence_violation)
        if self.duplicate_event_id is not None:
            raise ValueError(f"Duplicate event_id in sequence: {self.duplicate_event_id!r}")
        if len(self.observed_patch_ids) > 1:
            pid_list = ", ".join(
                f"{pid!r} (first seen at sequence {seq})"
                for pid, seq in sorted(self.observed_patch_ids.items(), key=lambda kv: kv[1])
            )
            raise ValueError(
                f"All patch review events in a loop sequence must reference the same "
                f"patch_id; found {len(self.observed_patch_ids)} distinct patch_ids: {pid_list}"
            )
        if self.post_terminal_violation is not None:
            raise ValueError(self.post_terminal_violation)
        if self.decision_violation is not None:
            raise ValueError(self.decision_violation)
        if self.inflight_violation is not None:
            raise ValueError(self.inflight_violation)

    def outcome(self, events: list[dict[str, Any]]) -> EngineLoopOutcome:
        inflight_selected = self.inflight_selected
        inflight_action_id = inflight_selected.get("action_id") if inflight_selected is not None else None
        sequence_patch_id = next(iter(self.observed_patch_ids), None)
        return {
            "run_id": events[0]["run_id"],
            "patch_id": sequence_patch_id,
            "patch_outcome": self.patch_outcome,
            "inflight_action_id": inflight_action_id,
            "event_count": len(events),
            "last_sequence": events[-1]["sequence"],
            "context_basket_outcomes": self.context_basket_outcomes,
            "status": _compute_engine_loop_status(
                inflight_action_id=inflight_action_id,
                patch_id=sequence_patch_id,
                patch_outcome=self.patch_outcome,
            ),
        }


def is_engine_loop_outcome_terminal(outcome: EngineLoopOutcome) -> bool:
    """Return True if the engine-loop outcome represents a fully-resolved state.

    A terminal outcome satisfies ALL of:
    - No action is currently in-flight (inflight_action_id is None).
    - If a patch was published, it has been applied or rejected.

    An outcome with no patch and no in-flight action is also terminal (e.g. a
    retrieval-only run that completed all basket/context actions).  Engine-runs
    can poll this helper to decide when to stop waiting for further events.
    """
    if not isinstance(outcome, dict):
        raise ValueError("outcome must be a dictionary")
    if outcome.get("inflight_action_id") is not None:
        return False
    patch_id = outcome.get("patch_id")
    if patch_id is not None:
        return outcome.get("patch_outcome") in {"applied", "rejected"}
    return True


def engine_loop_outcome_next_action_hints(
    outcome: "EngineLoopOutcome | dict[str, Any]",
) -> "list[dict[str, Any]]":
    """Return structured next-action hints for a given engine-loop outcome.

    Returns a list of ``{"action_id": str, "label": str}`` dicts representing
    the actions a client (CLI or Textual) should surface to the user next.

    Rules:
    - If an action is in-flight, no hints are returned (already waiting).
    - If no patch is involved, no hints are returned (nothing to decide).
    - If a patch is pending preview, return ``preview_patch``.
    - If a patch has been previewed and is awaiting decision, return
      ``apply_patch`` and ``reject_patch`` in canonical order.
    - If the patch is already resolved (applied/rejected), return no hints.

    This is the structured counterpart to the ``Next:`` lines in
    ``render_engine_loop_outcome`` and is intended for UI clients that build
    action buttons rather than parse rendered text.
    """
    if not isinstance(outcome, dict):
        raise ValueError("outcome must be a dictionary")
    if outcome.get("inflight_action_id") is not None:
        return []
    patch_id = outcome.get("patch_id")
    if patch_id is None:
        return []
    patch_outcome = outcome.get("patch_outcome")
    if patch_outcome in {"applied", "rejected"}:
        return []
    if patch_outcome is None:
        return [{"action_id": "preview_patch", "label": "Preview"}]
    if patch_outcome == "previewed":
        return [
            {"action_id": "apply_patch", "label": "Apply"},
            {"action_id": "reject_patch", "label": "Reject"},
        ]
    return []


# Confirm dialogs for canonical patch-review actions.
_PATCH_ACTION_CONFIRM: dict[str, dict[str, str]] = {
    "apply_patch": {"title": "Apply patch?"},
    "reject_patch": {"title": "Reject patch?"},
}


def action_ref_from_next_action_hint(
    hint: dict[str, Any],
    outcome: "EngineLoopOutcome | dict[str, Any]",
) -> ActionRef:
    """Build a fully-formed ActionRef from a next-action hint and an engine loop outcome.

    Bridges ``engine_loop_outcome_next_action_hints`` to
    ``execute_action_with_policy_gate``: callers iterate the hint list, pick a
    hint, and pass it here together with the same outcome to get an ActionRef
    ready for policy-gated dispatch — without manually extracting patch_id or
    hard-coding confirm/policy_sensitive values.

    Raises ValueError if the outcome has no patch_id, the hint action_id is
    not a supported patch-review action, or the hint is stale for the supplied
    engine outcome.
    """
    if not isinstance(hint, dict):
        raise ValueError("hint must be a dictionary")
    if not isinstance(outcome, dict):
        raise ValueError("outcome must be a dictionary")
    label_val = hint.get("label")
    if label_val is not None and not isinstance(label_val, str):
        raise ValueError("hint label must be a string")
    action_id: str | None = hint.get("action_id")
    if not isinstance(action_id, str) or action_id not in {"preview_patch", "apply_patch", "reject_patch"}:
        raise ValueError(
            f"hint action_id {action_id!r} is not a supported patch-review action; "
            "expected one of 'preview_patch', 'apply_patch', 'reject_patch'"
        )
    available_action_ids = {
        available_hint["action_id"]
        for available_hint in engine_loop_outcome_next_action_hints(outcome)
        if isinstance(available_hint.get("action_id"), str)
    }
    if action_id not in available_action_ids:
        available = ", ".join(sorted(available_action_ids)) or "<none>"
        raise ValueError(
            f"hint action_id {action_id!r} is not available for the current engine outcome; "
            f"available actions: {available}"
        )
    patch_id: str | None = outcome.get("patch_id")
    if not isinstance(patch_id, str):
        raise ValueError(
            "outcome has no patch_id; cannot build an ActionRef from the hint"
        )
    label: str = hint.get("label") or action_id
    return ActionRef(
        id=action_id,
        label=label,
        payload={"patch_id": patch_id},
        confirm=deepcopy(_PATCH_ACTION_CONFIRM.get(action_id)),
        policy_sensitive=is_policy_sensitive_action(action_id),
    )


def execute_patch_review_from_hint_with_policy_gate_and_advance_state(
    *,
    hint: dict[str, Any],
    outcome: "EngineLoopOutcome | dict[str, Any]",
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    current_state: "dict[str, Any] | None" = None,
) -> dict[str, Any]:
    """Execute a patch-review hint through the policy gate and return the advanced state.

    Integrates the canonical demo-path pipeline for UI clients (CLI and Textual):
    ``engine_loop_outcome_next_action_hints`` → ``action_ref_from_next_action_hint``
    → ``advance_patch_review_state`` → ``execute_action_with_policy_gate``.

    The caller picks a hint from ``engine_loop_outcome_next_action_hints``, passes
    it here with the same ``outcome``, and receives the updated ``PatchReviewState``
    dict — without manually extracting ``patch_id`` or calling each step in sequence.

    Returns the dict returned by ``advance_patch_review_state`` (keys:
    ``patch_id``, ``previewed``, and optionally ``resolved``/``resolved_as``).

    Raises:
    - ``ValueError`` if the hint action_id is not a supported patch-review action
      or the outcome carries no ``patch_id``.
    - ``PermissionError`` if the policy gate blocks the action, or the state
      precondition for a decision action (apply/reject) is not met.
    """
    ref = action_ref_from_next_action_hint(hint, outcome)
    patch_id: str = ref.payload["patch_id"]
    control_map = {"preview_patch": "preview", "apply_patch": "apply", "reject_patch": "reject"}
    control = control_map[ref.id]
    next_state = advance_patch_review_state(
        patch_id=patch_id,
        control=control,
        current_state=current_state,
    )
    execute_action_with_policy_gate(
        action=ref,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )
    return next_state


def execute_patch_review_from_hint_with_policy_gate_and_advance_state_typed(
    *,
    hint: dict[str, Any],
    outcome: "EngineLoopOutcome | dict[str, Any]",
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    current_state: "PatchReviewState | None" = None,
) -> PatchReviewState:
    """Execute a patch-review hint through the policy gate and return a typed PatchReviewState.

    Typed variant of ``execute_patch_review_from_hint_with_policy_gate_and_advance_state``.
    Accepts an optional ``PatchReviewState`` as ``current_state`` and returns a new
    ``PatchReviewState`` reflecting the transition.  Delegates to
    ``advance_patch_review_state_typed`` for the state update so callers (CLI and
    future Textual client) receive a typed object rather than a raw dict.

    Raises:
    - ``ValueError`` if the hint action_id is not a supported patch-review action,
      the outcome carries no ``patch_id``, or ``current_state`` is not a
      ``PatchReviewState``.
    - ``PermissionError`` if the policy gate blocks the action or a precondition
      for a decision action (apply/reject) is not satisfied.
    """
    if current_state is not None and not isinstance(current_state, PatchReviewState):
        raise ValueError(
            "execute_patch_review_from_hint_with_policy_gate_and_advance_state_typed: "
            "current_state must be a PatchReviewState or None"
        )
    ref = action_ref_from_next_action_hint(hint, outcome)
    patch_id: str = ref.payload["patch_id"]
    control_map = {"preview_patch": "preview", "apply_patch": "apply", "reject_patch": "reject"}
    control = control_map[ref.id]
    next_state = advance_patch_review_state_typed(
        patch_id=patch_id,
        control=control,
        current_state=current_state,
    )
    execute_action_with_policy_gate(
        action=ref,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )
    return next_state
