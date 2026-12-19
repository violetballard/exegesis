from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from textual.widgets import Markdown, OptionList

from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.modals import TranscriptWarningModal
from exegesis_engine.api import BasketItem
from exegesis_engine.api.durable_basket import BasketSourceTarget
from exegesis_textual.panes.basket_pane import (
    BASKET_DOCUMENTS_LIST_ID,
    BASKET_EXCERPTS_LIST_ID,
    BasketEntry,
    BasketPane,
)
from exegesis_textual.panes.document_pane import DocumentPane, fixture_is_transcript
from exegesis_textual.panes.inspector_pane import InspectorPane
from exegesis_textual.panes.project_browser_tree import ProjectBrowserTree
from exegesis_textual.services.imports import is_safe_external_link


class BasketControllerMixin:
    def _basket_entry_is_transcript(self, entry: BasketEntry) -> bool:
        fixture = self.document_registry.get(entry.source_document_slug or "")
        if entry.source_document_type == "transcript" or (fixture is not None and fixture_is_transcript(fixture)):
            return True
        return self._engine_adapter.is_transcript_basket_item(BasketItem(
            id=entry.slug, item_type=entry.kind, label=entry.source,
            payload={"source_document_id": entry.source_document_id, "source_document_type": entry.source_document_type},
        ))

    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        basket_entry = self.query_one(BasketPane).get_entry(event.option.id)
        if basket_entry is not None:
            await self._handle_basket_selection(basket_entry)
            return
        label = event.option.prompt
        control_id = event.option_list.id or "pane"
        self._set_status(f"Selected {control_id} item: {label.plain if hasattr(label, 'plain') else label}")

    async def _handle_basket_selection(self, entry: BasketEntry) -> None:
        kind_label = "document" if entry.kind == "document" else "excerpt"
        self._set_status(f"Selected basket {kind_label} from {entry.source}")
        self._show_basket_subject(entry)

    async def on_markdown_link_clicked(self, event: Markdown.LinkClicked) -> None:
        href = event.href
        if not href.startswith("exegesis://document/"):
            if href.startswith("exegesis://basket/"):
                event.stop()
                event.prevent_default()
                await self._open_basket_entry_link(href)
                return
            if not is_safe_external_link(href):
                event.stop()
                event.prevent_default()
                self._set_status("Blocked unsafe link action.")
                return
            self.open_url(href)
            return
        event.stop()
        event.prevent_default()
        parsed = urlparse(href)
        slug = unquote(parsed.path.lstrip("/"))
        if not slug or slug not in self.document_registry:
            self._set_status("Linked document is no longer available.")
            return
        query = parse_qs(parsed.query)
        start = self._first_int_query_value(query, "start")
        end = self._first_int_query_value(query, "end")
        await self._open_inspector_document(slug, start, end)

    async def _open_inspector_document(self, slug: str, start: int | None, end: int | None) -> None:
        document_pane = self.query_one(DocumentPane)
        if start is not None and end is not None:
            result = await self.dispatch_app_action("open_search_result", {"document_slug": slug, "start": start, "end": end}, source="button")
        else:
            result = await self.dispatch_app_action("open_document", {"document": slug}, source="button")
        if result.status != "completed":
            self._set_status(result.message)
            return
        document_pane.focus_editor()
        self._sync_save_controls()
        self._show_document_subject(self.document_registry[slug])
        self._set_status(f"Opened {self.document_registry[slug].title} from inspector.")

    async def on_inspector_pane_go_to_excerpt_requested(self, message: InspectorPane.GoToExcerptRequested) -> None:
        await self._go_to_basket_excerpt(message.entry_id)

    async def _go_to_basket_excerpt(self, entry_id: str) -> None:
        entry = self.query_one(BasketPane).get_entry(entry_id)
        if entry is None or not self._basket_excerpt_can_navigate(entry):
            self.notify("The excerpt's source passage is no longer available.", severity="warning")
            return
        slug, start, end = entry.source_document_slug, entry.selection_start, entry.selection_end
        assert slug is not None and start is not None and end is not None
        content = self.document_registry[slug].content
        if end > len(content) or content[start:end].strip() != entry.content:
            self.notify("The source changed. The saved excerpt no longer matches that location.", severity="warning")
            return
        await self._open_inspector_document(slug, start, end)

    async def _open_basket_entry_link(self, href: str) -> None:
        parsed = urlparse(href)
        basket_slug = unquote(parsed.path.lstrip("/"))
        entry = self.query_one(BasketPane).get_entry(basket_slug)
        if entry is None:
            self._set_status("Basket snapshot is no longer available.")
            return
        if entry.source_status != "source_deleted":
            await self._go_to_basket_excerpt(basket_slug)
            return
        document_pane = self.query_one(DocumentPane)
        is_transcript = self._basket_entry_is_transcript(entry)
        await document_pane.open_readonly_snapshot(
            slug=self._basket_snapshot_slug(entry),
            title=entry.source,
            content=entry.content,
            document_type="transcript" if is_transcript else ("excerpt" if entry.kind == "excerpt" else entry.source_document_type),
            status="source_deleted",
            focus=False,
            source_document_id=self._basket_capture_history_id(entry),
        )
        self._show_document_subject(document_pane.active_document)
        self._set_status(f"Opened deleted-source basket snapshot: {entry.source}.")

    def _basket_capture_history_id(self, entry: BasketEntry) -> str | None:
        bound_at = entry.source_reference_at or entry.captured_at
        if entry.source_document_id is None or bound_at is None:
            return entry.source_document_id
        return self._engine_adapter.service.resolve_basket_capture_document_id(
            entry.source_document_id, bound_at,
        )

    def _first_int_query_value(self, query: dict[str, list[str]], key: str) -> int | None:
        values = query.get(key)
        if not values:
            return None
        try:
            return int(values[0])
        except ValueError:
            return None

    async def on_document_pane_excerpt_requested(self, message: DocumentPane.ExcerptRequested) -> None:
        result = await self.dispatch_app_action("add_excerpt_to_basket",
            {"document": message.slug, "excerpt": message.excerpt_text, "start": message.start, "end": message.end}, source="button")
        self._set_status(result.message)

    async def on_document_pane_document_requested(self, message: DocumentPane.DocumentRequested) -> None:
        result = await self.dispatch_app_action("add_document_to_basket", {"document": message.slug}, source="button")
        self._set_status(result.message)

    def _add_document_slug_to_basket(self, slug: str) -> bool:
        active = self.document_registry.get(slug)
        if active is None:
            return False
        if fixture_is_transcript(active) and not self._current_project_is_confidential():
            self.push_screen(TranscriptWarningModal())
            self._set_status("Transcript blocked from basket in non-confidential model mode.")
            return False
        document_id = self._document_id_by_slug.get(slug, active.location)
        item_id = f"document:{document_id}"
        items = self._engine_adapter.add_document_to_basket(
            document_id=document_id,
            label=active.title,
            document_type=active.document_type,
            content=active.content,
            metadata={
                "source_document_slug": slug,
                "source_title": active.title,
                **self._basket_source_metadata(),
            },
        )
        entry = self._sync_basket_from_engine_items(items, selected_item_id=item_id)
        self._set_status(f"Added document {active.title} to the basket.")
        self._show_basket_subject(entry)
        return True

    def _sync_basket_from_engine_items(self, items: list[BasketItem], *, selected_item_id: str | None = None) -> BasketEntry:
        basket = self.query_one(BasketPane)
        seen = {item.id for item in items}
        for slug in list(basket.entries):
            if slug not in seen:
                basket.remove_entry(slug)
        selected_entry: BasketEntry | None = None
        for item in items:
            entry = self._basket_entry_from_engine_item(item)
            basket.add_entry(entry)
            if item.id == selected_item_id:
                selected_entry = entry
        self._refresh_notebook_context_meter()
        if selected_entry is not None:
            return selected_entry
        if items:
            return self._basket_entry_from_engine_item(items[-1])
        raise RuntimeError("basket sync requires at least one item")

    def _refresh_basket_from_engine(self) -> None:
        basket = self.query_one(BasketPane)
        items = self._engine_adapter.service.basket_snapshot().items
        seen = {item.id for item in items}
        for slug in list(basket.entries):
            if slug not in seen:
                basket.remove_entry(slug)
        for item in items:
            basket.add_entry(self._basket_entry_from_engine_item(item))
        self._refresh_notebook_context_meter()

    def _basket_source_metadata(self) -> dict[str, str]:
        return {
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "source_status": "current",
        }

    def _basket_entry_from_engine_item(self, item: BasketItem) -> BasketEntry:
        payload = dict(item.payload)
        if item.item_type == "document":
            return self._document_basket_entry(item, payload)
        return self._excerpt_basket_entry(item, payload)

    def _document_basket_entry(self, item: BasketItem, payload: dict) -> BasketEntry:
        document_id = str(payload.get("document_id") or "")
        shell_slug = str(self._slug_for_document_id(document_id) or "")
        title = str(payload.get("source_title") or item.label)
        document_type = str(payload.get("document_type") or "document")
        content = str(payload.get("content") or "")
        source_status = str(payload.get("source_status") or "current")
        captured_at = str(payload.get("captured_at") or "")
        return BasketEntry(
            slug=item.id,
            kind="document",
            title="Document",
            source=title,
            source_document_slug=shell_slug or None,
            source_document_type=document_type,
            summary="",
            bullets=(
                f"Source file: {document_id}",
                f"Captured at: {captured_at or 'unknown'}",
            ),
            content=content,
            document_slug=shell_slug or None,
            source_document_id=document_id or None,
            source_reference_at=str(payload.get("source_reference_at") or "") or None,
            source_status=source_status,
            captured_at=captured_at or None,
        )

    def _excerpt_basket_entry(self, item: BasketItem, payload: dict) -> BasketEntry:
        source_document_id = str(payload.get("source_document_id") or "")
        shell_slug = str(self._slug_for_document_id(source_document_id) or "")
        title = str(payload.get("source_title") or item.label)
        document_type = str(payload.get("source_document_type") or "document")
        selected_text = str(payload.get("selected_text") or "")
        source_status = str(payload.get("source_status") or "current")
        captured_at = str(payload.get("captured_at") or "")
        selection_start = self._coerce_optional_int(payload.get("start"))
        selection_end = self._coerce_optional_int(payload.get("end"))
        return BasketEntry(
            slug=item.id,
            kind="excerpt",
            title="Excerpt",
            source=title,
            source_document_slug=shell_slug or None,
            source_document_type=document_type,
            summary="",
            bullets=(
                f"Source file: {source_document_id}",
                f"Captured at: {captured_at or 'unknown'}",
            ),
            content=selected_text,
            document_slug=shell_slug or None,
            source_document_id=source_document_id or None,
            source_reference_at=str(payload.get("source_reference_at") or "") or None,
            source_status=source_status,
            captured_at=captured_at or None,
            selection_start=selection_start,
            selection_end=selection_end,
        )

    def _slug_for_document_id(self, document_id: str) -> str | None:
        direct = next((slug for slug, candidate in self._document_id_by_slug.items() if candidate == document_id), None)
        if direct is not None:
            return direct
        label = self._engine_adapter.active_document_label(document_id)
        if label is None:
            return None
        return next((slug for slug, candidate in self._document_id_by_slug.items() if candidate == label), None)

    def _mark_basket_sources(
        self,
        *,
        source_document_id: str | None = None,
        source_document_slug: str | None = None,
        status: str,
    ) -> None:
        target = BasketSourceTarget(source_document_id, source_document_slug, tuple(self._document_id_by_slug.items()))
        if self._engine_adapter.project_basket_source_status(target, status=status):
            self._refresh_basket_from_engine()
            self._refresh_notebook_context_meter()

    def _rebind_basket_sources_after_restore(
        self,
        *,
        old_source_document_id: str | None,
        old_source_document_slug: str | None,
        new_source_document_id: str,
        new_source_document_slug: str,
        source_title: str,
    ) -> None:
        target = BasketSourceTarget(
            old_source_document_id, old_source_document_slug, tuple(self._document_id_by_slug.items()),
        )
        if self._engine_adapter.project_basket_restore_display(
            target, source_document_id=new_source_document_id,
            source_slug=new_source_document_slug, source_title=source_title,
        ):
            self._refresh_basket_from_engine()
            self._refresh_notebook_context_meter()

    def _rebind_basket_sources_to_trash(
        self,
        *,
        old_source_document_id: str | None,
        old_source_document_slug: str | None,
        trash_source_document_slug: str,
        source_title: str,
    ) -> None:
        target = BasketSourceTarget(
            old_source_document_id, old_source_document_slug, tuple(self._document_id_by_slug.items()),
        )
        if self._engine_adapter.project_basket_trash_display(
            target, source_slug=trash_source_document_slug, source_title=source_title,
        ):
            self._refresh_basket_from_engine()
            self._refresh_notebook_context_meter()

    def _add_marked_project_documents_to_basket(self) -> bool:
        marked = self.query_one(ProjectBrowserTree).marked_entry_infos(kinds={"entry"})
        eligible = [info.slug for info in marked if info.slug is not None and info.slug in self.document_registry]
        if not eligible:
            return False
        added = 0
        blocked = 0
        for slug in eligible:
            fixture = self.document_registry.get(slug)
            if fixture is None:
                continue
            if fixture_is_transcript(fixture) and not self._current_project_is_confidential():
                blocked += 1
            elif self._add_document_slug_to_basket(slug):
                added += 1
        if blocked:
            self.push_screen(TranscriptWarningModal())
        if added:
            self.query_one(ProjectBrowserTree).clear_marked_entries(set(eligible))
        status = _marked_documents_basket_status(added, blocked)
        if status is not None:
            self._set_status(status)
        return True

    def _delete_selected_basket_item(self) -> AppActionResult:
        selected = self.query_one(BasketPane).selected_entry()
        if selected is None:
            message = "Select a basket item first."
            self._set_status(message)
            return AppActionResult("failed", message)
        items = self._engine_adapter.remove_basket_item(selected.slug)
        self.query_one(BasketPane).remove_entry(selected.slug)
        if items:
            self._sync_basket_from_engine_items(items, selected_item_id=items[-1].id)
        else:
            self._refresh_notebook_context_meter()
        message = f"Removed {selected.source} from the basket."
        self._set_status(message)
        self._show_document_subject(self.query_one(DocumentPane).active_document, refresh_notebook_context=False)
        return AppActionResult("completed", message)


def _marked_documents_basket_status(added: int, blocked: int) -> str | None:
    """Status line after adding marked documents; None when nothing was added or blocked."""
    if added and blocked:
        return f"Added {added} documents to the basket. Blocked {blocked} transcript documents."
    if added:
        return f"Added {added} documents to the basket."
    if blocked:
        return "Transcript documents are blocked from basket in non-confidential model mode."
    return None
