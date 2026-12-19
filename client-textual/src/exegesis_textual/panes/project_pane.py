from __future__ import annotations

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.message import Message
from textual.widgets import Button, Static

from exegesis_textual.panes import PaneCopy
from exegesis_textual.panes.project_browser_tree import (
    PROJECT_BROWSER_ID,
    PROJECT_BROWSER_LABEL_WRAP_WIDTH,
    ProjectBrowserTree,
)
from exegesis_textual.panes.project_entries import (
    CURRENT_DRAFT_BULLETS,
    CURRENT_DRAFT_LOCATION,
    CURRENT_DRAFT_NAME,
    CURRENT_DRAFT_SUMMARY,
    PROJECT_CATEGORY_FOLDERS,
    PROJECT_ENTRIES,
    PROJECT_ENTRY_MAP,
    PROJECT_NAME,
    PROJECT_SECTION_INFO,
    ProjectEntry,
    ProjectNodeInfo,
)

PROJECT_PANE_COPY = PaneCopy(
    pane_id="project-pane",
    title="Project",
    summary="Project browser with drafts, source materials, and supporting writing artifacts.",
    bullets=(
        "The current project name should stay visible at the top of the rail.",
        "Drafts should feel like first-class writing outputs, not a special one-off box.",
        "Supporting materials should stay grouped underneath without competing with the draft.",
    ),
)

PROJECT_NEW_PROJECT_ID = "project-new-project"
PROJECT_DELETE_PROJECT_ID = "project-delete-project"
PROJECT_OPEN_PROJECT_ID = "project-open-project"
PROJECT_NEW_DRAFT_ID = "project-new-draft"
PROJECT_NEW_MEMO_ID = "project-new-memo"
PROJECT_NEW_SUMMARY_ID = "project-new-summary"
PROJECT_NEW_TRANSCRIPT_ID = "project-new-transcript"
PROJECT_NEW_LITERATURE_ID = "project-new-literature"
PROJECT_NEW_FOLDER_ID = "project-new-folder"
PROJECT_IMPORT_ID = "project-import"
PROJECT_DELETE_ID = "project-delete"
PROJECT_TRASH_DELETE_ID = "project-trash-delete"
PROJECT_TRASH_RESTORE_ID = "project-trash-restore"


class ProjectPane(Vertical):
    class NewProjectRequested(Message):
        def __init__(self, project_pane: "ProjectPane") -> None:
            super().__init__()
            self.project_pane = project_pane

    class OpenProjectRequested(Message):
        def __init__(self, project_pane: "ProjectPane") -> None:
            super().__init__()
            self.project_pane = project_pane

    class CreateRequested(Message):
        def __init__(self, project_pane: "ProjectPane", category: str) -> None:
            super().__init__()
            self.project_pane = project_pane
            self.category = category

    class ImportRequested(Message):
        def __init__(self, project_pane: "ProjectPane") -> None:
            super().__init__()
            self.project_pane = project_pane

    class DeleteRequested(Message):
        def __init__(self, project_pane: "ProjectPane") -> None:
            super().__init__()
            self.project_pane = project_pane

    class RestoreRequested(Message):
        def __init__(self, project_pane: "ProjectPane") -> None:
            super().__init__()
            self.project_pane = project_pane

    class RenameProjectRequested(Message):
        def __init__(self, project_pane: "ProjectPane") -> None:
            super().__init__()
            self.project_pane = project_pane

    class UpdateItemRequested(Message):
        def __init__(self, project_pane: "ProjectPane") -> None:
            super().__init__()
            self.project_pane = project_pane

    def __init__(self) -> None:
        super().__init__(id=PROJECT_PANE_COPY.pane_id, classes="shell-pane")
        self.border_title = PROJECT_PANE_COPY.title
        self._project_name = PROJECT_NAME

    def compose(self) -> ComposeResult:
        with Vertical(id="project-project-actions"):
            yield Button("New Project", id=PROJECT_NEW_PROJECT_ID, variant="warning")
            yield Button("Delete Project", id=PROJECT_DELETE_PROJECT_ID, variant="error", disabled=True)
            yield Button("Project Browser", id=PROJECT_OPEN_PROJECT_ID, variant="primary")
        yield ProjectTitle(Content.from_markup("[b]$name[/b]", name=self._project_name), id="project-header")
        yield ProjectBrowserTree()
        with Vertical(id="project-actions"):
            with Horizontal(classes="project-action-row"):
                yield Button("New Draft", id=PROJECT_NEW_DRAFT_ID, variant="warning")
            with Horizontal(classes="project-action-row"):
                yield Button("New Memo", id=PROJECT_NEW_MEMO_ID, variant="warning")
            with Horizontal(classes="project-action-row"):
                yield Button("New Summary", id=PROJECT_NEW_SUMMARY_ID, variant="warning")
            with Horizontal(classes="project-action-row"):
                yield Button("New Transcript", id=PROJECT_NEW_TRANSCRIPT_ID, variant="warning")
            with Horizontal(classes="project-action-row"):
                yield Button("New Literature", id=PROJECT_NEW_LITERATURE_ID, variant="warning")
            with Horizontal(classes="project-action-row"):
                yield Button("New Folder", id=PROJECT_NEW_FOLDER_ID, variant="warning")
            with Horizontal(classes="project-action-row"):
                yield Button("Import", id=PROJECT_IMPORT_ID, variant="warning")
            with Horizontal(id="project-delete-action-row", classes="project-action-row"):
                yield Button("Delete", id=PROJECT_DELETE_ID, variant="error")
                yield Button("Restore", id=PROJECT_TRASH_RESTORE_ID, variant="warning", classes="trash-context-action")
                yield Button("Delete Forever", id=PROJECT_TRASH_DELETE_ID, variant="error", classes="trash-context-action")

    def on_mount(self) -> None:
        # The side borders take the place of Textual's default line padding.
        for button in self.query(Button):
            button.styles.line_pad = 0
        self.set_trash_action_mode(False)

    def on_resize(self) -> None:
        width = self.region.width
        longest_header = max(button.label.cell_length for button in self.query("#project-project-actions Button").results(Button))
        restore = self.query_one(f"#{PROJECT_TRASH_RESTORE_ID}", Button)
        delete = self.query_one(f"#{PROJECT_TRASH_DELETE_ID}", Button)
        trash_width = 2 * (max(restore.label.cell_length, delete.label.cell_length) + 2) + 1
        # Padded pane: four cells of borders and padding; each button adds two edges.
        self.set_class(width < longest_header + 6, "tight-project-pane")
        self.set_class(width < trash_width + 4, "stack-trash-actions")

    def set_project_name(self, project_name: str) -> None:
        self._project_name = project_name
        self.query_one("#project-header", ProjectTitle).update(
            Content.from_markup("[b]$name[/b]", name=project_name)
        )

    def reset_project_entries(self, entries: tuple[ProjectEntry, ...]) -> None:
        self.query_one(ProjectBrowserTree).reset_entries(entries)
        self.set_trash_action_mode(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == PROJECT_NEW_PROJECT_ID:
            self.post_message(self.NewProjectRequested(self))
        elif button_id == PROJECT_OPEN_PROJECT_ID:
            self.post_message(self.OpenProjectRequested(self))
        elif button_id == PROJECT_NEW_DRAFT_ID:
            self.post_message(self.CreateRequested(self, "Drafts"))
        elif button_id == PROJECT_NEW_MEMO_ID:
            self.post_message(self.CreateRequested(self, "Memos"))
        elif button_id == PROJECT_NEW_SUMMARY_ID:
            self.post_message(self.CreateRequested(self, "Summaries"))
        elif button_id == PROJECT_NEW_TRANSCRIPT_ID:
            self.post_message(self.CreateRequested(self, "Transcripts"))
        elif button_id == PROJECT_NEW_LITERATURE_ID:
            self.post_message(self.CreateRequested(self, "Literature"))
        elif button_id == PROJECT_NEW_FOLDER_ID:
            self.post_message(self.CreateRequested(self, "Folder"))
        elif button_id == PROJECT_IMPORT_ID:
            self.post_message(self.ImportRequested(self))
        elif button_id == PROJECT_DELETE_ID:
            self.post_message(self.DeleteRequested(self))
        elif button_id == PROJECT_TRASH_DELETE_ID:
            self.post_message(self.DeleteRequested(self))
        elif button_id == PROJECT_TRASH_RESTORE_ID:
            self.post_message(self.RestoreRequested(self))

    def on_project_browser_tree_delete_requested(self, message: ProjectBrowserTree.DeleteRequested) -> None:
        self.post_message(self.DeleteRequested(self))

    def on_project_browser_tree_update_requested(self, message: ProjectBrowserTree.UpdateRequested) -> None:
        self.post_message(self.UpdateItemRequested(self))

    def on_project_title_rename_requested(self, message: "ProjectTitle.RenameRequested") -> None:
        message.stop()
        self.post_message(self.RenameProjectRequested(self))

    def set_trash_action_mode(self, enabled: bool) -> None:
        self.query_one("#project-delete-action-row").set_class(enabled, "trash-actions")
        self.query_one(f"#{PROJECT_DELETE_ID}", Button).display = not enabled
        self.query_one(f"#{PROJECT_TRASH_DELETE_ID}", Button).display = enabled
        self.query_one(f"#{PROJECT_TRASH_RESTORE_ID}", Button).display = enabled

    # The shell talks to ProjectBrowserTree directly. These read and folder
    # helpers remain only because UI qualification scripts still call them on
    # the pane.
    def add_folder(self, *, category: str, folder_path: str) -> None:
        self.query_one(ProjectBrowserTree).add_folder(category=category, folder_path=folder_path)

    def select_folder(self, *, category: str, folder_path: str) -> bool:
        return self.query_one(ProjectBrowserTree).select_folder(category=category, folder_path=folder_path)

    def selected_category(self) -> str | None:
        return self.query_one(ProjectBrowserTree).selected_category()

    def selected_entry_info(self) -> ProjectNodeInfo | None:
        return self.query_one(ProjectBrowserTree).selected_entry_info()

    def selected_folder_path(self) -> str:
        return self.query_one(ProjectBrowserTree).selected_folder_path()

    def selected_container_info(self) -> ProjectNodeInfo | None:
        return self.query_one(ProjectBrowserTree).selected_container_info()

    def selected_container_entry_infos(self, *, kinds: set[str]) -> tuple[ProjectNodeInfo, ...]:
        return self.query_one(ProjectBrowserTree).selected_container_entry_infos(kinds=kinds)

    def marked_entry_infos(self, *, kinds: set[str] | None = None) -> tuple[ProjectNodeInfo, ...]:
        return self.query_one(ProjectBrowserTree).marked_entry_infos(kinds=kinds)


class ProjectTitle(Static, can_focus=True):
    BINDINGS = [
        Binding("enter", "rename_project", "Rename project", show=False),
    ]

    class RenameRequested(Message):
        def __init__(self, title: "ProjectTitle") -> None:
            super().__init__()
            self.title = title

    def on_click(self, event: events.Click) -> None:
        self.focus()
        if event.chain >= 2:
            event.stop()
            self.post_message(self.RenameRequested(self))

    def action_rename_project(self) -> None:
        self.post_message(self.RenameRequested(self))


__all__ = [
    "CURRENT_DRAFT_BULLETS",
    "CURRENT_DRAFT_LOCATION",
    "CURRENT_DRAFT_NAME",
    "CURRENT_DRAFT_SUMMARY",
    "PROJECT_DELETE_ID",
    "PROJECT_TRASH_DELETE_ID",
    "PROJECT_TRASH_RESTORE_ID",
    "PROJECT_ENTRIES",
    "PROJECT_ENTRY_MAP",
    "PROJECT_IMPORT_ID",
    "PROJECT_NAME",
    "PROJECT_NEW_DRAFT_ID",
    "PROJECT_NEW_LITERATURE_ID",
    "PROJECT_NEW_FOLDER_ID",
    "PROJECT_NEW_MEMO_ID",
    "PROJECT_NEW_PROJECT_ID",
    "PROJECT_DELETE_PROJECT_ID",
    "PROJECT_NEW_SUMMARY_ID",
    "PROJECT_NEW_TRANSCRIPT_ID",
    "PROJECT_OPEN_PROJECT_ID",
    "PROJECT_PANE_COPY",
    "PROJECT_SECTION_INFO",
    "ProjectEntry",
    "ProjectNodeInfo",
    "ProjectPane",
    "ProjectBrowserTree",
    "ProjectTitle",
]
