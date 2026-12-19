"""Project, folder, trash and duplicate-name modals for the shell."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static, Tree
from textual.widgets.option_list import Option

from exegesis_textual.widgets import SystemClipboardInput as Input
from exegesis_textual.services.imports import document_filename_error
from exegesis_textual.services.project_fixtures import DEFAULT_EMPTY_PROJECT_NAME
from exegesis_textual.services.projects import (
    ProjectRecord,
    project_rename_name_error,
    safe_project_dir_name,
    CONFIDENTIALITY_NON_CONFIDENTIAL,
)


PROJECT_NAME_INPUT_ID = "project-name-input"
PROJECT_NAME_CREATE_ID = "project-name-create"
PROJECT_NAME_CANCEL_ID = "project-name-cancel"
PROJECT_RENAME_ACTIVE_INPUT_ID = "project-rename-active-input"
PROJECT_RENAME_ACTIVE_CONFIRM_ID = "project-rename-active-confirm"
PROJECT_RENAME_ACTIVE_CANCEL_ID = "project-rename-active-cancel"
PROJECT_PICKER_OPTIONS_ID = "project-picker-options"
PROJECT_PICKER_OPEN_ID = "project-picker-open"
PROJECT_PICKER_DELETE_ID = "project-picker-delete"
PROJECT_PICKER_CANCEL_ID = "project-picker-cancel"
PROJECT_DELETE_CONFIRM_ID = "project-delete-confirm"
PROJECT_DELETE_CANCEL_ID = "project-delete-cancel"
PROJECTS_DIRECTORY_PATH_ID = "projects-directory-path"
PROJECTS_DIRECTORY_NEW_FOLDER_INPUT_ID = "projects-directory-new-folder-input"
PROJECTS_DIRECTORY_CREATE_FOLDER_ID = "projects-directory-create-folder"
PROJECTS_DIRECTORY_OPTIONS_ID = "projects-directory-options"
PROJECTS_DIRECTORY_SELECT_ID = "projects-directory-select"
PROJECTS_DIRECTORY_CANCEL_ID = "projects-directory-cancel"
PROJECT_FOLDER_INPUT_ID = "project-folder-input"
PROJECT_FOLDER_CREATE_ID = "project-folder-create"
PROJECT_FOLDER_CANCEL_ID = "project-folder-cancel"
PROJECT_UPDATE_TITLE_INPUT_ID = "project-update-title-input"
PROJECT_UPDATE_FOLDER_TREE_ID = "project-update-folder-tree"
PROJECT_UPDATE_SELECTED_FOLDER_ID = "project-update-selected-folder"
PROJECT_UPDATE_CONFIRM_ID = "project-update-confirm"
PROJECT_UPDATE_CANCEL_ID = "project-update-cancel"
TRASH_RESTORE_ID = "trash-restore"
TRASH_PERMANENT_DELETE_ID = "trash-permanent-delete"
TRASH_CANCEL_ID = "trash-cancel"
DUPLICATE_REPLACE_ID = "duplicate-replace"
DUPLICATE_REPLACE_ALL_ID = "duplicate-replace-all"
DUPLICATE_RENAME_ID = "duplicate-rename"
DUPLICATE_CANCEL_ID = "duplicate-cancel"
DUPLICATE_SKIP_ALL_IMPORT_ID = "duplicate-skip-all-import"
DUPLICATE_CANCEL_IMPORT_ID = "duplicate-cancel-import"
DUPLICATE_RENAME_INPUT_ID = "duplicate-rename-input"
PROJECT_DUPLICATE_REPLACE_ID = "project-duplicate-replace"
PROJECT_DUPLICATE_RENAME_ID = "project-duplicate-rename"
PROJECT_DUPLICATE_CANCEL_ID = "project-duplicate-cancel"
PROJECT_DUPLICATE_RENAME_INPUT_ID = "project-duplicate-rename-input"


NewProjectResult = tuple[str, str]


class NewProjectModal(ModalScreen[NewProjectResult | str | None]):
    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="project-name-modal"):
                yield Static("[b]New Project[/b]", id="project-modal-title")
                yield Input(placeholder="Project name", id=PROJECT_NAME_INPUT_ID)
                with Horizontal(classes="project-modal-actions"):
                    yield Button("Create Project", id=PROJECT_NAME_CREATE_ID, variant="warning")
                    yield Button("Cancel", id=PROJECT_NAME_CANCEL_ID)

    def on_mount(self) -> None:
        self.query_one(f"#{PROJECT_NAME_INPUT_ID}", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == PROJECT_NAME_INPUT_ID:
            self._submit(CONFIDENTIALITY_NON_CONFIDENTIAL)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == PROJECT_NAME_CREATE_ID:
            self._submit(CONFIDENTIALITY_NON_CONFIDENTIAL)
        elif event.button.id == PROJECT_NAME_CANCEL_ID:
            self.dismiss(None)

    def _submit(self, confidentiality: str) -> None:
        raw = self.query_one(f"#{PROJECT_NAME_INPUT_ID}", Input).value.strip()
        self.dismiss((raw or DEFAULT_EMPTY_PROJECT_NAME, confidentiality))


class RenameActiveProjectModal(ModalScreen[str | None]):
    def __init__(self, current_name: str) -> None:
        super().__init__()
        self._current_name = current_name

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="project-name-modal"):
                yield Static("[b]Rename Project[/b]", id="project-modal-title")
                yield Static("", id="project-rename-active-error", markup=False)
                yield Input(value=self._current_name, id=PROJECT_RENAME_ACTIVE_INPUT_ID)
                with Horizontal(classes="project-modal-actions"):
                    yield Button("Rename", id=PROJECT_RENAME_ACTIVE_CONFIRM_ID, variant="warning")
                    yield Button("Cancel", id=PROJECT_RENAME_ACTIVE_CANCEL_ID)

    def on_mount(self) -> None:
        self.query_one("#project-rename-active-error").display = False
        rename_input = self.query_one(f"#{PROJECT_RENAME_ACTIVE_INPUT_ID}", Input)
        rename_input.focus()
        rename_input.action_end()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == PROJECT_RENAME_ACTIVE_INPUT_ID and project_rename_name_error(event.value) is None:
            self.query_one("#project-rename-active-error").display = False

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == PROJECT_RENAME_ACTIVE_INPUT_ID:
            self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == PROJECT_RENAME_ACTIVE_CONFIRM_ID:
            self._submit()
        elif event.button.id == PROJECT_RENAME_ACTIVE_CANCEL_ID:
            self.dismiss(None)

    def _submit(self) -> None:
        field = self.query_one(f"#{PROJECT_RENAME_ACTIVE_INPUT_ID}", Input)
        name = field.value.strip()
        message = project_rename_name_error(name)
        if message is not None:
            error = self.query_one("#project-rename-active-error", Static)
            error.update(message)
            error.display = True
            field.focus()
            return
        self.dismiss(name)


ProjectBrowserAction = tuple[str, str]


class ProjectPickerOptionList(OptionList):
    _last_clicked_slug: str | None = None

    async def _on_click(self, event: events.Click) -> None:
        event.prevent_default()
        event.stop()
        previous_slug = self._last_clicked_slug
        self._last_clicked_slug = None
        index = event.style.meta.get("option")
        if event.button != 1 or self.is_disabled or not isinstance(index, int) or not 0 <= index < self.option_count:
            return
        option = self.get_option_at_index(index)
        if option.disabled:
            return
        self.highlighted = index
        self.focus()
        if event.chain == 2 and option.id is not None and option.id == previous_slug:
            self.action_select()
        else:
            self._last_clicked_slug = option.id


class OpenProjectModal(ModalScreen[ProjectBrowserAction | None]):
    def __init__(self, projects: list[ProjectRecord], *, active_project_slug: str | None = None) -> None:
        super().__init__()
        self._projects = projects
        self._opening = False
        self._active_project_slug = active_project_slug
        self._project_labels = [self._project_label(project) for project in projects]
        self._project_by_slug = {project.slug: project for project in projects}

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="project-picker-modal"):
                yield Static("[b]Project Browser[/b]", id="project-modal-title")
                yield ProjectPickerOptionList(
                    *[
                        Option(
                            self._project_labels[index],
                            id=project.slug,
                            disabled=False,
                        )
                        for index, project in enumerate(self._projects)
                    ],
                    id=PROJECT_PICKER_OPTIONS_ID,
                )
                with Horizontal(classes="project-modal-actions"):
                    yield Button("Open", id=PROJECT_PICKER_OPEN_ID, variant="primary")
                    yield Button("Change Password", id="project-picker-password", variant="warning", disabled=True)
                    yield Button("Delete", id=PROJECT_PICKER_DELETE_ID, variant="error")
                with Horizontal(classes="project-modal-actions"):
                    yield Button("New Project", id="project-picker-new", variant="warning")
                    yield Button("Cancel", id=PROJECT_PICKER_CANCEL_ID)

    def on_mount(self) -> None:
        options = self.query_one(f"#{PROJECT_PICKER_OPTIONS_ID}", OptionList)
        if self._projects:
            options.highlighted = next(
                (index for index, project in enumerate(self._projects) if project.slug == self._active_project_slug),
                0,
            )
        options.focus()
        self._sync_password_action()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == PROJECT_PICKER_OPTIONS_ID:
            event.stop()
            self._sync_password_action()

    def _sync_password_action(self) -> None:
        project = self._selected_project()
        allowed = getattr(self.app, "shell_can_change_project_password", None)
        self.query_one("#project-picker-password", Button).disabled = not (
            project is not None and callable(allowed) and allowed(project))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == PROJECT_PICKER_OPTIONS_ID:
            event.stop()
            project = self._project_by_slug.get(event.option.id or "")
            if project is not None:
                self._open(project)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == PROJECT_PICKER_OPEN_ID:
            project = self._selected_project()
            if project is not None:
                self._open(project)
        elif event.button.id == PROJECT_PICKER_DELETE_ID:
            project = self._selected_project()
            if project is not None:
                self.dismiss(("delete", project.slug))
        elif event.button.id == PROJECT_PICKER_CANCEL_ID:
            self.dismiss(None)
        elif event.button.id == "project-picker-new" and not self._opening:
            event.stop()
            await self.app.dispatch_app_action("new_project", source="button")
        elif event.button.id == "project-picker-password":
            project = self._selected_project()
            change = getattr(self.app, "shell_change_project_password_from_browser", None)
            if project is not None and callable(change):
                change(self, project)

    def set_opening(self, project_name: str | None, *, action: str = "Opening") -> None:
        self._opening = project_name is not None
        self.query_one("#project-picker-modal").disabled = self._opening
        self.query_one("#project-modal-title", Static).update(
            Text(f"{action} {project_name}..." if self._opening else "Project Browser", style="bold"))
        if not self._opening:
            self.query_one(OptionList).focus()

    def _open(self, project: ProjectRecord) -> None:
        if self._opening:
            return
        open_in_place = getattr(self.app, "shell_open_project_from_browser", None)
        if callable(open_in_place):
            self.set_opening(project.name)
            open_in_place(self, project)
        else:
            self.dismiss(("open", project.slug))

    def _selected_project(self) -> ProjectRecord | None:
        options = self.query_one(f"#{PROJECT_PICKER_OPTIONS_ID}", OptionList)
        highlighted = options.highlighted
        if highlighted is None or highlighted < 0 or highlighted >= len(self._projects):
            return None
        project = self._projects[highlighted]
        return project

    def _project_label(self, project: ProjectRecord) -> Text:
        text = Text(project.name if project.slug == safe_project_dir_name(project.name) else f"{project.name} ({project.slug})")
        return text

class DeleteProjectConfirmModal(ModalScreen[bool]):
    AUTO_FOCUS = f"#{PROJECT_DELETE_CANCEL_ID}"

    def __init__(self, project: ProjectRecord) -> None:
        super().__init__()
        self._project = project

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="project-delete-confirm-modal"):
                yield Static("[b]Delete Project[/b]", id="project-modal-title")
                yield Static(
                    f"Exegesis will remove {self._project.name} from the project list.\n\n"
                    "The project will no longer appear in Exegesis. Its encrypted data and history are retained.\n\n"
                    "Any unencrypted original copies stored in its project folder will be deleted. This is not secure erasure.",
                    id="project-delete-confirm-text",
                    markup=False,
                )
                with Horizontal(classes="project-modal-actions"):
                    yield Button("Delete", id=PROJECT_DELETE_CONFIRM_ID, variant="error")
                    yield Button("Cancel", id=PROJECT_DELETE_CANCEL_ID)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == PROJECT_DELETE_CONFIRM_ID:
            self.dismiss(True)
        elif event.button.id == PROJECT_DELETE_CANCEL_ID:
            self.dismiss(False)


class DeleteFolderConfirmModal(ModalScreen[bool]):
    def __init__(self, folder_label: str, document_count: int) -> None:
        super().__init__()
        self._folder_label = folder_label
        self._document_count = document_count

    def compose(self) -> ComposeResult:
        noun = "document" if self._document_count == 1 else "documents"
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="folder-delete-confirm-modal"):
                yield Static("[b]Move Folder to Trash[/b]", id="project-modal-title")
                yield Static(
                    f"Exegesis will move {self._folder_label} and its {self._document_count} {noun} to the project trash.",
                    id="project-delete-confirm-text",
                    markup=False,
                )
                with Horizontal(classes="project-modal-actions"):
                    yield Button(
                        "Move to Trash",
                        id=PROJECT_DELETE_CONFIRM_ID,
                        variant="warning",
                        classes="confirm-modal-button",
                    )
                    yield Button(
                        "Cancel",
                        id=PROJECT_DELETE_CANCEL_ID,
                        classes="confirm-modal-button",
                    )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == PROJECT_DELETE_CONFIRM_ID:
            self.dismiss(True)
        elif event.button.id == PROJECT_DELETE_CANCEL_ID:
            self.dismiss(False)


class PermanentDeleteTrashConfirmModal(ModalScreen[bool]):
    def __init__(self, title: str, count: int = 1) -> None:
        super().__init__()
        self._title = title
        self._count = count

    def compose(self) -> ComposeResult:
        subject = self._title if self._count == 1 else f"{self._count} trash items"
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="trash-delete-confirm-modal"):
                yield Static("[b]Delete Forever[/b]", id="project-modal-title")
                yield Static(
                    f"Exegesis will permanently remove {subject} from the project trash.\n\n"
                    "This removes the item from use. Encrypted history and audit records are retained. "
                    "This is not secure erasure.",
                    id="project-delete-confirm-text",
                    markup=False,
                )
                with Horizontal(classes="project-modal-actions"):
                    yield Button(
                        "Delete Forever",
                        id=PROJECT_DELETE_CONFIRM_ID,
                        variant="error",
                        classes="confirm-modal-button",
                    )
                    yield Button(
                        "Cancel",
                        id=PROJECT_DELETE_CANCEL_ID,
                        classes="confirm-modal-button",
                    )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == PROJECT_DELETE_CONFIRM_ID:
            self.dismiss(True)
        elif event.button.id == PROJECT_DELETE_CANCEL_ID:
            self.dismiss(False)


class SelectProjectsDirectoryModal(ModalScreen[Path | None]):
    def __init__(self, start_dir: Path) -> None:
        super().__init__()
        self._current_dir = start_dir.expanduser().resolve()
        self._entry_map: dict[str, Path] = {}

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="projects-directory-modal"):
                yield Static("[b]Projects Directory[/b]", id="project-modal-title")
                yield Static("Choose an empty folder outside the current projects folder. All projects, history and hidden project data will move there after confirmation.")
                yield Static(str(self._current_dir), id=PROJECTS_DIRECTORY_PATH_ID, markup=False)
                with Horizontal(id="projects-directory-create-row"):
                    yield Input(placeholder="New folder name", id=PROJECTS_DIRECTORY_NEW_FOLDER_INPUT_ID)
                    yield Button("Create Folder", id=PROJECTS_DIRECTORY_CREATE_FOLDER_ID, variant="warning")
                yield Static("", id="projects-directory-error", markup=False)
                yield OptionList(id=PROJECTS_DIRECTORY_OPTIONS_ID)
                with Horizontal(classes="project-modal-actions"):
                    yield Button("Use This Folder", id=PROJECTS_DIRECTORY_SELECT_ID, variant="primary")
                    yield Button("Cancel", id=PROJECTS_DIRECTORY_CANCEL_ID)

    def on_mount(self) -> None:
        self._refresh_entries()
        self.query_one(f"#{PROJECTS_DIRECTORY_OPTIONS_ID}", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != PROJECTS_DIRECTORY_OPTIONS_ID:
            return
        target = self._entry_map.get(event.option.id or "")
        if target is None:
            return
        self._current_dir = target.resolve()
        self._refresh_entries()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == PROJECTS_DIRECTORY_CREATE_FOLDER_ID:
            self._create_folder()
        elif event.button.id == PROJECTS_DIRECTORY_SELECT_ID:
            self.dismiss(self._current_dir)
        elif event.button.id == PROJECTS_DIRECTORY_CANCEL_ID:
            self.dismiss(None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == PROJECTS_DIRECTORY_NEW_FOLDER_INPUT_ID:
            self._create_folder()

    def _create_folder(self) -> None:
        folder_input = self.query_one(f"#{PROJECTS_DIRECTORY_NEW_FOLDER_INPUT_ID}", Input)
        raw = folder_input.value.strip()
        error = document_filename_error(raw, name_kind="folder", default_suffix_bytes=0)
        if error:
            self._folder_error(error)
            return
        target = self._current_dir / raw
        try:
            target.mkdir()
        except FileExistsError:
            self._folder_error("A file or folder with that name already exists. Choose another name.")
            return
        except OSError:
            self._folder_error("The folder could not be created. Check permissions and try again.")
            return
        self._current_dir = target
        self._folder_error("")
        folder_input.value = ""
        self._refresh_entries()

    def _folder_error(self, message: str) -> None:
        notice = self.query_one("#projects-directory-error", Static)
        notice.update(message)
        notice.display = bool(message)
        if message:
            self.query_one(f"#{PROJECTS_DIRECTORY_NEW_FOLDER_INPUT_ID}", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if self.is_mounted and event.input.id == PROJECTS_DIRECTORY_NEW_FOLDER_INPUT_ID:
            self._folder_error("")

    def _refresh_entries(self) -> None:
        self._entry_map.clear()
        options: list[Option] = []
        if self._current_dir.parent != self._current_dir:
            self._entry_map["parent"] = self._current_dir.parent
            options.append(Option("../", id="parent"))
        try:
            directories = [
                entry
                for entry in self._current_dir.iterdir()
                if entry.is_dir() and not entry.name.startswith(".")
            ]
        except OSError:
            directories = []
        for index, entry in enumerate(sorted(directories, key=lambda path: path.name.lower()), start=1):
            option_id = f"entry-{index}"
            self._entry_map[option_id] = entry
            options.append(Option(f"{entry.name}/", id=option_id))
        self.query_one(f"#{PROJECTS_DIRECTORY_OPTIONS_ID}", OptionList).set_options(options)
        self.query_one(f"#{PROJECTS_DIRECTORY_PATH_ID}", Static).update(str(self._current_dir))


class NewProjectFolderModal(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel", priority=True)]

    def __init__(self, category: str, parent_folder: str = "") -> None:
        super().__init__()
        self._category = category
        self._parent_folder = parent_folder

    def compose(self) -> ComposeResult:
        destination = self._category
        if self._parent_folder:
            destination += f": {self._parent_folder}"
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="project-name-modal"):
                yield Static("[b]New Folder[/b]", id="project-modal-title")
                yield Static(f"Create a folder in {destination}", id="project-modal-subtitle", markup=False)
                yield Input(placeholder="Folder name", id=PROJECT_FOLDER_INPUT_ID)
                with Horizontal(classes="project-modal-actions"):
                    yield Button("Create Folder", id=PROJECT_FOLDER_CREATE_ID, variant="warning")
                    yield Button("Cancel", id=PROJECT_FOLDER_CANCEL_ID)

    def on_mount(self) -> None:
        self.query_one(f"#{PROJECT_FOLDER_INPUT_ID}", Input).focus()

    def check_consume_key(self, key: str, character: str | None) -> bool:
        # Keep priority shell bindings from seeing Escape while this modal is open.
        return key == "escape" or super().check_consume_key(key, character)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == PROJECT_FOLDER_INPUT_ID:
            self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == PROJECT_FOLDER_CREATE_ID:
            self._submit()
        elif event.button.id == PROJECT_FOLDER_CANCEL_ID:
            self.action_cancel()

    def _submit(self) -> None:
        raw = self.query_one(f"#{PROJECT_FOLDER_INPUT_ID}", Input).value.strip()
        self.dismiss(raw or None)


class UpdateFolderPickerTree(Tree[str]):
    def __init__(self, category: str, folder_paths: tuple[str, ...], current_folder: str = "") -> None:
        super().__init__(category, data="", id=PROJECT_UPDATE_FOLDER_TREE_ID)
        self.show_root = True
        self.auto_expand = True
        self._node_by_folder: dict[str, Tree.Node[str]] = {"": self.root}
        self._build_folder_tree(folder_paths)
        self.select_folder(current_folder)

    def _build_folder_tree(self, folder_paths: tuple[str, ...]) -> None:
        for folder_path in sorted({path for path in folder_paths if path}, key=lambda path: (Path(path).parts, path.casefold())):
            current = self.root
            accumulated: list[str] = []
            for part in Path(folder_path).parts:
                accumulated.append(part)
                folder = Path(*accumulated).as_posix()
                node = self._node_by_folder.get(folder)
                if node is None:
                    node = current.add(part, data=folder)
                    node.expand()
                    self._node_by_folder[folder] = node
                current = node
        self.root.expand()

    def on_mount(self) -> None:
        self.select_folder(self.selected_folder)

    @property
    def selected_folder(self) -> str:
        node = self.cursor_node
        return "" if node is None or node.data is None else node.data

    def select_folder(self, folder: str) -> None:
        normalized = "" if folder in {"", "."} else Path(folder).as_posix()
        node = self._node_by_folder.get(normalized, self.root)
        _ = self._tree_lines
        self.move_cursor(node, animate=False)


class UpdateProjectItemModal(ModalScreen[tuple[str, str] | None]):
    _instructions = "Rename the item or move it to a folder in the same document category."

    def __init__(
        self, current_title: str, category: str, current_folder: str = "",
        folder_paths: tuple[str, ...] = (), *, folder_item: bool = False,
    ) -> None:
        super().__init__()
        self._current_title = current_title
        self._category = category
        self._current_folder = current_folder
        self._draft_title = current_title
        self._selected_folder = current_folder
        self._action_dispatched = False
        self._name_error = False
        self._folder_paths = tuple(sorted({"", current_folder, *folder_paths}))
        self._name_kind = "folder" if folder_item else "file"

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="project-update-modal"):
                yield Static("[b]Update Item[/b]", id="project-modal-title")
                yield Static(
                    self._instructions,
                    id="project-update-modal-subtitle",
                )
                yield Static(f"{self._name_kind.capitalize()} name", classes="project-modal-field-label")
                yield Input(value=self._current_title, id=PROJECT_UPDATE_TITLE_INPUT_ID)
                yield Static("Move to folder", classes="project-modal-field-label")
                yield UpdateFolderPickerTree(self._category, self._folder_paths, self._current_folder)
                yield Static(self._folder_label(self._current_folder), id=PROJECT_UPDATE_SELECTED_FOLDER_ID, markup=False)
                with Horizontal(classes="project-modal-actions"):
                    yield Button("Update Item", id=PROJECT_UPDATE_CONFIRM_ID, variant="warning")
                    yield Button("Cancel", id=PROJECT_UPDATE_CANCEL_ID)

    def on_mount(self) -> None:
        title_input = self.query_one(f"#{PROJECT_UPDATE_TITLE_INPUT_ID}", Input)
        title_input.focus()
        title_input.action_end()
        self.query_one(UpdateFolderPickerTree).select_folder(self._current_folder)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted[str]) -> None:
        if isinstance(event.control, UpdateFolderPickerTree):
            event.stop()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == PROJECT_UPDATE_TITLE_INPUT_ID:
            event.stop()
            self._submit()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == PROJECT_UPDATE_TITLE_INPUT_ID:
            self._draft_title = event.value
            if self._name_error and self.is_mounted:
                self._name_error = False
                self.query_one("#project-update-modal-subtitle", Static).update(self._instructions)

    def on_tree_node_selected(self, event: Tree.NodeSelected[str]) -> None:
        if isinstance(event.control, UpdateFolderPickerTree):
            folder = event.node.data or ""
            self._selected_folder = folder
            self.query_one(f"#{PROJECT_UPDATE_SELECTED_FOLDER_ID}", Static).update(self._folder_label(folder))
            event.stop()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id not in {PROJECT_UPDATE_CONFIRM_ID, PROJECT_UPDATE_CANCEL_ID}:
            return
        event.stop()
        if self._action_dispatched:
            return
        self._action_dispatched = True
        if event.button.id == PROJECT_UPDATE_CONFIRM_ID:
            self._submit()
        else:
            self._cancel()

    def _submit(self) -> None:
        title_input = self.query_one(f"#{PROJECT_UPDATE_TITLE_INPUT_ID}", Input)
        title = title_input.value.strip()
        folder = self._selected_folder
        error = document_filename_error(title, name_kind=self._name_kind, default_suffix_bytes=0)
        if error:
            self._name_error = True
            self._action_dispatched = False
            self.query_one("#project-update-modal-subtitle", Static).update(Text(error, style="red"))
            title_input.focus()
            return
        self.dismiss((title, folder))

    def _cancel(self) -> None:
        self.dismiss(None)

    def _folder_label(self, folder: str) -> str:
        return f"Selected folder: {folder}" if folder else f"Selected folder: {self._category}"


class TrashDocumentModal(ModalScreen[str | None]):
    def __init__(self, title: str, original_id: str) -> None:
        super().__init__()
        self._title = title
        self._original_id = original_id

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="trash-document-modal"):
                yield Static("[b]Trash[/b]", id="project-modal-title")
                yield Static(
                    f"{self._title}\n\nRestore target: {self._original_id or 'Unknown'}",
                    id="trash-document-details",
                    markup=False,
                )
                with Horizontal(classes="project-modal-actions trash-modal-actions"):
                    yield Button("Restore", id=TRASH_RESTORE_ID, variant="warning", classes="trash-modal-button trash-modal-side-button")
                    yield Button(
                        "Permanently Delete",
                        id=TRASH_PERMANENT_DELETE_ID,
                        variant="error",
                        classes="trash-modal-button trash-modal-danger-button",
                    )
                    yield Button("Cancel", id=TRASH_CANCEL_ID, classes="trash-modal-button trash-modal-side-button")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == TRASH_RESTORE_ID:
            self.dismiss("restore")
        elif event.button.id == TRASH_PERMANENT_DELETE_ID:
            self.dismiss("permanent_delete")
        elif event.button.id == TRASH_CANCEL_ID:
            self.dismiss(None)


class DuplicateDocumentModal(ModalScreen[tuple[str, str | None] | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel", priority=True)]

    def __init__(
        self,
        title: str,
        existing_id: str,
        *,
        cancel_label: str = "Cancel",
        cancel_result: tuple[str, str | None] | None = None,
        replace_all_label: str | None = None,
        replace_all_result: tuple[str, str | None] | None = None,
        skip_all_label: str | None = None,
        skip_all_result: tuple[str, str | None] | None = None,
        cancel_import_label: str | None = None,
        cancel_import_result: tuple[str, str | None] | None = None,
        progress_summary: str | None = None,
        validate_name: Callable[[str], str | None] | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._existing_id = existing_id
        self._cancel_label = cancel_label
        self._cancel_result = cancel_result
        self._replace_all_label = replace_all_label
        self._replace_all_result = replace_all_result
        self._skip_all_label = skip_all_label
        self._skip_all_result = skip_all_result
        self._cancel_import_label = cancel_import_label
        self._cancel_import_result = cancel_import_result
        self._is_batch = cancel_result is not None and cancel_result[0] == "skip"
        self._progress_summary = progress_summary
        self._validate_name = validate_name
        self._rename_error: str | None = None

    def _details_text(self) -> Text:
        details = Text.from_markup(self._progress_summary + "\n\n") if self._progress_summary else Text()
        instruction = "Replace it, choose a new name, or skip." if self._is_batch else "Replace it, choose a new name, or cancel."
        details.append(f"A document already exists at:\n{self._existing_id}\n\n{instruction}")
        if self._rename_error:
            details.append("\n\n" + self._rename_error, style="red")
        return details

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="duplicate-document-modal"):
                yield Static("[b]Duplicate Document[/b]", id="project-modal-title")
                yield Static(
                    self._details_text(),
                    id="duplicate-document-details",
                )
                yield Input(value=self._title, id=DUPLICATE_RENAME_INPUT_ID)
                with Horizontal(classes="project-modal-actions duplicate-modal-actions"):
                    yield Button("Replace", id=DUPLICATE_REPLACE_ID, variant="warning")
                    if self._replace_all_label is not None:
                        yield Button(self._replace_all_label, id=DUPLICATE_REPLACE_ALL_ID, variant="warning")
                    yield Button("Rename", id=DUPLICATE_RENAME_ID, variant="warning")
                    if not self._is_batch:
                        yield Button(self._cancel_label, id=DUPLICATE_CANCEL_ID, variant="default")
                if self._is_batch or self._skip_all_label is not None or self._cancel_import_label is not None:
                    with Horizontal(classes="project-modal-actions duplicate-modal-cancel-actions"):
                        if self._is_batch:
                            yield Button(self._cancel_label, id=DUPLICATE_CANCEL_ID, variant="default")
                        if self._skip_all_label is not None:
                            yield Button(self._skip_all_label, id=DUPLICATE_SKIP_ALL_IMPORT_ID, variant="default")
                        if self._cancel_import_label is not None:
                            yield Button(self._cancel_import_label, id=DUPLICATE_CANCEL_IMPORT_ID)

    def on_mount(self) -> None:
        rename_input = self.query_one(f"#{DUPLICATE_RENAME_INPUT_ID}", Input)
        rename_input.focus()
        rename_input.action_end()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == DUPLICATE_REPLACE_ID:
            self.dismiss(("replace", None))
        elif event.button.id == DUPLICATE_REPLACE_ALL_ID:
            self.dismiss(self._replace_all_result)
        elif event.button.id == DUPLICATE_RENAME_ID:
            event.stop()
            self._rename()
        elif event.button.id == DUPLICATE_CANCEL_ID:
            self.dismiss(self._cancel_result)
        elif event.button.id == DUPLICATE_SKIP_ALL_IMPORT_ID:
            self.dismiss(self._skip_all_result)
        elif event.button.id == DUPLICATE_CANCEL_IMPORT_ID:
            self.dismiss(self._cancel_import_result)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == DUPLICATE_RENAME_INPUT_ID:
            event.stop()
            self._rename()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == DUPLICATE_RENAME_INPUT_ID and self._rename_error and self.is_mounted:
            self._rename_error = None
            self.query_one("#duplicate-document-details", Static).update(self._details_text())

    def _rename(self) -> None:
        field = self.query_one(f"#{DUPLICATE_RENAME_INPUT_ID}", Input)
        value = field.value.strip()
        error = document_filename_error(value)
        if error is None:
            try:
                error = self._validate_name(value) if self._validate_name else (
                    "A file with that name already exists. Choose a different name." if value.casefold() == Path(self._existing_id).name.casefold() else None)
            except (OSError, RuntimeError, ValueError):
                error = "Could not check this name. Try again."
        if error:
            self._rename_error = error
            self.query_one("#duplicate-document-details", Static).update(self._details_text())
            field.focus()
            return
        field.value = value
        self.dismiss(("rename", value))

    def action_cancel(self) -> None:
        # Escape cancels a whole batch; it must not act as the per-file Skip.
        self.dismiss(self._cancel_import_result if self._is_batch else self._cancel_result)


class DuplicateProjectModal(ModalScreen[tuple[str, str | None] | None]):
    def __init__(self, project_name: str, existing_slug: str) -> None:
        super().__init__()
        self._project_name = project_name
        self._existing_slug = existing_slug

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="duplicate-project-modal"):
                yield Static("[b]Duplicate Project[/b]", id="project-modal-title")
                yield Static(
                    f"A project folder already exists at:\n{self._existing_slug}\n\n"
                    "Replace it with the current project, rename this project, or cancel.",
                    id="duplicate-document-details",
                    markup=False,
                )
                yield Input(value=self._project_name, id=PROJECT_DUPLICATE_RENAME_INPUT_ID)
                with Horizontal(classes="project-modal-actions duplicate-modal-actions"):
                    yield Button("Replace", id=PROJECT_DUPLICATE_REPLACE_ID, variant="error")
                    yield Button("Rename", id=PROJECT_DUPLICATE_RENAME_ID, variant="warning")
                    yield Button("Cancel", id=PROJECT_DUPLICATE_CANCEL_ID)

    def on_mount(self) -> None:
        rename_input = self.query_one(f"#{PROJECT_DUPLICATE_RENAME_INPUT_ID}", Input)
        rename_input.focus()
        rename_input.action_end()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == PROJECT_DUPLICATE_RENAME_INPUT_ID:
            self._rename()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == PROJECT_DUPLICATE_REPLACE_ID:
            self.dismiss(("replace", None))
        elif event.button.id == PROJECT_DUPLICATE_RENAME_ID:
            self._rename()
        elif event.button.id == PROJECT_DUPLICATE_CANCEL_ID:
            self.dismiss(None)

    def _rename(self) -> None:
        value = self.query_one(f"#{PROJECT_DUPLICATE_RENAME_INPUT_ID}", Input).value.strip()
        self.dismiss(("rename", value or self._project_name))
