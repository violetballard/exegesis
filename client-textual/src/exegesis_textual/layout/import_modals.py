"""Markdown import browser and import progress modals."""

from __future__ import annotations

from pathlib import Path

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Select, Static
from textual.widgets.option_list import Option

from exegesis_shared.utils.document_names import DOCUMENT_CATEGORY_FOLDERS
from exegesis_textual.widgets import SystemClipboardInput as Input
from exegesis_textual.services.imports import (
    browseable_import_entries,
    importable_markdown_files_in_folder,
    import_source_path_error,
    is_markdown_file,
)

IMPORT_CATEGORY_SELECT_ID = "import-category-select"
IMPORT_BROWSER_PATH_ID = "import-browser-path"
IMPORT_BROWSER_SEARCH_ID = "import-browser-search"
IMPORT_BROWSER_OPTIONS_ID = "import-browser-options"
IMPORT_BROWSER_HELP_ID = "import-browser-help"
IMPORT_BROWSER_IMPORT_SELECTED_ID = "import-browser-import-selected"
IMPORT_BROWSER_IMPORT_FILES_FROM_FOLDER_ID = "import-browser-import-files-from-folder"
IMPORT_BROWSER_IMPORT_FOLDER_ID = "import-browser-import-folder"
IMPORT_BROWSER_CANCEL_ID = "import-browser-cancel"
IMPORT_PROGRESS_CURRENT_ID = "import-progress-current"
IMPORT_PROGRESS_COUNTS_ID = "import-progress-counts"
IMPORT_PROGRESS_STATUS_ID = "import-progress-status"
IMPORT_PROGRESS_CANCEL_ID = "import-progress-cancel"
IMPORT_PROGRESS_SKIP_ID = "import-progress-skip"
IMPORTABLE_PROJECT_CATEGORIES = tuple(DOCUMENT_CATEGORY_FOLDERS)
DEFAULT_IMPORT_CATEGORY = "Memos"


class ImportBrowserOptionList(OptionList):
    async def _on_click(self, event: events.Click) -> None:
        if event.button != 1:
            return
        event.prevent_default()
        clicked_option = event.style.meta.get("option")
        modal = next((ancestor for ancestor in self.ancestors_with_self if isinstance(ancestor, ImportMarkdownModal)), None)
        if not isinstance(clicked_option, int) or modal is None:
            return
        try:
            option = self.get_option_at_index(clicked_option)
        except (IndexError, ValueError):
            return
        if option.disabled:
            return
        highlighted = self.highlighted_option
        modal.record_option_click(option.id or "", shift=event.shift, prior_option_id=highlighted.id if highlighted else None, click_count=event.chain)
        self.highlighted = clicked_option
        self.focus()
        self.action_select()
        event.stop()

    def on_key(self, event: events.Key) -> None:
        if event.key in {"up", "down", "home", "end", "pageup", "pagedown"}:
            modal = next((ancestor for ancestor in self.ancestors_with_self if isinstance(ancestor, ImportMarkdownModal)), None)
            if modal is not None:
                modal._mouse_single_path = None


class ImportMarkdownModal(ModalScreen[tuple[object, ...] | None]):
    BINDINGS = [
        Binding("space", "toggle_selected_file", "Select file", priority=True),
    ]

    def __init__(self, start_dir: Path | None = None, default_category: str = DEFAULT_IMPORT_CATEGORY) -> None:
        super().__init__()
        self._current_dir = (start_dir or Path.home()).expanduser().resolve()
        self._selected_category = default_category if default_category in IMPORTABLE_PROJECT_CATEGORIES else DEFAULT_IMPORT_CATEGORY
        self._search_query = ""
        self._entry_map: dict[str, Path] = {}
        self._selected_paths: set[Path] = set()
        self._pending_option_click: tuple[str, bool, str | None, int] | None = None
        self._mouse_single_path: Path | None = None
        self._last_mouse_click_shift = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="import-browser-modal"):
                yield Static("[b]Import Markdown[/b]", id="project-modal-title")
                yield Static("Document type", id="import-category-label")
                yield Select(
                    [(category, category) for category in IMPORTABLE_PROJECT_CATEGORIES],
                    value=self._selected_category,
                    allow_blank=False,
                    id=IMPORT_CATEGORY_SELECT_ID,
                )
                yield Static(str(self._current_dir), id=IMPORT_BROWSER_PATH_ID, markup=False)
                yield Input(placeholder="Search filenames in this folder", id=IMPORT_BROWSER_SEARCH_ID)
                yield Static(
                    "Click a file to select it. Shift-click to add or remove files.\n"
                    "Double-click a file to import it. Click a folder to open it.\n"
                    "Use arrow keys to move and Space to mark or unmark files.\n"
                    "Enter imports selected files or the highlighted file.",
                    id=IMPORT_BROWSER_HELP_ID,
                )
                yield ImportBrowserOptionList(id=IMPORT_BROWSER_OPTIONS_ID)
                yield Static(
                    "[b]Import all[/b] adds Markdown files here and below to one destination.\n"
                    "[b]Import folder[/b] adds the same files and keeps the folder structure.",
                    classes="import-mode-help",
                )
                with Horizontal(classes="project-modal-actions import-browser-actions"):
                    yield Button("Import", id=IMPORT_BROWSER_IMPORT_SELECTED_ID, variant="warning")
                    yield Button("Import all", id=IMPORT_BROWSER_IMPORT_FILES_FROM_FOLDER_ID, variant="warning")
                    yield Button("Import folder", id=IMPORT_BROWSER_IMPORT_FOLDER_ID, variant="warning")
                    yield Button("Cancel", id=IMPORT_BROWSER_CANCEL_ID)

    def on_mount(self) -> None:
        self._refresh_entries()
        self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != IMPORT_BROWSER_OPTIONS_ID:
            return
        pending = self._pending_option_click
        self._pending_option_click = None
        if pending is not None and pending[0] == (event.option.id or ""):
            option_id, shift, _prior_option_id, click_count = pending
            target = self._entry_map.get(option_id)
            if target is not None and import_source_path_error(target):
                self._refresh_entries()
                return
            if target is not None and target.is_dir():
                self.select_option_id(option_id)
                return
            if target is not None and is_markdown_file(target):
                if shift:
                    self._mouse_select_file(target, additive=True)
                elif click_count < 2 or self._mouse_single_path != target:
                    self._mouse_select_file(target, additive=False)
                else:
                    self.select_option_id(option_id)
                return
        self._activate_import(event.option.id or "")

    def _activate_import(self, option_id: str | None = None) -> None:
        selected = tuple(str(path) for path in sorted(self._selected_paths, key=lambda item: item.name.casefold()))
        if selected:
            self.dismiss((selected, self._selected_category, "selected", None))
            return
        if option_id is None:
            option = self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList).highlighted_option
            option_id = option.id if option is not None else None
        if option_id:
            self.select_option_id(option_id)

    def record_option_click(self, option_id: str, *, shift: bool, prior_option_id: str | None, click_count: int = 1) -> None:
        if self._last_mouse_click_shift and not shift:
            click_count = 1
        self._last_mouse_click_shift = shift
        self._pending_option_click = (option_id, shift, prior_option_id, click_count)

    def _mouse_select_file(self, target: Path, *, additive: bool) -> None:
        if not additive:
            self._selected_paths.clear()
            self._mouse_single_path = target
        else:
            anchor = self._mouse_single_path
            if anchor is not None and anchor != target:
                self._selected_paths.add(anchor)
            if target in self._selected_paths:
                self._selected_paths.remove(target)
            else:
                self._selected_paths.add(target)
            self._mouse_single_path = None
            if len(self._selected_paths) == 1:
                self._mouse_single_path = next(iter(self._selected_paths))
                self._selected_paths.clear()
        options = self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
        for option_id, path in self._entry_map.items():
            if is_markdown_file(path):
                self._refresh_option_label(option_id)
                if path.resolve() == self._mouse_single_path:
                    options.highlighted = options.get_option_index(option_id)

    def select_option_index(self, option_index: int) -> bool:
        option_list = self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
        try:
            option = option_list.get_option_at_index(option_index)
        except (IndexError, ValueError):
            return False
        option_list.highlighted = option_index
        return self.select_option_id(option.id or "")

    def select_option_id(self, option_id: str) -> bool:
        target = self._entry_map.get(option_id)
        if target is None:
            return False
        if import_source_path_error(target):
            self._refresh_entries()
            return False
        if target.is_dir():
            self._mouse_single_path = None
            self._current_dir = target.resolve()
            self._search_query = ""
            self._refresh_entries()
            return True
        if is_markdown_file(target):
            self.dismiss((str(target), self._selected_category))
            return True
        return False

    def action_toggle_selected_file(self) -> None:
        self._mouse_single_path = None
        option = self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList).highlighted_option
        if option is None:
            return
        self.toggle_option_id(option.id or "", include_highlighted=False)

    def toggle_option_index(self, option_index: int, *, include_highlighted: bool) -> bool:
        option_list = self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
        try:
            option = option_list.get_option_at_index(option_index)
        except (IndexError, ValueError):
            return False
        if include_highlighted:
            highlighted = option_list.highlighted_option
            if highlighted is not None and highlighted.id != option.id and self._is_option_marked(highlighted.id or ""):
                self._mark_option_id(highlighted.id or "")
        option_list.highlighted = option_index
        selected = self.toggle_option_id(option.id or "", include_highlighted=False)
        return selected

    def toggle_option_id(self, option_id: str, *, include_highlighted: bool) -> bool:
        if include_highlighted:
            highlighted = self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList).highlighted_option
            if highlighted is not None and highlighted.id != option_id:
                self._mark_option_id(highlighted.id or "")
        target = self._entry_map.get(option_id)
        if target is None or import_source_path_error(target) or not is_markdown_file(target):
            return False
        if target in self._selected_paths:
            self._selected_paths.remove(target)
        else:
            self._selected_paths.add(target)
        self._refresh_option_label(option_id)
        return True

    def _mark_option_id(self, option_id: str) -> None:
        target = self._entry_map.get(option_id)
        if target is not None and not import_source_path_error(target) and is_markdown_file(target):
            self._selected_paths.add(target)
            self._refresh_option_label(option_id)

    def _is_option_marked(self, option_id: str) -> bool:
        target = self._entry_map.get(option_id)
        return target is not None and target in self._selected_paths

    def _refresh_option_label(self, option_id: str) -> None:
        target = self._entry_map.get(option_id)
        if target is None:
            return
        self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList).replace_option_prompt(option_id, self._entry_label(target))

    def _entry_label(self, target: Path) -> Text:
        if target.is_dir():
            return Text(f"{target.name}/")
        selected_marker = "[*] " if target.resolve() in self._selected_paths else ""
        return Text(f"{selected_marker}{target.name}")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != IMPORT_CATEGORY_SELECT_ID:
            return
        value = event.value
        if isinstance(value, str) and value in IMPORTABLE_PROJECT_CATEGORIES:
            self._selected_category = value

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != IMPORT_BROWSER_SEARCH_ID:
            return
        self._mouse_single_path = None
        self._search_query = event.value
        self._refresh_entries()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == IMPORT_BROWSER_CANCEL_ID:
            self.dismiss(None)
        elif event.button.id == IMPORT_BROWSER_IMPORT_SELECTED_ID:
            self._activate_import()
        elif event.button.id == IMPORT_BROWSER_IMPORT_FILES_FROM_FOLDER_ID:
            files = tuple(str(path) for path in importable_markdown_files_in_folder(self._current_dir))
            if files:
                self.dismiss((files, self._selected_category, "folder_flat", str(self._current_dir)))
        elif event.button.id == IMPORT_BROWSER_IMPORT_FOLDER_ID:
            event.stop()
            dispatch = getattr(self.app, "dispatch_app_action", None)
            if not callable(dispatch):
                self.notify("Folder import is unavailable.", severity="error")
                return
            result = await dispatch("import_folder", source="button")
            if result.status in {"failed", "refused"}:
                self.notify(result.message, severity="error")

    def import_current_folder(self) -> bool:
        """Complete the current picker selection only from the action executor."""
        files = tuple(str(path) for path in importable_markdown_files_in_folder(self._current_dir))
        if not files:
            return False
        self.dismiss((files, self._selected_category, "folder_tree", str(self._current_dir)))
        return True

    def _refresh_entries(self, *, preserve_view: bool = False, preserve_highlight: bool = True) -> None:
        option_list = self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
        scroll_y = option_list.scroll_y
        highlighted = option_list.highlighted if preserve_highlight else None
        self._entry_map.clear()
        options: list[Option] = []
        if self._current_dir.parent != self._current_dir:
            self._entry_map["parent"] = self._current_dir.parent
            options.append(Option("../", id="parent"))
        entries = [] if import_source_path_error(self._current_dir) else browseable_import_entries(self._current_dir, self._search_query)
        for index, entry in enumerate(entries, start=1):
            option_id = f"entry-{index}"
            self._entry_map[option_id] = entry
            options.append(Option(self._entry_label(entry), id=option_id))
        option_list.set_options(options)
        if preserve_view:
            self._restore_option_view(scroll_y=scroll_y, highlighted=highlighted)
            self.call_after_refresh(lambda: self._restore_option_view(scroll_y=scroll_y, highlighted=highlighted))
        else:
            self._clear_option_highlight()
            self.call_after_refresh(self._clear_option_highlight)
        path_label = self.query_one(f"#{IMPORT_BROWSER_PATH_ID}", Static)
        path_label.update(str(self._current_dir))
        path_label.tooltip = Text(str(self._current_dir))
        search_input = self.query_one(f"#{IMPORT_BROWSER_SEARCH_ID}", Input)
        if search_input.value != self._search_query:
            search_input.value = self._search_query

    def _clear_option_highlight(self) -> None:
        option_list = self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
        option_list.highlighted = None
        option_list._mouse_hovering_over = None

    def _restore_option_view(self, *, scroll_y: float, highlighted: int | None) -> None:
        option_list = self.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
        option_list.highlighted = highlighted
        option_list.scroll_y = scroll_y


class ImportSkipButton(Button):
    file_generation = 0

    class Pressed(Button.Pressed):
        def __init__(self, button: ImportSkipButton) -> None:
            super().__init__(button)
            self.file_generation = button.file_generation

    def post_message(self, message: Message) -> bool:
        if type(message) is Button.Pressed and message.button is self:
            message = self.Pressed(self)
        return super().post_message(message)


class ImportProgressModal(ModalScreen[None]):
    def __init__(self, *, total: int, category: str) -> None:
        super().__init__()
        self._total = total
        self._category = category
        self.cancel_requested = False
        self.skip_current_requested = False
        self._file_generation = 0
        self._can_skip_current = False
        self._conflict_indices: set[int] | None = None
        self._conflict_resolutions: dict[int, str] = {}
        self.failures: list[tuple[str, str]] = []
        self._imported_count = 0

    def record_failure(self, filename: str, reason: str) -> None:
        self.failures.append((filename, reason))

    def failure_message(self) -> str:
        imported, failed = self._imported_count, len(self.failures)
        summary = (f"{imported} {'file was' if imported == 1 else 'files were'} imported into {self._category}. "
            f"{failed} {'file' if failed == 1 else 'files'} could not be imported.")
        details = "\n\n".join(f"{filename}\n{reason}" for filename, reason in self.failures)
        return summary + "\n\n" + details + "\n\nImported files have been kept. Original files were not changed."

    @property
    def conflicts_initialized(self) -> bool:
        return self._conflict_indices is not None

    def set_conflicts(self, indices: set[int]) -> None:
        self._conflict_indices = set(indices)

    def record_conflict(self, index: int) -> None:
        if self._conflict_indices is None:
            self._conflict_indices = set()
        self._conflict_indices.add(index)

    def resolve_conflict(self, index: int, action: str) -> None:
        if action not in {"skip", "rename", "replace"}:
            raise ValueError("Unknown conflict resolution")
        if index in (self._conflict_indices or set()):
            self._conflict_resolutions.setdefault(index, action)

    def conflict_summary(self, *, processed: int, skipped: int) -> str:
        actions = list(self._conflict_resolutions.values())
        skipped = max(0, skipped - len(self.failures))
        failed_text = f" | [b]Failed:[/b] {len(self.failures)}" if self.failures else ""
        return (
            f"[b]Conflicts:[/b] {len(actions)} of {len(self._conflict_indices or set())} resolved"
            f" | [b]Files processed:[/b] {processed} of {self._total}\n"
            f"[b]Skipped:[/b] {skipped} | [b]Renamed:[/b] {actions.count('rename')}"
            f" | [b]Replaced:[/b] {actions.count('replace')}{failed_text}"
        )

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="import-progress-modal"):
                yield Static("[b]Importing Markdown[/b]", id="project-modal-title")
                yield Static(f"Preparing to import {self._total} files into {self._category}.", id=IMPORT_PROGRESS_CURRENT_ID, markup=False)
                yield Static(f"0 of {self._total} processed. 0 added. 0 skipped.", id=IMPORT_PROGRESS_COUNTS_ID, markup=False)
                yield Static("Duplicate files will ask whether to replace, rename, or skip.", id=IMPORT_PROGRESS_STATUS_ID, markup=False)
                with Horizontal(classes="project-modal-actions import-progress-actions"):
                    yield ImportSkipButton("Skip current", id=IMPORT_PROGRESS_SKIP_ID, variant="default", disabled=True)
                    yield Button("Cancel remaining", id=IMPORT_PROGRESS_CANCEL_ID, variant="default")

    def begin_current_file(self) -> None:
        self._file_generation += 1
        self.skip_current_requested = False
        self._can_skip_current = not self.cancel_requested
        button = self.query_one(f"#{IMPORT_PROGRESS_SKIP_ID}", ImportSkipButton)
        button.file_generation = self._file_generation
        button.disabled = not self._can_skip_current
        if self._file_generation == 1 and self._can_skip_current:
            button.focus()

    def begin_commit(self) -> bool:
        if self.skip_current_requested or self.cancel_requested:
            return False
        self._can_skip_current = False
        self.query_one(f"#{IMPORT_PROGRESS_SKIP_ID}", Button).disabled = True
        self.query_one(f"#{IMPORT_PROGRESS_STATUS_ID}", Static).update("Saving this file. It can no longer be skipped.")
        return True

    @on(ImportSkipButton.Pressed)
    def skip_current(self, event: ImportSkipButton.Pressed) -> None:
        event.stop()
        if not self._can_skip_current or event.file_generation != self._file_generation:
            return
        self.skip_current_requested = True
        self._can_skip_current = False
        event.button.disabled = True
        self.query_one(f"#{IMPORT_PROGRESS_STATUS_ID}", Static).update("Skipping the current file.")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == IMPORT_PROGRESS_CANCEL_ID:
            self.cancel_requested = True
            self._can_skip_current = False
            self.query_one(f"#{IMPORT_PROGRESS_SKIP_ID}", Button).disabled = True
            event.button.disabled = True
            self.query_one(f"#{IMPORT_PROGRESS_STATUS_ID}", Static).update(
                "Stopping import. Already imported files will remain."
            )

    def update_progress(
        self,
        *,
        current: str,
        processed: int,
        imported: int,
        skipped: int,
        status: str = "Importing...",
    ) -> None:
        self.query_one(f"#{IMPORT_PROGRESS_CURRENT_ID}", Static).update(current)
        self._imported_count = imported
        replaced = list(self._conflict_resolutions.values()).count("replace")
        replacement_text = f" {replaced} replaced." if replaced else ""
        failed_text = f" {len(self.failures)} failed." if self.failures else ""
        self.query_one(f"#{IMPORT_PROGRESS_COUNTS_ID}", Static).update(
            f"{processed} of {self._total} processed. {imported - replaced} added.{replacement_text}{failed_text} {max(0, skipped - len(self.failures))} skipped."
        )
        self.query_one(f"#{IMPORT_PROGRESS_STATUS_ID}", Static).update(status)

    def complete(self, message: str) -> None:
        self.query_one(f"#{IMPORT_PROGRESS_STATUS_ID}", Static).update(message)
