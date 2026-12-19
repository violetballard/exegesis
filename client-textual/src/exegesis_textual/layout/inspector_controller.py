from __future__ import annotations

from dataclasses import dataclass, replace
from math import ceil
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote, urlencode
from textual.worker import Worker

from exegesis_shared.utils.document_names import DOCUMENT_CATEGORY_TYPES
from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.action_handlers.core import ActionCall
from exegesis_textual.layout.modals import SummaryProgressModal
from exegesis_textual.layout.project_modals import DuplicateDocumentModal
from exegesis_textual.panes.basket_pane import BasketEntry
from exegesis_textual.panes.document_pane import DocumentPane, fixture_is_transcript, register_document_fixture
from exegesis_textual.panes.inspector_pane import InspectorPane, escape_markdown_heading
from exegesis_textual.panes.project_browser_tree import ProjectBrowserTree
from exegesis_textual.panes.project_pane import ProjectNodeInfo
from exegesis_textual.workflow.mistral_chat import ChatMessage
from exegesis_textual.workflow.workflow_pane import TERMINAL_CONTEXT_WINDOW_TOKENS, WorkflowPane


@dataclass(frozen=True)
class InspectorSummarySource:
    title: str
    document_type: str
    content: str
    document_slug: str | None = None
    available: bool = True
    is_excerpt: bool = False


_UNAVAILABLE_SOURCE_STATUSES = frozenset({"trashed", "source_deleted", "source_unavailable"})
_BASKET_EMPHASISED_BULLET_LABELS = frozenset({"Source file", "Captured at"})


def _basket_source_available(entry: BasketEntry) -> bool:
    return entry.source_status not in _UNAVAILABLE_SOURCE_STATUSES


def _basket_excerpt_note(content: str) -> str:
    """An excerpt is shown as captured, cut to the inspector's 480-character note."""
    return content if len(content) <= 480 else content[:479].rstrip() + "…"


def _basket_subject_summary(entry: BasketEntry) -> str:
    status = escape_markdown_heading(entry.source_status.replace("_", " ").capitalize())
    return f"{entry.summary} Source status: **{status}**".strip()


def _basket_subject_bullets(entry: BasketEntry) -> tuple[str, ...]:
    """Inspector bullets for a basket entry, with the source file and capture time emphasised.

    The source status is shown in the summary, so a stale "Source status:" bullet is dropped.
    """
    if entry.kind == "document":
        bullets: tuple[str, ...] = (
            f"Source file: {entry.source_document_id or 'unknown'}",
            f"Captured at: {entry.captured_at or 'unknown'}",
        )
    else:
        bullets = tuple(bullet for bullet in entry.bullets if not bullet.startswith("Source status:"))
    return tuple(
        f"{label}: **{escape_markdown_heading(value)}**" if label in _BASKET_EMPHASISED_BULLET_LABELS and separator else bullet
        for bullet in bullets
        for label, separator, value in (bullet.partition(": "),)
    )


def _summary_prompt(size: str, source_label: str, word_count: int) -> str:
    return (
        f"Write a {size} summary of {source_label}, aiming for {word_count} words when the source supports it. "
        "Use only claims supported by the source text. Preserve its figures, qualifications, and limitations. "
        "Use fewer words when needed to avoid adding details or speculation. Save-ready summary text only."
    )


class InspectorControllerMixin:
    _inspector_summary_source: InspectorSummarySource | None = None
    _inspector_history_document_id: str | None = None
    _inspector_history_retained: bool = False

    def on_inspector_pane_restore_chat_requested(self, message: InspectorPane.RestoreChatRequested) -> None:
        source = self._inspector_summary_source
        if source is not None and source.available and source.document_slug == message.document_slug:
            self._restore_compacted_conversation_chat(message.document_slug)

    async def on_inspector_pane_summary_requested(self, message: InspectorPane.SummaryRequested) -> None:
        if message.size in {"short", "medium", "long"}:
            await self.dispatch_app_action(f"save_{message.size}_summary", source="button")

    def on_summary_progress_modal_cancel_requested(self, message: SummaryProgressModal.CancelRequested) -> None:
        self._workflow_backend.cancel(message.chat_slug)
        self._set_status("Cancelling summary generation.")

    def _request_summary(
        self, size: str, word_count: int, source: InspectorSummarySource | None = None, *,
        approval: ActionCall | None = None,
    ) -> Worker[AppActionResult] | None:
        self._save_dirty_documents()
        if not self._workflow_backend.is_configured():
            self._set_status("Open Model Settings and save an API key before generating summaries.")
            request_settings = getattr(self, "shell_request_model_settings", None)
            if callable(request_settings):
                request_settings()
            return
        return self.run_worker(
            self._save_summary_from_inspector(
                size, word_count, source if source is not None else self._summary_source(), approval=approval,
            ),
            thread=False,
            exclusive=True,
            group="inspector-summary",
        )

    async def _generate_summary_action(
        self, size: str, source: InspectorSummarySource | None = None, *, approval: ActionCall | None = None,
    ) -> AppActionResult:
        worker = self._request_summary(size, {"short": 100, "medium": 500, "long": 1000}[size], source, approval=approval)
        if worker is None:
            return AppActionResult("refused", "Configure a model before generating a summary.")
        return await worker.wait()

    def _show_subject(
        self,
        title: str,
        summary: str,
        bullets: tuple[str, ...],
        note: str | None = None,
        *,
        title_href: str | None = None,
        selection_type: str | None = None,
        word_count: int | None = None,
        token_count: int | None = None,
        token_capacity: int | None = None,
        allow_summary_actions: bool = False,
        excerpt_entry_id: str | None = None,
    ) -> None:
        self._inspector_summary_source = None
        self._inspector_history_document_id = None
        self._inspector_history_retained = False
        self.query_one(InspectorPane).show_subject(
            title,
            summary,
            bullets,
            note,
            title_href=title_href,
            selection_type=selection_type,
            word_count=word_count,
            token_count=token_count,
            token_capacity=token_capacity,
            allow_summary_actions=allow_summary_actions,
            excerpt_entry_id=excerpt_entry_id,
        )

    def _show_document_subject(
        self,
        fixture,
        *,
        summary: str | None = None,
        bullets: tuple[str, ...] | None = None,
        note: str | None = None,
        refresh_notebook_context: bool = True,
    ) -> None:
        available = self.query_one(DocumentPane).document_view_status(fixture.slug) not in {"trashed", "source_deleted"}
        self._show_subject(
            fixture.title,
            summary or "",
            bullets or (),
            note or self._document_excerpt(fixture.content),
            title_href=self._document_link_href(fixture.slug),
            selection_type=fixture.document_type,
            word_count=self._count_words(fixture.content),
            token_count=self._estimate_tokens(fixture.content),
            allow_summary_actions=available and (
                not fixture_is_transcript(fixture) or self._current_project_is_confidential()
            ),
        )
        self._inspector_summary_source = InspectorSummarySource(
            fixture.title, "transcript" if fixture.is_transcript else fixture.document_type, fixture.content, fixture.slug, available,
        )
        snapshot_id = self.query_one(DocumentPane).snapshot_source_document_id(fixture.slug)
        self._inspector_history_document_id = snapshot_id or self._document_id_by_slug.get(fixture.slug)
        self._inspector_history_retained = snapshot_id is not None or (
            self.query_one(DocumentPane).document_view_status(fixture.slug) == "source_deleted"
        )
        if available and self._is_saved_notebook_conversation_slug(fixture.slug):
            self.query_one(InspectorPane).set_restore_chat(fixture.slug)
        self._sync_save_controls()
        if refresh_notebook_context:
            self._refresh_notebook_context_meter()

    def _show_trash_subject(self, info: ProjectNodeInfo) -> None:
        fixture = self.document_registry.get(info.slug or "")
        content = fixture.content if fixture is not None else self._read_trash_document_content(info.slug)
        metadata = self._trash_metadata_by_slug.get(info.slug or "", {})
        original_id = str(metadata.get("original_id") or info.note or "")
        trashed_at = str(metadata.get("trashed_at") or "")
        document_type = self._document_type_for_document_id(original_id)
        bullets = (
            *info.bullets,
            f"Original location: {original_id or 'Unknown'}",
            f"Deleted at: {trashed_at or 'Unknown'}",
        )
        note = self._document_excerpt(content) if content else "Trash file content is unavailable."
        self._show_subject(
            info.title,
            info.summary,
            bullets,
            note,
            selection_type=document_type,
            word_count=self._count_words(content) if content else None,
            token_count=self._estimate_tokens(content) if content else None,
            allow_summary_actions=False,
        )
        self._inspector_summary_source = InspectorSummarySource(info.title, document_type, content, available=False)
        self._inspector_history_document_id = str(metadata.get("internal_id") or "") or None
        self._inspector_history_retained = True

    def _read_trash_document_content(self, slug: str | None) -> str:
        if slug is None:
            return ""
        trash_id = self._trash_id_by_slug.get(slug)
        return self._read_trash_document_content_by_id(trash_id)

    def _read_trash_document_content_by_id(self, trash_id: str | None) -> str:
        if trash_id is None:
            return ""
        try:
            return self._engine_adapter.read_trash_document(trash_id).content
        except (FileNotFoundError, RuntimeError, ValueError, OSError):
            return ""

    def _document_type_for_document_id(self, document_id: str) -> str:
        category = self._category_for_document_id(document_id)
        return DOCUMENT_CATEGORY_TYPES.get(category or "", "document")

    def _show_chat_subject(self, chat) -> None:
        self._show_subject(
            chat.title,
            chat.summary,
            chat.bullets,
            None,
            token_count=self._estimate_chat_tokens(chat),
            token_capacity=self._workflow_context_window_tokens(),
        )

    def _workflow_context_window_tokens(self) -> int:
        try:
            workflow = self.query_one(WorkflowPane)
        except Exception:
            return TERMINAL_CONTEXT_WINDOW_TOKENS
        context_window = getattr(workflow, "_context_window_tokens", None)
        if callable(context_window):
            try:
                return int(context_window())
            except (TypeError, ValueError):
                return TERMINAL_CONTEXT_WINDOW_TOKENS
        return TERMINAL_CONTEXT_WINDOW_TOKENS

    def _document_excerpt(self, text: str) -> str:
        excerpt = " ".join(text.strip().split())
        if len(excerpt) > 480:
            return f"{excerpt[:479].rstrip()}…"
        return excerpt

    def _document_link_href(self, slug: str, selection_range: tuple[int, int] | None = None) -> str:
        href = f"exegesis://document/{quote(slug, safe='')}"
        if selection_range is None:
            return href
        start, end = selection_range
        return f"{href}?{urlencode({'start': start, 'end': end})}"

    def _basket_entry_link_href(self, entry: BasketEntry) -> str | None:
        if entry.source_status == "source_deleted" or self._basket_excerpt_can_navigate(entry):
            return f"exegesis://basket/{quote(entry.slug, safe='')}"
        if not _basket_source_available(entry):
            return None
        if entry.source_document_slug is None or entry.source_document_slug not in self.document_registry:
            return None
        return self._document_link_href(entry.source_document_slug)

    def _basket_excerpt_can_navigate(self, entry: BasketEntry) -> bool:
        start, end = entry.selection_start, entry.selection_end
        return (entry.kind == "excerpt" and _basket_source_available(entry)
                and entry.source_document_slug in self.document_registry
                and start is not None and end is not None and 0 <= start < end)

    def _basket_snapshot_slug(self, entry: BasketEntry) -> str:
        safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", entry.slug).strip("-") or "snapshot"
        return f"basket-snapshot-{safe_slug}"

    def _coerce_optional_int(self, value: object) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _show_basket_subject(self, entry: BasketEntry) -> None:
        source_type = "transcript" if self._basket_entry_is_transcript(entry) else entry.source_document_type
        is_source_entry = entry.kind in {"document", "excerpt"}
        available = _basket_source_available(entry)
        note = _basket_excerpt_note(entry.content) if entry.kind == "excerpt" else self._document_excerpt(entry.content)
        self._show_subject(
            entry.source,
            _basket_subject_summary(entry),
            _basket_subject_bullets(entry),
            note,
            title_href=self._basket_entry_link_href(entry),
            selection_type="excerpt" if entry.kind == "excerpt" else entry.source_document_type,
            word_count=self._count_words(entry.content),
            token_count=self._estimate_tokens(entry.content),
            excerpt_entry_id=entry.slug if self._basket_excerpt_can_navigate(entry) else None,
            allow_summary_actions=is_source_entry and available and (
                source_type != "transcript" or self._current_project_is_confidential()
            ),
        )
        if is_source_entry:
            self._inspector_history_document_id = (
                entry.source_document_id if available else self._basket_capture_history_id(entry)
            )
            self._inspector_history_retained = not available
            self._inspector_summary_source = InspectorSummarySource(
                entry.source, source_type, entry.content, available=available, is_excerpt=entry.kind == "excerpt",
            )

    def _summary_source(self) -> InspectorSummarySource:
        source = self._inspector_summary_source
        if source is not None and source.document_slug is None:
            return source
        fixture = self.document_registry.get(source.document_slug) if source is not None else None
        if source is not None and fixture is None:
            return source
        if fixture is None:
            fixture = self.query_one(DocumentPane).active_document
        return InspectorSummarySource(
            fixture.title, "transcript" if fixture.is_transcript else fixture.document_type, fixture.content,
            available=self.query_one(DocumentPane).document_view_status(fixture.slug) not in {"trashed", "source_deleted"},
        )

    async def _save_summary_from_inspector(
        self, size: str, word_count: int, source: InspectorSummarySource | None = None, *,
        approval: ActionCall | None = None,
    ) -> AppActionResult:
        document_pane = self.query_one(DocumentPane)
        active = source if source is not None else self._summary_source()
        refusal = self._summary_refusal(active)
        if refusal is not None:
            self._set_status(refusal)
            return AppActionResult("refused", refusal)
        target_adapter = self._engine_adapter
        opening = target_adapter.current_project_opening

        def project_is_current() -> bool:
            return self._engine_adapter is target_adapter and target_adapter.current_project_opening is opening

        source_label = f"excerpt from {active.title}" if active.is_excerpt else active.title
        chat_slug = f"inspector-summary-{size}"
        progress_modal = SummaryProgressModal(size=size, title=source_label, chat_slug=chat_slug)
        await self.push_screen(progress_modal)
        self._set_status(f"Generating {size} summary for {active.title}.")
        try:
            summary_instruction = ChatMessage(
                "user", _summary_prompt(size, source_label, word_count),
                remote_content=_summary_prompt(size, "the supplied excerpt" if active.is_excerpt else "the supplied document", word_count),
            )
            reply = await self._collect_summary_reply(
                chat_slug, summary_instruction, self._summary_model_context(active), progress_modal,
            )
            if isinstance(reply, AppActionResult):
                return reply
            summary_text, instruction_id = reply
            if not summary_text.strip():
                self._set_status(f"{size.capitalize()} summary returned no text.")
                return AppActionResult("failed", f"{size.capitalize()} summary returned no text.")
        finally:
            self._finish_summary_progress(progress_modal)
        if not project_is_current():
            return self._summary_save_refusal("Summary discarded because the project changed.")
        slug = self._next_dynamic_slug(f"summary-{size}")
        prefix = active.title.removesuffix(".md") + ("_excerpt" if active.is_excerpt else "")
        filename = f"{prefix}_{size}_summary_{slug.split('-')[-1]}.md"
        path = self._target_document_id("Summaries", filename)
        title = f"{size.capitalize()} summary of {source_label}"
        content = summary_text if instruction_id else f"# {title}\n\n{summary_text.strip()}\n"
        replacement = None
        try:
            if self._project_document_exists(path):
                replacement = self._active_document_identity_at_label(path)
                if replacement is None:
                    return self._summary_save_refusal("The summary destination changed. Generate the summary again.")
                modal = DuplicateDocumentModal(filename, path, validate_name=self._duplicate_name_validator("Summaries"))
                try:
                    choice = await self.push_screen_wait(modal)
                finally:
                    if self.screen is modal:
                        self.pop_screen()
                if choice is None:
                    return self._summary_save_refusal("Summary save cancelled.")
                if not project_is_current():
                    return self._summary_save_refusal("Summary discarded because the project changed.")
                if choice[0] == "rename" and choice[1] is not None:
                    path = self._target_document_id("Summaries", choice[1])
                    replacement = None
                elif any(self._document_id_by_slug.get(slug) == path for slug in self._dirty_document_slugs):
                    return self._summary_save_refusal("Save the existing summary edits before replacing it.")
            item = self._write_generated_summary(
                path, content, instruction_id, approval=approval, replacement=replacement,
            )
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            message = "Summary could not be saved. Check the destination and generate the summary again."
            self._set_status(message)
            self.notify(message, severity="error")
            return AppActionResult("failed", message)
        await self._show_saved_summary(slug, active, item, document_pane, content, size, word_count, source_label)
        return AppActionResult("completed", f"{size.capitalize()} summary generated.")

    def _summary_save_refusal(self, message: str) -> AppActionResult:
        self._set_status(message)
        return AppActionResult("refused", message)

    def _summary_refusal(self, active: InspectorSummarySource) -> str | None:
        """Why this source may not be summarised now, or None when it may."""
        if not active.available:
            return "Restore the source document before generating a summary."
        if active.document_type == "transcript" and not self._current_project_is_confidential():
            return "Whole-transcript summaries require a configured local model. Anonymize excerpts in a memo or summary first."
        return None

    def _summary_model_context(self, active: InspectorSummarySource):
        """The notebook context for a summary: the source alone, with basket context dropped for an excerpt."""
        context = replace(
            self._shell_chat_context_model(),
            document_title=active.title, document_type=active.document_type, document_content=active.content,
            selected_text="", selection_start=None, selection_end=None,
        )
        if active.is_excerpt:
            context = replace(context, basket_context="", remote_basket_context="", basket_contains_transcript=False)
        return context

    async def _collect_summary_reply(
        self, chat_slug: str, instruction: ChatMessage, context, progress_modal: SummaryProgressModal,
    ) -> tuple[str, str | None] | AppActionResult:
        """Stream the summary and return (text, instruction id), or the result to return when cancelled or failed."""
        chunks: list[str] = []
        instruction_id = None
        async for event in self._workflow_backend.stream_reply(
            chat_slug,
            [instruction],
            context,
            request_mode="summary",
        ):
            if progress_modal.cancel_requested:
                return self._summary_cancelled()
            if event.kind == "assistant_delta":
                chunks.append(event.text)
            elif event.kind == "assistant_done":
                instruction_id = event.instruction_message_id
            elif event.kind == "error":
                self._set_status(event.error)
                return AppActionResult("failed", event.error)
        if progress_modal.cancel_requested:
            return self._summary_cancelled()
        return "".join(chunks), instruction_id

    def _summary_cancelled(self) -> AppActionResult:
        self._set_status("Summary generation cancelled.")
        return AppActionResult("refused", "Cancelled generating a summary.", status_label="Cancelled generating a summary")

    def _write_generated_summary(
        self, path: str, content: str, instruction_id: str | None, *,
        approval: ActionCall | None, replacement: tuple[str, str, str] | None,
    ):
        adapter = self._engine_adapter

        def create():
            return adapter.create_document(
                category="Summaries", title=Path(path).name, relative_path=path, content=content,
                document_type="summary",
                model_run_id=instruction_id.removeprefix("inst-") if instruction_id else None,
                confirm=approval.confirmed if approval is not None else None,
                source=approval.source if approval is not None else None,
                confirmation_source=approval.confirmation_source if approval is not None else None,
            )

        if replacement is None:
            return create()
        existing_slug = next((slug for slug, label in self._document_id_by_slug.items() if label == path), None)
        try:
            with adapter.service.proposal_editor_staging(), adapter.document_write_transaction(replacement_label=path):
                if self._active_document_identity_at_label(path) != replacement:
                    raise ValueError("The reviewed summary destination changed.")
                replaced = adapter.delete_document(
                    path, display_label=Path(path).name, confirm=True, source="button", confirmation_source="user_ui",
                )
                item = create()
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            adapter.service.list_project_items()
            raise
        self._forget_replaced_project_item(replaced, existing_slug, path)
        return item

    async def _show_saved_summary(
        self, slug: str, active: InspectorSummarySource, item, document_pane: DocumentPane,
        content: str, size: str, word_count: int, source_label: str,
    ) -> None:
        filename = item.label
        self._document_id_by_slug[slug] = item.id
        register_document_fixture(
            registry=self.document_registry,
            slug=slug,
            title=filename,
            location=item.id,
            summary=f"{size.capitalize()} summary generated from {source_label}.",
            content=content,
            document_type="summary",
        )
        self.query_one(ProjectBrowserTree).add_dynamic_entry(
            category="Summaries",
            slug=slug,
            title=filename,
            location=item.id,
            summary=f"{size.capitalize()} summary generated from {source_label}.",
            bullets=(
                f"Source document: {active.title}",
                "Source scope: selected excerpt" if active.is_excerpt else "Source scope: whole document",
                f"Target length: ~{word_count} words",
                "Document type: summary",
            ),
        )
        await document_pane.open_document(slug)
        self._sync_save_controls()
        self._set_status(f"Saved {size} summary to Summaries: {filename}.")
        self._show_document_subject(self.document_registry[slug])

    def _finish_summary_progress(self, progress_modal: SummaryProgressModal | None) -> None:
        if progress_modal is not None and self.screen is progress_modal:
            self.pop_screen()

    def _estimate_tokens(self, text: str) -> int:
        stripped = text.strip()
        if not stripped:
            return 0
        return max(1, ceil(len(stripped) / 4))

    def _count_words(self, text: str) -> int:
        return len(re.findall(r"\b[\w'-]+\b", text))

    def _estimate_chat_tokens(self, chat) -> int:
        total_chars = sum(len(message.content) for message in chat.messages)
        structural_overhead = max(1, len(chat.messages)) * 12
        return max(0, ceil((total_chars / 4) + structural_overhead))
