from __future__ import annotations

import sqlite3
from collections.abc import Callable, MutableMapping
from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.geometry import Size
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, OptionList, TabbedContent, TextArea, Tree
from textual.widgets.tree import UnknownNodeID

from exegesis_engine.api import ProjectItem
from exegesis_textual.actions.registry import (
    AppActionResult,
    AppActionSpec,
    app_action_specs,
    get_app_action_spec,
)
from exegesis_textual.cards.patch_card import PatchReviewCardData
from exegesis_textual.commands.palette import ExegesisCommandPalette, ExegesisCommandProvider
from exegesis_textual.engine_adapter import ShellEngineAdapter, ShellEngineRewriteAdapter
from exegesis_textual.layout.action_dispatcher import AppActionDispatcherMixin
from exegesis_textual.layout.action_handlers import ActionCall, ActionHandlersMixin
from exegesis_textual.layout.basket_controller import BasketControllerMixin
from exegesis_textual.layout.inspector_controller import InspectorControllerMixin
from exegesis_textual.layout.blueprint import PaneBlueprint, SHELL_BLUEPRINT, ShellBlueprint
from exegesis_textual.layout.chrome import (
    COMMAND_ROW_LAYOUT,
    EDITOR_COLUMN_LAYOUT,
    FOOTER_CONTROLS_LAYOUT,
    FOOTER_LAYOUT,
    WORKSPACE_LAYOUT,
)
from exegesis_textual.layout.notebook_controller import NotebookControllerMixin
from exegesis_textual.layout.labels import shortcut_label
from exegesis_textual.layout.model_settings_controller import ModelSettingsControllerMixin
from exegesis_textual.layout.styles import SHELL_CSS
from exegesis_textual.layout.project_controller import ProjectControllerMixin
from exegesis_textual.layout.trust_controller import TrustControllerMixin
from exegesis_textual.layout.modals import (
    DEFAULT_IMPORT_CATEGORY,
    IMPORTABLE_PROJECT_CATEGORIES,
    ImportMarkdownModal,
    NewProjectFolderModal,
    NewProjectModal,
    OpenProjectModal,
    SelectProjectsDirectoryModal,
    SummaryProgressModal,
    TrashDocumentModal,
    UpdateProjectItemModal,
)
from exegesis_textual.panes.basket_pane import BasketPane
from exegesis_textual.panes.document_pane import (
    DOCUMENT_APPLY_PROPOSAL_ID,
    DOCUMENT_FIXTURES,
    DOCUMENT_REJECT_PROPOSAL_ID,
    DOCUMENT_TABBED_CONTENT_ID,
    DocumentFixture,
    DocumentPane,
)
from exegesis_textual.panes.inspector_pane import InspectorPane, INSPECTOR_DOCUMENT_HISTORY_ID
from exegesis_textual.panes.project_pane import (
    ProjectBrowserTree,
    ProjectNodeInfo,
    ProjectPane,
)
from exegesis_textual.services.project_fixtures import DEFAULT_PROJECT_NAMES
from exegesis_textual.services.projects import (
    ProjectRecord,
    is_local_developer_mode,
    is_prepared_stock_fixture,
    textual_projects_dir,
)
from exegesis_textual.workflow.mistral_chat import MistralChatBackend, TerminalChatBackend
from exegesis_textual.workflow.status import action_description
from exegesis_textual.workflow.cards import RewriteReviewHistoryCard
from exegesis_textual.workflow.workflow_pane import (
    WORKFLOW_TABBED_CONTENT_ID,
    WorkflowPane,
)


FOOTER_CONFIDENTIALITY_ID = "shell-footer-confidentiality"
NON_CONFIDENTIAL_MODE_LABEL = "Non-confidential"
CONFIDENTIAL_MODE_LABEL = "Confidential"
FOOTER_HINTS_ID = "shell-footer-hints"
FOOTER_PALETTE_ID = "shell-footer-palette"
FOOTER_CLOSE_ID = "shell-footer-close"
FOOTER_RESTART_ID = "shell-footer-restart"
FOOTER_RESET_ID = "shell-footer-reset"
FOOTER_LOCK_ID = "shell-footer-lock"
FOOTER_QUIT_ID = "shell-footer-quit"
FOOTER_PROJECT_ID = "shell-footer-project"
FOOTER_DOCUMENT_ID = "shell-footer-document"
FOOTER_BASKET_ID = "shell-footer-basket"
FOOTER_TERMINAL_ID = "shell-footer-terminal"
FOOTER_INSPECTOR_ID = "shell-footer-inspector"
COMMAND_BAR_ID = "shell-command-bar"
COMMAND_BAR_TOP_ID = "shell-command-bar-top"
COMMAND_BAR_BOTTOM_ID = "shell-command-bar-bottom"
COMMAND_BAR_FILE_ID = "shell-command-bar-file"
COMMAND_BAR_SUMMARY_ID = "shell-command-bar-summary"
COMMAND_BAR_TERMINAL_ID = "shell-command-bar-terminal"
COMMAND_BAR_NOTEBOOK_ID = "shell-command-bar-notebook"
TOP_EXCERPT_ID = "top-add-excerpt"
TOP_FILE_ID = "top-add-file"
TOP_NEW_DRAFT_ID = "top-new-draft"
TOP_NEW_MEMO_ID = "top-new-memo"
TOP_NEW_SUMMARY_ID = "top-new-summary"
TOP_NEW_TRANSCRIPT_ID = "top-new-transcript"
TOP_NEW_LITERATURE_ID = "top-new-literature"
TOP_NEW_FOLDER_ID = "top-new-folder"
TOP_IMPORT_ID = "top-import"
TOP_SAVE_DOCUMENT_ID = "top-save-document"
TOP_MOVE_TO_TRASH_ID = "top-move-to-trash"
TOP_RESTORE_TRASH_ID = "top-restore-trash"
TOP_UPDATE_ITEM_ID = "top-update-item"
TOP_PERMANENT_DELETE_TRASH_ID = "top-permanent-delete-trash"
TOP_DELETE_ID = "top-delete"
TOP_SAVE_SHORT_SUMMARY_ID = "top-save-short-summary"
TOP_SAVE_MEDIUM_SUMMARY_ID = "top-save-medium-summary"
TOP_SAVE_LONG_SUMMARY_ID = "top-save-long-summary"
TOP_TERMINAL_SEARCH_ID = "top-terminal-search"
TOP_TERMINAL_DRAFT_ID = "top-terminal-draft"
TOP_TERMINAL_REWRITE_ID = "top-terminal-rewrite"
TOP_TERMINAL_ACCEPT_ID = "top-terminal-accept"
TOP_TERMINAL_REJECT_ID = "top-terminal-reject"
TOP_TERMINAL_NEW_CHAT_ID = "top-terminal-new-chat"
TOP_TERMINAL_SAVE_ID = "top-terminal-save"
TOP_TERMINAL_COMPACT_ID = "top-terminal-compact"


def _binding_for_spec(spec: AppActionSpec) -> Binding | None:
    if not spec.shortcut:
        return None
    if spec.shortcut == "delete":
        # Delete is focus-sensitive in project and basket panes; a global shell binding steals it.
        return None
    return Binding(",".join((spec.shortcut, *spec.shortcut_aliases)), spec.action_name, spec.label, priority=True)


def _shell_bindings() -> list[Binding]:
    bindings = [
        binding
        for spec in app_action_specs(include_local_developer=True)
        if (binding := _binding_for_spec(spec)) is not None
    ]
    # Backspace should behave like Delete, but the visible shortcut stays Ctrl+Shift+Del.
    bindings.append(
        Binding(
            "ctrl+shift+backspace",
            "permanently_delete_selected_trash_item",
            "Permanently delete trash item",
            priority=True,
        )
    )
    return bindings


def _footer_focus_label(action_id: str, label: str) -> Text:
    chord = get_app_action_spec(action_id).shortcut or ""
    return shortcut_label(chord.title(), label)


TOP_BUTTON_ACTIONS: dict[str, str] = {
    INSPECTOR_DOCUMENT_HISTORY_ID: "document_history",
    "project-delete-project": "delete_project",
    TOP_EXCERPT_ID: "add_excerpt_to_basket",
    TOP_FILE_ID: "add_document_to_basket",
    TOP_DELETE_ID: "remove_basket_item",
    TOP_NEW_DRAFT_ID: "create_draft",
    TOP_NEW_MEMO_ID: "create_memo",
    TOP_NEW_SUMMARY_ID: "create_summary",
    TOP_NEW_TRANSCRIPT_ID: "create_transcript",
    TOP_NEW_LITERATURE_ID: "create_literature",
    TOP_NEW_FOLDER_ID: "create_folder",
    TOP_UPDATE_ITEM_ID: "update_selected_project_item",
    TOP_IMPORT_ID: "import_document",
    TOP_SAVE_DOCUMENT_ID: "save_current_document",
    TOP_MOVE_TO_TRASH_ID: "move_document_to_trash",
    TOP_RESTORE_TRASH_ID: "restore_trash_item",
    TOP_PERMANENT_DELETE_TRASH_ID: "permanently_delete_trash_item",
    TOP_SAVE_SHORT_SUMMARY_ID: "save_short_summary",
    TOP_SAVE_MEDIUM_SUMMARY_ID: "save_medium_summary",
    TOP_SAVE_LONG_SUMMARY_ID: "save_long_summary",
    TOP_TERMINAL_SEARCH_ID: "search_documents",
    TOP_TERMINAL_DRAFT_ID: "draft_into_document",
    TOP_TERMINAL_REWRITE_ID: "rewrite_selection",
    TOP_TERMINAL_ACCEPT_ID: "accept_proposal",
    TOP_TERMINAL_REJECT_ID: "reject_proposal",
    TOP_TERMINAL_NEW_CHAT_ID: "new_chat",
    TOP_TERMINAL_SAVE_ID: "save_transcript",
    TOP_TERMINAL_COMPACT_ID: "compact_chat",
}


FOOTER_BUTTON_ACTIONS: dict[str, str] = {
    FOOTER_CONFIDENTIALITY_ID: "model_settings",
    FOOTER_PALETTE_ID: "show_palette",
    FOOTER_RESTART_ID: "restart_exegesis",
    FOOTER_RESET_ID: "reset_stock_fixture",
    FOOTER_LOCK_ID: "lock_project",
    FOOTER_QUIT_ID: "quit",
    FOOTER_CLOSE_ID: "close_document_tab",
    FOOTER_PROJECT_ID: "focus_project",
    FOOTER_DOCUMENT_ID: "focus_document",
    FOOTER_BASKET_ID: "focus_basket",
    FOOTER_TERMINAL_ID: "focus_notebook",
    FOOTER_INSPECTOR_ID: "focus_inspector",
}





class QualShellApp(AppActionDispatcherMixin, ActionHandlersMixin, TrustControllerMixin, ModelSettingsControllerMixin, ProjectControllerMixin, BasketControllerMixin, NotebookControllerMixin, InspectorControllerMixin, App[None]):
    """Basic shell scaffold for the future Qual Textual client."""

    TITLE = "Exegesis"
    SUB_TITLE = ""
    COMMANDS = App.COMMANDS | {ExegesisCommandProvider}
    CSS = SHELL_CSS
    BINDINGS = _shell_bindings()

    async def run_action(self, action, default_namespace=None, namespaces=None) -> bool:
        target, name, params = self._parse_action(action, self if default_namespace is None else default_namespace, namespaces)
        spec = next((item for item in app_action_specs(include_local_developer=True) if item.action_name == name), None)
        if target is self and spec is not None:
            if params or not self.check_action(name, params):
                return False
            action_id = spec.id
            if action_id == "close_document_tab" and self._focus_is_inside(self.query_one(WorkflowPane)):
                action_id = "close_chat"
            if action_id == "save_transcript":
                self.run_worker(self._dispatch_shell_transcript_save("shortcut"))
                return True
            if action_id in {"save_current_document", "accept_proposal"}:
                result = await self.dispatch_app_action(action_id, source="shortcut", confirmed=True)
            else:
                result = await self.dispatch_app_action(action_id, source="shortcut")
            if result.status in {"refused", "failed"}:
                self._set_status(result.message)
            return True
        return await super().run_action(action, default_namespace, namespaces)

    async def _dispatch_shell_transcript_save(self, source: str) -> None:
        # Keep the application message pump free to deliver the conflict dialog's decision.
        result = await self.dispatch_app_action("save_transcript", source=source)
        if result.status in {"refused", "failed"}:
            self._set_status(result.message)

    def action_command_palette(self) -> None:
        if self.use_command_palette and not ExegesisCommandPalette.is_open(self):
            self.push_screen(ExegesisCommandPalette(id="--command-palette"))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if getattr(self, "_locking_project", False):
            return False
        if action in {"focus_next", "focus_previous"}:
            return super().check_action(action, parameters)
        if action == "terminal_reject_proposal" and self.is_running and self.screen is not self.default_screen:
            return False
        if (not getattr(self, "_data_handling_acknowledged", True) or not getattr(self, "_sharing_choice_recorded", True)) and action not in {"quit", "restart_exegesis"}:
            return False
        if action in {"restart_exegesis", "reset_stock_fixture"} and not is_local_developer_mode():
            return False
        if not getattr(self, "_project_ready", False) and action not in {
            "new_project", "open_project_browser", "show_palette", "model_settings", "settings",
            "local_search_settings", "privacy_settings", "project_security", "change_projects_directory",
            "quit", "restart_exegesis", "focus_project", "lock_project",
        }:
            return False
        return super().check_action(action, parameters)

    def __init__(
        self,
        workflow_backend: TerminalChatBackend | None = None,
        projects_base_dir: Path | None = None,
        *,
        document_registry: MutableMapping[str, DocumentFixture] | None = None,
    ) -> None:
        super().__init__()
        # The one registry of open documents (titles and in-memory content)
        # this shell reads and edits. The document pane, the notebook pane and
        # every controller go through it, so a lock blanks exactly what they
        # show. It defaults to the shared module registry, which the UI
        # qualification scripts still read directly.
        self._document_registry: MutableMapping[str, DocumentFixture] = (
            DOCUMENT_FIXTURES if document_registry is None else document_registry
        )
        self.theme = "textual-dark"
        self._workflow_backend = workflow_backend or MistralChatBackend()
        from exegesis_textual.services import setup
        self._data_handling_acknowledged = not isinstance(self._workflow_backend, MistralChatBackend) or not setup.needs_setup_step("privacy", self._repo_root())
        self._sharing_choice_recorded = not isinstance(self._workflow_backend, MistralChatBackend) or (
            not setup.needs_setup_step("sharing", self._repo_root()) and not setup.needs_research_consent(self._repo_root()))
        self._engine_adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        self._init_trust_runtime()
        self._rewrite_adapter = ShellEngineRewriteAdapter(self._engine_adapter)
        self._document_id_by_slug: dict[str, str] = {}
        self._trash_id_by_slug: dict[str, str] = {}
        self._trash_metadata_by_slug: dict[str, dict[str, object]] = {}
        self._dirty_document_slugs: set[str] = set()
        self._unverified_proposal_document_slugs: set[str] = set()
        self._navigating_search_result = False
        self._project_names = list(DEFAULT_PROJECT_NAMES)
        self._project_records: list[ProjectRecord] = []
        self._projects_base_dir = projects_base_dir or textual_projects_dir(self._repo_root())
        self._current_project_slug: str | None = None
        self._prompt_for_initial_project = not self._has_project_directories()
        self._current_project_name = self._initial_project_name()
        self._current_project_slug = self._project_slug_for_name(self._current_project_name)
        self._project_root = self._project_root_for_name(self._current_project_name)
        self._current_project_confidentiality = self._project_confidentiality_from_root(self._project_root)
        self._initial_placeholder_project_root = None
        self._rewrite_adapter.set_document_mapping(self._document_id_by_slug)

    @property
    def document_registry(self) -> MutableMapping[str, DocumentFixture]:
        return self._document_registry

    def get_system_commands(self, screen):
        aliases = {f"action_{spec.action_name}": spec.id for spec in app_action_specs(include_local_developer=True)}
        for command in super().get_system_commands(screen):
            if command.title in {"Theme", "Quit"}:
                continue  # Quit already has a registered Application entry.
            callback = command.callback
            action_id = aliases.get(getattr(callback, "__name__", "")) if getattr(callback, "__self__", None) is self else None
            if action_id is not None:
                command = command._replace(callback=lambda action_id=action_id: self.run_worker(
                    self.dispatch_app_action(action_id, source="palette", confirmed=action_id == "save_current_document")
                ))
            yield command

    def compose(self) -> ComposeResult:
        with Vertical(id="shell-status"):
            with Vertical(id=COMMAND_BAR_ID):
                # Textual's layout setter resolves layout names, not custom instances.
                with Horizontal(id=COMMAND_BAR_TOP_ID) as row:
                    row.styles.set_rule("layout", COMMAND_ROW_LAYOUT)
                    yield Button(shortcut_label("Ctrl+Shift+E", "Add excerpt to basket"), id=TOP_EXCERPT_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+B", "Add document to basket"), id=TOP_FILE_ID, classes="command-link")
                    yield Button(shortcut_label("Delete", "Delete basket item"), id=TOP_DELETE_ID, classes="command-link")
                with Horizontal(id=COMMAND_BAR_BOTTOM_ID) as row:
                    row.styles.set_rule("layout", COMMAND_ROW_LAYOUT)
                    yield Button(shortcut_label("Ctrl+Shift+D", "New draft"), id=TOP_NEW_DRAFT_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+M", "New memo"), id=TOP_NEW_MEMO_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+S", "New summary"), id=TOP_NEW_SUMMARY_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+T", "New transcript"), id=TOP_NEW_TRANSCRIPT_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+L", "New literature"), id=TOP_NEW_LITERATURE_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+I", "Import"), id=TOP_IMPORT_ID, classes="command-link")
                with Horizontal(id=COMMAND_BAR_FILE_ID) as row:
                    row.styles.set_rule("layout", COMMAND_ROW_LAYOUT)
                    yield Button(shortcut_label("Ctrl+S", "Save"), id=TOP_SAVE_DOCUMENT_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+F", "New folder"), id=TOP_NEW_FOLDER_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+U", "Update item"), id=TOP_UPDATE_ITEM_ID, classes="command-link")
                    yield Button(shortcut_label("Delete", "Move to trash"), id=TOP_MOVE_TO_TRASH_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+R", "Restore"), id=TOP_RESTORE_TRASH_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+Del", "Delete forever"), id=TOP_PERMANENT_DELETE_TRASH_ID, classes="command-link")
                with Horizontal(id=COMMAND_BAR_SUMMARY_ID) as row:
                    row.styles.set_rule("layout", COMMAND_ROW_LAYOUT)
                    yield Button(shortcut_label("Ctrl+Shift+1", "Short summary"), id=TOP_SAVE_SHORT_SUMMARY_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+2", "Medium summary"), id=TOP_SAVE_MEDIUM_SUMMARY_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+3", "Long summary"), id=TOP_SAVE_LONG_SUMMARY_ID, classes="command-link")
                with Horizontal(id=COMMAND_BAR_TERMINAL_ID) as row:
                    row.styles.set_rule("layout", COMMAND_ROW_LAYOUT)
                    yield Button(shortcut_label("Ctrl+Enter", "Search"), id=TOP_TERMINAL_SEARCH_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+G", "Draft"), id=TOP_TERMINAL_DRAFT_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+W", "Rewrite"), id=TOP_TERMINAL_REWRITE_ID, classes="command-link")
                    yield Button(shortcut_label("Shift+Enter", "Accept"), id=TOP_TERMINAL_ACCEPT_ID, classes="command-link")
                    yield Button(shortcut_label("Esc", "Reject"), id=TOP_TERMINAL_REJECT_ID, classes="command-link")
                with Horizontal(id=COMMAND_BAR_NOTEBOOK_ID) as row:
                    row.styles.set_rule("layout", COMMAND_ROW_LAYOUT)
                    yield Button(shortcut_label("Ctrl+Shift+N", "New Chat"), id=TOP_TERMINAL_NEW_CHAT_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+X", "Save transcript"), id=TOP_TERMINAL_SAVE_ID, classes="command-link")
                    yield Button(shortcut_label("Ctrl+Shift+V", "Compact"), id=TOP_TERMINAL_COMPACT_ID, classes="command-link")
        with Horizontal(id="shell-body") as body:
            body.styles.set_rule("layout", WORKSPACE_LAYOUT)
            yield ProjectPane()
            with Vertical(id="document-column") as column:
                column.styles.set_rule("layout", EDITOR_COLUMN_LAYOUT)
                yield BasketPane()
                yield DocumentPane(registry=self._document_registry)
                yield WorkflowPane(backend=self._workflow_backend, document_registry=self._document_registry)
            with Vertical(id="right-column"):
                yield InspectorPane()
        with Horizontal(id="shell-footer-bar") as footer:
            footer.styles.set_rule("layout", FOOTER_LAYOUT)
            yield Button(NON_CONFIDENTIAL_MODE_LABEL, id=FOOTER_CONFIDENTIALITY_ID,
                         classes="footer-link", tooltip="Model Settings")
            yield Button("No Index", id="shell-footer-indexing", classes="footer-link index-no-index")
            with Horizontal(id=FOOTER_HINTS_ID) as hints:
                hints.styles.set_rule("layout", FOOTER_CONTROLS_LAYOUT)
                for hint in (
                    Button(shortcut_label("Ctrl+W", "Close tab"), id=FOOTER_CLOSE_ID, classes="footer-link"),
                    Button(_footer_focus_label("focus_project", "Project"), id=FOOTER_PROJECT_ID, classes="footer-link"),
                    Button(_footer_focus_label("focus_document", "Document"), id=FOOTER_DOCUMENT_ID, classes="footer-link"),
                    Button(shortcut_label("F3", "Basket"), id=FOOTER_BASKET_ID, classes="footer-link"),
                    Button(shortcut_label("F4", "Notebook"), id=FOOTER_TERMINAL_ID, classes="footer-link"),
                    Button(shortcut_label("F5", "Inspector"), id=FOOTER_INSPECTOR_ID, classes="footer-link"),
                ):
                    hint.styles.line_pad = 0
                    yield hint
            with Horizontal(id="shell-footer-actions") as actions:
                actions.styles.set_rule("layout", FOOTER_CONTROLS_LAYOUT)
                developer_actions = (
                    Button(shortcut_label("Ctrl+R", "Restart"), id=FOOTER_RESTART_ID, classes="footer-link"),
                    Button("Reset", id=FOOTER_RESET_ID, classes="footer-link", tooltip="Reset Stock Fixture (Ctrl+Alt+R)"),
                ) if is_local_developer_mode() else ()
                for action in (
                    *developer_actions,
                    Button(shortcut_label("Ctrl+P", "Palette"), id=FOOTER_PALETTE_ID, classes="footer-link"),
                    Button(shortcut_label("Ctrl+L", "Lock"), id=FOOTER_LOCK_ID, classes="footer-link"),
                    Button(shortcut_label("Ctrl+Q", "Quit"), id=FOOTER_QUIT_ID, classes="footer-link"),
                ):
                    action.styles.line_pad = 0
                    yield action

    def on_mount(self) -> None:
        self._sync_compact_workspace(self.size)
        self._sync_workspace_availability()
        self._load_engine_project_entries()
        self._sync_footer_bar()
        self._sync_save_controls()
        self._index_timer = self.set_interval(3, self._poll_indexing)
        self.call_after_refresh(
            lambda: self.run_worker(
                self._run_startup_prompts(),
                name="startup-prompts",
                group="startup",
                exclusive=True,
                thread=False,
            )
        )

    def on_resize(self, event: events.Resize) -> None:
        self._sync_compact_workspace(event.size)

    def _sync_compact_workspace(self, size: Size) -> None:
        compact = size.height < 54 or (size.height == 54 and size.width < 180)
        for body in self.query("#shell-body"):
            body.set_class(compact, "compact-workspace")

    async def action_close_document_tab(self) -> None:
        action_id = "close_chat" if self._focus_is_inside(self.query_one(WorkflowPane)) else "close_document_tab"
        await self.dispatch_app_action(action_id, source="shortcut")

    async def action_close_notebook_chat(self) -> None:
        await self.dispatch_app_action("close_chat", source="shortcut")

    def _focus_is_inside(self, container: Widget) -> bool:
        focused = self.focused
        while focused is not None:
            if focused is container:
                return True
            focused = focused.parent
        return False

    async def action_save_current_document(self) -> None:
        await self.dispatch_app_action("save_current_document", source="shortcut", confirmed=True)

    def action_show_palette(self) -> None:
        self.action_command_palette()

    async def action_model_settings(self) -> None:
        self.run_worker(self._open_model_settings(first_launch=False), group="model-settings-open", exclusive=True)

    async def action_rename_project(self) -> None:
        await self.dispatch_app_action("rename_project", source="shortcut")

    async def action_close_chat(self) -> None:
        await self.dispatch_app_action("close_chat", source="shortcut")

    def shell_request_model_settings(self) -> None:
        self.call_after_refresh(lambda: self.run_worker(self.dispatch_app_action("model_settings", source="system"), thread=False))

    def _model_backend(self) -> MistralChatBackend | None:
        return self._workflow_backend if isinstance(self._workflow_backend, MistralChatBackend) else None

    async def _run_startup_prompts(self) -> None:
        if self._model_backend() is not None:
            from exegesis_textual.services.setup import needs_setup_step
            if not needs_setup_step("models", self._repo_root()):
                await self._model_backend().refresh_credentials()
            if not await self._run_setup_steps():
                return
        from exegesis_textual.services.setup import model_download_allowed
        if model_download_allowed(self._repo_root()):
            self._start_local_search_download()
        self._refresh_project_names(include_fallback=False)
        if self._manual_unlock_required:
            await self._show_locked_project_browser()
            return
        if not self._project_records:
            result = await self.push_screen_wait(NewProjectModal())
            if result:
                name, policy = result if isinstance(result, tuple) else (result, "non_confidential")
                await self._open_project_interactively(name, created=True, project_slug=self._dedupe_project_folder_slug(name), confidentiality=policy)
        else:
            self._current_project_name = self._initial_project_name()
            self._current_project_slug = self._project_slug_for_name(self._current_project_name)
            await self._open_project_interactively(self._current_project_name, created=False, project_slug=self._current_project_slug)
        self._sync_workspace_availability()
        if self._project_ready:
            await self.dispatch_app_action("focus_document", source="system")

    def action_restart_exegesis(self) -> None:
        if not is_local_developer_mode():
            self._set_status("Restart is only available in local developer mode.")
            return
        self.run_worker(self._save_and_exit("restart"), group="shutdown", exclusive=True)

    def action_reset_stock_fixture(self) -> None:
        self.run_worker(self.dispatch_app_action("reset_stock_fixture", source="keyboard"),
                        group="shutdown", exclusive=True)

    async def _confirm_stock_fixture_reset(self) -> None:
        if not is_local_developer_mode():
            return
        if not is_prepared_stock_fixture(self._project_root, self._repo_root()):
            self._set_status("Open the prepared SQLite Stock Test project before resetting it.")
            return
        from exegesis_textual.layout.trust_modals import ChoiceModal
        choice = await self.push_screen_wait(ChoiceModal(
            "Reset Stock Fixture?",
            "Save and archive this test state, restore the stock documents, then restart? "
            "Other projects, provider settings and consent choices are unchanged.",
            (("reset", "Reset and Restart"), ("cancel", "Cancel")),
            button_variants={"reset": "warning", "cancel": "default"},
        ))
        if choice == "reset":
            await self._save_and_exit("reset_stock_fixture")

    def action_quit(self) -> None:
        self.run_worker(self._save_and_exit(), group="shutdown", exclusive=True)

    async def action_lock_project(self) -> None:
        await self.dispatch_app_action("lock_project", source="shortcut")

    async def _save_and_exit(self, result=None) -> None:
        await self.query_one(WorkflowPane).stop_project_requests()
        self._save_dirty_documents()
        if self._dirty_document_slugs:
            await self._show_document_save_failure()
            return
        try:
            await self._persist_notebook()
        except (OSError, RuntimeError, ValueError):
            await self._show_document_save_failure()
            return
        self.exit(result=result)

    async def action_add_excerpt_to_basket(self) -> None:
        result = await self.dispatch_app_action("add_excerpt_to_basket", source="shortcut")
        if result.status in {"refused", "failed"}:
            self._set_status(result.message)

    async def action_add_file_to_basket(self) -> None:
        result = await self.dispatch_app_action("add_document_to_basket", source="shortcut")
        if result.status in {"refused", "failed"}:
            self._set_status(result.message)

    async def action_create_draft(self) -> None:
        await self._create_project_document("Drafts")

    async def action_create_memo(self) -> None:
        await self._create_project_document("Memos")

    async def action_create_summary(self) -> None:
        await self._create_project_document("Summaries")

    async def action_create_transcript(self) -> None:
        await self._create_project_document("Transcripts")

    async def action_create_literature(self) -> None:
        await self._create_project_document("Literature")

    async def action_create_folder(self) -> None:
        browser = self.query_one(ProjectBrowserTree)
        category = browser.selected_category()
        if category not in IMPORTABLE_PROJECT_CATEGORIES:
            category = DEFAULT_IMPORT_CATEGORY
        await self.push_screen(
            NewProjectFolderModal(category, browser.selected_folder_path()),
            callback=self._folder_create_callback(category),
        )

    async def action_update_selected_project_item(self) -> None:
        if getattr(self, "_item_update_context", "project") == "notebook":
            self.query_one(WorkflowPane).request_chat_rename()
            return
        browser = self.query_one(ProjectBrowserTree)
        selected = browser.selected_container_info()
        if selected is not None and selected.kind == "folder" and selected.note:
            category = browser.selected_category()
            if category in IMPORTABLE_PROJECT_CATEGORIES:
                await self._open_folder_update(category, selected.note)
                return
        selected = browser.selected_entry_info()
        if selected is None or selected.kind != "entry" or selected.slug is None:
            self._set_status("Select a project document or folder to update first.")
            return
        current_folder = ""
        document_id = self._document_id_by_slug.get(selected.slug) or selected.note or ""
        if document_id:
            current_folder = self._folder_path_for_document_id(document_id)
        category = self._category_for_document_id(document_id) or "Project"
        await self.push_screen(
            UpdateProjectItemModal(
                selected.title,
                category,
                current_folder,
                self._folder_choices_for_document_id(document_id),
            ),
            callback=self._project_update_callback(selected.slug),
        )

    async def action_import_document(self) -> None:
        self._save_dirty_documents()
        await self.push_screen(ImportMarkdownModal(), callback=self._handle_import_result)

    async def on_key(self, event: events.Key) -> None:
        """Make notebook proposal decisions work even when the card is not focused."""
        if isinstance(self.screen, ModalScreen):
            return
        decision = self._proposal_decision_from_key_event(event)
        if decision is None:
            return
        workflow_pane = self.query_one(WorkflowPane)
        result = await self.dispatch_app_action(
            "accept_proposal" if decision == "apply" else "reject_proposal",
            source="shortcut", confirmed=decision == "apply",
        )
        if result.status == "refused":
            return
        workflow_pane.set_status(result.message, label=result.status_label)
        event.stop()
        event.prevent_default()

    @staticmethod
    def _proposal_decision_from_key_event(event: events.Key) -> str | None:
        key_aliases = {event.key, *(getattr(event, "aliases", ()) or ())}
        modifiers = {str(modifier).casefold() for modifier in (getattr(event, "modifiers", ()) or ())}
        if "shift+enter" in key_aliases or (event.key == "enter" and "shift" in modifiers):
            return "apply"
        if "escape" in key_aliases:
            return "reject"
        return None

    async def action_new_project(self) -> None:
        self._save_dirty_documents()
        if isinstance(self.screen, OpenProjectModal):
            self.shell_new_project_from_browser(self.screen)
            return
        await self.push_screen(NewProjectModal(), callback=self._handle_new_project_result)

    async def action_open_project_browser(self) -> None:
        self._save_dirty_documents()
        if not self._has_project_directories():
            await self.push_screen(NewProjectModal(), callback=self._handle_new_project_result)
            return
        self._refresh_project_names(include_fallback=False)
        if not self._project_names:
            await self.push_screen(NewProjectModal(), callback=self._handle_new_project_result)
            return
        await self.push_screen(OpenProjectModal(
            self._project_records,
            active_project_slug=self._current_project_slug if self._project_ready else None,
        ), callback=self._handle_open_project_result)

    async def action_change_projects_directory(self) -> bool:
        self._save_dirty_documents()
        if self._dirty_document_slugs:
            await self._show_document_save_failure()
            return False
        expected_source = self._projects_base_dir
        await self.push_screen(
            SelectProjectsDirectoryModal(expected_source),
            callback=lambda destination: self._handle_projects_directory_result(destination, expected_source=expected_source),
        )
        return True

    async def action_move_selected_project_document_to_trash(self) -> None:
        await self.dispatch_app_action("move_document_to_trash", source="shortcut")

    async def action_restore_selected_trash_item(self) -> None:
        result = await self.dispatch_app_action("restore_trash_item", source="shortcut")
        if result.status in {"refused", "failed"}:
            self._set_status(result.message)

    def _restore_selected_trash_items(self, *, source: str, confirmation_source: str) -> AppActionResult:
        if self._restore_selected_compacted_conversation():
            return AppActionResult("completed", "Restored compacted conversation.")
        slugs = self._selected_trash_slugs()
        if not slugs:
            return AppActionResult("failed", "Select a trash item first.")
        results = [
            self._dispatch_restore_trash_from_payload(
                {"trash_item": slug}, source=source, confirmation_source=confirmation_source, from_model=False,
            )
            for slug in slugs
        ]
        incomplete = next((result for result in results if result.status != "completed"), None)
        if incomplete is not None:
            return incomplete
        if len(slugs) > 1:
            self._set_status(f"Restored {len(slugs)} trash items.")
            self._sync_project_context_actions()
            self._show_document_subject(self.query_one(DocumentPane).active_document, refresh_notebook_context=False)
        return results[-1]

    def action_permanently_delete_selected_trash_item(self) -> None:
        slugs = self._selected_trash_slugs()
        if not slugs:
            self._set_status("Select a trash item first.")
            return
        self._confirm_permanent_delete_trash_items(slugs)

    async def action_delete_selected_item(self) -> None:
        if self.query_one(BasketPane).has_list_focus():
            await self.action_delete_selected_basket_item()
            return
        await self.dispatch_app_action("move_document_to_trash", source="shortcut")

    async def action_delete_selected_basket_item(self) -> None:
        await self.dispatch_app_action("remove_basket_item", source="shortcut")

    def action_save_short_summary(self, *, approval: ActionCall | None = None) -> None:
        self._request_summary("short", 100, approval=approval)

    def action_save_medium_summary(self, *, approval: ActionCall | None = None) -> None:
        self._request_summary("medium", 500, approval=approval)

    def action_save_long_summary(self, *, approval: ActionCall | None = None) -> None:
        self._request_summary("long", 1000, approval=approval)

    def action_terminal_draft(self) -> None:
        self._save_dirty_documents()
        workflow_pane = self.query_one(WorkflowPane)
        workflow_pane.draft_into_document()

    def action_terminal_search(self) -> None:
        self._save_dirty_documents()
        workflow_pane = self.query_one(WorkflowPane)
        workflow_pane.search_documents()

    def action_terminal_rewrite(self) -> None:
        workflow_pane = self.query_one(WorkflowPane)
        workflow_pane.rewrite_selection()

    async def action_terminal_accept_proposal(self) -> None:
        result = await self.dispatch_app_action("accept_proposal", source="shortcut", confirmed=True)
        self.query_one(WorkflowPane).set_status(result.message, label=result.status_label)

    async def action_terminal_reject_proposal(self) -> None:
        result = await self.dispatch_app_action("reject_proposal", source="shortcut")
        self.query_one(WorkflowPane).set_status(result.message, label=result.status_label)

    def _decide_active_notebook_proposal_or_card(
        self, decision: str, *, generated_card: RewriteReviewHistoryCard | None = None,
        approval_source: str | None = None,
        rejection_source: str | None = None,
    ) -> AppActionResult:
        if any(isinstance(screen, SummaryProgressModal) for screen in self.screen_stack):
            return AppActionResult("refused", "A summary is being generated. Use Cancel in the progress window to stop it.")
        workflow_pane = self.query_one(WorkflowPane)
        if approval_source is not None and workflow_pane.active_chat.pending_patch_id in self._rendered_candidates:
            return workflow_pane.decide_active_notebook_card(decision, approval_source=approval_source)
        return workflow_pane.decide_active_notebook_card(
            decision, generated_card=generated_card, rejection_source=rejection_source,
        )

    async def action_terminal_new_chat(self) -> None:
        workflow_pane = self.query_one(WorkflowPane)
        await workflow_pane.new_chat()

    def action_terminal_save(self, *, archive_writer: Callable[..., ProjectItem] | None = None) -> None:
        self._save_dirty_documents()
        workflow_pane = self.query_one(WorkflowPane)
        workflow_pane.save_active_transcript(archive_writer=archive_writer)

    def action_focus_project(self) -> None:
        self._save_dirty_documents()
        self.query_one("#project-browser").focus()
        self._set_status("Focus moved to Project. Use this rail for workspace and document selection.")
        self._show_document_subject(self.query_one(DocumentPane).active_document)

    def action_focus_document(self) -> None:
        document_pane = self.query_one(DocumentPane)
        document_pane.focus_editor()
        self._set_status("Focus moved to Document. This is the main writing surface scaffold.")
        active = document_pane.active_document
        self._show_document_subject(active)

    def action_focus_basket(self) -> None:
        self._save_dirty_documents()
        basket_pane = self.query_one(BasketPane)
        basket_pane.focus_primary()
        self._set_status("Focus moved to Basket. Promoted excerpts and files live here.")
        selected = basket_pane.selected_entry()
        if selected is not None:
            self._show_basket_subject(selected)

    def action_focus_workflow(self) -> None:
        self._save_dirty_documents()
        workflow_pane = self.query_one(WorkflowPane)
        workflow_pane.focus_editor()
        self._set_status("Focus moved to Notebook. This pane is for prompts, context status, and future cards.")
        self._show_chat_subject(workflow_pane.active_chat)

    def action_focus_inspector(self) -> None:
        self._save_dirty_documents()
        self.query_one(InspectorPane).focus_primary()
        self._set_status("Focus moved to Inspector.")

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id in {DOCUMENT_APPLY_PROPOSAL_ID, DOCUMENT_REJECT_PROPOSAL_ID}:
            event.stop()
            await self._decide_editor_proposal(apply=button_id == DOCUMENT_APPLY_PROPOSAL_ID)
            return
        if button_id == "shell-footer-indexing":
            await self.dispatch_app_action("local_search_settings", source="button")
            return
        action_id = FOOTER_BUTTON_ACTIONS.get(button_id or "") or TOP_BUTTON_ACTIONS.get(button_id or "")
        if action_id is not None:
            if action_id == "save_transcript":
                self.run_worker(self._dispatch_shell_transcript_save("button"))
                return
            if action_id == "save_current_document":
                await self.dispatch_app_action(action_id, source="button", confirmed=True)
                return
            if action_id == "accept_proposal":
                result = await self.dispatch_app_action(action_id, source="button", confirmed=True)
            else:
                result = await self.dispatch_app_action(action_id, source="button")
            if action_id in {"accept_proposal", "reject_proposal"} and result.status in {"refused", "failed"}:
                self.query_one(WorkflowPane).set_status(result.message, label=result.status_label)
            elif action_id.startswith("create_") and result.status == "failed":
                self.notify(f"Could not {action_description(action_id)}.", severity="error")

    async def _decide_editor_proposal(self, *, apply: bool) -> None:
        preview = self.query_one(DocumentPane).pending_preview_for()
        workflow = self.query_one(WorkflowPane)
        card = next(
            (candidate for candidate in workflow.query(RewriteReviewHistoryCard)
             if preview is not None and candidate.entry.patch_id == preview.patch_id
             and workflow.is_active_generated_proposal(candidate)),
            None,
        )
        if card is None:
            self.notify("Open the Notebook chat containing this proposal before deciding it.", severity="warning")
            return
        result = await self.dispatch_app_action(
            "accept_proposal" if apply else "reject_proposal",
            {"_generated_proposal_card": card}, source="button", confirmed=True,
        )
        if result.status in {"refused", "failed"}:
            workflow.set_status(result.message, label=result.status_label)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        option_id = event.option_id
        basket_entry = self.query_one(BasketPane).get_entry(option_id)
        if basket_entry is not None:
            self._show_basket_subject(basket_entry)

    @staticmethod
    def _tree_event_node_is_current(node) -> bool:
        try:
            return node.tree.is_attached and node.tree.get_node_by_id(node.id) is node
        except UnknownNodeID:
            return False

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted[ProjectNodeInfo]) -> None:
        if not self._tree_event_node_is_current(event.node):
            return
        data = event.node.data
        if data is None or not isinstance(data, ProjectNodeInfo):
            return
        self._sync_project_context_actions(data)
        if data.kind == "entry" and data.slug is not None and data.slug in self.document_registry:
            self._show_document_subject(self.document_registry[data.slug])
            return
        if data.kind == "trash_entry":
            self._show_trash_subject(data)
            return
        self._show_subject(data.title, data.summary, data.bullets, None)

    async def on_tree_node_selected(self, event: Tree.NodeSelected[ProjectNodeInfo]) -> None:
        if not self._tree_event_node_is_current(event.node):
            return
        data = event.node.data
        if data is None or not isinstance(data, ProjectNodeInfo):
            return
        self._sync_project_context_actions(data)
        if data.kind == "entry" and data.slug is not None:
            self._save_dirty_documents()
            result = await self.dispatch_app_action("open_document", {"document": data.slug}, source="button")
            if result.status != "completed":
                self._set_status(result.message)
                return
            self._sync_save_controls()
            self._sync_terminal_patch_card()
        elif data.kind == "trash_entry" and data.slug is not None:
            self._save_dirty_documents()
            result = await self.dispatch_app_action("open_document", {"document": data.slug}, source="button")
            if result.status != "completed":
                self._set_status(result.message)
                return
            self._sync_save_controls()
            self._set_status("Double-select a trash item to restore or permanently delete it.")
        self._set_status(f"Selected project browser item: {data.title}")
        if data.kind == "entry" and data.slug is not None and data.slug in self.document_registry:
            self._show_document_subject(self.document_registry[data.slug])
        elif data.kind == "trash_entry":
            self._show_trash_subject(data)
        else:
            self._show_subject(data.title, data.summary, data.bullets, None)

    def _sync_project_context_actions(self, data: ProjectNodeInfo | None = None) -> None:
        selected = data or self.query_one(ProjectBrowserTree).selected_entry_info()
        is_trash = selected is not None and selected.kind in {"trash_entry", "trash_category", "trash_folder"}
        self.query_one(ProjectPane).set_trash_action_mode(is_trash)

    async def on_project_browser_tree_double_selected(self, message: ProjectBrowserTree.DoubleSelected) -> None:
        data = message.info
        if data.slug is None:
            return
        if data.kind == "trash_entry":
            root, adapter, slug = self._project_root, self._engine_adapter, data.slug
            access = getattr(self, "_unlocked_project_access", None)
            trash_id = self._trash_id_by_slug.get(slug)
            async def choose(result):
                actions = {"restore": "restore_trash_item", "permanent_delete": "permanently_delete_trash_item"}
                if (result in actions and trash_id and root == self._project_root and adapter is self._engine_adapter
                        and getattr(self, "_unlocked_project_access", None) is access
                        and self._trash_id_by_slug.get(slug) == trash_id):
                    outcome = await self.dispatch_app_action(actions[result], {"trash_item": slug}, source="button")
                    if outcome.status in {"refused", "failed"}:
                        self._set_status(outcome.message)
            self.push_screen(
                TrashDocumentModal(data.title, data.note or ""),
                callback=choose,
            )
        elif data.kind == "entry" and self._is_compacted_conversation_slug(data.slug):
            self._restore_compacted_conversation_chat(data.slug)
        elif data.kind == "entry":
            selected = self.query_one(ProjectBrowserTree).selected_entry_info()
            if selected is not None and selected.slug == data.slug:
                await self.dispatch_app_action("update_selected_project_item", source="button")

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if self._shutting_down or not self._project_ready:
            return
        if event.tabbed_content.id == DOCUMENT_TABBED_CONTENT_ID:
            self._item_update_context = "project"
            panes = list(self.query(DocumentPane))
            if not panes:
                return
            document_pane = panes[0]
            active = document_pane.active_document
            self._set_status(f"Active document tab: {active.title}")
            if active.slug in self._trash_id_by_slug:
                selected = self.query_one(ProjectBrowserTree).selected_entry_info()
                if selected is not None and selected.slug == active.slug:
                    self._show_trash_subject(selected)
                else:
                    self._show_document_subject(active, refresh_notebook_context=not self._navigating_search_result)
            else:
                self._show_document_subject(active, refresh_notebook_context=not self._navigating_search_result)
            self._sync_terminal_patch_card()
        elif event.tabbed_content.id == WORKFLOW_TABBED_CONTENT_ID:
            if not event.tabbed_content.is_attached:
                return
            workflow_pane = self.query_one_optional(WorkflowPane)
            if workflow_pane is None or self.query_one_optional(InspectorPane) is None:
                return
            self._item_update_context = "notebook"
            active = workflow_pane.active_chat
            self._set_status(f"Active notebook chat: {active.title}")
            self._show_chat_subject(active)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        # Queued focus can arrive after the final screen has been removed.
        if getattr(self, "_shutting_down", False) or not self.screen_stack:
            return
        if not isinstance(self.screen, ModalScreen):
            if any(isinstance(parent, WorkflowPane) for parent in event.widget.ancestors):
                self._item_update_context = "notebook"
            elif any(isinstance(parent, (DocumentPane, ProjectPane, BasketPane)) for parent in event.widget.ancestors):
                self._item_update_context = "project"
        widget_id = event.widget.id or ""
        if not widget_id.startswith("document-editor-"):
            return
        try:
            active = self.query_one(DocumentPane).active_document
            self._show_document_subject(active)
        except NoMatches:
            return

    async def on_document_pane_close_requested(self, message: DocumentPane.CloseRequested) -> None:
        await self.dispatch_app_action("close_document_tab", source="button")

    async def on_document_pane_save_requested(self, message: DocumentPane.SaveRequested) -> None:
        await self.dispatch_app_action("save_current_document", source="button", confirmed=True)

    def on_text_area_selection_changed(self, message: TextArea.SelectionChanged) -> None:
        editor_id = message.text_area.id or ""
        if not editor_id.startswith("document-editor-"):
            return
        document = self.query_one(DocumentPane).active_document
        if editor_id == f"document-editor-{document.slug}":
            self._refresh_notebook_context_meter()

    def on_document_pane_content_changed(self, message: DocumentPane.ContentChanged) -> None:
        if message.slug not in self._dirty_document_slugs:
            self._unverified_proposal_document_slugs.discard(message.slug)
        self._dirty_document_slugs.add(message.slug)
        self._mark_basket_sources(
            source_document_id=self._document_id_by_slug.get(message.slug),
            source_document_slug=message.slug,
            status="changed",
        )
        source = getattr(self, "_inspector_summary_source", None)
        fixture = self.document_registry.get(message.slug)
        if source is not None and fixture is not None and source.document_slug == message.slug:
            self._show_document_subject(fixture, refresh_notebook_context=False)
        self._sync_save_controls()
        self._refresh_notebook_context_meter()

    async def on_project_pane_new_project_requested(self, message: ProjectPane.NewProjectRequested) -> None:
        await self.dispatch_app_action("new_project", source="button")

    async def on_project_pane_open_project_requested(self, message: ProjectPane.OpenProjectRequested) -> None:
        await self.dispatch_app_action("open_project_browser", source="button")

    async def on_project_pane_rename_project_requested(self, message: ProjectPane.RenameProjectRequested) -> None:
        await self.dispatch_app_action("rename_project", source="button")

    async def on_project_pane_update_item_requested(self, message: ProjectPane.UpdateItemRequested) -> None:
        await self.dispatch_app_action("update_selected_project_item", source="button")

    async def on_project_pane_create_requested(self, message: ProjectPane.CreateRequested) -> None:
        actions = {"Folder": "create_folder", "Drafts": "create_draft", "Memos": "create_memo",
                   "Summaries": "create_summary", "Transcripts": "create_transcript", "Literature": "create_literature"}
        if message.category in actions:
            await self.dispatch_app_action(actions[message.category], source="button")

    async def on_project_pane_import_requested(self, message: ProjectPane.ImportRequested) -> None:
        await self.dispatch_app_action("import_document", source="button")

    async def on_project_pane_delete_requested(self, message: ProjectPane.DeleteRequested) -> None:
        browser = self.query_one(ProjectBrowserTree)
        selected = browser.selected_entry_info() or browser.selected_container_info()
        if selected is not None and selected.kind in {"trash_entry", "trash_category", "trash_folder"}:
            await self.dispatch_app_action("permanently_delete_trash_item", source="button")
            return
        await self.dispatch_app_action("move_document_to_trash", source="button")

    async def on_project_pane_restore_requested(self, message: ProjectPane.RestoreRequested) -> None:
        await self.dispatch_app_action("restore_trash_item", source="button")

    async def on_basket_pane_delete_requested(self, message: BasketPane.DeleteRequested) -> None:
        await self.action_delete_selected_basket_item()

    def _sync_footer_bar(self) -> None:
        badge = self.query_one(f"#{FOOTER_CONFIDENTIALITY_ID}", Button)
        if self._current_project_is_confidential():
            badge.label = CONFIDENTIAL_MODE_LABEL
            badge.add_class("confidential")
            badge.remove_class("non-confidential")
        else:
            badge.label = NON_CONFIDENTIAL_MODE_LABEL
            badge.add_class("non-confidential")
            badge.remove_class("confidential")

    def _sync_save_controls(self) -> None:
        document_pane = self.query_one(DocumentPane)
        active_slug = document_pane.active_document.slug
        is_dirty = active_slug in self._dirty_document_slugs and document_pane.document_view_status(active_slug) is None
        document_pane.set_save_enabled(is_dirty)

    def _sync_terminal_patch_card(self) -> None:
        document_pane = self.query_one(DocumentPane)
        workflow_pane = self.query_one(WorkflowPane)
        preview = document_pane.pending_preview_for()
        if preview is None:
            pending_id = workflow_pane.active_chat.pending_patch_id
            if pending_id and not pending_id.startswith("draft-") and pending_id in self._rendered_candidates:
                _, reviewed = document_pane._find_preview_by_patch_id(pending_id)
                if reviewed is not None:
                    return
            workflow_pane.clear_patch_review()
            return
        workflow_pane.show_patch_review(
            PatchReviewCardData(
                patch_id=preview.patch_id,
                document_title=document_pane.active_document.title,
                instruction_text=preview.instruction_text,
                source_chat_slug=preview.source_chat_slug,
                original_text=preview.original_text,
                proposed_text=preview.proposed_text,
                document_slug=preview.document_slug,
                target_range=preview.target_range,
                block_insert=preview.block_insert,
            )
        )

    def _set_status(self, message: str) -> None:
        return

    def _save_dirty_documents(self, slugs: set[str] | None = None) -> bool:
        target_slugs = set(self._dirty_document_slugs if slugs is None else slugs & self._dirty_document_slugs)
        self._unverified_proposal_document_slugs.intersection_update(self._dirty_document_slugs)
        saved_any = False
        for slug in sorted(target_slugs):
            document_id = self._document_id_by_slug.get(slug)
            fixture = self.document_registry.get(slug)
            if document_id is None or fixture is None:
                self._dirty_document_slugs.discard(slug)
                self._unverified_proposal_document_slugs.discard(slug)
                continue
            try:
                if slug in self._unverified_proposal_document_slugs:
                    if self._engine_adapter.read_document(document_id) != fixture.content:
                        continue
                    self._unverified_proposal_document_slugs.discard(slug)
                else:
                    self._engine_adapter.open_document(document_id)
                    self._engine_adapter.save_document(fixture.content, document_id=document_id, _autosave=True)
                    saved_any = True
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                self._set_status("Could not save document. Unsaved changes remain open.")
                continue
            self._mark_basket_sources(
                source_document_id=document_id,
                source_document_slug=slug,
                status="changed",
            )
            self._dirty_document_slugs.discard(slug)
        self._sync_save_controls()
        return saved_any



__all__ = ["PaneBlueprint", "QualShellApp", "SHELL_BLUEPRINT", "ShellBlueprint"]
