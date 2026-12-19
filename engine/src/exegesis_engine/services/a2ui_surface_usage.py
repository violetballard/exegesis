"""The durable usage outcome of a generated A2UI surface and its transitions.

The candidate store keeps a surface's usage outcome as one string: None
(captured, not yet shown), ``"rendered"``, ``"dismissed"`` or
``"acted_on:<action id>"``. This module is the only place in the engine
lifecycle that spells that encoding. Lifecycle code parses a stored value once
into a frozen ``UsageOutcome`` and looks up in ``USAGE_TRANSITIONS`` what each
lifecycle event may do from that state. The stored strings are unchanged.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

from exegesis_engine.services.a2ui_surface_identity import identity_reference_fingerprint

_STORED_RENDERED = "rendered"
_STORED_DISMISSED = "dismissed"
ACTED_ON_PREFIX = "acted_on:"
_AUDIT_SAFE_STORED_OUTCOMES = frozenset({_STORED_RENDERED, _STORED_DISMISSED})
PATCH_DECISION_ACTIONS = frozenset({"apply_patch", "reject_patch"})


class UsageKind(Enum):
    """The state a stored usage outcome encodes."""

    CAPTURED = "captured"
    RENDERED = "rendered"
    DISMISSED = "dismissed"
    ACTED_ON = "acted_on"
    # Any other stored value, including "acted_on:" with no action. It is
    # never written by the lifecycle and never treated as a known state.
    UNRECOGNIZED = "unrecognized"


@dataclass(frozen=True)
class UsageOutcome:
    """A parsed usage outcome; ``action_id`` is set only for ``ACTED_ON``."""

    kind: UsageKind
    action_id: str | None = None

    @classmethod
    def parse(cls, stored: object) -> UsageOutcome:
        """Parse a stored outcome without hashing it, so any stored value parses."""
        if stored is None:
            return USAGE_CAPTURED
        if not isinstance(stored, str):
            return _USAGE_UNRECOGNIZED
        if stored == _STORED_RENDERED:
            return USAGE_RENDERED
        if stored == _STORED_DISMISSED:
            return USAGE_DISMISSED
        action_id = stored.removeprefix(ACTED_ON_PREFIX)
        if action_id and action_id != stored:
            return cls(UsageKind.ACTED_ON, action_id)
        return _USAGE_UNRECOGNIZED

    @classmethod
    def acted_on(cls, action_id: str) -> UsageOutcome:
        return cls(UsageKind.ACTED_ON, action_id)

    @property
    def stored(self) -> str | None:
        """Return the stored string for this outcome."""
        if self.kind is UsageKind.CAPTURED:
            return None
        if self.kind is UsageKind.RENDERED:
            return _STORED_RENDERED
        if self.kind is UsageKind.DISMISSED:
            return _STORED_DISMISSED
        if self.kind is UsageKind.ACTED_ON:
            return f"{ACTED_ON_PREFIX}{self.action_id}"
        raise ValueError("An unrecognized usage outcome has no stored form")

    def completes_interaction(self, declared_action_ids: Collection[str]) -> bool:
        """Return whether this outcome completes the surface's interaction.

        An action outcome counts only for an action the candidate declares. A
        surface that offers a patch decision completes only with that
        decision; any other surface completes when dismissed or acted on.
        """
        if self.kind is UsageKind.ACTED_ON and self.action_id not in declared_action_ids:
            return False
        if PATCH_DECISION_ACTIONS.intersection(declared_action_ids):
            return self.kind is UsageKind.ACTED_ON and self.action_id in PATCH_DECISION_ACTIONS
        return self.kind in (UsageKind.DISMISSED, UsageKind.ACTED_ON)


USAGE_CAPTURED = UsageOutcome(UsageKind.CAPTURED)
USAGE_RENDERED = UsageOutcome(UsageKind.RENDERED)
USAGE_DISMISSED = UsageOutcome(UsageKind.DISMISSED)
_USAGE_UNRECOGNIZED = UsageOutcome(UsageKind.UNRECOGNIZED)


class LifecycleEvent(Enum):
    """A lifecycle call that reads or advances the usage outcome."""

    RENDER = "render"
    DISMISS = "dismiss"
    ACT = "act"
    RECONCILE = "reconcile"
    FEEDBACK = "feedback"
    BIND = "bind"


class Step(Enum):
    """What a lifecycle event does from a given usage state."""

    # The event goes ahead from this state (for RENDER, DISMISS and ACT it
    # stores the new outcome).
    PROCEED = "proceed"
    # A repeated or late delivery: the stored outcome stays as it is.
    KEEP = "keep"
    # The requested action decides, against the action already recorded.
    BY_ACTION = "by_action"
    REJECT = "reject"


_C, _R, _D, _A, _U = (
    UsageKind.CAPTURED,
    UsageKind.RENDERED,
    UsageKind.DISMISSED,
    UsageKind.ACTED_ON,
    UsageKind.UNRECOGNIZED,
)
_PROCEED, _KEEP, _BY_ACTION, _REJECT = Step.PROCEED, Step.KEEP, Step.BY_ACTION, Step.REJECT

# Every event lists every state. An unrecognized or undeclared stored outcome
# is rejected before this table is read, except by BIND, which only needs
# the surface to be rendered; it is still REJECT here so the table alone
# fails closed.
USAGE_TRANSITIONS: Mapping[LifecycleEvent, Mapping[UsageKind, Step]] = MappingProxyType({
    LifecycleEvent.RENDER: MappingProxyType(
        {_C: _PROCEED, _R: _KEEP, _D: _REJECT, _A: _REJECT, _U: _REJECT}),
    # A dismissal after an action is the client tearing the card down; it
    # must not overwrite the action evidence.
    LifecycleEvent.DISMISS: MappingProxyType(
        {_C: _REJECT, _R: _PROCEED, _D: _KEEP, _A: _KEEP, _U: _REJECT}),
    # The same action again is a replay and keeps; any other action is rejected.
    LifecycleEvent.ACT: MappingProxyType(
        {_C: _REJECT, _R: _PROCEED, _D: _REJECT, _A: _BY_ACTION, _U: _REJECT}),
    # A rendered surface records the action; a later outcome is preserved,
    # except that a completed patch decision replaces a conflicting one.
    LifecycleEvent.RECONCILE: MappingProxyType(
        {_C: _REJECT, _R: _PROCEED, _D: _KEEP, _A: _BY_ACTION, _U: _REJECT}),
    LifecycleEvent.FEEDBACK: MappingProxyType(
        {_C: _REJECT, _R: _PROCEED, _D: _PROCEED, _A: _PROCEED, _U: _REJECT}),
    LifecycleEvent.BIND: MappingProxyType(
        {_C: _REJECT, _R: _PROCEED, _D: _REJECT, _A: _REJECT, _U: _REJECT}),
})

# Each event's error text when its step is REJECT; the caller appends the
# fingerprinted candidate reference.
REJECTION_MESSAGES: Mapping[LifecycleEvent, str] = MappingProxyType({
    LifecycleEvent.RENDER: "A2UI candidate must be captured and unacknowledged before it can be rendered",
    LifecycleEvent.DISMISS: "A2UI candidate must be rendered before it can be dismissed",
    LifecycleEvent.ACT: "A2UI candidate must be actively rendered before its action can be recorded",
    LifecycleEvent.RECONCILE: "A2UI candidate must be rendered before its action can be reconciled",
    LifecycleEvent.FEEDBACK: "A2UI candidate must be rendered before feedback can be recorded",
    LifecycleEvent.BIND: "A2UI candidate must be actively rendered before an action can mutate state",
})


def is_conflicting_patch_decision(completed_action: str | None, action_id: str) -> bool:
    """Return whether replay must restore its authoritative patch decision."""
    return (
        action_id in PATCH_DECISION_ACTIONS
        and completed_action in PATCH_DECISION_ACTIONS
        and action_id != completed_action
    )


def audit_safe_usage_outcome(usage_outcome: str | None) -> str | None:
    """Project a durable outcome into audit-safe lifecycle state."""
    if usage_outcome is None:
        return None
    outcome = UsageOutcome.parse(usage_outcome)
    if outcome.kind is UsageKind.ACTED_ON:
        return f"{ACTED_ON_PREFIX}[ACTION_SHA256]{identity_reference_fingerprint(outcome.action_id)}"
    if usage_outcome in _AUDIT_SAFE_STORED_OUTCOMES:
        return usage_outcome
    # Candidate rows are encrypted local state, but they can be restored from
    # older versions or supplied through a future lifecycle call site.  Do not
    # treat an unrecognized state as safe merely because it is a string.
    return f"[USAGE_OUTCOME_SHA256]{identity_reference_fingerprint(usage_outcome)}"


__all__ = [
    "ACTED_ON_PREFIX",
    "PATCH_DECISION_ACTIONS",
    "REJECTION_MESSAGES",
    "USAGE_CAPTURED",
    "USAGE_DISMISSED",
    "USAGE_RENDERED",
    "USAGE_TRANSITIONS",
    "LifecycleEvent",
    "Step",
    "UsageKind",
    "UsageOutcome",
    "audit_safe_usage_outcome",
    "is_conflicting_patch_decision",
]
