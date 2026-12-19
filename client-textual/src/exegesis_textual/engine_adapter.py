from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

from exegesis_engine.api import (
    AppState,
    BasketItem,
    DocumentSnapshot,
    DocumentState,
    ExegesisAppService,
    ProjectItem,
    ProjectState,
    is_trusted_confirmation_source,
)

from exegesis_engine.api.durable_basket import BasketSourceTarget
from exegesis_engine.api.project_credentials import CreatedProjectRecovery, ProjectCredentialTarget, ProjectRelocationReopener
from exegesis_textual.workflow.engine_rewrite_adapter import ShellEngineRewriteAdapter
from exegesis_textual.workflow.rewrite_adapter import (
    DocumentSelectionLike,
    PatchProposalLike,
    UpdatedDocumentLike,
)

if TYPE_CHECKING:
    from exegesis_engine.retrieval.models import RetrievalHit
    from exegesis_engine.retrieval.results import _RetrievalRun

_SEARCH_RENDERING = ContextVar("_SEARCH_RENDERING", default=False)


@contextmanager
def rendering_search_hits() -> Iterator[None]:
    """Ask the adapter for the compact result during the current Search render."""
    token = _SEARCH_RENDERING.set(True)
    try:
        yield
    finally:
        _SEARCH_RENDERING.reset(token)


class SearchDisplay:
    """Provide hit-list fields eagerly and expand details on inspection."""

    def __init__(self, run: _RetrievalRun) -> None:
        self._run = run

    @property
    def hits(self) -> list[RetrievalHit]:
        return self._run.hits

    @property
    def result_fingerprint(self) -> str:
        return self._run.result_fingerprint

    @property
    def audit_ref(self) -> str:
        return self._run.audit_ref

    @property
    def search_mode(self) -> tuple[str | None, str]:
        return self._run.fts_only_request_prefix, self._run.retrieval_resolution

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._run.detailed_result, name)


@dataclass(frozen=True)
class ShellDocumentSnapshot:
    document_id: str
    title: str
    content: str
    dirty: bool


@dataclass(frozen=True)
class _ResolvedConfirmation:
    """Who asked for a protected mutation and over which channel it was confirmed.

    ``channel`` is the explicit confirmation channel, if any.
    ``effective_channel`` falls back to the request source and then, outside
    a dispatch, to ``"system"``; inside a dispatch with no channel it is empty,
    which no trust check accepts.
    """

    confirmed: bool | None
    source: str | None
    channel: str | None
    effective_channel: str
    in_dispatch_context: bool

    @property
    def channel_trusted(self) -> bool:
        return is_trusted_confirmation_source(self.effective_channel)


class ShellEngineAdapter:
    """Thin Textual-facing seam over the canonical engine app service.

    The shell should translate widget actions through this adapter rather than
    reaching into engine internals or the old mock fixture registry.

    Mutating methods forward model origin and human confirmation separately to
    the engine's protected-mutation gate. Standalone confirmation requires a
    named source or channel. The shell opts into its trusted direct-UI boundary.
    """

    def __init__(
        self,
        service: ExegesisAppService | None = None,
        *,
        trusted_ui_boundary: bool = False,
    ) -> None:
        self.service = service or ExegesisAppService()
        self._trusted_ui_boundary = trusted_ui_boundary
        self._confirmation_context: ContextVar[tuple[bool, str, str] | None] = ContextVar(
            f"shell_confirmation_{id(self)}", default=None
        )
        self._client_template: ContextVar[str | None] = ContextVar(
            f"shell_client_template_{id(self)}", default=None
        )

    @contextmanager
    def confirmation_context(
        self, confirmed: bool, source: str, confirmation_source: str
    ) -> Iterator[None]:
        token = self._confirmation_context.set((confirmed, source, confirmation_source))
        try:
            yield
        finally:
            self._confirmation_context.reset(token)

    @contextmanager
    def client_template_context(self, content: str) -> Iterator[None]:
        """Mark the heading template the shell itself writes for a document a request only named.

        Only shell code that builds the template sets this; no request payload
        reaches it. ``create_document`` uses it only at the trusted UI
        boundary and only for exactly this text.
        """
        token = self._client_template.set(content)
        try:
            yield
        finally:
            self._client_template.reset(token)

    def _ui_confirmation_defaults(
        self,
        confirm: bool | None,
        source: str | None,
        confirmation_source: str | None,
    ) -> tuple[bool | None, str | None, str | None]:
        contextual = self._confirmation_context.get()
        if contextual is not None and confirm is None:
            ctx_confirm, ctx_source, ctx_confirmation_source = contextual
            return (
                ctx_confirm,
                source if source is not None else ctx_source,
                confirmation_source if confirmation_source is not None else ctx_confirmation_source,
            )
        source_free = source is None and confirmation_source is None
        if self._trusted_ui_boundary and confirm is None and source_free:
            return True, "user_ui", "user_ui"
        if not self._trusted_ui_boundary and (
            confirm is None or (confirm is True and contextual is None and source_free)
        ):
            return False, (source or "standalone_adapter"), (confirmation_source or "standalone_adapter")
        if confirm is None:
            if (source is not None and not is_trusted_confirmation_source(source)) or (
                confirmation_source is not None and not is_trusted_confirmation_source(confirmation_source)
            ):
                return False, source, confirmation_source
        return confirm, source, confirmation_source

    def _resolve_confirmation(
        self,
        confirm: bool | None,
        source: str | None,
        confirmation_source: str | None,
    ) -> _ResolvedConfirmation:
        """The one place a mutating call's confirmation channel is resolved."""
        in_dispatch_context = self._confirmation_context.get() is not None
        confirmed, resolved_source, channel = self._ui_confirmation_defaults(
            confirm, source, confirmation_source
        )
        if channel is not None:
            effective_channel = channel
        elif resolved_source is not None:
            effective_channel = resolved_source
        else:
            effective_channel = "" if in_dispatch_context else "system"
        return _ResolvedConfirmation(
            confirmed=confirmed,
            source=resolved_source,
            channel=channel,
            effective_channel=effective_channel,
            in_dispatch_context=in_dispatch_context,
        )

    def _relabel_document(
        self,
        relabel,
        document_id: str,
        new_label: str,
        refusal: str,
        confirm: bool | None,
        source: str | None,
        confirmation_source: str | None,
    ) -> ProjectItem:
        resolved = self._resolve_confirmation(confirm, source, confirmation_source)
        if resolved.confirmed is not True or not resolved.channel_trusted:
            raise ValueError(refusal)
        metadata = None
        if resolved.in_dispatch_context or source is not None or confirmation_source is not None:
            metadata = {
                "app_action_id": "update_selected_project_item",
                "request_source": resolved.source or "user_ui",
                "confirmation_source": resolved.effective_channel,
            }
        return relabel(
            document_id,
            new_label,
            metadata=metadata,
            confirm=True,
            source=resolved.source,
            confirmation_source=resolved.effective_channel,
        )

    def _request_source(self) -> str | None:
        """Who asked for the action being run: the dispatch's source, or the shell's own user interface."""
        return self._ui_confirmation_defaults(None, None, None)[1]

    @property
    def state(self) -> AppState:
        return self.service.state

    def open_project(
        self, project_path: str | Path, *, password: str | None = None,
        recovery_key: str | None = None,
        expected_project_id: str | None = None,
    ) -> ProjectState:
        from exegesis_textual.services.project_security import project_device_identity_path
        return self.service.open_project(project_path, password=password, recovery_key=recovery_key,
            expected_project_id=expected_project_id, existing_only=expected_project_id is not None,
            device_identity_path=project_device_identity_path())

    def open_existing_project_for_unlock(
        self, project_root: Path, *, expected_project_id: str, password: str | None = None,
        recovery_key: str | None = None,
    ) -> ProjectCredentialTarget:
        from exegesis_textual.services.project_security import project_device_identity_path

        return self.service.open_existing_project_for_unlock(project_root, expected_project_id=expected_project_id,
            password=password, recovery_key=recovery_key, device_identity_path=project_device_identity_path())

    def create_password_protected_project(
        self, project_root: Path, *, password: str, display_name: str | None = None,
    ) -> CreatedProjectRecovery:
        from exegesis_textual.services.project_security import project_device_identity_path

        confirmation = self._resolve_confirmation(None, None, None)
        return self.service.create_password_protected_project(project_root, password=password, display_name=display_name,
            confirmed=confirmation.in_dispatch_context and confirmation.confirmed is True,
            confirmation_source=confirmation.effective_channel, device_identity_path=project_device_identity_path())

    @property
    def project_store(self):
        """The unlocked project's store, or None while no project is open."""
        return getattr(self.service, "_project_store", None)

    def rename_project_reopener(
        self, original_root: Path, renamed_root: Path,
    ) -> AbstractContextManager[Callable[[bool], None]]:
        """Open a same-project rename scope from the registered UI confirmation."""
        confirmation = self._resolve_confirmation(None, None, None)
        return self.service.rename_project_reopener(
            original_root, renamed_root,
            confirmed=confirmation.in_dispatch_context and confirmation.confirmed is True,
            confirmation_source=confirmation.effective_channel,
        )

    def rename_confirmed_project_folder(
        self, original_root: Path, renamed_root: Path, new_name: str,
    ) -> AbstractContextManager[Callable[[bool, Callable[[], None]], None]]:
        confirmation = self._resolve_confirmation(None, None, None)
        return self.service.rename_confirmed_project_folder(
            original_root, renamed_root, new_name,
            source=confirmation.source or "",
            confirmed=confirmation.in_dispatch_context and confirmation.confirmed is True,
            confirmation_source=confirmation.effective_channel,
        )

    def rename_project_in_place(self, project_root: Path, new_name: str) -> None:
        confirmation = self._resolve_confirmation(None, None, None)
        self.service.rename_confirmed_project_in_place(
            project_root, new_name,
            source=confirmation.source or "",
            confirmed=confirmation.in_dispatch_context and confirmation.confirmed is True,
            confirmation_source=confirmation.effective_channel,
        )

    def relocate_project_reopener(
        self, original_projects_root: Path, relocated_projects_root: Path,
    ) -> AbstractContextManager[ProjectRelocationReopener]:
        """Suspend and reopen the same project for an approved workspace move."""
        confirmation = self._resolve_confirmation(None, None, None)
        return self.service.relocate_project_reopener(
            original_projects_root, relocated_projects_root,
            confirmed=confirmation.in_dispatch_context and confirmation.confirmed is True,
            confirmation_source=confirmation.effective_channel,
            source=confirmation.source or "",
        )

    @property
    def project_database(self):
        """The open project's database handle, or None while no project is open.

        Used by the shell's remaining storage helpers.
        """
        store = self.project_store
        return None if store is None else store.db

    def _require_project_database(self):
        # Resolved at call time: once the service closes and drops its store,
        # an operation fails instead of reaching the released project.
        database = self.project_database
        if database is None:
            raise RuntimeError("Open a project first.")
        return database

    def set_project_metadata(self, key: str, value: Any) -> None:
        self._require_project_database().set_project_metadata(key, value)

    def project_id(self) -> str:
        """The open project's immutable id."""
        return self.service.read_open_project_id()

    def read_open_project_name(self, project_root: Path, *, expected_project_id: str) -> str:
        """Read the reviewed project's authenticated display name."""
        return self.service.read_open_project_name(project_root, expected_project_id=expected_project_id)

    def read_open_project_document_ids(self, project_root: Path) -> tuple[str, ...]:
        """Read active document IDs for the shell's authenticated project root."""
        return self.service.read_open_project_document_ids(project_root, expected_opening=self.current_project_opening)

    def change_unlocked_project_password(
        self, project_id: str, new_password: str, *, recovery_key: str | None = None,
        credential_target: ProjectCredentialTarget | None = None,
    ) -> ProjectCredentialTarget:
        """Change the active project's password using engine-owned authorization."""
        confirmation = self._resolve_confirmation(None, None, None)
        return self.service.change_unlocked_project_password(new_password, project_id=project_id, recovery_key=recovery_key,
            confirmed=confirmation.in_dispatch_context and confirmation.confirmed is True,
            confirmation_source=confirmation.effective_channel, credential_target=credential_target)

    def capture_recovery_key_rotation_target(self) -> ProjectCredentialTarget:
        return self.service.capture_recovery_key_rotation_target()

    def capture_project_credential_target(self) -> ProjectCredentialTarget:
        with self.service.unlocked_project_credential_scope() as target:
            return target

    def unlocked_project_credential_scope(
        self, target: ProjectCredentialTarget,
    ) -> AbstractContextManager[ProjectCredentialTarget]:
        return self.service.unlocked_project_credential_scope(target)

    def rotate_unlocked_project_recovery_key(
        self, target: ProjectCredentialTarget, *, password: str | None = None, recovery_key: str | None = None,
    ) -> str:
        """Pass an explicit credential and the approved project to the engine."""
        confirmation = self._resolve_confirmation(None, None, None)
        return self.service.rotate_unlocked_project_recovery_key(target, password=password, recovery_key=recovery_key,
            confirmed=confirmation.in_dispatch_context and confirmation.confirmed is True,
            confirmation_source=confirmation.effective_channel)

    def read_snapshot(self) -> AbstractContextManager[None]:
        return self.service.project_read_snapshot()

    def active_document_label(self, document_id: str) -> str | None:
        """The current label of an active document, or None when it is gone or unknown."""
        return self.service.active_document_label(document_id)

    def resolve_active_document_id(self, document_id: str) -> str | None:
        return self.service.resolve_active_document_id(document_id)

    def active_document_version_at_label(self, label: str | None) -> tuple[str, str, str] | None:
        return self.service.active_document_version_at_label(label)

    def read_search_source_heads(
        self, project: object, labels: tuple[str, ...], *, include_content: bool = False,
    ) -> dict[str, tuple[str | None, str | None]]:
        return self.service.read_search_source_heads(project, labels, include_content=include_content)

    def document_label_exists(self, label: str) -> bool:
        return self.service.document_label_exists(label)

    def is_transcript_basket_item(self, item: BasketItem) -> bool:
        """Classify basket material with the engine's canonical transcript rules."""
        return self.service.is_transcript_basket_item(item)

    def read_document(self, document_id: str) -> str:
        """Read canonical content without changing the editor's active document."""
        return self.service.read_document_content(document_id)

    def document_history(self, document_id: str) -> list[dict[str, Any]]:
        return self.service.read_document_history(document_id)

    def document_deletion_state(self, document_id: str) -> str | None:
        return self.service.document_deletion_state(document_id)

    def document_history_decisions(self, document_id: str) -> list[dict[str, Any]]:
        return self.service.read_document_history_decisions(document_id)

    def document_history_view(self, document_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return self.service.read_document_history_view(document_id)

    def inspector_document_history(
        self, document_id: str, *, retained: bool,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
        return self.service.read_inspector_document_history(document_id, retained=retained)

    def mark_notebook_transcript(self, document_id: str) -> None:
        self.service.mark_notebook_transcript(document_id)

    def is_notebook_transcript(self, document_id: str) -> bool:
        return self.service.is_notebook_transcript(document_id)

    @property
    def has_open_project(self) -> bool:
        return self.service.has_project_store

    @property
    def current_project_opening(self) -> object | None:
        return self.service.current_project_opening

    def export_support_bundle(
        self, diagnostics: dict[str, str] | None = None, *, project: object | None = None,
    ) -> Path:
        """Write the engine's redacted diagnostic snapshot inside the reviewed project."""
        from exegesis_textual.services.support_export import write_project_support_bundle
        reviewed = self.current_project_opening if project is None else project
        return self.service.export_project_support_bundle(reviewed, write_project_support_bundle, diagnostics=diagnostics)

    def search_documents(self, query: str):
        if _SEARCH_RENDERING.get():
            return SearchDisplay(self.service.search_project_for_display(query, max_results=50))
        return self.service.search_project(query, max_results=50)

    def activate_trust_retrieval(self, downloader=None) -> None:
        self.service.activate_trust_retrieval(downloader)

    def list_project_items(self) -> list[ProjectItem]:
        return self.service.list_project_items()

    def open_document(self, document_id: str) -> ShellDocumentSnapshot:
        document = self.service.open_document(document_id)
        return self._document_snapshot(document)

    def create_document(
        self,
        *,
        category: str,
        title: str,
        content: str,
        document_type: str,
        relative_path: str | None = None,
        model_run_id: str | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        confirm, source, confirmation_source = self._ui_confirmation_defaults(
            confirm, source, confirmation_source
        )
        template = self._client_template.get()
        if self._trusted_ui_boundary and model_run_id is None and template is not None and template == content:
            return self.service._create_client_template_document(
                category=category,
                title=title,
                content=content,
                document_type=document_type,
                relative_path=relative_path,
                confirm=confirm,
                source=source,
                confirmation_source=confirmation_source,
            )
        return self.service.create_document(
            category=category,
            title=title,
            content=content,
            document_type=document_type,
            relative_path=relative_path,
            model_run_id=model_run_id,
            confirm=confirm,
            source=source,
            confirmation_source=confirmation_source,
        )

    def _reviewed_notebook_archive_scope(self, expected_project_id: str) -> AbstractContextManager[None]:
        if not self._trusted_ui_boundary:
            raise PermissionError("The Notebook archive requires a reviewed confirmation.")
        return self.service._reviewed_notebook_archive_project(expected_project_id)

    def _create_reviewed_notebook_archive(
        self, *, title: str, content: str, relative_path: str,
        expected_project_id: str, compacted: bool, source: str, replacement: tuple[str, str, str] | None = None,
    ) -> ProjectItem:
        if not self._trusted_ui_boundary:
            raise PermissionError("The Notebook archive requires a reviewed confirmation.")
        return self.service._create_reviewed_notebook_archive(
            title=title, content=content, relative_path=relative_path,
            expected_project_id=expected_project_id, compacted=compacted, source=source, replacement=replacement,
        )

    def import_markdown_document(
        self,
        *,
        source_path: str | Path,
        category: str,
        relative_path: str | None = None,
        replace_existing: bool = False,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        if not isinstance(replace_existing, bool):
            raise TypeError("replace_existing must be a boolean")
        if replace_existing or self._confirmation_context.get() is not None:
            confirm, source, confirmation_source = self._ui_confirmation_defaults(confirm, source, confirmation_source)
        return self.service.import_markdown_document(
            source_path=source_path, category=category, relative_path=relative_path,
            replace_existing=replace_existing, confirm=confirm, source=source, confirmation_source=confirmation_source,
        )

    def rename_document(
        self,
        document_id: str,
        new_title: str,
        *,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        return self._relabel_document(
            self.service.rename_document, document_id, new_title,
            "Renaming a document requires user confirmation.",
            confirm, source, confirmation_source,
        )

    def move_document(
        self,
        document_id: str,
        new_relative_path: str,
        *,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        return self._relabel_document(
            self.service.move_document, document_id, new_relative_path,
            "Moving a document requires user confirmation.",
            confirm, source, confirmation_source,
        )

    def delete_document(
        self,
        document_id: str,
        *,
        display_label: str | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        confirm, source, confirmation_source = self._ui_confirmation_defaults(
            confirm, source, confirmation_source
        )
        return self.service.delete_document(
            document_id,
            display_label=display_label,
            confirm=confirm,
            source=source,
            confirmation_source=confirmation_source,
        )

    def list_trash_items(self) -> list[ProjectItem]:
        return self.service.list_trash_items()

    def read_trash_document(self, trash_id: str) -> ShellDocumentSnapshot:
        return self._document_snapshot(self.service.read_trash_document(trash_id))

    def restore_trash_document(
        self, trash_id: str, *, confirm: bool | None = None, source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        confirm, source, confirmation_source = self._ui_confirmation_defaults(
            confirm, source, confirmation_source
        )
        return self.service.restore_trash_document(
            trash_id, confirm=confirm, source=source, confirmation_source=confirmation_source
        )

    def restore_trash_document_as(
        self, trash_id: str, new_title: str, *, confirm: bool | None = None, source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        confirm, source, confirmation_source = self._ui_confirmation_defaults(
            confirm, source, confirmation_source
        )
        return self.service.restore_trash_document_as(
            trash_id,
            new_title,
            confirm=confirm,
            source=source,
            confirmation_source=confirmation_source,
        )

    def permanently_delete_trash_document(
        self, trash_id: str, *, confirm: bool | None = None, source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        confirm, source, confirmation_source = self._ui_confirmation_defaults(
            confirm, source, confirmation_source
        )
        return self.service.permanently_delete_trash_document(
            trash_id, confirm=confirm, source=source, confirmation_source=confirmation_source
        )

    def save_document(
        self, content: str | None = None, *, document_id: str | None = None,
        confirm: bool | None = None, source: str | None = None,
        confirmation_source: str | None = None,
        _autosave: bool = False,
    ) -> ShellDocumentSnapshot:
        """Save the engine's open document.

        A caller that names document_id has the save refused unless that is
        still the open document, so a save cannot land in a document another
        caller opened between this caller's open and its save.
        """
        if _autosave:
            if not self._trusted_ui_boundary or document_id is None or content is None:
                raise ValueError("Editor autosave requires trusted editor text and its open document")
            if confirm is not None or source is not None or confirmation_source is not None:
                raise ValueError("Editor autosave does not accept confirmation arguments")
            return self._document_snapshot(self.service._autosave_edited_document(content, document_id=document_id))
        confirm, source, confirmation_source = self._ui_confirmation_defaults(
            confirm, source, confirmation_source
        )
        document = self.service.save_document(
            content, document_id=document_id, confirm=confirm, source=source,
            confirmation_source=confirmation_source,
        )
        return self._document_snapshot(document)

    def _save_reviewed_editor_buffer(
        self, content: str, *, document_id: str, confirm: bool,
        source: str, confirmation_source: str | None,
    ) -> ShellDocumentSnapshot:
        if not self._trusted_ui_boundary or not confirm or confirmation_source != "user_ui":
            raise PermissionError("The editor save requires a reviewed Notebook request.")
        return self._document_snapshot(
            self.service._save_reviewed_editor_buffer(content, document_id=document_id, source=source)
        )

    def set_document_selection(self, start: int, end: int) -> None:
        self.service.set_document_selection(start=start, end=end)

    def add_excerpt_to_basket(
        self,
        *,
        item_id: str,
        label: str,
        source_document_id: str,
        source_document_type: str,
        selected_text: str,
        start: int,
        end: int,
        metadata: dict[str, Any] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> list[BasketItem]:
        basket = self._admit_basket_item(
            self._resolve_confirmation(confirm, source, confirmation_source),
            item_id,
            item_type="excerpt",
            label=label,
            payload={
                **dict(metadata or {}),
                "source_document_id": source_document_id,
                "source_document_type": source_document_type,
                "selected_text": selected_text,
                "start": start,
                "end": end,
            },
        )
        return list(basket.items)

    def add_document_to_basket(
        self,
        *,
        document_id: str,
        label: str,
        document_type: str,
        content: str,
        metadata: dict[str, Any] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> list[BasketItem]:
        basket = self._admit_basket_item(
            self._resolve_confirmation(confirm, source, confirmation_source),
            f"document:{document_id}",
            item_type="document",
            label=label,
            payload={
                **dict(metadata or {}),
                "document_id": document_id,
                "document_type": document_type,
                "content": content,
            },
        )
        return list(basket.items)

    def _admit_basket_item(self, resolved: _ResolvedConfirmation, item_id: str, **kwargs):
        kwargs.update(confirm=resolved.confirmed, source=resolved.source, confirmation_source=resolved.channel)
        if not self.service.has_project_store or resolved.confirmed is not True or not resolved.channel_trusted:
            return self.service.add_basket_item(item_id, **kwargs)
        with self.basket_admission_transaction():
            return self.service.add_basket_item(item_id, **kwargs)

    def project_basket_source_status(
        self,
        matched_items: tuple[BasketItem, ...] | BasketSourceTarget,
        *,
        status: str,
    ) -> bool:
        return self.service.project_basket_source_status(matched_items, status=status)

    def project_basket_trash_display(
        self,
        matched_items: tuple[BasketItem, ...] | BasketSourceTarget,
        *,
        source_slug: str,
        source_title: str,
    ) -> bool:
        return self.service.project_basket_trash_display(
            matched_items, source_slug=source_slug, source_title=source_title,
        )

    def project_basket_restore_display(
        self,
        matched_items: tuple[BasketItem, ...] | BasketSourceTarget,
        *,
        source_document_id: str,
        source_slug: str,
        source_title: str,
    ) -> bool:
        return self.service.project_basket_restore_display(
            matched_items, source_document_id=source_document_id,
            source_slug=source_slug, source_title=source_title,
        )

    def basket_admission_transaction(self):
        """Group synchronous basket admissions into one store publication.

        The manual search controller wraps its admission handlers here; do not
        await worker IO inside it.
        """
        return self.service.basket_admission_transaction()

    def document_write_transaction(self, *, replacement_label: str | None = None):
        """Group synchronous document mutations into one store publication.

        The replacing move wraps its delete and move here; do not await worker
        IO inside it.
        """
        return self.service.document_write_transaction(replacement_label=replacement_label)

    def remove_basket_item(self, item_id: str) -> list[BasketItem]:
        return list(self.service.remove_basket_item(item_id, **self._basket_removal_confirmation()).items)

    def clear_basket(self) -> None:
        self.service.clear_basket(**self._basket_removal_confirmation())

    def _basket_removal_confirmation(self) -> dict[str, Any]:
        resolved = self._resolve_confirmation(None, None, None)
        if resolved.in_dispatch_context and not is_trusted_confirmation_source(resolved.source):
            return dict(source=resolved.source, confirm=resolved.confirmed, confirmation_source=resolved.channel)
        return dict(source=resolved.source)

    def describe_state(self) -> dict[str, Any]:
        return self.service.describe_state()

    @staticmethod
    def _document_snapshot(document: DocumentState | DocumentSnapshot) -> ShellDocumentSnapshot:
        document_id = document.current_document_id or ""
        return ShellDocumentSnapshot(
            document_id=document_id,
            title=Path(document_id).name or document_id,
            content=document.current_document_content,
            dirty=document.dirty,
        )


__all__ = [
    "DocumentSelectionLike",
    "PatchProposalLike",
    "ShellDocumentSnapshot",
    "ShellEngineAdapter",
    "ShellEngineRewriteAdapter",
    "UpdatedDocumentLike",
]
