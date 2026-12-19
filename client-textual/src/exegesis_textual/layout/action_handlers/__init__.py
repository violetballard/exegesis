"""App-action handlers, one domain module per group of actions.

Importing this package registers every handler. Each domain module keeps its
handlers next to the payload helpers they call; those helpers stay methods on
the app (through ``ActionHandlersMixin``) because the shell, its controllers and
the UI qualification scripts call or patch them there.
"""

from __future__ import annotations

from exegesis_textual.layout.action_handlers import navigation  # noqa: F401  (registers handlers)
from exegesis_textual.layout.action_handlers.basket import BasketActionsMixin
from exegesis_textual.layout.action_handlers.core import (
    CREATE_CATEGORIES,
    MANUAL_SOURCES,
    ActionCall,
    app_action_handler_ids,
    handler_for,
)
from exegesis_textual.layout.action_handlers.documents import DocumentActionsMixin
from exegesis_textual.layout.action_handlers.notebook import NotebookActionsMixin
from exegesis_textual.layout.action_handlers.projects import ProjectActionsMixin
from exegesis_textual.layout.action_handlers.targets import ActionTargetsMixin
from exegesis_textual.layout.action_handlers.trash import TrashActionsMixin


class ActionHandlersMixin(
    ActionTargetsMixin,
    NotebookActionsMixin,
    BasketActionsMixin,
    DocumentActionsMixin,
    TrashActionsMixin,
    ProjectActionsMixin,
):
    """Payload helpers the registered handlers call on the app."""


__all__ = [
    "CREATE_CATEGORIES",
    "MANUAL_SOURCES",
    "ActionCall",
    "ActionHandlersMixin",
    "app_action_handler_ids",
    "handler_for",
]
