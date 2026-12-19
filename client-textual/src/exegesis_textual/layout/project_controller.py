from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import errno
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from typing import Callable, TypeVar
from uuid import uuid4

from exegesis_engine.api.app_service import ProjectRenamePublicationUncertain
from exegesis_engine.api.project_manifest import PROJECT_MANIFEST_PATH, project_manifest_text
from exegesis_textual.engine_adapter import ShellEngineAdapter

from exegesis_textual.layout.modals import (
    DEFAULT_IMPORT_CATEGORY,
    IMPORTABLE_PROJECT_CATEGORIES,
    DeleteFolderConfirmModal,
    DeleteProjectConfirmModal,
    DuplicateDocumentModal,
    DuplicateProjectModal,
    ImportProgressModal,
    NewProjectModal,
    NewProjectFolderModal,
    OpenProjectModal,
    PermanentDeleteTrashConfirmModal,
    ProjectBrowserAction,
    TrashDocumentModal,
    UpdateProjectItemModal,
)
from exegesis_textual.layout.import_session import (
    MISSING_IMPORT_SOURCE_REASON,
    ImportBatchSession,
    ImportCandidate,
    import_failure_reason,
)
from exegesis_textual.layout.trust_modals import ChoiceModal
from exegesis_textual.panes.document_pane import (
    CURRENT_DRAFT_SLUG,
    DocumentPane,
    register_document_fixture,
)
from exegesis_textual.panes.basket_pane import BasketPane
from exegesis_textual.panes.project_pane import (
    CURRENT_DRAFT_BULLETS,
    CURRENT_DRAFT_LOCATION,
    CURRENT_DRAFT_NAME,
    CURRENT_DRAFT_SUMMARY,
    PROJECT_ENTRIES,
    PROJECT_NAME,
    ProjectEntry,
    ProjectBrowserTree,
    ProjectNodeInfo,
    ProjectPane,
)
from exegesis_shared.utils.document_names import (
    DOCUMENT_CATEGORY_FOLDERS,
    DOCUMENT_CATEGORY_TYPES,
    document_category_for_label,
    document_label,
    safe_document_filename,
)
from exegesis_textual.services.imports import (
    MARKDOWN_EXTENSIONS,
    document_filename_error,
    importable_markdown_files_in_folder,
    import_source_path_error,
    is_markdown_file,
    path_has_hidden_part,
)
from exegesis_textual.services.model_settings import (
    LOCAL_OPENAI_PROVIDER,
    load_model_settings,
)
from exegesis_textual.services.project_fixtures import (
    DEFAULT_EMPTY_PROJECT_NAME,
    DEFAULT_PROJECT_DOCUMENT_IDS,
    DEFAULT_PROJECT_NAMES,
    NEW_PROJECT_CURRENT_DRAFT_CONTENT,
    NEW_PROJECT_CURRENT_DRAFT_ENTRY,
    default_project_fixture_content,
)
from exegesis_textual.services.project_security import project_envelope_identity
from exegesis_textual.services.projects import (
    CONFIDENTIALITY_CONFIDENTIAL,
    CONFIDENTIALITY_NON_CONFIDENTIAL,
    ProjectRecord,
    is_local_developer_mode,
    normalize_project_confidentiality,
    project_rename_name_error,
    resolve_model_document_folder_path,
    resolve_model_folder_creation_path,
    resolve_model_move_folder,
    safe_folder_path,
    safe_project_dir_name,
    save_textual_last_project_name,
    save_textual_projects_dir,
    textual_last_project_name,
    textual_projects_dir,
)

_ProjectRenameChoice = TypeVar("_ProjectRenameChoice")


# The single-file route reports refusals on the status line; failures (unsafe,
# missing) go through _report_import_failure on both routes.
_SINGLE_IMPORT_REFUSAL_STATUS = {
    "hidden": "Cannot import hidden files or files from hidden folders.",
    "not_markdown": "Import only supports markdown files.",
}

# A batch counts every refused source as skipped and shows it in the progress window.
_BATCH_IMPORT_SKIP_PROGRESS = {
    "unsafe": ("Failed", "Continuing import after an unsafe source."),
    "missing": ("Failed", "Continuing import after a missing file."),
    "hidden": ("Skipped non-markdown file", "Only markdown files are imported."),
    "not_markdown": ("Skipped non-markdown file", "Only markdown files are imported."),
    "already_imported": ("Skipped already imported file", "Already imported project files are skipped."),
}


def _project_update_failure_message(exc: BaseException) -> str:
    """Return fixed copy for a rename/move that did not happen; exception text can hold private paths."""
    if isinstance(exc, FileExistsError):
        return "A document already uses that name, so the item keeps its current name and location. Choose a different name and try again."
    if not isinstance(exc, OSError) or isinstance(exc, FileNotFoundError):
        return "The item could not be renamed or moved. It keeps its current name and location. Open Update Item and try again."
    causes, cause = [], exc
    while isinstance(cause, BaseException) and len(causes) < 8:
        causes.append(cause)
        cause = cause.__cause__ or cause.__context__
    codes = {getattr(error, "errno", None) for error in causes}
    if codes & {errno.ENOSPC, errno.EDQUOT}:
        advice = "Free some disk space, then try again."
    elif codes & {errno.EACCES, errno.EPERM, errno.EROFS} or any(isinstance(error, PermissionError) for error in causes):
        advice = "Check that the project folder can be written, then try again."
    else:
        advice = "Check the project storage, then try again."
    return f"The item could not be renamed or moved because the project could not be saved. It keeps its current name and location. {advice}"


# A projects-folder move waits for these shell workers to finish.
_PROJECTS_MOVE_BLOCKING_WORKER_GROUPS = frozenset(
    {"project-import", "project-opening", "project-delete", "project-removal",
     "project-removal-request", "project-security", "shutdown"}
)


@dataclass(frozen=True)
class _ReviewedProjectRemoval:
    project: ProjectRecord
    root: Path
    folder_identity: tuple[int, int]
    project_id: str
    envelope_digest: str
    adapter: ShellEngineAdapter = field(repr=False)


@dataclass(frozen=True)
class _ReviewedRenameDestination:
    root: Path
    folder_identity: tuple[int, int]
    envelope_identity: tuple[str, str] | None


@dataclass
class _ProjectsMove:
    """One "Move All Projects" attempt: what to reopen and how far it got."""

    source: Path
    selected: Path
    project_root: Path
    progress: object | None = None
    adapter: object | None = field(default=None, repr=False)
    cached_access: tuple | None = field(default=None, repr=False)
    relative: Path | None = None
    active_document: str | None = None
    activated_base: Path | None = None
    index_stopped: bool = False
    committed: bool = False
    fatal: bool = False
    error: str = ""



class ProjectControllerMixin:
    _confirmed_project_removal: _ReviewedProjectRemoval | None = None
    _confirmed_projects_move: _ProjectsMove | None = None
    # Why the last _update_project_item call failed, in copy safe to show; read by its registered executor.
    _project_update_failure: str | None = None

    def _selected_project_category(self) -> str:
        category = self.query_one(ProjectBrowserTree).selected_category()
        return category if category in IMPORTABLE_PROJECT_CATEGORIES else DEFAULT_IMPORT_CATEGORY

    def _repo_root(self) -> Path:
        return Path(__file__).resolve().parents[4]

    def _project_root_for_name(self, project_name: str) -> Path:
        if project_name == getattr(self, "_current_project_name", None) and getattr(self, "_current_project_slug", None):
            return self._projects_base_dir / str(self._current_project_slug)
        return self._projects_base_dir / self._safe_project_dir_name(project_name)

    def _project_root_for_slug(self, slug: str) -> Path:
        return self._projects_base_dir / slug

    def _project_record_for_slug(self, slug: str) -> ProjectRecord | None:
        return next((record for record in self._project_records if record.slug == slug), None)

    def _project_record_for_name(self, project_name: str) -> ProjectRecord | None:
        return next((record for record in self._project_records if record.name == project_name), None)

    def _project_slug_for_name(self, project_name: str) -> str | None:
        record = self._project_record_for_name(project_name)
        return record.slug if record is not None else None

    def _safe_project_dir_name(self, project_name: str) -> str:
        return safe_project_dir_name(project_name)

    def _empty_project_fallback_name(self) -> str:
        from exegesis_textual.services.projects import first_run_test_profile
        if first_run_test_profile(self._repo_root()):
            return DEFAULT_EMPTY_PROJECT_NAME
        return PROJECT_NAME if is_local_developer_mode() else DEFAULT_EMPTY_PROJECT_NAME

    def _has_project_directories(self) -> bool:
        try:
            return any(path.is_dir() and not path.name.startswith(".") for path in self._projects_base_dir.iterdir())
        except OSError:
            return False

    def _initial_project_name(self) -> str:
        self._refresh_project_names()
        last_project_name = textual_last_project_name(self._repo_root())
        if last_project_name in self._project_names:
            return last_project_name
        return self._project_names[0] if self._project_names else self._empty_project_fallback_name()

    def _project_manifest_path(self, project_root: Path) -> Path:
        return project_root / PROJECT_MANIFEST_PATH

    def _write_project_manifest(self, project_root: Path, project_name: str, confidentiality: str | None = None) -> None:
        manifest_path = self._project_manifest_path(project_root)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            self._project_manifest_text(project_root, project_name, confidentiality), encoding="utf-8",
        )

    def _project_manifest_text(self, project_root: Path, project_name: str, confidentiality: str | None = None) -> str:
        if confidentiality is None:
            confidentiality = self._project_confidentiality_from_root(project_root)
        return project_manifest_text(project_root, project_name, normalize_project_confidentiality(confidentiality))

    def _project_name_from_root(self, project_root: Path) -> str:
        manifest_path = self._project_manifest_path(project_root)
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            if project_root.name == self._safe_project_dir_name(PROJECT_NAME):
                return PROJECT_NAME
            return project_root.name.replace("-", " ").strip().title() or project_root.name
        name = raw.get("name")
        return name if isinstance(name, str) and name.strip() else project_root.name

    def _project_confidentiality_from_root(self, project_root: Path) -> str:
        manifest_path = self._project_manifest_path(project_root)
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return CONFIDENTIALITY_NON_CONFIDENTIAL
        return normalize_project_confidentiality(raw.get("confidentiality"))

    def _refresh_project_names(self, *, include_fallback: bool = True) -> None:
        projects_root = self._projects_base_dir
        projects_root.mkdir(parents=True, exist_ok=True)
        records = [
            ProjectRecord(self._project_name_from_root(path), path.name, self._project_confidentiality_from_root(path))
            for path in sorted(projects_root.iterdir(), key=lambda item: item.name.lower())
            if path.is_dir() and not path.name.startswith(".")
        ]
        self._project_records = records
        self._project_names = [record.name for record in records]
        if not records and include_fallback:
            self._project_names = [self._empty_project_fallback_name()]

    def _ensure_demo_project_available(self) -> None:
        from exegesis_textual.services.projects import first_run_test_profile
        if first_run_test_profile(self._repo_root()):
            return
        previous_project_name = getattr(self, "_current_project_name", None)
        previous_project_slug = getattr(self, "_current_project_slug", None)
        previous_project_root = getattr(self, "_project_root", None)
        try:
            self._current_project_name = PROJECT_NAME
            self._current_project_slug = self._safe_project_dir_name(PROJECT_NAME)
            self._project_root = self._project_root_for_name(PROJECT_NAME)
            self._ensure_default_project_documents()
        finally:
            if previous_project_name is not None:
                self._current_project_name = previous_project_name
            self._current_project_slug = previous_project_slug
            if previous_project_root is not None:
                self._project_root = previous_project_root

    def _ensure_default_project_documents(self) -> None:
        if self._current_project_name != PROJECT_NAME:
            return
        self._write_project_manifest(self._project_root, PROJECT_NAME, CONFIDENTIALITY_NON_CONFIDENTIAL)
        for entry in PROJECT_ENTRIES:
            document_id = DEFAULT_PROJECT_DOCUMENT_IDS.get(entry.slug)
            if document_id is None:
                continue
            store = self._engine_adapter.project_store
            if store is None or not store.database_only or store.project_root != self._project_root:
                raise RuntimeError("Unlock the encrypted project before initializing documents")
            store.ensure_document(document_id, default_project_fixture_content(entry.slug))

    def _map_default_project_documents(self) -> None:
        if self._current_project_name != PROJECT_NAME:
            return
        for entry in PROJECT_ENTRIES:
            document_id = DEFAULT_PROJECT_DOCUMENT_IDS.get(entry.slug)
            if document_id is None:
                continue
            content = self._engine_adapter.read_document(document_id)
            category = self._category_for_document_id(document_id) or entry.category
            register_document_fixture(
                registry=self.document_registry,
                slug=entry.slug,
                title=entry.title,
                location=document_id,
                summary=entry.summary,
                content=content,
                document_type=self._category_document_type(category),
                is_transcript=(category == "Transcripts"),
            )
            self._document_id_by_slug[entry.slug] = document_id

    def _ensure_minimal_project_documents(self) -> None:
        self._write_project_manifest(
            self._project_root,
            self._current_project_name,
            getattr(self, "_current_project_confidentiality", CONFIDENTIALITY_NON_CONFIDENTIAL),
        )
        store = self._engine_adapter.project_store
        if store is None or not store.database_only:
            raise RuntimeError("Unlock the encrypted project before initializing documents")
        store.ensure_document("drafts/current_draft.md", NEW_PROJECT_CURRENT_DRAFT_CONTENT)

    def _map_minimal_project_documents(self) -> None:
        document_id = "drafts/current_draft.md"
        content = NEW_PROJECT_CURRENT_DRAFT_CONTENT
        cached = getattr(self, "_hydrated_documents", {}).get(document_id)
        if cached is not None:
            content = cached
        else:
            content = self._engine_adapter.read_document(document_id)
        register_document_fixture(
            registry=self.document_registry,
            slug=NEW_PROJECT_CURRENT_DRAFT_ENTRY.slug,
            title=NEW_PROJECT_CURRENT_DRAFT_ENTRY.title,
            location=document_id,
            summary=NEW_PROJECT_CURRENT_DRAFT_ENTRY.summary,
            content=content,
            document_type="draft",
            is_transcript=False,
        )
        self._document_id_by_slug[NEW_PROJECT_CURRENT_DRAFT_ENTRY.slug] = document_id

    def _load_engine_project_entries(self) -> None:
        if not self.is_mounted:
            return
        if self._engine_adapter.service.state.project.current_project_id_or_path is None:
            return
        browser = self.query_one(ProjectBrowserTree)
        self._load_project_folders(browser)
        unreadable = 0
        for item in self._engine_adapter.state.project.project_items:
            if item.item_type != "document":
                continue
            if item.id in self._document_id_by_slug.values():
                continue
            category = self._category_for_document_id(item.id)
            if category is None:
                continue
            slug = self._next_dynamic_slug(self._category_slug_prefix(category))
            try:
                content = getattr(self, "_hydrated_documents", {}).get(item.id)
                if content is None:
                    content = self._engine_adapter.read_document(item.id)
            except OSError:
                unreadable += 1
                continue
            summary = f"{item.label} in {category.lower()}."
            self._document_id_by_slug[slug] = item.id
            register_document_fixture(
                registry=self.document_registry,
                slug=slug,
                title=item.label,
                location=item.id,
                summary=summary,
                content=content,
                document_type=self._category_document_type(category),
                is_transcript=(category == "Transcripts"),
            )
            browser.add_dynamic_entry(
                category=category,
                slug=slug,
                title=item.label,
                location=item.id,
                summary=summary,
                bullets=(
                    f"Category: {category}",
                    f"Location: {item.id}",
                    "Loaded from the real project folder.",
                ),
            )
        for item in self._engine_adapter.list_trash_items():
            if item.id in self._trash_id_by_slug.values():
                continue
            self._register_trash_entry(item.id, item.label, dict(item.metadata))
        if unreadable:
            noun = "document" if unreadable == 1 else "documents"
            message = f"{unreadable} project {noun} could not be read and {'is' if unreadable == 1 else 'are'} not shown."
            self._set_status(message)
            # The shell's status line is a no-op, so the warning also goes
            # through a toast the user actually sees.
            self.notify(message, severity="warning")

    def _load_project_folders(self, browser: ProjectBrowserTree) -> None:
        for category in IMPORTABLE_PROJECT_CATEGORIES:
            for folder in self._project_category_folders(category):
                if folder:
                    browser.add_folder(category=category, folder_path=folder)

    def _project_category_folders(self, category: str) -> tuple[str, ...]:
        """Merge virtual document ancestry with explicit empty folder metadata."""
        project_root = self._project_root
        prefix = self._category_folder(category)
        folders = {""}
        for document_id in self._engine_adapter.read_open_project_document_ids(project_root):
            parts = Path(document_id).parts
            if not parts or parts[0] != prefix:
                continue
            for length in range(2, len(parts)):
                folders.add(Path(*parts[1:length]).as_posix())
        category_root = project_root / prefix
        if category_root.is_dir() and not category_root.is_symlink():
            for path in category_root.rglob("*"):
                relative = path.relative_to(category_root)
                if path.is_dir() and not path.is_symlink() and not any(part.startswith(".") for part in relative.parts):
                    folders.add(relative.as_posix())
        return tuple(sorted(folders, key=lambda folder: (Path(folder).parts, folder.casefold())))

    def _register_trash_entry(
        self,
        trash_id: str,
        title: str,
        metadata: dict[str, object],
        *,
        old_source_slug: str | None = None,
    ) -> str:
        slug = self._next_dynamic_slug("trash")
        display_title = str(metadata.get("display_label") or title)
        original_id = str(metadata.get("original_id") or "")
        trashed_at = str(metadata.get("trashed_at") or "")
        content = self._read_trash_document_content_by_id(trash_id)
        document_type = self._document_type_for_document_id(original_id)
        category = self._category_for_document_id(original_id)
        folder_path = self._folder_path_for_document_id(original_id) if category is not None else ""
        self._trash_id_by_slug[slug] = trash_id
        self._trash_metadata_by_slug[slug] = dict(metadata)
        register_document_fixture(
            registry=self.document_registry,
            slug=slug,
            title=display_title,
            location=trash_id,
            summary=f"{display_title} is in the project trash. Double-select to restore or permanently delete it.",
            content=content,
            document_type=document_type,
            is_transcript=(document_type == "transcript"),
        )
        self.query_one(DocumentPane).set_document_view_status(slug, "trashed")
        self.query_one(ProjectBrowserTree).add_trash_entry(
            slug=slug,
            title=display_title,
            location=original_id,
            summary=f"{display_title} is in the project trash. Double-select to restore or permanently delete it.",
            bullets=(
                f"Trash location: {trash_id}",
            ),
            category=category,
            folder_path=folder_path,
        )
        self._rebind_basket_sources_to_trash(
            old_source_document_id=original_id or None,
            old_source_document_slug=old_source_slug,
            trash_source_document_slug=slug,
            source_title=display_title,
        )
        return slug

    def _project_title_for_slug(self, slug: str | None) -> str | None:
        if not slug:
            return None
        try:
            node = self.query_one(ProjectBrowserTree)._entry_nodes.get(slug)
        except Exception:
            node = None
        if node is not None and node.data is not None and node.data.title:
            return node.data.title
        fixture = self.document_registry.get(slug)
        if fixture is not None and fixture.title:
            return fixture.title
        return None

    # Categories, their folders and types, and the naming rule are the
    # engine's, shared through exegesis_shared.utils.document_names.
    def _category_for_document_id(self, document_id: str) -> str | None:
        return document_category_for_label(document_id)

    def _category_slug_prefix(self, category: str) -> str:
        return DOCUMENT_CATEGORY_TYPES[category]

    def _category_document_type(self, category: str) -> str:
        return self._category_slug_prefix(category)

    def _category_folder(self, category: str) -> str:
        return DOCUMENT_CATEGORY_FOLDERS[category]

    def _target_document_id(self, category: str, title: str, folder: str = "", *, allow_extensionless: bool = False) -> str:
        category_root = self._category_folder(category)
        folder_path = self._safe_folder_path(folder)
        filename = self._safe_document_filename(
            title,
            self._category_document_type(category),
            allow_extensionless=allow_extensionless,
        )
        if folder_path.parts:
            return document_label(category_root, *folder_path.parts, filename)
        return document_label(category_root, filename)

    def _target_document_path(self, category: str, title: str, folder: str = "") -> Path:
        return self._project_child_path(self._target_document_id(category, title, folder))

    def _project_document_exists(self, document_id: str) -> bool:
        self._project_child_path(document_id)
        return self._engine_adapter.document_label_exists(document_id)

    def _duplicate_name_validator(self, category: str | None, folder: str = "", *, allow_extensionless: bool = False):
        root, adapter, access = self._project_root, self._engine_adapter, getattr(self, "_unlocked_project_access", None)
        def validate(value: str) -> str | None:
            if self._project_root != root or self._engine_adapter is not adapter or getattr(self, "_unlocked_project_access", None) is not access:
                return "The project changed. Cancel and reopen this dialog."
            if category is None:
                return "Choose a valid file name."
            error = document_filename_error(value)
            if error:
                return error
            try:
                target = self._target_document_id(category, value.strip(), folder, allow_extensionless=allow_extensionless)
                if len(Path(target).name.encode("utf-8")) > 255:
                    return "Keep the file name within 255 bytes."
                if self._project_document_exists(target):
                    return "A file with that name already exists. Choose a different name."
            except (OSError, RuntimeError, ValueError):
                return "Could not check this name. Try again."
            return None
        return validate

    def _project_child_path(self, *parts: str | Path) -> Path:
        root = self._project_root.resolve()
        target = self._project_root.joinpath(*parts).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Project path escaped project root: {target}") from exc
        return target

    def _is_self_import(self, source: Path, category: str, folder: str = "") -> bool:
        target = self._target_document_path(category, source.name, folder)
        try:
            return source.resolve() == target.resolve()
        except OSError:
            return False

    def _safe_folder_path(self, folder: str | Path | None) -> Path:
        return safe_folder_path(folder)

    def _category_folder_path_exists(self, category: str, folder_path: Path) -> bool:
        if not folder_path.parts:
            return False
        return folder_path.as_posix() in self._project_category_folders(category)

    def _resolve_model_document_folder_path(self, category: str, requested_folder: object | None) -> str:
        """Resolve model-supplied folder hints without accidentally nesting the active folder."""
        return resolve_model_document_folder_path(
            requested_folder,
            category_root=self._category_folder(category),
            selected_folder=self._selected_project_folder_path(category),
            folder_exists=lambda path: self._category_folder_path_exists(category, path),
        )

    def _resolve_model_move_folder(self, category: str, requested_folder: object) -> str:
        """Resolve a move against folders already present in the source category."""
        folders = set(self._project_category_folders(category))
        return resolve_model_move_folder(requested_folder, category_root=self._category_folder(category), folders=folders)

    def _resolve_model_folder_creation_path(self, category: str, name: str, parent_folder: object | None = None) -> Path:
        return resolve_model_folder_creation_path(
            name,
            parent_folder,
            category_root=self._category_folder(category),
            selected_folder=lambda: self._selected_project_folder_path(category),
            folder_exists=lambda path: self._category_folder_path_exists(category, path),
        )

    def _folder_path_for_document_id(self, document_id: str) -> str:
        category = self._category_for_document_id(document_id)
        if category is None:
            return ""
        category_root = self._category_folder(category)
        parent = Path(document_id).parent
        if str(parent) in {"", ".", category_root}:
            return ""
        try:
            return Path(*parent.parts[1:]).as_posix()
        except TypeError:
            return ""

    def _folder_choices_for_document_id(self, document_id: str) -> tuple[str, ...]:
        category = self._category_for_document_id(document_id)
        if category is None:
            return ("",)
        folders = {*self._project_category_folders(category), self._folder_path_for_document_id(document_id)}
        return tuple(sorted(folders, key=lambda folder: (Path(folder).parts, folder.casefold())))

    def _selected_project_folder_path(self, category: str) -> str:
        browser = self.query_one(ProjectBrowserTree)
        selected_category = browser.selected_category()
        if selected_category != category:
            return ""
        folder = browser.selected_folder_path()
        category_root = self._category_folder(category)
        if folder == category_root:
            return ""
        if folder.startswith(f"{category_root}/"):
            return folder[len(category_root) + 1 :]
        return folder

    def _safe_document_filename(self, title: str, default_stem: str = "document", *, allow_extensionless: bool = False) -> str:
        return safe_document_filename(title, default_stem=default_stem, allow_extensionless=allow_extensionless)

    def _current_project_is_confidential(self) -> bool:
        settings = load_model_settings(self._repo_root())
        return settings.provider == LOCAL_OPENAI_PROVIDER and settings.local_endpoint_configured()

    def _handle_new_project_result(self, result: tuple[str, str] | str | None) -> None:
        if result is None:
            return
        if isinstance(result, tuple):
            name, confidentiality = result
        else:
            name = result
            confidentiality = CONFIDENTIALITY_NON_CONFIDENTIAL
        project_name = name.strip() or DEFAULT_EMPTY_PROJECT_NAME
        self._remove_initial_placeholder_project_root()
        project_slug = self._dedupe_project_folder_slug(project_name)
        self._prompt_for_initial_project = False
        self._switch_project(project_name, created=True, project_slug=project_slug, confidentiality=confidentiality)

    def _remove_initial_placeholder_project_root(self) -> None:
        placeholder = getattr(self, "_initial_placeholder_project_root", None)
        if placeholder is None:
            return
        self._initial_placeholder_project_root = None
        placeholder = Path(placeholder)
        if placeholder.name != self._safe_project_dir_name(DEFAULT_EMPTY_PROJECT_NAME):
            return
        try:
            placeholder.relative_to(self._projects_base_dir)
        except ValueError:
            return
        if not placeholder.exists():
            return
        try:
            shutil.rmtree(placeholder)
        except OSError:
            return

    def _handle_open_project_result(self, result: ProjectBrowserAction | str | None) -> None:
        if result is None:
            return
        self._refresh_project_names()
        if isinstance(result, tuple):
            action, slug_or_name = result
            record = self._project_record_for_slug(slug_or_name)
            if record is None:
                record = self._project_record_for_name(slug_or_name)
        else:
            action, slug_or_name = "open", result
            record = self._project_record_for_name(slug_or_name)
        if record is None:
            self._set_status(f"Project is not available in the Exegesis project folder: {slug_or_name}")
            return
        if action == "open":
            self._switch_project(record.name, created=False, project_slug=record.slug)
        elif action == "delete":
            async def request_removal() -> None:
                result = await self.dispatch_app_action("delete_project", {"project_slug": record.slug}, source="button")
                if result.status != "completed":
                    self._set_status(result.message)
                    self.notify(result.message, severity="warning")
                    self._open_project_browser_after_project_delete()
            self.run_worker(request_removal(), group="project-removal-request", exclusive=True)

    def _handle_import_result(self, result: tuple[object, ...] | None) -> None:
        if result is None:
            return
        path_payload, category, mode, source_root = self._parse_import_result(result)
        destination_folder = self._selected_project_folder_path(category)
        if isinstance(path_payload, str):
            self.run_worker(
                self._import_project_document(Path(path_payload), category=category, destination_folder=destination_folder),
                thread=False,
                exclusive=False,
                group="project-import",
            )
            return
        path_texts = path_payload
        self.run_worker(
            self._run_bulk_import(
                [Path(str(path_text)) for path_text in path_texts],
                category=category,
                destination_folder=destination_folder,
                mode=mode,
                source_root=source_root,
            ),
            thread=False,
            exclusive=False,
            group="project-import",
        )

    def _parse_import_result(self, result: tuple[object, ...]) -> tuple[object, str, str, Path | None]:
        path_payload = result[0]
        category = str(result[1]) if len(result) > 1 else DEFAULT_IMPORT_CATEGORY
        mode = str(result[2]) if len(result) > 2 and result[2] is not None else "selected"
        source_root = Path(str(result[3])).expanduser() if len(result) > 3 and result[3] else None
        return path_payload, category, mode, source_root

    async def _run_bulk_import(
        self,
        paths: list[Path],
        *,
        category: str,
        destination_folder: str = "",
        mode: str = "selected",
        source_root: Path | None = None,
    ) -> None:
        progress_modal = ImportProgressModal(total=len(paths), category=category)
        await self.push_screen(progress_modal)
        await self._import_project_documents(
            paths,
            category=category,
            destination_folder=destination_folder,
            mode=mode,
            source_root=source_root,
            progress_modal=progress_modal,
        )

    def _count_import_conflicts(self, paths: list[Path], category: str, destination_folder: str, mode: str, source_root: Path | None) -> set[int]:
        conflicts = set()
        for index, path in enumerate(paths):
            candidate = self._preflight_import_candidate(path, category, destination_folder, mode=mode, source_root=source_root)
            if candidate.status == "ready" and self._project_document_exists(candidate.target_id):
                conflicts.add(index)
        return conflicts

    def _handle_projects_directory_result(self, projects_dir: Path | None, *, expected_source: Path | None = None) -> None:
        if projects_dir is None or self._locking_project:
            return
        if expected_source is not None and expected_source != self._projects_base_dir:
            self._set_status("The projects folder changed. Open the chooser again.")
            return
        source = self._projects_base_dir.resolve()
        destination = projects_dir.expanduser().resolve()
        if destination == source:
            self._set_status("This is already your projects folder.")
            return
        move = _ProjectsMove(source, destination, self._project_root,
            adapter=self._engine_adapter, cached_access=getattr(self, "_unlocked_project_access", None))
        self._projects_relocation_worker = self.run_worker(
            self._review_projects_move(move), group="project-relocation", exclusive=True)

    def _projects_move_is_current(self, move: _ProjectsMove) -> bool:
        return (
            self._projects_base_dir.resolve() == move.source
            and self._project_root == move.project_root
            and self._engine_adapter is move.adapter
            and getattr(self, "_unlocked_project_access", None) is move.cached_access
        )

    async def _review_projects_move(self, move: _ProjectsMove) -> None:
        if self._locking_project or not self._projects_move_is_current(move):
            return
        refusal = self._projects_move_refusal()
        if refusal is not None:
            self.notify(refusal, severity="warning")
            return
        self._locking_project = True
        try:
            confirmed = await self._confirm_projects_move(move)
        finally:
            self._locking_project = False
        if not confirmed:
            return
        self._confirmed_projects_move = move
        try:
            result = await self.dispatch_app_action(
                "change_projects_directory", {"_reviewed_projects_move": move}, source="button", confirmed=True
            )
        finally:
            if self._confirmed_projects_move is move:
                self._confirmed_projects_move = None
        if result.status == "refused":
            self._set_status(result.message)

    def _consume_projects_move_confirmation(self, move: object) -> bool:
        if not isinstance(move, _ProjectsMove) or move is not self._confirmed_projects_move:
            return False
        self._confirmed_projects_move = None
        return self._projects_move_is_current(move)

    async def _relocate_projects_directory(self, move: _ProjectsMove, *, source: str) -> bool:
        from exegesis_textual.layout.trust_modals import ProjectMoveProgressModal
        from exegesis_textual.services.project_relocation import RelocationRecoveryRequired, validate_relocation_destination
        self._locking_project = True
        body = self.query_one("#shell-body")
        try:
            await self._trust_io(validate_relocation_destination, move.source, move.selected)
            body.disabled = True
            move.progress = ProjectMoveProgressModal("Moving Projects", "Saving and preparing your projects...", ())
            await self.push_screen(move.progress)
            move.index_stopped = True
            if not await self._quiesce_project_workspace(wait_for_index_polling=True):
                raise OSError("Unsaved edits could not be saved. No projects were moved.")
            self._prepare_projects_move(move)
            try:
                retained = await self._trust_io(self._move_projects_with_reopen, move, source=source)
            finally:
                if move.committed:
                    self._adopt_moved_projects_root(move)
            self._adopt_moved_projects(move, retained)
        except RelocationRecoveryRequired:
            move.fatal = True
            self._project_ready = False
            move.error = "Both project folders were preserved, but the saved location could not be restored reliably. Quit and restart Exegesis before editing. No copies were overwritten."
        except Exception:
            self._set_projects_move_failure(move)
        finally:
            if move.progress is not None and self.screen is move.progress:
                await self.pop_screen()
            self._locking_project = False
            body.disabled = move.fatal or not self._project_ready
            if move.index_stopped and self._project_ready and not self._shutting_down:
                self._start_project_indexing()
        await self._report_projects_move(move)
        return not move.error

    def _projects_move_refusal(self) -> str | None:
        """Why the projects folder cannot move right now, or None when it can."""
        from exegesis_textual.workflow.workflow_pane import HistoryActionRequestEntry, WorkflowPane
        if any(w.is_running and w.node is self and w.group in _PROJECTS_MOVE_BLOCKING_WORKER_GROUPS for w in self.workers):
            return "Finish the current project operation before moving projects."
        workflow = self.query_one(WorkflowPane)
        chats = [workflow.chats[slug] for slug in workflow._open_tabs]
        if any(c.generating or c.pending_patch_id or any(isinstance(e, HistoryActionRequestEntry) for e in c.history_entries) for c in chats):
            return "Finish or cancel notebook requests and proposals before moving projects."
        return None

    async def _confirm_projects_move(self, move: _ProjectsMove) -> bool:
        choice = await self.push_screen_wait(ChoiceModal("Move All Projects",
            f"Move every project, including encrypted history, trash and hidden project data, from:\n{move.source}\n\nTo:\n{move.selected}\n\nNothing is overwritten. Originals are kept until the move is verified.",
            (("move", "Move Projects"), ("cancel", "Cancel")), button_variants={"move": "warning", "cancel": "default"}))
        return choice == "move"

    def _prepare_projects_move(self, move: _ProjectsMove) -> None:
        pane = self.query_one(DocumentPane)
        move.active_document = self._document_id_by_slug.get(pane.active_document.slug) if pane.active_document else None
        if move.adapter.has_open_project:
            move.relative = self._project_root.resolve().relative_to(move.source)

    def _move_projects_with_reopen(self, move: _ProjectsMove, *, source: str) -> Path | None:
        """Run the copy and its authenticated reopen callbacks in the same worker."""
        from exegesis_textual.services.project_relocation import RelocationRecoveryRequired, relocate_projects
        from contextlib import nullcontext

        with move.adapter.confirmation_context(True, source, source):
            scope = (move.adapter.relocate_project_reopener(move.source, move.selected)
                     if move.relative is not None else nullcontext())
            with scope as reopen:
                def activate(base: Path) -> None:
                    if reopen is None:
                        return
                    if base not in (move.source, move.selected):
                        raise PermissionError("The workspace folder was not approved for this move.")
                    reopen(base == move.source)
                    if move.active_document:
                        move.adapter.open_document(move.active_document)
                    move.activated_base = base

                try:
                    retained = relocate_projects(move.source, move.selected,
                        activate=activate, persist=self._persist_projects_dir,
                        progress=lambda message: self._show_projects_move_progress(move, message))
                except RelocationRecoveryRequired:
                    raise
                except Exception:
                    if reopen is not None and move.activated_base != move.source:
                        try:
                            activate(move.source)
                        except Exception as recovery:
                            raise RelocationRecoveryRequired("The original project could not be reopened.") from recovery
                    raise
                move.committed = True
                if reopen is not None:
                    reopen.complete()
                return retained

    def _persist_projects_dir(self, base: Path) -> None:
        from exegesis_textual.services.project_relocation import sync_directory
        from exegesis_textual.services.projects import textual_settings_path
        save_textual_projects_dir(base, self._repo_root())
        sync_directory(textual_settings_path(self._repo_root()).parent)

    def _show_projects_move_progress(self, move: _ProjectsMove, message: str) -> None:
        self.call_from_thread(lambda: move.progress.query_one("#trust-message").update(message))

    def _adopt_moved_projects_root(self, move: _ProjectsMove) -> None:
        """Keep shell state pointed at the committed folder even on audit failure."""
        self._projects_base_dir = move.selected
        if move.relative is not None:
            self._project_root = move.selected / move.relative
            if move.cached_access:
                self._unlocked_project_access = (self._project_root, move.cached_access[1])

    def _adopt_moved_projects(self, move: _ProjectsMove, retained: Path | None) -> None:
        """Refresh the shell after a committed project move."""
        if os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR"):
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = str(move.selected)
        self._refresh_project_names(include_fallback=False)
        self._sync_footer_bar()
        self._set_status("Moved all projects. An old recovery copy needs cleanup." if retained else "Moved all projects to the new folder.")
        if retained:
            self.notify(f"Projects moved successfully. Old recovery files may remain at {retained}.", severity="warning", timeout=15)

    def _set_projects_move_failure(self, move: _ProjectsMove) -> None:
        """Set the failure message and, before commit, make sure the original project is open again."""
        move.error = "Projects could not be moved. The originals were kept. Check that the destination is empty, outside the current folder, writable, and has enough space. Unsaved edits remain open if saving failed."
        if move.committed:
            move.fatal = True
            self._project_ready = False
            move.error = "The verified projects were moved, but the workspace could not be refreshed. Quit and restart Exegesis to reopen the saved new location."

    async def _report_projects_move(self, move: _ProjectsMove) -> None:
        if move.fatal:
            await self.push_screen_wait(ChoiceModal("Project Move Needs Recovery", move.error, (("quit", "Quit"),),
                                                    button_variants={"quit": "warning"}))
            self.exit()
        elif move.error:
            failure = ChoiceModal("Project Move Failed", move.error, (("ok", "OK"),))
            failure.add_class("operation-failed")
            await self.push_screen(failure)
        elif not self._project_ready:
            await self.action_open_project_browser()

    async def _quiesce_project_workspace(self, *, wait_for_index_polling: bool = False) -> bool:
        """Stop indexing and flush edits and the notebook before the project folder moves.

        Waits for index initialization, optionally for an in-flight index poll,
        closes the index runtime, drains pending trust I/O, saves dirty
        documents and persists the notebook. Returns False, without persisting
        the notebook, when an edit could not be saved; the caller must then
        leave the project where it is.
        """
        import asyncio
        pending = [w for w in self.workers if w.node is self and w.group == "index-initialization"]
        if pending:
            await asyncio.gather(*(w.wait() for w in pending), return_exceptions=True)
        if wait_for_index_polling:
            while self._index_polling:
                await asyncio.sleep(0.05)
        if self._index_runtime is not None:
            await self._trust_io(self._index_runtime.close)
            self._index_runtime = None
        if self._trust_io_tasks:
            await asyncio.gather(*self._trust_io_tasks)
        self._save_dirty_documents()
        if self._dirty_document_slugs:
            return False
        await self._persist_notebook()
        return True

    def _handle_active_project_rename_result(self, result: str | None) -> None:
        if result is None:
            return
        new_name = result.strip()
        if not new_name or new_name == self._current_project_name:
            return
        self._rename_active_project(new_name)

    def _bind_project_rename_callback(
        self, callback: Callable[[_ProjectRenameChoice | None], None],
    ) -> Callable[[_ProjectRenameChoice | None], None]:
        root, adapter = self._project_root, self._engine_adapter

        def finish(result: _ProjectRenameChoice | None) -> None:
            if result is not None and (self._project_root != root or self._engine_adapter is not adapter):
                self._set_status("The reviewed project changed. Open Rename Project again.")
                return
            callback(result)

        return finish

    def _handle_duplicate_project_rename_result(
        self,
        requested_name: str,
        reviewed_replacement: _ReviewedRenameDestination | None,
        result: tuple[str, str | None] | None,
    ) -> None:
        if result is None:
            self._set_status("Project rename cancelled.")
            return
        action, replacement_name = result
        if action == "replace":
            if reviewed_replacement is None:
                self._set_status("The replacement folder could not be reviewed. Open Rename Project again.")
                return
            self._rename_active_project(requested_name, reviewed_replacement=reviewed_replacement)
            return
        if action == "rename":
            next_name = (replacement_name or requested_name).strip()
            if not next_name:
                self._set_status("Project rename cancelled.")
                return
            self._rename_active_project(next_name)

    def _rename_active_project(self, new_name: str, *,
                               reviewed_replacement: _ReviewedRenameDestination | None = None) -> None:
        root, adapter = self._project_root, self._engine_adapter
        payload: dict[str, object] = {"name": new_name, "_reviewed_project": str(root)}
        if reviewed_replacement is not None:
            payload.update(duplicate_action="replace", _reviewed_rename_destination=reviewed_replacement)

        async def submit() -> None:
            if self._engine_adapter is not adapter:
                self._set_status("The reviewed project changed. Open Rename Project again.")
                return
            result = await self.dispatch_app_action("rename_project", payload, source="user_ui", confirmed=True)
            if result.status == "pending_confirmation" and result.card and result.card.get("action_id") == "rename_project":
                self._prompt_project_rename_conflict(new_name, self._project_root_for_name(new_name))
            elif result.status != "completed":
                self._set_status(result.message)

        self.run_worker(submit(), group="project-relocation", exclusive=True)

    async def _rename_project_when_quiet(self, new_name: str, *, replace_existing: bool,
                                        reviewed_replacement: object = None,
                                        allow_conflict_modal: bool = True) -> bool:
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        if self._locking_project or any(chat.generating for pane in self.query(WorkflowPane) for chat in pane.chats.values()):
            self.notify("Stop the active notebook request before renaming the project.", severity="warning")
            return False
        if any(w.is_running and w.group in {"project-import", "project-opening", "project-delete", "project-removal"} for w in self.workers):
            return False
        self._locking_project = True
        try:
            if not await self._quiesce_project_workspace():
                return False
            if replace_existing and not self._project_rename_replacement_is_current(
                self._project_root_for_name(new_name), reviewed_replacement,
            ):
                return False
            return self._rename_active_project_now(new_name, replace_existing=replace_existing,
                allow_conflict_modal=allow_conflict_modal)
        finally:
            self._locking_project = False
            if self._project_ready and not self._shutting_down and list(self.query("#shell-footer-indexing")):
                self._start_project_indexing()

    def _rename_active_project_now(self, new_name: str, *, replace_existing: bool, allow_conflict_modal: bool = True) -> bool:
        from exegesis_textual.services.project_relocation import same_project_folder
        if project_rename_name_error(new_name) is not None:
            return False
        old_root = self._project_root
        new_root = self._project_root_for_name(new_name)
        if old_root.is_symlink() or new_root.is_symlink():
            return False
        if not self._engine_adapter.has_open_project:
            self._set_status("Unlock the project before renaming it.")
            return False
        if same_project_folder(old_root, new_root):
            self._rename_project_in_place(old_root, new_name)
            return True
        if new_root.exists() and not replace_existing:
            if allow_conflict_modal:
                self._prompt_project_rename_conflict(new_name, new_root)
            return False
        return self._move_active_project_folder(old_root, new_root, new_name, replace_existing=replace_existing)

    def _rename_project_in_place(self, project_root: Path, new_name: str) -> None:
        """Rename a project whose folder name does not change: only the name records move."""
        self._engine_adapter.rename_project_in_place(project_root, new_name)
        self._current_project_name = new_name
        self.query_one(ProjectPane).set_project_name(new_name)
        self._refresh_project_names()
        save_textual_last_project_name(new_name, self._repo_root())
        self._set_status(f"Renamed project to {new_name}.")

    @staticmethod
    def _review_project_rename_destination(root: Path) -> _ReviewedRenameDestination | None:
        try:
            folder = root.lstat()
            if not stat.S_ISDIR(folder.st_mode):
                return None
            envelope = project_envelope_identity(root)
        except (OSError, ValueError):
            return None
        return _ReviewedRenameDestination(root, (folder.st_dev, folder.st_ino), envelope)

    def _project_rename_replacement_is_current(self, root: Path, reviewed: object) -> bool:
        return isinstance(reviewed, _ReviewedRenameDestination) and reviewed == self._review_project_rename_destination(root)

    def _prompt_project_rename_conflict(self, new_name: str, new_root: Path) -> None:
        reviewed = self._review_project_rename_destination(new_root)
        self.push_screen(
            DuplicateProjectModal(new_name, new_root.name),
            callback=self._bind_project_rename_callback(
                lambda duplicate_result: self._handle_duplicate_project_rename_result(new_name, reviewed, duplicate_result),
            ),
        )
        self._set_status(f"Rename conflict: {new_root.name} already exists.")

    def _move_active_project_folder(self, old_root: Path, new_root: Path, new_name: str, *,
                                    replace_existing: bool) -> bool:
        """Run the folder transaction in services.project_relocation and report its outcome."""
        from exegesis_textual.services.project_relocation import RenameRecoveryRequired, rename_project_folder
        adapter = self._engine_adapter
        active_document = adapter.state.document.current_document_id
        self._save_dirty_documents()

        def restore_workspace_view() -> None:
            if active_document:
                adapter.open_document(active_document)

        activated = False

        try:
            with adapter.rename_confirmed_project_folder(old_root, new_root, new_name) as finish:
                def activate(_root: Path) -> None:
                    nonlocal activated
                    try:
                        finish(False, restore_workspace_view)
                    except ProjectRenamePublicationUncertain as error:
                        raise RenameRecoveryRequired("The moved project needs rename recovery.") from error
                    activated = True

                def restore(_root: Path) -> None:
                    finish(True, restore_workspace_view)

                retained = rename_project_folder(old_root, new_root, activate=activate, restore=restore)
        except RenameRecoveryRequired:
            self._project_ready = False
            self.query_one("#shell-body").disabled = True
            self._set_status("Project rename could not finish. Preserved folders require recovery; no replacement backup was deleted.")
            return False
        except Exception:
            if activated:
                self._finish_project_folder_rename(
                    old_root, new_root, new_name, replace_existing=replace_existing
                )
                raise
            self._set_status("Project rename failed; original folders were restored.")
            return False
        if retained is not None:
            self._set_status("Project renamed; the replaced folder remains in a hidden recovery backup.")
        self._finish_project_folder_rename(old_root, new_root, new_name, replace_existing=replace_existing)
        return True

    def _finish_project_folder_rename(self, old_root: Path, new_root: Path, new_name: str, *,
                                      replace_existing: bool) -> None:
        replaced = " Replaced the existing project folder." if replace_existing else ""
        self._current_project_name = new_name
        self._current_project_slug = new_root.name
        self._project_root = new_root
        cached = getattr(self, "_unlocked_project_access", None)
        if cached and cached[0] == old_root:
            self._unlocked_project_access = (new_root, cached[1])
        self.query_one(ProjectPane).set_project_name(new_name)
        self._refresh_project_names()
        save_textual_last_project_name(new_name, self._repo_root())
        self._set_status(f"Renamed project to {new_name}.{replaced}")

    def _open_project_browser_after_project_delete(self) -> None:
        self._refresh_project_names(include_fallback=False)
        if self._project_records:
            self.push_screen(OpenProjectModal(
                self._project_records,
                active_project_slug=self._current_project_slug if self._project_ready else None,
            ), callback=self._handle_open_project_result)
        else:
            self.push_screen(NewProjectModal(), callback=self._handle_new_project_result)

    def _handle_duplicate_batch_import_result(
        self,
        paths: list[Path],
        category: str,
        index: int,
        result: tuple[str, str | None] | None,
        progress_modal: ImportProgressModal | None = None,
        imported_count: int = 0,
        skipped_count: int = 0,
        destination_folder: str = "",
        mode: str = "selected",
        source_root: Path | None = None,
        replace_all_duplicates: bool = False,
        skip_all_duplicates: bool = False,
    ) -> None:
        """Resume a batch from the user's duplicate decision.

        The arguments are the continuation ImportBatchSession.decision_args
        builds when the batch prompt opens; this rebuilds the session from them.
        """
        session = ImportBatchSession(
            paths,
            category,
            destination_folder,
            mode,
            source_root,
            progress_modal,
            imported=imported_count,
            skipped=skipped_count,
            replace_all=replace_all_duplicates,
            skip_all=skip_all_duplicates,
        )
        self._resume_import_after_duplicate(session, index, result)

    def _resume_import_after_duplicate(
        self,
        session: ImportBatchSession,
        index: int,
        result: tuple[str, str | None] | None,
        *,
        standalone: bool = False,
    ) -> None:
        """Apply a duplicate decision for single-file and batch imports alike.

        Closing the prompt cancels and Cancel import stops the run. Any other
        choice starts a new import worker at the conflicting file: the
        single-file route re-enters _import_project_document with the chosen
        action, a batch re-enters _import_project_documents at ``index``.
        """
        if result is None:
            self._finish_import_progress(session.progress_modal, "Import cancelled.")
            self._set_status("Import cancelled.")
            return
        action, new_title = result
        if action == "cancel_import":
            self._stop_import_batch(session, index)
            return
        if standalone:
            resumed = self._import_project_document(
                session.paths[index],
                category=session.category,
                destination_folder=session.destination_folder,
                duplicate_action=action,
                duplicate_title=new_title,
            )
        else:
            resumed = self._import_project_documents(session.paths, **session.resume_kwargs(index, result))
        self.run_worker(resumed, thread=False, exclusive=False, group="project-import")

    def _stop_import_batch(self, session: ImportBatchSession, index: int) -> None:
        """End an import early at ``index``, keeping every file already committed."""
        message = self._import_result_message(session.imported, session.category, session.skipped, session.progress_modal, stopped=True)
        session.report("Import stopped.", index, message)
        self._finish_import_progress(session.progress_modal, message)
        self._set_status(message)

    def _import_result_message(self, imported: int, category: str, skipped: int, progress: ImportProgressModal | None, *, stopped: bool = False) -> str:
        failed = len(progress.failures) if progress is not None else 0
        message = ("Import stopped. " if stopped else "") + f"Imported {imported} markdown files into {category}."
        if failed:
            message += f" Failed {failed}."
        if skipped > failed:
            message += f" Skipped {skipped - failed}."
        return message

    def _finish_import_progress(self, progress_modal: ImportProgressModal | None, message: str) -> None:
        if progress_modal is None:
            return
        progress_modal.complete(message)
        if self.screen is progress_modal:
            self.pop_screen()
        if progress_modal.failures:
            notice = ChoiceModal("Import Stopped with Errors" if progress_modal.cancel_requested else "Import Finished with Errors",
                progress_modal.failure_message(), (("ok", "OK"),))
            notice.add_class("operation-failed")
            self.push_screen(notice)

    def _report_import_failure(self, filename: str, reason: str, progress_modal: ImportProgressModal | None) -> None:
        self._set_status(f"Could not import {filename}. {reason}")
        if progress_modal is not None:
            progress_modal.record_failure(filename, reason)
        else:
            notice = ChoiceModal("Import Failed", f"{filename}\n{reason}", (("ok", "OK"),))
            notice.add_class("operation-failed")
            self.push_screen(notice)

    def _dedupe_project_folder_slug(self, raw_name: str) -> str:
        base = self._safe_project_dir_name(raw_name.strip() or DEFAULT_EMPTY_PROJECT_NAME)
        self._refresh_project_names()
        if not self._project_root_for_slug(base).exists():
            return base
        index = 2
        while self._project_root_for_slug(f"{base}-{index}").exists():
            index += 1
        return f"{base}-{index}"

    def _switch_project(
        self,
        project_name: str,
        *,
        created: bool,
        project_slug: str | None = None,
        confidentiality: str | None = None,
        engine_adapter=None,
        document_contents=None,
    ) -> None:
        if engine_adapter is None:
            self._request_project_switch(project_name, created=created, project_slug=project_slug, confidentiality=confidentiality)
            return
        self._save_dirty_documents()
        if self._engine_adapter is not engine_adapter:
            self._engine_adapter.service.close()
        self._engine_adapter = engine_adapter
        self._hydrated_documents = dict(document_contents or {})
        from exegesis_textual.engine_adapter import ShellEngineRewriteAdapter
        self._rewrite_adapter = ShellEngineRewriteAdapter(engine_adapter)
        self._current_project_name = project_name
        self._current_project_slug = project_slug or self._project_slug_for_name(project_name)
        self._project_root = self._project_root_for_name(project_name)
        self._current_project_confidentiality = normalize_project_confidentiality(
            confidentiality if confidentiality is not None else self._project_confidentiality_from_root(self._project_root)
        )
        self._document_id_by_slug.clear()
        self._trash_id_by_slug.clear()
        self._trash_metadata_by_slug.clear()
        self._dirty_document_slugs.clear()
        if self._current_project_name == PROJECT_NAME:
            self._ensure_default_project_documents()
            self._map_default_project_documents()
            self.query_one(ProjectPane).reset_project_entries(PROJECT_ENTRIES)
        else:
            self._ensure_minimal_project_documents()
            self._map_minimal_project_documents()
            self.query_one(ProjectPane).reset_project_entries((NEW_PROJECT_CURRENT_DRAFT_ENTRY,))
        self._rewrite_adapter.set_document_mapping(self._document_id_by_slug)
        self.query_one(BasketPane).clear_entries()
        self._refresh_notebook_context_meter()
        self._project_document_reset_worker = self.run_worker(
            self.query_one(DocumentPane).reset_for_project(),
            name="project-document-reset",
            group="project",
            exclusive=True,
        )
        self.query_one(ProjectPane).set_project_name(project_name)
        self._refresh_project_names()
        save_textual_last_project_name(project_name, self._repo_root())
        verb = "Created" if created else "Opened"
        self._sync_footer_bar()
        self._set_status(f"{verb} project: {project_name}")
        self._show_subject(
            project_name,
            "Active project.",
            (
                f"Project name: {project_name}",
                "Documents are available from the project rail.",
                "Notebook actions use the active document and basket context.",
            ),
            None,
        )
        self._load_engine_project_entries()

    def _review_project_removal(self, project: ProjectRecord) -> _ReviewedProjectRemoval | None:
        root = self._project_root_for_slug(project.slug)
        if not self._project_ready or self._project_root != root or self._current_project_slug != project.slug:
            return None
        adapter = self._engine_adapter
        try:
            folder = root.lstat()
            if not stat.S_ISDIR(folder.st_mode) or root.parent.resolve() != self._projects_base_dir.resolve():
                return None
            envelope_identity = project_envelope_identity(root)
            if envelope_identity is None or adapter.project_id() != envelope_identity[0]:
                return None
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            return None
        project_id, envelope_digest = envelope_identity
        return _ReviewedProjectRemoval(project, root, (folder.st_dev, folder.st_ino), project_id, envelope_digest, adapter)

    def _project_removal_is_current(self, reviewed: object) -> bool:
        return isinstance(reviewed, _ReviewedProjectRemoval) and self._review_project_removal(reviewed.project) == reviewed

    def _consume_project_removal_confirmation(self, reviewed: object) -> bool:
        if reviewed is None or reviewed is not self._confirmed_project_removal:
            return False
        self._confirmed_project_removal = None
        return self._project_removal_is_current(reviewed)

    async def _confirm_project_removal(self, reviewed: _ReviewedProjectRemoval, *, from_browser: bool) -> None:
        if not await self.push_screen_wait(DeleteProjectConfirmModal(reviewed.project)):
            self._set_status(f"Kept project: {reviewed.project.name}.")
            if from_browser:
                self._open_project_browser_after_project_delete()
            return
        self._confirmed_project_removal = reviewed
        try:
            result = await self.dispatch_app_action(
                "delete_project", {"_reviewed_removal": reviewed}, source="button", confirmed=True
            )
        finally:
            if self._confirmed_project_removal is reviewed:
                self._confirmed_project_removal = None
        if result.status == "refused":
            self._set_status(result.message)
            if from_browser:
                self._open_project_browser_after_project_delete()

    async def _delete_project(self, reviewed: _ReviewedProjectRemoval, *, source: str) -> bool:
        if self._locking_project or not self._project_removal_is_current(reviewed):
            return False
        root = reviewed.root
        active_adapter = reviewed.adapter
        retained = False
        audit_complete = False
        request_id = str(uuid4())

        def record_removal(*, failed: bool = False) -> None:
            if not self._project_removal_is_current(reviewed):
                raise ValueError("The reviewed project changed before its removal could be recorded.")
            active_adapter.service.record_client_project_removal(
                reviewed.project_id, request_id, source=source, confirmed=True, failed=failed,
            )

        self._locking_project = True
        try:
            self.query_one("#shell-body").disabled = True
            self.query_one("#shell-body").display = False
            await self._trust_io(record_removal)
            await self._settle_project_workers()
            if not self._project_removal_is_current(reviewed):
                raise ValueError("The reviewed project changed before it could be retained.")
            self._save_dirty_documents()
            if self._dirty_document_slugs:
                raise RuntimeError("Project removal requires saved edits")
            await self._persist_notebook()

            def retain_project():
                nonlocal retained, audit_complete
                if not self._project_removal_is_current(reviewed):
                    raise ValueError("The reviewed project folder changed before it could be retained.")
                archive = self._projects_base_dir / ".removed-projects"
                if archive.is_symlink():
                    raise ValueError("Removed-project storage must not be a symlink")
                archive.mkdir(mode=0o700, exist_ok=True)
                if archive.is_symlink() or archive.resolve().parent != self._projects_base_dir.resolve():
                    raise ValueError("Removed-project storage is outside project storage")
                destination = archive / uuid4().hex
                if destination.exists() or destination.is_symlink():
                    raise FileExistsError("Removed-project destination already exists")
                with active_adapter.service.prepare_client_project_removal_completion(
                    root, destination, reviewed.folder_identity, reviewed.project_id, request_id, source=source,
                ) as complete:
                    # The native move retains the encrypted database and envelopes.
                    root.rename(destination)
                    retained = True
                    complete()
                    audit_complete = True

            try:
                await self._trust_io(retain_project)
            finally:
                # Trust I/O settles the relocation before propagating cancellation.
                if retained:
                    try:
                        await self._clear_locked_project()
                    finally:
                        self._current_project_name = DEFAULT_EMPTY_PROJECT_NAME
                        self._current_project_slug = None
                        self._project_root = self._project_root_for_name(DEFAULT_EMPTY_PROJECT_NAME)
                        self._set_index_indicator("No Index", "index-no-index")
            self.notify(f"Removed project: {reviewed.project.name}. Encrypted data retained.")
            return True
        except (OSError, RuntimeError, ValueError):
            if retained:
                message = ("Project removed and encrypted data retained. Restart Exegesis to clear the workspace."
                    if audit_complete else "Project removed and encrypted data retained. The removal audit is incomplete.")
                self.notify(message, severity="warning")
                return True
            try:
                await self._trust_io(record_removal, failed=True)
            except (OSError, RuntimeError, ValueError):
                self._set_status("The removal attempt could not be recorded in the project audit.")
            self.notify("Project could not be removed. Data was preserved; check storage and retry.", severity="error")
            return False
        finally:
            self._locking_project = False
            if (not retained and self._index_runtime is None and not self._shutting_down
                    and self._project_removal_is_current(reviewed)):
                self._start_project_indexing()
            self._sync_workspace_availability()
            self._open_project_browser_after_project_delete()

    def _selected_trash_slug(self) -> str | None:
        selected = self.query_one(ProjectBrowserTree).selected_entry_info()
        if selected is None or selected.kind != "trash_entry" or selected.slug is None:
            return None
        return selected.slug

    def _selected_trash_slugs(self) -> tuple[str, ...]:
        browser = self.query_one(ProjectBrowserTree)
        marked = tuple(info.slug for info in browser.marked_entry_infos(kinds={"trash_entry"}) if info.slug is not None)
        if marked:
            return marked
        selected = self._selected_trash_slug()
        if selected is not None:
            return (selected,)
        descendants = browser.selected_container_entry_infos(kinds={"trash_entry"})
        return tuple(info.slug for info in descendants if info.slug is not None)

    def _handle_trash_document_result(self, slug: str, result: str | None) -> None:
        if result is None:
            return
        trash_id = self._trash_id_by_slug.get(slug)
        if trash_id is None:
            self._set_status("Trash item is no longer available.")
            return
        if result == "restore":
            try:
                item = self._engine_adapter.restore_trash_document(trash_id)
                content = self._engine_adapter.read_document(item.id)
            except (FileExistsError, FileNotFoundError, RuntimeError, ValueError, OSError) as exc:
                self._set_status(f"Could not restore trash item: {exc}")
                return
            self._finish_restored_trash_item(slug, item, content)
            return
        if result == "permanent_delete":
            self._confirm_permanent_delete_trash_items((slug,))

    def _confirm_permanent_delete_trash_items(self, slugs: tuple[str, ...]) -> None:
        available = tuple(slug for slug in slugs if slug in self._trash_id_by_slug)
        if not available:
            self._set_status("Trash item is no longer available.")
            return
        title = self._trash_title_for_confirm(available[0])
        root, adapter, access = self._project_root, self._engine_adapter, getattr(self, "_unlocked_project_access", None)
        targets = tuple((slug, self._trash_id_by_slug[slug]) for slug in available)
        decided = False
        async def finish(confirmed):
            nonlocal decided
            if decided:
                return
            decided = True
            if confirmed and (self._project_root != root or self._engine_adapter is not adapter
                    or getattr(self, "_unlocked_project_access", None) is not access
                    or any(self._trash_id_by_slug.get(slug) != trash_id for slug, trash_id in targets)):
                self._set_status("Could not delete the selection: its project or trash items changed. Select them again.")
                return
            await self._handle_permanent_delete_confirmed(available, confirmed)
        self.push_screen(
            PermanentDeleteTrashConfirmModal(title, count=len(available)),
            callback=finish,
        )

    def _trash_title_for_confirm(self, slug: str) -> str:
        fixture = self.document_registry.get(slug)
        if fixture is not None and fixture.title:
            return fixture.title
        metadata = self._trash_metadata_by_slug.get(slug, {})
        original_id = str(metadata.get("original_id") or "")
        return Path(original_id).name if original_id else "selected trash item"

    async def _handle_permanent_delete_confirmed(self, slugs: tuple[str, ...], confirmed: bool | None) -> None:
        if not confirmed:
            self._set_status("Permanent delete cancelled.")
            return
        deleted_count = 0
        for slug in slugs:
            result = await self.dispatch_app_action("permanently_delete_trash_item", {"trash_item": slug}, source="button", confirmed=True)
            if result.status == "completed":
                deleted_count += 1
            else:
                self._set_status(result.message)
        if deleted_count > 1:
            self._set_status(f"Permanently deleted {deleted_count} trash items. Audit trail retained.")
            if not any(slug in self._trash_id_by_slug for slug in slugs):
                self._sync_project_context_actions()
                # Tree pruning queues a fallback highlight; refresh after it settles.
                self.call_after_refresh(self._show_document_subject, self.query_one(DocumentPane).active_document,
                                        refresh_notebook_context=False)

    def _permanently_delete_trash_item(self, slug: str) -> bool:
        trash_id = self._trash_id_by_slug.get(slug)
        if trash_id is None:
            self._set_status("Trash item is no longer available.")
            return False
        metadata = self._trash_metadata_by_slug.get(slug, {})
        original_id = str(metadata.get("original_id") or "")
        try:
            item = self._engine_adapter.permanently_delete_trash_document(trash_id)
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            self._set_status(f"Could not permanently delete trash item: {exc}")
            return False
        self._mark_basket_sources(
            source_document_id=original_id or None,
            source_document_slug=slug,
            status="source_deleted",
        )
        self._remove_document_tab(slug)
        self.query_one(ProjectBrowserTree).remove_entry(slug)
        self._trash_id_by_slug.pop(slug, None)
        self._trash_metadata_by_slug.pop(slug, None)
        self._set_status(f"Permanently deleted {item.label}. Audit trail retained.")
        return True

    def _active_document_identity_at_label(self, document_id: str | None) -> tuple[str, str, str] | None:
        """Bind an exact current label to its encrypted document and version."""
        return self._engine_adapter.active_document_version_at_label(document_id)

    def _prompt_duplicate_restore(self, slug: str, original_id: str, payload: dict[str, object]) -> None:
        root, adapter = self._project_root, self._engine_adapter
        access = getattr(self, "_unlocked_project_access", None)
        trash_id = self._trash_id_by_slug[slug]

        async def finish(choice: tuple[str, str | None] | None) -> None:
            if choice is None:
                self._set_status("Restore cancelled.")
                return
            if (self._project_root != root or self._engine_adapter is not adapter
                    or getattr(self, "_unlocked_project_access", None) is not access
                    or self._trash_id_by_slug.get(slug) != trash_id):
                self._set_status("The reviewed trash item or project changed. Request a new confirmation.")
                return
            action, title = choice
            result = await self.dispatch_app_action(
                "restore_trash_item", {**payload, "duplicate_action": action, "duplicate_title": title},
                source="button", confirmed=True,
            )
            if result.status != "completed":
                self._set_status(result.message)

        self.push_screen(
            DuplicateDocumentModal(
                Path(original_id).name,
                original_id,
                validate_name=self._duplicate_name_validator(
                    self._category_for_document_id(original_id), self._folder_path_for_document_id(original_id),
                    allow_extensionless=True,
                ),
            ),
            callback=finish,
        )
        self._set_status(f"Restore conflict: {original_id} already exists.")

    def _handle_duplicate_restore_result(
        self,
        slug: str,
        result: tuple[str, str | None],
        *,
        replacement_label: str | None,
    ) -> None:
        trash_id = self._trash_id_by_slug.get(slug)
        metadata = self._trash_metadata_by_slug.get(slug, {})
        original_id = str(metadata.get("original_id") or "")
        if trash_id is None or not original_id:
            self._set_status("Trash item is no longer available.")
            return
        action, new_title = result
        try:
            if action == "replace":
                if replacement_label is None:
                    raise ValueError("Restore replacement requires the reviewed document.")
                existing_slug = next((doc_slug for doc_slug, doc_id in self._document_id_by_slug.items() if doc_id == original_id), None)
                existing_title = self._project_title_for_slug(existing_slug) or Path(original_id).name
                replaced = self._engine_adapter.delete_document(replacement_label, display_label=existing_title)
                if existing_slug is not None:
                    self.query_one(ProjectBrowserTree).remove_entry(existing_slug)
                    self._document_id_by_slug.pop(existing_slug, None)
                    self._remove_document_tab(existing_slug)
                    self._mark_basket_sources(
                        source_document_id=original_id,
                        source_document_slug=existing_slug,
                        status="trashed",
                    )
                self._register_trash_entry(replaced.id, replaced.label, dict(replaced.metadata), old_source_slug=existing_slug)
                item = self._engine_adapter.restore_trash_document(trash_id)
            elif action == "rename":
                item = self._engine_adapter.restore_trash_document_as(trash_id, new_title or Path(original_id).name)
            else:
                self._set_status("Unknown restore conflict action.")
                return
            content = self._engine_adapter.read_document(item.id)
        except (FileExistsError, FileNotFoundError, RuntimeError, ValueError, OSError) as exc:
            message = "A document already uses that name.\n\nChoose a different name and try again. The original item is still in Trash." if isinstance(exc, FileExistsError) else "The restore could not be completed. Check the project and Trash before trying again."
            notice = ChoiceModal("Restore Not Completed", message, (("ok", "OK"),))
            notice.add_class("operation-failed")
            self.push_screen(notice)
            return
        self._finish_restored_trash_item(slug, item, content)

    def _finish_restored_trash_item(self, trash_slug: str, item, content: str) -> None:
        metadata = self._trash_metadata_by_slug.get(trash_slug, {})
        original_id = str(metadata.get("original_id") or "") or None
        restored_title = str(metadata.get("display_label") or item.label)
        if original_id and item.id != original_id:
            restored_title = Path(item.id).name
        self._remove_document_tab(trash_slug)
        self.query_one(ProjectBrowserTree).remove_entry(trash_slug)
        self._trash_id_by_slug.pop(trash_slug, None)
        self._trash_metadata_by_slug.pop(trash_slug, None)
        category = self._category_for_document_id(item.id)
        if category is None:
            self._set_status(f"Restored {restored_title}, but it is outside a visible project category.")
            return
        restored_slug = self._next_dynamic_slug(self._category_slug_prefix(category))
        self._document_id_by_slug[restored_slug] = item.id
        summary = f"{restored_title} restored from trash."
        register_document_fixture(
            registry=self.document_registry,
            slug=restored_slug,
            title=restored_title,
            location=item.id,
            summary=summary,
            content=content,
            document_type=self._category_document_type(category),
            is_transcript=(category == "Transcripts"),
        )
        self.query_one(ProjectBrowserTree).add_dynamic_entry(
            category=category,
            slug=restored_slug,
            title=restored_title,
            location=item.id,
            summary=summary,
            bullets=(
                f"Category: {category}",
                f"Location: {item.id}",
                "Restored from project trash.",
            ),
        )
        self._rebind_basket_sources_after_restore(
            old_source_document_id=original_id,
            old_source_document_slug=trash_slug,
            new_source_document_id=item.id,
            new_source_document_slug=restored_slug,
            source_title=restored_title,
        )
        self._set_status(f"Restored {restored_title} to {item.id}.")

    def _remove_document_tab(self, slug: str) -> None:
        self.run_worker(
            self.query_one(DocumentPane).remove_document(slug),
            thread=False,
            exclusive=False,
            group="document-tabs",
        )

    def _next_dynamic_slug(self, prefix: str) -> str:
        index = 1
        while (
            f"{prefix}-{index:02d}" in self.document_registry
            or f"{prefix}-{index:02d}" in self._document_id_by_slug
            or f"{prefix}-{index:02d}" in self._trash_id_by_slug
        ):
            index += 1
        return f"{prefix}-{index:02d}"

    async def _create_project_document(self, category: str, *, folder: str | None = None) -> None:
        self._save_dirty_documents()
        specs = {
            "Drafts": ("working_draft", "Working Draft"),
            "Memos": ("memo", "Working Memo"),
            "Summaries": ("summary", "Summary"),
            "Transcripts": ("transcript", "Transcript"),
            "Literature": ("literature_note", "Literature Note"),
        }
        prefix = DOCUMENT_CATEGORY_TYPES[category]
        filename_root, title_root = specs[category]
        slug = self._next_dynamic_slug(prefix)
        folder = self._selected_project_folder_path(category) if folder is None else folder
        number = int(slug.rsplit("-", 1)[1])
        # Reopened documents can receive different UI slugs from their stored names.
        while True:
            filename = f"{filename_root}_{number:02d}.md"
            relative_path = self._target_document_id(category, filename, folder)
            if not self._project_document_exists(relative_path):
                break
            number += 1
        title = f"{title_root} {number:02d}"
        summary = f"{title} in {category.lower()}."
        content = f"# {title}\n\nThis is a new {prefix} document.\n"
        item = self._engine_adapter.create_document(
            category=category,
            title=filename,
            content=content,
            document_type=prefix,
            relative_path=relative_path,
        )
        self._document_id_by_slug[slug] = item.id
        register_document_fixture(
            registry=self.document_registry,
            slug=slug,
            title=filename,
            location=item.id,
            summary=summary,
            content=content,
            document_type=prefix,
            is_transcript=(category == "Transcripts"),
        )
        self.query_one(ProjectBrowserTree).add_dynamic_entry(
            category=category,
            slug=slug,
            title=filename,
            location=item.id,
            summary=summary,
            bullets=(
                f"Category: {category}",
                f"Location: {item.id}",
                f"Document type: {prefix}",
            ),
        )
        await self.query_one(DocumentPane).open_document(slug)
        self._sync_save_controls()
        self._set_status(f"Created {filename} in {category}.")

    def _folder_create_callback(self, category: str):
        root, adapter = self._project_root, self._engine_adapter
        access, parent = getattr(self, "_unlocked_project_access", None), self._selected_project_folder_path(category)
        async def finish(result):
            if result is not None and (self._project_root != root or self._engine_adapter is not adapter
                    or getattr(self, "_unlocked_project_access", None) is not access or self._selected_project_folder_path(category) != parent):
                self._show_folder_creation_failure("Could not create the folder: its project or destination changed. Open New Folder again.")
                return
            if result is None:
                await self._handle_new_folder_result(category, result)
            else:
                await self._handle_new_folder_result(category, result, parent_folder=parent)
        return finish

    async def _handle_new_folder_result(self, category: str, result: str | None, *, parent_folder: str | None = None) -> None:
        if result is None:
            return
        outcome = await self.dispatch_app_action("create_folder", {"category": category, "name": result,
            "parent_folder": self._selected_project_folder_path(category) if parent_folder is None else parent_folder},
            source="button", confirmed=True)
        if outcome.status in {"failed", "refused"}:
            self._show_folder_creation_failure(outcome.message)
        else:
            self._set_status(outcome.message)

    def _show_folder_creation_failure(self, message: str) -> None:
        self._set_status(message)
        notice = ChoiceModal("Folder Not Created", message, (("ok", "OK"),))
        notice.add_class("operation-failed")
        self.push_screen(notice)

    def _create_project_folder(self, category: str, folder_path: Path, *, source: str = "user_ui") -> bool:
        created = self._engine_adapter.service.create_confirmed_project_folder(
            self._project_root, category, folder_path, source=source,
        )
        browser = self.query_one(ProjectBrowserTree)
        browser.add_folder(category=category, folder_path=folder_path.as_posix())
        browser.select_folder(category=category, folder_path=folder_path.as_posix())
        self._set_status(f"Created folder {folder_path.as_posix()} in {category}.")
        return created

    async def _open_folder_update(self, category: str, source_folder: str) -> None:
        opening = self._engine_adapter.current_project_opening
        folders = tuple(folder for folder in self._project_category_folders(category)
                        if folder != source_folder and not folder.startswith(f"{source_folder}/"))
        parent = Path(source_folder).parent

        async def finish(result):
            if result is None:
                return
            title, destination = result
            outcome = await self.dispatch_app_action(
                "update_selected_project_item",
                {"_folder_update": (opening, category, source_folder), "title": title, "folder": destination},
                source="button", confirmed=True,
            )
            self._set_status(outcome.message)
            if outcome.status == "failed":
                self._show_project_update_failure(outcome.message)

        await self.push_screen(
            UpdateProjectItemModal(Path(source_folder).name, category, "" if parent == Path(".") else parent.as_posix(),
                                   folders, folder_item=True),
            callback=finish,
        )

    def _update_folder_item(self, opening: object, category: str, source: str, title: str, parent: str) -> str:
        if opening is None or self._engine_adapter.current_project_opening is not opening:
            raise ValueError("The reviewed project is no longer open.")
        error = document_filename_error(title, name_kind="folder", default_suffix_bytes=0)
        if error:
            raise ValueError(error)
        if category not in IMPORTABLE_PROJECT_CATEGORIES or parent not in self._project_category_folders(category):
            raise ValueError("The selected destination is no longer available.")
        folder = (Path(parent) / title).as_posix()
        if folder == source:
            return "No changes needed."
        prefix = Path(self._category_folder(category))
        moved = self._engine_adapter.service.move_confirmed_document_folder(
            opening, prefix / source, prefix / folder, source="button",
        )
        slugs = {label: slug for slug, label in self._document_id_by_slug.items()}
        for old_label, item in moved.items():
            slug = slugs.get(old_label)
            if slug is not None:
                self._apply_moved_project_item(slug, self.document_registry[slug], old_label, category, item)
        browser = self.query_one(ProjectBrowserTree)
        browser.remove_folder(category=category, folder_path=source)
        self._load_project_folders(browser)
        browser.select_folder(category=category, folder_path=folder)
        return f"Updated folder {folder}."

    def _project_update_callback(
        self, slug: str, *, title: str | None = None, folder: str = "", replacement: str | None = None,
    ):
        root, adapter = self._project_root, self._engine_adapter
        access, document_id = getattr(self, "_unlocked_project_access", None), self._document_id_by_slug.get(slug)
        reviewed_source = self._active_document_identity_at_label(document_id)
        reviewed_replacement = self._active_document_identity_at_label(replacement) if replacement is not None else None

        async def finish(result, slug=slug):
            if result is not None and (self._project_root != root or self._engine_adapter is not adapter
                    or getattr(self, "_unlocked_project_access", None) is not access or self._document_id_by_slug.get(slug) != document_id
                    or reviewed_source is None or self._active_document_identity_at_label(document_id) != reviewed_source):
                self._set_status("Could not update the item: its project or document changed. Open Update Item again.")
                self._show_project_update_failure(
                    "The item was not renamed or moved because its project or document changed. Open Update Item again.")
                return
            if title is None:
                await self._handle_project_update_result(slug, result)
            else:
                await self._handle_duplicate_update_result(
                    slug, title, folder, result, reviewed_source=reviewed_source, reviewed_replacement=reviewed_replacement,
                )
        return finish

    async def _handle_project_update_result(self, slug: str, result: tuple[str, str] | None) -> None:
        if result is None:
            return
        title, folder = result
        await self._dispatch_manual_project_item_update(slug, title, folder)

    async def _dispatch_manual_project_item_update(self, slug: str, title: str, folder: str, **choices: object) -> None:
        result = await self.dispatch_app_action("update_selected_project_item",
            {"document": slug, "title": title, "folder": folder, **choices}, source="button", confirmed=True)
        self._set_status(result.message)
        if result.status == "failed":
            self._show_project_update_failure(result.message)
            return
        if result.status == "pending_confirmation" and result.card and result.card.get("action_id") == "update_selected_project_item":
            category = self._category_for_document_id(self._document_id_by_slug.get(slug, ""))
            target = self._target_document_id(category, str(choices.get("duplicate_title") or title), folder, allow_extensionless=True)
            self._show_update_conflict(slug, title, folder, target)

    def _show_project_update_failure(self, message: str) -> None:
        # The Update Item dialog has already closed and the status line is not shown, so say so in a notice.
        notice = ChoiceModal("Item Not Updated", message, (("ok", "OK"),))
        notice.add_class("operation-failed")
        self.push_screen(notice)

    def _show_update_conflict(self, slug: str, title: str, folder: str, target_id: str) -> None:
        self.push_screen(
            DuplicateDocumentModal(Path(target_id).name, target_id, cancel_label="Cancel", cancel_result=("cancel", None),
                validate_name=self._duplicate_name_validator(self._category_for_document_id(target_id), self._folder_path_for_document_id(target_id), allow_extensionless=True)),
            callback=self._project_update_callback(slug, title=title, folder=folder, replacement=target_id),
        )

    def _update_project_item(
        self,
        slug: str,
        title: str,
        folder: str,
        *,
        duplicate_action: str | None = None,
        duplicate_title: str | None = None,
        reviewed_source: object = None,
        reviewed_replacement: object = None,
    ) -> bool:
        subject = self._project_update_subject(slug)
        if subject is None:
            self._project_update_failure = "The selected item is no longer available, so it was not renamed or moved."
            return False
        fixture, document_id, category = subject
        target_id = self._target_document_id(category, duplicate_title or title, folder, allow_extensionless=True)
        if target_id == document_id:
            self._set_status(f"No changes for {fixture.title}.")
            return False
        if duplicate_action is None and self._project_document_exists(target_id):
            self._show_update_conflict(slug, title, folder, target_id)
            self._set_status(f"Update conflict: {target_id} already exists.")
            return False
        if duplicate_action == "cancel":
            self._set_status("Update cancelled.")
            return False
        existing_slug = next((candidate for candidate, candidate_id in self._document_id_by_slug.items() if candidate_id == target_id), None)
        try:
            item, replaced = self._move_project_item_in_engine(
                document_id, target_id, existing_slug=existing_slug, replace=duplicate_action == "replace",
                reviewed_source=reviewed_source, reviewed_replacement=reviewed_replacement,
            )
        except (FileExistsError, FileNotFoundError, RuntimeError, ValueError, OSError) as exc:
            self._engine_adapter.service.list_project_items()
            self._set_status(f"Could not update project item: {exc}")
            self._project_update_failure = _project_update_failure_message(exc)
            return False
        if replaced is not None:
            self._forget_replaced_project_item(replaced, existing_slug, target_id)
        self._apply_moved_project_item(slug, fixture, document_id, category, item)
        return True

    def _project_update_subject(self, slug: str):
        """Return (fixture, document id, category) for an update, or None after reporting why not."""
        fixture = self.document_registry.get(slug)
        document_id = self._document_id_by_slug.get(slug)
        if fixture is None or document_id is None:
            self._set_status("Selected project item is no longer available.")
            return None
        category = self._category_for_document_id(document_id)
        if category is None:
            self._set_status("Selected project item is outside a visible document category.")
            return None
        return fixture, document_id, category

    def _move_project_item_in_engine(
        self, document_id: str, target_id: str, *, existing_slug: str | None, replace: bool,
        reviewed_source: object = None, reviewed_replacement: object = None,
    ):
        """Move the document in one write transaction, trashing an existing target first when replacing.

        Returns (moved item, trashed item or None).
        """
        replaced = None
        with self._engine_adapter.document_write_transaction():
            for label, expected, subject in (
                (document_id, reviewed_source, "source document"),
                (target_id, reviewed_replacement, "document to replace"),
            ):
                if expected is not None:
                    current = self._active_document_identity_at_label(label)
                    if current is None or expected not in (current, list(current)):
                        raise ValueError(f"The reviewed {subject} changed. Open Update Item again.")
            if replace and self._project_document_exists(target_id):
                existing_title = self._project_title_for_slug(existing_slug) if existing_slug else Path(target_id).name
                replaced = self._engine_adapter.delete_document(target_id, display_label=existing_title)
            item = self._engine_adapter.move_document(document_id, target_id)
        return item, replaced

    def _forget_replaced_project_item(self, replaced, existing_slug: str | None, target_id: str) -> None:
        """Drop the replaced document from the shell and record it in Trash, with its basket sources marked trashed."""
        if existing_slug is not None:
            self.query_one(ProjectBrowserTree).remove_entry(existing_slug)
            self._document_id_by_slug.pop(existing_slug, None)
            self.document_registry.pop(existing_slug, None)
            self._remove_document_tab(existing_slug)
            self._mark_basket_sources(source_document_id=target_id, source_document_slug=existing_slug, status="trashed")
        self._register_trash_entry(replaced.id, replaced.label, dict(replaced.metadata), old_source_slug=existing_slug)

    def _apply_moved_project_item(self, slug: str, fixture, document_id: str, category: str, item) -> None:
        self._document_id_by_slug[slug] = item.id
        fixture.title = item.label
        fixture.location = item.id
        self.query_one(ProjectBrowserTree).move_entry(slug, category=category, title=item.label, location=item.id)
        self.query_one(DocumentPane).rename_document(slug, item.label, item.id)
        self._mark_basket_sources(source_document_id=document_id, source_document_slug=slug, status="changed")
        self._set_status(f"Updated {item.label}: {item.id}.")
        self._show_document_subject(fixture)

    async def _handle_duplicate_update_result(
        self,
        slug: str,
        title: str,
        folder: str,
        result: tuple[str, str | None] | None,
        *,
        reviewed_source: tuple[str, str, str] | None,
        reviewed_replacement: tuple[str, str, str] | None,
    ) -> None:
        if result is None:
            self._set_status("Update cancelled.")
            return
        action, new_title = result
        if action == "rename":
            await self._dispatch_manual_project_item_update(
                slug, title, folder, duplicate_action="rename", duplicate_title=new_title or title,
                _reviewed_update_source=reviewed_source,
            )
        elif action == "replace":
            await self._dispatch_manual_project_item_update(
                slug, title, folder, duplicate_action=action, _reviewed_update_source=reviewed_source,
                _reviewed_update_replacement=reviewed_replacement,
            )
        elif action == "cancel":
            await self._dispatch_manual_project_item_update(slug, title, folder, duplicate_action=action)
        else:
            self._set_status("Unknown update conflict action.")

    async def _import_project_document(
        self,
        path: Path,
        *,
        category: str | None = None,
        destination_folder: str = "",
        duplicate_action: str | None = None,
        duplicate_title: str | None = None,
        open_document: bool = True,
        progress_modal: ImportProgressModal | None = None,
    ) -> bool:
        """Import one Markdown source: the single-file route, and each batch file's commit.

        The source is classified again here even when a batch already did, so
        a source that changed since the batch preflight is still refused.
        Refusals are reported the single-file way (status line or failure
        notice); the batch keeps its own progress accounting around this call.
        """
        target_adapter = self._engine_adapter
        category = category or DEFAULT_IMPORT_CATEGORY
        if category not in IMPORTABLE_PROJECT_CATEGORIES:
            self._set_status(f"Cannot import into {category}. Choose a document type.")
            return False
        candidate = self._preflight_import_candidate(path, category, destination_folder, destination_is_final=True)
        if candidate.status != "ready":
            self._report_refused_import(path, candidate, progress_modal)
            return False
        if duplicate_action == "skip":
            self._set_status(f"Skipped duplicate import: {candidate.target_id}.")
            return False
        if duplicate_action is None and self._project_document_exists(candidate.target_id):
            self._prompt_single_import_duplicate(candidate, category)
            return False
        return await self._commit_imported_document(
            target_adapter,
            candidate,
            category,
            duplicate_action=duplicate_action,
            duplicate_title=duplicate_title,
            open_document=open_document,
            progress_modal=progress_modal,
        )

    def _report_refused_import(self, path: Path, candidate: ImportCandidate, progress_modal: ImportProgressModal | None) -> None:
        if candidate.is_failure:
            self._report_import_failure(candidate.display_name(path), candidate.reason or "", progress_modal)
        elif candidate.status == "already_imported":
            self._set_status(f"Skipped already imported file: {candidate.target_id}.")
        else:
            self._set_status(_SINGLE_IMPORT_REFUSAL_STATUS[candidate.status])

    def _prompt_single_import_duplicate(self, candidate: ImportCandidate, category: str) -> None:
        """Ask how to resolve a single-file conflict; the decision resumes as a one-file session."""
        pending = ImportBatchSession([candidate.source], category, candidate.folder)
        self.push_screen(
            DuplicateDocumentModal(candidate.source.name, candidate.target_id, validate_name=self._duplicate_name_validator(category, candidate.folder)),
            callback=lambda result: self._resume_import_after_duplicate(pending, 0, result, standalone=True),
        )
        self._set_status(f"Import conflict: {candidate.target_id} already exists.")

    async def _commit_imported_document(
        self,
        target_adapter,
        candidate: ImportCandidate,
        category: str,
        *,
        duplicate_action: str | None,
        duplicate_title: str | None,
        open_document: bool,
        progress_modal: ImportProgressModal | None,
    ) -> bool:
        """Read a classified source and import it as new, replacing, or under a new name.

        The rename is validated before any content is read. A pending skip or
        cancel in the progress window stops the file before its commit begins,
        and a project switch during the commit leaves the shell untouched.
        """
        resolved, folder = candidate.source, candidate.folder
        if duplicate_action == "rename":
            duplicate_title = (duplicate_title or "").strip()
            error = self._duplicate_name_validator(category, folder)(duplicate_title)
            if error:
                self.notify(error, severity="error")
                return False
        try:
            if progress_modal is not None and progress_modal.skip_current_requested:
                return False
            content = await self._trust_io(resolved.read_text, encoding="utf-8")
            if progress_modal is not None and not progress_modal.begin_commit():
                return False
            relative_path, replace_options = candidate.target_id, {}
            if duplicate_action == "replace":
                replace_options = {"replace_existing": True, "confirm": True, "source": "button", "confirmation_source": "button"}
            elif duplicate_action == "rename":
                relative_path = self._target_document_id(category, duplicate_title or resolved.name, folder)
                if self._project_document_exists(relative_path):
                    self._set_status(f"Rename conflict: {relative_path} already exists.")
                    return False
            item = await self._trust_io(target_adapter.import_markdown_document,
                source_path=resolved, category=category, relative_path=relative_path, **replace_options)
            content = await self._trust_io(target_adapter.read_document, item.id)
        except (OSError, RuntimeError, ValueError) as exc:
            if progress_modal is not None and (progress_modal.cancel_requested or progress_modal.skip_current_requested):
                return False
            self._report_import_failure(resolved.name, import_failure_reason(exc), progress_modal)
            return False
        if target_adapter is not self._engine_adapter:
            return False
        await self._register_imported_document(item.id, item.label, content, resolved, category,
            replaced=duplicate_action == "replace", open_document=open_document)
        return True

    def _preflight_import_candidate(
        self,
        path: Path,
        category: str,
        destination_folder: str = "",
        *,
        mode: str = "selected",
        source_root: Path | None = None,
        destination_is_final: bool = False,
    ) -> ImportCandidate:
        """Classify one picked source before any content is read.

        Single-file import, batch import and the batch conflict count share this
        so they refuse, skip and target files identically. The batch caller
        passes the picker folder and lets the source tree choose the subfolder;
        a single-file import passes the folder it has already resolved.
        """
        if error := import_source_path_error(path, mode=mode, source_root=source_root):
            return ImportCandidate(path.expanduser(), "unsafe", reason=error)
        resolved = path.expanduser().resolve()
        if path_has_hidden_part(resolved):
            return ImportCandidate(resolved, "hidden")
        if resolved.suffix.lower() in MARKDOWN_EXTENSIONS and not resolved.exists():
            return ImportCandidate(resolved, "missing", reason=MISSING_IMPORT_SOURCE_REASON)
        if not is_markdown_file(resolved):
            return ImportCandidate(resolved, "not_markdown")
        folder = destination_folder if destination_is_final else self._destination_folder_for_import(
            resolved, destination_folder=destination_folder, mode=mode, source_root=source_root)
        target_id = self._target_document_id(category, resolved.name, folder)
        status = "already_imported" if self._is_self_import(resolved, category, folder) else "ready"
        return ImportCandidate(resolved, status, folder=folder, target_id=target_id)

    async def _register_imported_document(
        self,
        item_id: str,
        item_label: str,
        content: str,
        source: Path,
        category: str,
        *,
        replaced: bool,
        open_document: bool,
    ) -> None:
        """Show a committed import in the document registry, the project rail and optionally the document pane."""
        existing_slug = None
        if replaced:
            existing_slug = next((slug for slug, document_id in self._document_id_by_slug.items() if document_id == item_id), None)
        slug = existing_slug if existing_slug is not None else self._next_dynamic_slug("imported")
        summary = f"Imported markdown file from {source} into {category.lower()}."
        self._document_id_by_slug[slug] = item_id
        register_document_fixture(
            registry=self.document_registry,
            slug=slug,
            title=item_label,
            location=item_id,
            summary=summary,
            content=content,
            document_type=self._category_document_type(category),
            is_transcript=(category == "Transcripts"),
        )
        if existing_slug is None:
            self.query_one(ProjectBrowserTree).add_dynamic_entry(
                category=category,
                slug=slug,
                title=item_label,
                location=item_id,
                summary=summary,
                bullets=(
                    "Imported through the project rail import action.",
                    "Only markdown files are shown in the import browser.",
                    f"Original path: {source}.",
                    "The imported document opens in the document pane like any other project file.",
                ),
            )
        if open_document:
            await self.query_one(DocumentPane).open_document(slug)
            self._sync_save_controls()
        verb = "Replaced" if replaced else "Imported"
        self._set_status(f"{verb} {item_label} in {category}.")

    def _destination_folder_for_import(
        self,
        path: Path,
        *,
        destination_folder: str = "",
        mode: str = "selected",
        source_root: Path | None = None,
    ) -> str:
        base = self._safe_folder_path(destination_folder)
        if mode != "folder_tree" or source_root is None:
            return base.as_posix() if base else ""
        try:
            relative_parent = path.resolve().relative_to(source_root.resolve()).parent
        except ValueError:
            relative_parent = Path("")
        source_folder = self._safe_folder_path(source_root.name)
        combined = base / source_folder / self._safe_folder_path(relative_parent)
        return combined.as_posix() if combined else ""

    async def _import_project_documents(
        self,
        paths: list[Path],
        *,
        category: str,
        destination_folder: str = "",
        mode: str = "selected",
        source_root: Path | None = None,
        start_index: int = 0,
        duplicate_result: tuple[str, str | None] | None = None,
        progress_modal: ImportProgressModal | None = None,
        imported_count: int = 0,
        skipped_count: int = 0,
        replace_all_duplicates: bool = False,
        skip_all_duplicates: bool = False,
    ) -> None:
        """Import picked Markdown sources in order from ``start_index``.

        These keywords are what a duplicate decision re-enters with
        (ImportBatchSession.resume_kwargs); ``duplicate_result`` applies only to
        the file at ``start_index``. A duplicate without a standing bulk choice
        suspends the run behind a prompt.
        """
        if not paths:
            self._set_status("No markdown files selected for import.")
            return
        session = ImportBatchSession(
            paths,
            category,
            destination_folder,
            mode,
            source_root,
            progress_modal,
            imported=imported_count,
            skipped=skipped_count,
            replace_all=replace_all_duplicates,
            skip_all=skip_all_duplicates,
        )
        if not await self._initialize_import_conflicts(session):
            return
        for index in range(start_index, session.total):
            if session.cancel_requested:
                self._stop_import_batch(session, index)
                return
            decision = duplicate_result if index == start_index else None
            if not await self._import_batch_entry(session, index, decision):
                return
        self._finish_import_batch(session)

    def _import_project_identity(self) -> tuple[object, ...]:
        return (self._engine_adapter, self._project_root, getattr(self, "_unlocked_project_access", None))

    async def _initialize_import_conflicts(self, session: ImportBatchSession) -> bool:
        """Count the run's conflicts once, before any file is read; False stops the run."""
        progress_modal = session.progress_modal
        if progress_modal is None or progress_modal.conflicts_initialized:
            return True
        identity = self._import_project_identity()
        try:
            conflicts = await self._trust_io(
                self._count_import_conflicts, session.paths, session.category, session.destination_folder, session.mode, session.source_root)
        except (OSError, RuntimeError, ValueError):
            message = "Could not check import conflicts. Try importing again."
            self._finish_import_progress(progress_modal, message)
            self.notify(message, severity="error")
            return False
        if identity != self._import_project_identity():
            self._finish_import_progress(progress_modal, "Import stopped because the project changed.")
            return False
        progress_modal.set_conflicts(conflicts)
        return True

    async def _import_batch_entry(
        self,
        session: ImportBatchSession,
        index: int,
        duplicate_result: tuple[str, str | None] | None,
    ) -> bool:
        """Classify, decide and commit the batch file at ``index``; False ends this run of the loop."""
        path = session.paths[index]
        candidate = self._preflight_import_candidate(path, session.category, session.destination_folder, mode=session.mode, source_root=session.source_root)
        if session.progress_modal is not None:
            session.progress_modal.begin_current_file()
            session.report(f"Importing: {candidate.source.name}", index)
        if candidate.status != "ready":
            self._skip_refused_batch_source(session, index, path, candidate)
            return True
        action, new_title, needs_prompt = self._batch_duplicate_action(session, index, candidate.target_id, duplicate_result)
        if needs_prompt:
            self._prompt_batch_import_duplicate(session, index, candidate)
            return False
        if action == "skip":
            session.skipped += 1
            if session.progress_modal is not None:
                session.progress_modal.resolve_conflict(index, "skip")
            session.report(f"Skipped duplicate: {candidate.source.name}", index + 1, "Skipped duplicate file.")
            return True
        return await self._commit_batch_entry(session, index, candidate, action, new_title)

    def _skip_refused_batch_source(self, session: ImportBatchSession, index: int, path: Path, candidate: ImportCandidate) -> None:
        session.skipped += 1
        name = candidate.display_name(path)
        if candidate.is_failure:
            self._report_import_failure(name, candidate.reason or "", session.progress_modal)
        label, status = _BATCH_IMPORT_SKIP_PROGRESS[candidate.status]
        session.report(f"{label}: {name}", index + 1, status)

    def _batch_duplicate_action(
        self,
        session: ImportBatchSession,
        index: int,
        target_id: str | None,
        duplicate_result: tuple[str, str | None] | None,
    ) -> tuple[str | None, str | None, bool]:
        """Return (action, new title, needs prompt) for one ready batch file.

        An explicit decision wins; Replace all and Skip all also become the
        session's standing choice. Otherwise an existing target takes the
        standing choice, or needs a prompt when there is none.
        """
        action, new_title = duplicate_result if duplicate_result is not None else (None, None)
        if action == "replace_all":
            session.replace_all, action = True, "replace"
        elif action == "skip_all":
            session.skip_all, action = True, "skip"
        target_exists = self._project_document_exists(target_id)
        if target_exists and session.progress_modal is not None:
            session.progress_modal.record_conflict(index)
        if action is None and target_exists:
            if session.replace_all:
                return "replace", new_title, False
            if session.skip_all:
                return "skip", new_title, False
            return None, new_title, True
        return action, new_title, False

    def _prompt_batch_import_duplicate(self, session: ImportBatchSession, index: int, candidate: ImportCandidate) -> None:
        """Suspend the batch behind a duplicate prompt whose decision resumes it at ``index``."""
        resolved, target_id, multi_file = candidate.source, candidate.target_id, session.is_multi_file
        session.report(f"Duplicate found: {resolved.name}", index,
            "Choose replace, rename, or skip to continue this batch." if multi_file else "Choose replace, rename, or cancel.")
        pending = session.snapshot()
        progress_modal = session.progress_modal
        self.push_screen(
            DuplicateDocumentModal(
                resolved.name,
                target_id,
                cancel_label="Skip" if multi_file else "Cancel",
                cancel_result=("skip", None) if multi_file else ("cancel_import", None),
                replace_all_label="Replace all" if multi_file else None,
                replace_all_result=("replace_all", None),
                skip_all_label="Skip all" if multi_file else None,
                skip_all_result=("skip_all", None),
                cancel_import_label="Cancel" if multi_file else None,
                cancel_import_result=("cancel_import", None),
                progress_summary=progress_modal.conflict_summary(processed=index, skipped=session.skipped) if progress_modal is not None else None,
                validate_name=self._duplicate_name_validator(session.category, candidate.folder),
            ),
            callback=lambda result: self._handle_duplicate_batch_import_result(*pending.decision_args(index, result)),
        )
        self._set_status(f"Import conflict: {target_id} already exists.")

    async def _commit_batch_entry(
        self,
        session: ImportBatchSession,
        index: int,
        candidate: ImportCandidate,
        action: str | None,
        new_title: str | None,
    ) -> bool:
        """Import one batch file through _import_project_document and count the outcome."""
        progress_modal, resolved = session.progress_modal, candidate.source
        failure_count = len(progress_modal.failures) if progress_modal is not None else 0
        if await self._import_project_document(
            resolved,
            category=session.category,
            destination_folder=candidate.folder,
            duplicate_action=action,
            duplicate_title=new_title,
            open_document=False,
            progress_modal=progress_modal,
        ):
            session.imported += 1
            if progress_modal is not None and action in {"rename", "replace"}:
                progress_modal.resolve_conflict(index, action)
            session.report(f"{'Replaced' if action == 'replace' else 'Added'}: {resolved.name}", index + 1, "Importing selected markdown files...")
            return True
        if session.cancel_requested:
            self._stop_import_batch(session, index)
            return False
        session.skipped += 1
        if progress_modal is not None:
            failed = len(progress_modal.failures) > failure_count
            if not failed:
                progress_modal.resolve_conflict(index, "skip")
            session.report(f"{'Failed' if failed else 'Skipped'}: {resolved.name}", index + 1,
                "Continuing import after a failed file." if failed else "Continuing import after skipped file.")
        return True

    def _finish_import_batch(self, session: ImportBatchSession) -> None:
        message = self._import_result_message(session.imported, session.category, session.skipped, session.progress_modal)
        if session.progress_modal is not None:
            session.report("Import complete.", session.total, message)
            self._finish_import_progress(session.progress_modal, message)
        if session.is_multi_file or session.progress_modal is not None:
            self._set_status(message)

    def _move_to_trash_binding(self, slug: str) -> tuple[str, str, str] | None:
        label = self._document_id_by_slug.get(slug)
        canonical_id = self._engine_adapter.resolve_active_document_id(label) if label else None
        return (str(self._project_root), label, canonical_id) if label and canonical_id else None

    def _move_to_trash_project(self) -> tuple[Path | None, object, object]:
        return self._project_root, self._engine_adapter, getattr(self, "_unlocked_project_access", None)

    def _is_current_move_to_trash_project(self, reviewed_project: tuple[Path | None, object, object]) -> bool:
        root, adapter, access = self._move_to_trash_project()
        return root == reviewed_project[0] and adapter is reviewed_project[1] and access is reviewed_project[2]

    async def _dispatch_reviewed_trash_selection(
        self,
        targets: tuple[tuple[str, tuple[str, str, str] | None], ...],
        reviewed_project: tuple[Path | None, object, object],
    ) -> bool:
        if not self._is_current_move_to_trash_project(reviewed_project) or any(
            binding is None or self._move_to_trash_binding(slug) != binding for slug, binding in targets
        ):
            self._set_status("Could not move the selection to trash: its project or documents changed. Select them again.")
            return False
        for slug, binding in targets:
            if not self._is_current_move_to_trash_project(reviewed_project):
                self._set_status("The project changed. Review the remaining documents before moving them to trash.")
                return False
            result = await self.dispatch_app_action(
                "move_document_to_trash", {"document": slug, "_reviewed_move_to_trash": binding},
                source="button", confirmed=True,
            )
            if result.status != "completed":
                self._set_status(result.message)
                return False
        return True

    async def _delete_selected_project_document(self) -> None:
        self._save_dirty_documents()
        if self._dirty_document_slugs:
            await self._show_document_save_failure()
            return
        browser = self.query_one(ProjectBrowserTree)
        selected_infos = browser.marked_entry_infos(kinds={"entry"})
        if not selected_infos:
            selected = browser.selected_entry_info()
            selected_infos = () if selected is None else (selected,)
        if not selected_infos:
            await self._delete_selected_project_folder()
            return
        selected_infos = tuple(
            info
            for info in selected_infos
            if info.slug is not None and info.kind == "entry" and info.slug != CURRENT_DRAFT_SLUG
        )
        if not selected_infos:
            self._set_status("Select a deletable document in the project rail first.")
            return
        reviewed_project = self._move_to_trash_project()
        targets = tuple((info.slug, self._move_to_trash_binding(info.slug)) for info in selected_infos)
        titles = tuple(info.title for info in selected_infos)
        subject = titles[0] if len(titles) == 1 else f"{len(titles)} selected documents"
        names = ", ".join(titles)
        message = f"Exegesis will move {names} to the project trash.\n\nYou can restore {'it' if len(titles) == 1 else 'them'} later."
        decided = False
        async def finish(choice):
            nonlocal decided
            if decided:
                return
            decided = True
            if choice != "delete":
                self._set_status(f"Cancelled moving {subject} to trash.")
                return
            if await self._dispatch_reviewed_trash_selection(targets, reviewed_project):
                self._set_status(f"Moved {subject} to trash.")
        await self.push_screen(ChoiceModal("Move to Trash", message,
            (("delete", "Move to Trash"), ("cancel", "Cancel")), button_variants={"cancel": "default", "delete": "warning"}), callback=finish)

    async def _delete_selected_project_folder(self) -> None:
        browser = self.query_one(ProjectBrowserTree)
        container = browser.selected_container_info()
        if container is None or container.kind != "folder":
            self._set_status("Select a deletable document or folder in the project rail first.")
            return
        descendants = tuple(
            info
            for info in browser.selected_container_entry_infos(kinds={"entry"})
            if info.slug is not None and info.slug != CURRENT_DRAFT_SLUG
        )
        category = browser.selected_category() or ""
        folder_path = browser.selected_folder_path()
        folder_label = container.note or container.title
        reviewed_project = self._move_to_trash_project()
        targets = tuple((info.slug, self._move_to_trash_binding(info.slug)) for info in descendants)
        decided = False

        def handle_confirmation(confirmed: bool) -> None:
            nonlocal decided
            if decided:
                return
            decided = True
            self._handle_folder_delete_confirmation(
                folder_label, category, folder_path, targets, confirmed, reviewed_project=reviewed_project,
            )

        await self.push_screen(
            DeleteFolderConfirmModal(folder_label, len(descendants)),
            callback=handle_confirmation,
        )

    def _handle_folder_delete_confirmation(
        self,
        folder_label: str,
        category: str,
        folder_path: str,
        targets: tuple[tuple[str, tuple[str, str, str] | None], ...],
        confirmed: bool,
        *,
        reviewed_project: tuple[Path | None, object, object],
    ) -> None:
        if not confirmed:
            self._set_status(f"Kept folder: {folder_label}.")
            return
        if not self._is_current_move_to_trash_project(reviewed_project):
            self._set_status("The project changed. Review the folder before moving it to trash.")
            return
        if not targets:
            self._delete_empty_project_folder(folder_label, category, folder_path)
            return
        self.run_worker(
            self._move_project_documents_to_trash(
                targets, reviewed_project, folder_label=folder_label, category=category, folder_path=folder_path,
            ),
            thread=False, exclusive=False, group="project-delete",
        )

    def _delete_empty_project_folder(self, folder_label: str, category: str, folder_path: str) -> None:
        if not category or not folder_path:
            self._set_status(f"Could not delete empty folder: {folder_label}.")
            return
        try:
            target = self._project_child_path(Path(self._category_folder(category)) / self._safe_folder_path(folder_path))
        except ValueError as exc:
            self._set_status(f"Could not delete empty folder: {exc}")
            return
        try:
            with contextlib.suppress(FileNotFoundError):  # Already gone counts as deleted.
                target.rmdir()
        except OSError as exc:
            self._set_status(f"Could not delete empty folder: {exc}")
            return
        self.query_one(ProjectBrowserTree).remove_folder(category=category, folder_path=folder_path)
        self._set_status(f"Deleted empty folder {folder_label}.")

    async def _move_project_documents_to_trash(
        self,
        targets: tuple[tuple[str, tuple[str, str, str] | None], ...],
        reviewed_project: tuple[Path | None, object, object],
        *,
        folder_label: str,
        category: str,
        folder_path: str,
    ) -> None:
        if not await self._dispatch_reviewed_trash_selection(targets, reviewed_project):
            return
        if category and folder_path:
            self.query_one(ProjectBrowserTree).remove_folder(category=category, folder_path=folder_path)
            self._show_document_subject(self.query_one(DocumentPane).active_document, refresh_notebook_context=False)
        self._set_status(f"Moved {len(targets)} documents from {folder_label} to trash.")

    async def _move_project_document_to_trash(self, selected: ProjectNodeInfo, *, canonical_id: str) -> bool:
        if selected.slug is None:
            return False
        browser = self.query_one(ProjectBrowserTree)
        document_id = self._document_id_by_slug.get(selected.slug)
        trashed_item = None
        if document_id is not None:
            try:
                trashed_item = self._engine_adapter.delete_document(canonical_id, display_label=selected.title)
            except (FileNotFoundError, RuntimeError, ValueError) as exc:
                self._set_status(f"Could not move backing file to trash: {exc}")
                return False
            self._mark_basket_sources(
                source_document_id=document_id,
                source_document_slug=selected.slug,
                status="trashed",
            )
            self._document_id_by_slug.pop(selected.slug, None)
        removed = browser.remove_entry(selected.slug)
        if removed is None or removed.slug is None:
            return False
        await self.query_one(DocumentPane).remove_document(removed.slug)
        if trashed_item is not None:
            self._register_trash_entry(trashed_item.id, trashed_item.label, dict(trashed_item.metadata), old_source_slug=removed.slug)
        return True
