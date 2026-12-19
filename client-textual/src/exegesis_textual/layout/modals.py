"""Shared shell modals and the import surface for the domain modal modules."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, LoadingIndicator, Static

from exegesis_textual.widgets import SystemClipboardInput as Input

# The domain modules own these; this module keeps re-exporting them for existing imports.
from exegesis_textual.layout.project_modals import (
    DUPLICATE_CANCEL_ID,
    DUPLICATE_CANCEL_IMPORT_ID,
    DUPLICATE_RENAME_ID,
    DUPLICATE_RENAME_INPUT_ID,
    DUPLICATE_REPLACE_ALL_ID,
    DUPLICATE_REPLACE_ID,
    DUPLICATE_SKIP_ALL_IMPORT_ID,
    PROJECTS_DIRECTORY_CANCEL_ID,
    PROJECTS_DIRECTORY_CREATE_FOLDER_ID,
    PROJECTS_DIRECTORY_NEW_FOLDER_INPUT_ID,
    PROJECTS_DIRECTORY_OPTIONS_ID,
    PROJECTS_DIRECTORY_PATH_ID,
    PROJECTS_DIRECTORY_SELECT_ID,
    PROJECT_DELETE_CANCEL_ID,
    PROJECT_DELETE_CONFIRM_ID,
    PROJECT_DUPLICATE_CANCEL_ID,
    PROJECT_DUPLICATE_RENAME_ID,
    PROJECT_DUPLICATE_RENAME_INPUT_ID,
    PROJECT_DUPLICATE_REPLACE_ID,
    PROJECT_FOLDER_CANCEL_ID,
    PROJECT_FOLDER_CREATE_ID,
    PROJECT_FOLDER_INPUT_ID,
    PROJECT_NAME_CANCEL_ID,
    PROJECT_NAME_CREATE_ID,
    PROJECT_NAME_INPUT_ID,
    PROJECT_PICKER_CANCEL_ID,
    PROJECT_PICKER_DELETE_ID,
    PROJECT_PICKER_OPEN_ID,
    PROJECT_PICKER_OPTIONS_ID,
    PROJECT_RENAME_ACTIVE_CANCEL_ID,
    PROJECT_RENAME_ACTIVE_CONFIRM_ID,
    PROJECT_RENAME_ACTIVE_INPUT_ID,
    PROJECT_UPDATE_CANCEL_ID,
    PROJECT_UPDATE_CONFIRM_ID,
    PROJECT_UPDATE_FOLDER_TREE_ID,
    PROJECT_UPDATE_SELECTED_FOLDER_ID,
    PROJECT_UPDATE_TITLE_INPUT_ID,
    TRASH_CANCEL_ID,
    TRASH_PERMANENT_DELETE_ID,
    TRASH_RESTORE_ID,
    DeleteFolderConfirmModal,
    DeleteProjectConfirmModal,
    DuplicateDocumentModal,
    DuplicateProjectModal,
    NewProjectFolderModal,
    NewProjectModal,
    NewProjectResult,
    OpenProjectModal,
    PermanentDeleteTrashConfirmModal,
    ProjectBrowserAction,
    ProjectPickerOptionList,
    RenameActiveProjectModal,
    SelectProjectsDirectoryModal,
    TrashDocumentModal,
    UpdateFolderPickerTree,
    UpdateProjectItemModal,
)
from exegesis_textual.layout.import_modals import (
    DEFAULT_IMPORT_CATEGORY,
    IMPORTABLE_PROJECT_CATEGORIES,
    IMPORT_BROWSER_CANCEL_ID,
    IMPORT_BROWSER_HELP_ID,
    IMPORT_BROWSER_IMPORT_FILES_FROM_FOLDER_ID,
    IMPORT_BROWSER_IMPORT_FOLDER_ID,
    IMPORT_BROWSER_IMPORT_SELECTED_ID,
    IMPORT_BROWSER_OPTIONS_ID,
    IMPORT_BROWSER_PATH_ID,
    IMPORT_BROWSER_SEARCH_ID,
    IMPORT_CATEGORY_SELECT_ID,
    IMPORT_PROGRESS_CANCEL_ID,
    IMPORT_PROGRESS_COUNTS_ID,
    IMPORT_PROGRESS_CURRENT_ID,
    IMPORT_PROGRESS_SKIP_ID,
    IMPORT_PROGRESS_STATUS_ID,
    ImportBrowserOptionList,
    ImportMarkdownModal,
    ImportProgressModal,
    ImportSkipButton,
)
from exegesis_textual.layout.model_settings_modal import (
    MODEL_SETTINGS_API_KEY_GROUP_ID,
    MODEL_SETTINGS_API_KEY_ID,
    MODEL_SETTINGS_CANCEL_ID,
    MODEL_SETTINGS_CLEAR_ID,
    MODEL_SETTINGS_CONTEXT_ID,
    MODEL_SETTINGS_LOCAL_CONTEXT_INPUT_ID,
    MODEL_SETTINGS_LOCAL_CONTEXT_SLIDER_ID,
    MODEL_SETTINGS_LOCAL_ENDPOINT_ID,
    MODEL_SETTINGS_LOCAL_FIELDS_ID,
    MODEL_SETTINGS_LOCAL_MODEL_ID,
    MODEL_SETTINGS_LOCAL_REASONING_ID,
    MODEL_SETTINGS_MODEL_ID,
    MODEL_SETTINGS_PROVIDER_ID,
    MODEL_SETTINGS_REASONING_END_TAG_ID,
    MODEL_SETTINGS_REASONING_ID,
    MODEL_SETTINGS_REASONING_START_TAG_ID,
    MODEL_SETTINGS_SAVE_ID,
    MODEL_SETTINGS_SKIP_ID,
    MODEL_SETTINGS_STANDARD_FIELDS_ID,
    MODEL_SETTINGS_STATUS_ID,
    MODEL_SETTINGS_TEST_ID,
    LocalContextBudgetSlider,
    ModelSettingsAction,
    ModelSettingsModal,
)


SUMMARY_PROGRESS_MODAL_ID = "summary-progress-modal"
SUMMARY_PROGRESS_CURRENT_ID = "summary-progress-current"
SUMMARY_PROGRESS_CANCEL_ID = "summary-progress-cancel"


class TranscriptWarningModal(ModalScreen[None]):
    def __init__(self, *, message: str | None = None) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="transcript-warning-modal"):
                yield Static("[b]Operation Denied[/b]", id="project-modal-title")
                yield Static(
                    self._message or ("Transcripts and transcript-sourced excerpts cannot be added to the basket in non-confidential mode.\n\n"
                    "Nothing was added or sent to a model.\n\n"
                    "For non-confidential use, anonymize the excerpt and save it in a summary or memo first, "
                    "then add that item to the basket.\n\n"
                    "To use the whole transcript, switch to a configured local model."),
                    id="transcript-warning-text",
                    markup=False,
                )
                with Horizontal(classes="project-modal-actions"):
                    yield Button("OK", id="transcript-warning-dismiss", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "transcript-warning-dismiss":
            self.dismiss(None)


class RenameChatModal(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, current_name: str, existing_names: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.current_name = current_name
        self.existing_names = existing_names
        self._close_when_resumed = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="project-name-modal"):
                yield Static("[b]Rename Chat[/b]", id="project-modal-title")
                yield Input(value=self.current_name, max_length=80, id="chat-rename-name")
                yield Static("", id="chat-rename-error", markup=False)
                with Horizontal(classes="project-modal-actions"):
                    yield Button("Rename", id="chat-rename-confirm", variant="warning")
                    yield Button("Cancel", id="chat-rename-cancel")

    def on_mount(self) -> None:
        self.query_one("#chat-rename-name", Input).focus()
        self.query_one("#chat-rename-error").styles.color = "red"
        self.query_one("#chat-rename-error").display = False

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "chat-rename-confirm":
            self._submit()
        elif event.button.id == "chat-rename-cancel":
            self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def close_without_rename(self) -> None:
        """Dismiss with no name: now if this dialog is on top, otherwise as soon as it is on top again."""
        if self not in self.app.screen_stack:
            return
        if self.app.screen is self:
            self.dismiss(None)
        else:
            self._close_when_resumed = True

    def on_screen_resume(self) -> None:
        # dismiss() pops the top screen, so only close while this dialog is on top; a later resume retries.
        if self._close_when_resumed and self.app.screen is self:
            self._close_when_resumed = False
            self.dismiss(None)

    def _submit(self) -> None:
        name = self.query_one("#chat-rename-name", Input).value.strip()
        if not name or len(name) > 80 or any(ord(char) < 32 for char in name):
            self.query_one("#chat-rename-error", Static).update("Enter a chat name (1-80 characters).")
            self.query_one("#chat-rename-error").display = True
        elif name.casefold() in {title.casefold() for title in self.existing_names}:
            self.query_one("#chat-rename-error", Static).update("A chat already has that name.")
            self.query_one("#chat-rename-error").display = True
        else:
            self.dismiss(name)


class SummaryProgressModal(ModalScreen[None]):
    class CancelRequested(Message):
        def __init__(self, modal: "SummaryProgressModal", chat_slug: str) -> None:
            super().__init__()
            self.modal = modal
            self.chat_slug = chat_slug

    def __init__(self, *, size: str, title: str, chat_slug: str) -> None:
        super().__init__()
        self._summary_size = size
        self._document_title = title
        self._chat_slug = chat_slug
        self.cancel_requested = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id=SUMMARY_PROGRESS_MODAL_ID):
                yield Static("[b]Generating Summary[/b]", id="project-modal-title")
                yield Static(
                    f"Writing a {self._summary_size} summary for {self._document_title}.\n\n"
                    "This can take a moment while the model reads the current document.",
                    id=SUMMARY_PROGRESS_CURRENT_ID,
                    markup=False,
                )
                yield LoadingIndicator()
                with Horizontal(classes="project-modal-actions summary-progress-actions"):
                    yield Button("Cancel", id=SUMMARY_PROGRESS_CANCEL_ID, classes="confirm-modal-button")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == SUMMARY_PROGRESS_CANCEL_ID:
            self.cancel_requested = True
            event.button.disabled = True
            self.query_one(f"#{SUMMARY_PROGRESS_CURRENT_ID}", Static).update(
                "Cancelling summary generation. Any partial response will be discarded."
            )
            self.post_message(self.CancelRequested(self, self._chat_slug))

    def complete(self, message: str) -> None:
        self.query_one(f"#{SUMMARY_PROGRESS_CURRENT_ID}", Static).update(message)
