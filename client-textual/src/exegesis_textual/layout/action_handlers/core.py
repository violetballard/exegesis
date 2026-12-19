"""Handler registry shared by the app-action domain modules.

Each domain module registers its module-level handlers with ``handles`` under
the ``AppActionSpec.id`` they execute. ``action_dispatcher`` looks the handler
up only after the workspace gates, the confirmation preflight and the reviewed
binding checks have passed, so a handler never runs an unchecked request.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable

from exegesis_engine.api import is_model_or_provider_source
from exegesis_textual.actions.registry import AppActionResult, AppActionSpec
from exegesis_textual.workflow.status import manual_action_message


# Sources that are a person acting in the UI; model and provider sources are never manual.
MANUAL_SOURCES = frozenset({"button", "shortcut", "palette", "user_ui"})
CREATE_CATEGORIES = {
    "create_draft": "Drafts", "create_memo": "Memos", "create_summary": "Summaries",
    "create_transcript": "Transcripts", "create_literature": "Literature",
}


@dataclass(frozen=True)
class ActionCall:
    spec: AppActionSpec
    payload: dict[str, object]
    source: str
    confirmed: bool
    confirmation_source: str

    @property
    def action_id(self) -> str:
        return self.spec.id

    @property
    def from_model(self) -> bool:
        return is_model_or_provider_source(self.source)

    @property
    def audit(self) -> dict[str, object]:
        return {"action_id": self.spec.id, "source": self.source}


ActionHandler = Callable[[object, ActionCall], Awaitable[AppActionResult]]
_APP_ACTION_HANDLERS: dict[str, ActionHandler] = {}


def handles(*action_ids: str) -> Callable[[ActionHandler], ActionHandler]:
    def register(handler: ActionHandler) -> ActionHandler:
        for action_id in action_ids:
            if action_id in _APP_ACTION_HANDLERS:
                raise ValueError(f"Duplicate app action handler: {action_id}")
            _APP_ACTION_HANDLERS[action_id] = handler
        return handler
    return register


def handler_for(action_id: str) -> ActionHandler | None:
    return _APP_ACTION_HANDLERS.get(action_id)


def app_action_handler_ids() -> frozenset[str]:
    """Action ids that have an execution handler."""
    return frozenset(_APP_ACTION_HANDLERS)


def manual_only_refusal(call: ActionCall) -> AppActionResult:
    return AppActionResult("refused", manual_action_message(call.spec.id), audit_metadata=call.audit)


def conflict_card_result(
    *,
    action_id: str,
    label: str,
    message: str,
    payload: dict[str, object],
    input_name: str | None = None,
    input_placeholder: str = "",
) -> AppActionResult:
    """Second-stage card for a name conflict: Replace, optional Rename, Cancel."""
    options: list[dict[str, object]] = [
        # Replacing a document keeps the old one in Trash; replacing a project folder deletes it.
        {"label": "Replace", "payload": {"duplicate_action": "replace"},
         "classes": "compact-action-error" if action_id == "rename_project" else "compact-action-warning"},
    ]
    if input_name:
        options.append({"label": "Rename", "payload": {"duplicate_action": "rename"}, "classes": "compact-action-warning"})
    options.append({"label": "Cancel", "payload": {"duplicate_action": "cancel"}, "classes": "compact-action-default", "cancel": True})
    card: dict[str, object] = {
        "type": "action_request",
        "action_id": action_id,
        "label": label,
        "payload": payload,
        "options": options,
    }
    if input_name:
        card["input"] = {"name": input_name, "placeholder": input_placeholder}
    return AppActionResult("pending_confirmation", message, card=card)
