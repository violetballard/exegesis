"""Capture builtin workflow cards and publish their session state."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, Protocol

from exegesis_engine.state.models import WorkflowCard

if TYPE_CHECKING:
    from collections.abc import Callable

    from exegesis_engine.state.models import WorkflowState


class _CaptureBuiltinCard(Protocol):
    def __call__(
        self, card: WorkflowCard, *, surface_origin: str, return_validated_card: Literal[True],
    ) -> tuple[str, WorkflowCard]: ...


@dataclass(frozen=True)
class WorkflowCardPublication:
    card: WorkflowCard
    captured: bool

    @classmethod
    def prepare(
        cls,
        card: WorkflowCard,
        *,
        capture: _CaptureBuiltinCard,
        remove_failed_patch: Callable[[str], object],
    ) -> WorkflowCardPublication:
        """Use the registered capture and detach its canonical card for workflow state."""
        # Only the engine card type controls this decision. Caller metadata
        # cannot opt a builtin card out of validation and capture.
        if not isinstance(card, WorkflowCard) or card.card_type in {
            "patch_resolution", "system_notification", "notification",
        }:
            return cls(card, captured=False)
        try:
            _, validated = capture(card, surface_origin="builtin", return_validated_card=True)
            validated = replace(
                validated,
                metadata=deepcopy(dict(validated.metadata)),
                actions=[deepcopy(dict(action)) for action in validated.actions],
            )
        except Exception:
            remove_failed_patch(card.id)
            raise
        return cls(validated, captured=True)

    def publish(self, workflow: WorkflowState, *, basket_continuation: bool) -> WorkflowCard:
        """Install the canonical card and the session pointers that refer to it."""
        workflow.cards.append(self.card)
        workflow.focused_card_id = self.card.id
        workflow.last_action_status = self.card.title
        if basket_continuation:
            # Revisions use this field for the latest Plan or Draft.
            workflow.last_plan_card_id = self.card.id
        return self.card
