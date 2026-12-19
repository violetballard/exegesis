"""Document, folder and import actions."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

from exegesis_engine.api import is_model_or_provider_source
from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.action_handlers.core import (
    CREATE_CATEGORIES,
    MANUAL_SOURCES,
    ActionCall,
    conflict_card_result,
    handles,
)
from exegesis_textual.layout.modals import DEFAULT_IMPORT_CATEGORY, IMPORTABLE_PROJECT_CATEGORIES
from exegesis_textual.panes.document_pane import DocumentPane, register_document_fixture
from exegesis_textual.panes.project_browser_tree import ProjectBrowserTree
from exegesis_textual.services.imports import document_filename_error
from exegesis_textual.workflow.status import action_confirmation_message, cancelled_action_message


class DocumentActionsMixin:
    async def _dispatch_create_document_from_payload(
        self,
        category: str,
        payload: dict[str, object],
        *,
        confirmed: bool = False,
        source: str = "system",
        confirmation_source: str | None = None,
    ) -> AppActionResult:
        duplicate_action = str(payload.get("duplicate_action") or "").strip().casefold()
        if duplicate_action == "rename" and not str(payload.get("duplicate_title") or "").strip():
            return AppActionResult("failed", "Rename needs an alternate file name.")
        title = str(payload.get("duplicate_title") or payload.get("title") or "").strip()
        raw_memo_body = payload.get("content") if category == "Memos" else None
        if raw_memo_body is not None and not isinstance(raw_memo_body, str):
            return AppActionResult("failed", "Memo content must be text.")
        memo_body = raw_memo_body.strip() if isinstance(raw_memo_body, str) else ""
        if memo_body and not title:
            return AppActionResult("failed", "Name the memo to save its supplied text.")
        if not title:
            with self._engine_adapter.confirmation_context(confirmed, source, confirmation_source or source):
                if "_reviewed_folder" in payload:
                    await self._create_project_document(category, folder=str(payload["_reviewed_folder"]))
                else:
                    await self._create_project_document(category)
            return AppActionResult("completed", f"Created a new {self._category_document_type(category)} document.", status_label="Item created")
        folder = (str(payload["_reviewed_folder"]) if "_reviewed_folder" in payload
                  else self._resolve_model_document_folder_path(category, payload.get("folder")))
        if duplicate_action == "cancel":
            return AppActionResult("refused", cancelled_action_message(f"create_{self._category_document_type(category)}"))
        target_id = self._target_document_id(category, title, folder)
        existing_slug = next((slug for slug, document_id in self._document_id_by_slug.items() if document_id == target_id), None)
        if self._project_document_exists(target_id) and duplicate_action not in {"replace", "rename"}:
            replacement = self._active_document_identity_at_label(target_id)
            if replacement is None:
                return AppActionResult("failed", "The existing document changed. Request a new confirmation.")
            conflict_payload: dict[str, object] = {
                "title": title,
                "folder": folder,
                "_reviewed_folder": folder,
                "_reviewed_project": str(self._project_root),
                "_reviewed_create_replacement": replacement,
            }
            if memo_body:
                conflict_payload["content"] = memo_body
            return conflict_card_result(
                action_id=f"create_{self._category_document_type(category)}",
                label=f"New {self._category_document_type(category)}",
                message=f"{target_id} already exists. Replace it or enter a different name.",
                payload=conflict_payload,
                input_name="duplicate_title",
                input_placeholder="Alternate file name",
            )
        document_type = self._category_document_type(category)
        content_title = Path(title).stem or document_type.title()
        content = f"# {content_title}\n\n"
        # A request that supplied only a name gets this fixed template, which
        # the shell wrote; mark it so the engine does not record it as the
        # requester's text. Supplied memo text is never marked.
        template = contextlib.nullcontext() if memo_body else self._engine_adapter.client_template_context(content)
        if memo_body:
            content += f"{memo_body}\n"
        replace = duplicate_action == "replace"
        replaced = None
        service = self._engine_adapter.service
        try:
            with contextlib.ExitStack() as scopes:
                if replace:
                    scopes.enter_context(service.proposal_editor_staging())
                    scopes.enter_context(self._engine_adapter.document_write_transaction(replacement_label=target_id))
                    current = self._active_document_identity_at_label(target_id)
                    reviewed = payload.get("_reviewed_create_replacement")
                    if current is None or reviewed not in (current, list(current)):
                        return AppActionResult("failed", "The reviewed replacement target changed. Request a new confirmation.")
                    replaced = self._engine_adapter.delete_document(
                        target_id, display_label=Path(target_id).name, confirm=confirmed,
                        source=source, confirmation_source=confirmation_source,
                    )
                with template:
                    item = self._engine_adapter.create_document(
                        category=category, title=Path(target_id).name, content=content,
                        document_type=document_type, relative_path=target_id,
                        confirm=confirmed, source=source, confirmation_source=confirmation_source,
                    )
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            if replaced is not None:
                service.list_project_items()
            raise
        if replaced is not None:
            self._forget_replaced_project_item(replaced, existing_slug, target_id)
        slug = self._next_dynamic_slug(self._category_slug_prefix(category))
        self._document_id_by_slug[slug] = item.id
        register_document_fixture(
            registry=self.document_registry,
            slug=slug,
            title=item.label,
            location=item.id,
            summary=f"{item.label} in {category.lower()}.",
            content=content,
            document_type=document_type,
            is_transcript=(category == "Transcripts"),
        )
        self.query_one(ProjectBrowserTree).add_dynamic_entry(
            category=category,
            slug=slug,
            title=item.label,
            location=item.id,
            summary=f"{item.label} in {category.lower()}.",
            bullets=(f"Category: {category}", f"Location: {item.id}", f"Document type: {document_type}"),
        )
        await self.query_one(DocumentPane).open_document(slug, focus=False)
        self._sync_save_controls()
        self._set_status(f"Created {item.label} in {category}.")
        return AppActionResult("completed", f"Created {item.label}.", data={"document_slug": slug, "location": item.id}, status_label="Item created")

    def _dispatch_create_folder_from_payload(self, payload: dict[str, object], *, source: str = "system") -> AppActionResult:
        category = str(payload.get("category") or self._selected_project_category()).strip()
        if category not in IMPORTABLE_PROJECT_CATEGORIES:
            category = DEFAULT_IMPORT_CATEGORY
        name = str(payload.get("name") or "").strip()
        if not name:
            return AppActionResult("failed", "Folder creation needs a folder name.")
        folder_path = (self._safe_folder_path(str(payload["_reviewed_folder"])) if "_reviewed_folder" in payload
                       else self._resolve_model_folder_creation_path(category, name, payload.get("parent_folder")))
        if not folder_path.parts:
            return AppActionResult("failed", "Folder creation needs a valid folder name.")
        created = self._create_project_folder(category, folder_path, source=source)
        return AppActionResult("completed", f"{'Created' if created else 'Using existing'} folder {folder_path.as_posix()} in {category}.")

    def _dispatch_update_project_item_from_payload(self, payload: dict[str, object], *, source: str) -> AppActionResult:
        slug = self._find_project_document_slug(payload.get("document"))
        if slug is None:
            return AppActionResult("failed", "Select or name a project document to update.")
        fixture = self.document_registry.get(slug)
        document_id = self._document_id_by_slug.get(slug, "")
        raw_title = payload.get("duplicate_title") or payload.get("title")
        title = str(raw_title if raw_title is not None else (fixture.title if fixture else "")).strip()
        duplicate_action = str(payload.get("duplicate_action") or "").strip().casefold()
        if duplicate_action == "rename" and not str(payload.get("duplicate_title") or "").strip():
            return AppActionResult("failed", "Rename needs an alternate file name.")
        if duplicate_action == "cancel":
            return AppActionResult("refused", cancelled_action_message("update_selected_project_item"))
        reviewed_source = payload.get("_reviewed_update_source")
        reviewed_replacement = payload.get("_reviewed_update_replacement")
        if duplicate_action == "replace" and (reviewed_source is None or reviewed_replacement is None):
            return AppActionResult("failed", "Review the exact source and destination before replacing the document.")
        error = document_filename_error(title, default_suffix_bytes=0)
        if error:
            return AppActionResult("failed", error)
        category = self._category_for_document_id(document_id)
        if category is None:
            return AppActionResult("failed", "Selected project item is outside a visible document category.")
        if "_reviewed_folder" in payload:
            folder = str(payload["_reviewed_folder"])
            if folder and folder not in self._project_category_folders(category):
                return AppActionResult("failed", "The reviewed folder is no longer available. Request the move again.")
        elif payload.get("folder") is not None:
            try:
                folder = (self._resolve_model_move_folder(category, payload["folder"])
                          if is_model_or_provider_source(source)
                          else self._resolve_model_document_folder_path(category, payload["folder"]))
            except ValueError as exc:
                return AppActionResult("failed", str(exc))
        else:
            folder = self._folder_path_for_document_id(document_id)
        target_id = self._target_document_id(category, title, folder, allow_extensionless=True)
        if target_id == document_id:
            return AppActionResult("completed", f"No changes needed for {title}.", status_label="No changes needed")
        if target_id != document_id and self._project_document_exists(target_id) and duplicate_action not in {"replace", "rename"}:
            reviewed_source = reviewed_source or self._active_document_identity_at_label(document_id)
            reviewed_replacement = self._active_document_identity_at_label(target_id)
            if reviewed_source is None or reviewed_replacement is None:
                return AppActionResult("failed", "The source or destination changed. Open Update Item again.")
            return conflict_card_result(
                action_id="update_selected_project_item",
                label="Update item",
                message=f"{target_id} already exists. Replace it or enter a different name.",
                payload={"document": slug, "title": title, "folder": folder, "_reviewed_folder": folder,
                         "_reviewed_document": (str(self._project_root), document_id),
                         "_reviewed_update_source": reviewed_source,
                         "_reviewed_update_replacement": reviewed_replacement},
                input_name="duplicate_title",
                input_placeholder="Alternate file name",
            )
        self._project_update_failure = None
        updated = self._update_project_item(
            slug,
            title,
            folder,
            duplicate_action=duplicate_action or None,
            duplicate_title=str(payload.get("duplicate_title") or "") or None,
            **({"reviewed_source": reviewed_source} if reviewed_source is not None else {}),
            **({"reviewed_replacement": reviewed_replacement} if duplicate_action == "replace" else {}),
        )
        if updated:
            return AppActionResult("completed", f"Updated {title}.", status_label="Item updated")
        return AppActionResult("failed", getattr(self, "_project_update_failure", None) or "Project item was not updated.")

    def _dispatch_save_current_document(
        self,
        *,
        confirmed: bool,
        source: str,
        confirmation_source: str | None,
    ) -> AppActionResult:
        document = self.query_one(DocumentPane).active_document
        document_id = self._document_id_by_slug.get(document.slug)
        fixture = self.document_registry.get(document.slug)
        if document_id is None or fixture is None:
            return AppActionResult("failed", "The active document is unavailable.")
        if document.slug not in self._dirty_document_slugs:
            return AppActionResult("completed", f"No unsaved changes in {document.title}.", status_label="No unsaved changes")
        if is_model_or_provider_source(source):
            self._engine_adapter._save_reviewed_editor_buffer(
                fixture.content, document_id=document_id, confirm=confirmed,
                source=source, confirmation_source=confirmation_source,
            )
        else:
            self._engine_adapter.open_document(document_id)
            self._engine_adapter.save_document(
                fixture.content,
                document_id=document_id,
                confirm=confirmed,
                source=source,
                confirmation_source=confirmation_source,
            )
        self._mark_basket_sources(
            source_document_id=document_id,
            source_document_slug=document.slug,
            status="changed",
        )
        self._dirty_document_slugs.discard(document.slug)
        self._sync_save_controls()
        return AppActionResult("completed", f"Saved {document.title}.", status_label="Saved")


@handles("close_document_tab")
async def _close_document_tab(app, call: ActionCall) -> AppActionResult:
    document_pane = app.query_one(DocumentPane)
    closing_title = document_pane.active_document.title
    app._save_dirty_documents()
    if app._dirty_document_slugs:
        await app._show_document_save_failure()
        return AppActionResult("failed", "Could not save changes. The document tab remains open.")
    closed = await document_pane.close_active_document()
    if closed:
        active = document_pane.active_document
        app._set_status(f"Closed tab. Active document: {active.title}")
        app._show_document_subject(active)
        return AppActionResult("completed", f"Closed {closing_title}.", data={"closed_document": closing_title})
    return AppActionResult("refused", "The main draft stays open as the anchor document.")


@handles("save_current_document")
async def _save_current_document(app, call: ActionCall) -> AppActionResult:
    try:
        return app._dispatch_save_current_document(
            confirmed=call.confirmed,
            source=call.source,
            confirmation_source=call.confirmation_source,
        )
    except Exception:
        # Storage exceptions may contain private paths or credentials.
        await app._show_document_save_failure()
        return AppActionResult("failed", "Could not save changes. Your changes remain open.",
            audit_metadata=call.audit)


async def _create_document(app, call: ActionCall, opener: str, created: AppActionResult) -> AppActionResult:
    try:
        if call.from_model or call.payload.get("title"):
            return await app._dispatch_create_document_from_payload(
                CREATE_CATEGORIES[call.action_id], call.payload,
                confirmed=call.confirmed, source=call.source, confirmation_source=call.confirmation_source,
            )
        with app._engine_adapter.confirmation_context(
            call.confirmed or call.source in MANUAL_SOURCES, call.source, call.confirmation_source or call.source
        ):
            await getattr(app, opener)()
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        message = "Could not create the document."
        if not call.from_model:
            app.notify(message, severity="error")
        return AppActionResult("failed", message)
    return created


@handles("create_draft")
async def _create_draft(app, call: ActionCall) -> AppActionResult:
    return await _create_document(app, call, "action_create_draft", AppActionResult("completed", "Created a new draft.", status_label="Item created"))


@handles("create_memo")
async def _create_memo(app, call: ActionCall) -> AppActionResult:
    return await _create_document(app, call, "action_create_memo", AppActionResult("completed", "Created a new memo.", status_label="Item created"))


@handles("create_summary")
async def _create_summary(app, call: ActionCall) -> AppActionResult:
    return await _create_document(app, call, "action_create_summary",
                                  AppActionResult("completed", "Created a new summary document.", status_label="Item created"))


@handles("create_transcript")
async def _create_transcript(app, call: ActionCall) -> AppActionResult:
    return await _create_document(app, call, "action_create_transcript",
                                  AppActionResult("completed", "Created a new transcript.", status_label="Item created"))


@handles("create_literature")
async def _create_literature(app, call: ActionCall) -> AppActionResult:
    return await _create_document(app, call, "action_create_literature",
                                  AppActionResult("completed", "Created a new literature document.", status_label="Item created"))


@handles("create_folder")
async def _create_folder(app, call: ActionCall) -> AppActionResult:
    if call.payload.get("name"):
        return app._dispatch_create_folder_from_payload(call.payload, source=call.source)
    if call.from_model:
        return AppActionResult("failed", "Folder creation needs a folder name.")
    await app.action_create_folder()
    return AppActionResult("completed", "New folder dialog opened.")


@handles("update_selected_project_item")
async def _update_selected_project_item(app, call: ActionCall) -> AppActionResult:
    if call.payload or call.from_model:
        if not call.confirmed:
            return AppActionResult("pending_confirmation", action_confirmation_message(call.action_id))
        if "_folder_update" in call.payload:
            if call.source not in MANUAL_SOURCES:
                return AppActionResult("refused", "Folder updates require the Update Item dialog.")
            try:
                opening, category, source_folder = call.payload["_folder_update"]
                message = app._update_folder_item(
                    opening, category, source_folder, str(call.payload["title"]), str(call.payload["folder"]),
                )
            except FileExistsError:
                return AppActionResult("failed", "The destination is occupied. Choose another folder name or location.")
            except (RuntimeError, ValueError, OSError):
                return AppActionResult("failed", "Could not move the folder. Check that the source and destination are still available.")
            return AppActionResult("completed", message)
        if call.from_model and "_reviewed_update_source" not in call.payload:
            return AppActionResult("failed", "Review the exact document before confirming its update.")
        try:
            with app._engine_adapter.confirmation_context(call.confirmed, call.source, call.confirmation_source):
                return app._dispatch_update_project_item_from_payload(call.payload, source=call.source)
        except Exception:
            # Storage exceptions may contain private paths, and the item may already have moved.
            return AppActionResult("failed", "The item update could not be completed. Check the project before trying again.",
                audit_metadata=call.audit)
    await app.action_update_selected_project_item()
    return AppActionResult("completed", "Item update dialog opened.")


@handles("import_folder")
async def _import_folder(app, call: ActionCall) -> AppActionResult:
    from exegesis_textual.layout.modals import ImportMarkdownModal as ImportPicker
    if call.payload or call.from_model:
        return AppActionResult("refused", "Choose the folder manually in Import.")
    if not isinstance(app.screen, ImportPicker):
        return AppActionResult("refused", "Open Import and choose a folder first.")
    if not app.screen.import_current_folder():
        return AppActionResult("refused", "No Markdown files to import.")
    return AppActionResult("completed", "Folder import started.")


@handles("import_document")
async def _import_document(app, call: ActionCall) -> AppActionResult:
    await app.action_import_document()
    return AppActionResult("completed", "Import opened.")
