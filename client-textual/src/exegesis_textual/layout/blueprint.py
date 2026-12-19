from __future__ import annotations

from dataclasses import dataclass

# Kept as blueprint.shortcut_label for attribute compatibility: it is the canonical labels helper.
from exegesis_textual.layout.labels import shortcut_label  # noqa: F401
from exegesis_textual.panes.basket_pane import BASKET_PANE_COPY
from exegesis_textual.panes.document_pane import DOCUMENT_PANE_COPY
from exegesis_textual.panes.project_pane import PROJECT_PANE_COPY
from exegesis_textual.workflow.workflow_pane import WORKFLOW_PANE_COPY


@dataclass(frozen=True)
class ShellBlueprint:
    protocol_target: str
    adapter_state: str
    engine_integration: str
    panes: tuple["PaneBlueprint", ...]


@dataclass(frozen=True)
class PaneBlueprint:
    slug: str
    title: str
    purpose: str


SHELL_BLUEPRINT = ShellBlueprint(
    protocol_target="Exegesis A2UI v1.0 card, action and event contract",
    adapter_state="Scoped Developer renderer for generated task surfaces and read-only promotion previews.",
    engine_integration="ShellEngineAdapter connects the Textual client to AppService and encrypted SQLite projects.",
    panes=(
        PaneBlueprint("project", PROJECT_PANE_COPY.title, PROJECT_PANE_COPY.summary),
        PaneBlueprint("document", DOCUMENT_PANE_COPY.title, DOCUMENT_PANE_COPY.summary),
        PaneBlueprint("basket", BASKET_PANE_COPY.title, BASKET_PANE_COPY.summary),
        PaneBlueprint("workflow", WORKFLOW_PANE_COPY.title, WORKFLOW_PANE_COPY.summary),
        PaneBlueprint("inspector", "Inspector", "Diagnostics and detail rail."),
    ),
)


__all__ = ["PaneBlueprint", "SHELL_BLUEPRINT", "ShellBlueprint"]
