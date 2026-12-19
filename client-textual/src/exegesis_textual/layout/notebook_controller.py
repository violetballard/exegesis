from __future__ import annotations

import sqlite3

from contextlib import ExitStack
from pathlib import Path

from exegesis_textual.layout.proposal_controller import NotebookProposalControllerMixin
from exegesis_textual.layout.search_controller import SearchControllerMixin
from exegesis_textual.panes.basket_pane import BasketEntry, BasketPane
from exegesis_textual.panes.document_pane import (
    DocumentPane,
    fixture_is_transcript,
    register_document_fixture,
)
from exegesis_textual.panes.project_browser_tree import ProjectBrowserTree
from exegesis_textual.workflow.mistral_chat import ShellChatContext
from exegesis_textual.workflow.workflow_pane import WorkflowPane


class NotebookControllerMixin(SearchControllerMixin, NotebookProposalControllerMixin):
    """Notebook chats, transcripts, chat context and basket serialization.

    Search and proposal handling live in the two base mixins; each Textual
    handler is defined by exactly one class so dispatch reaches it once.
    """

    def on_workflow_pane_chat_created(self, message: WorkflowPane.ChatCreated) -> None:
        if not self.is_running:
            return
        chat = message.chat
        self._set_status(f"Created new notebook chat: {chat.title}")
        self._show_chat_subject(chat)

    def on_workflow_pane_chat_activated(self, message: WorkflowPane.ChatActivated) -> None:
        if not self.is_running:
            return
        chat = message.chat
        self._show_chat_subject(chat)

    def shell_store_notebook_transcript(
        self, chat, content: str, *, compacted: bool, _reviewed_archive: tuple[str, str] | None = None,
        destination: str | None = None, replacement: tuple[str, str, str] | None = None,
    ):
        if not self._project_ready:
            raise RuntimeError("Open and unlock a project first.")
        folder = "transcripts/Compacted Conversations" if compacted else "transcripts"
        candidate = destination or f"{folder}/{chat.transcript_name}"
        index = 2
        while compacted and self._project_document_exists(candidate):
            candidate = f"{folder}/{Path(chat.transcript_name).stem}-{index}.md"
            index += 1
        if _reviewed_archive is not None:
            project_id, source = _reviewed_archive
            return self._engine_adapter._create_reviewed_notebook_archive(
                title=Path(candidate).name, content=content, relative_path=candidate,
                expected_project_id=project_id, compacted=compacted, source=source, replacement=replacement,
            )
        item = self._engine_adapter.create_document(
            category="Transcripts",
            title=Path(candidate).name,
            content=content,
            document_type="transcript",
            relative_path=candidate,
        )
        self._engine_adapter.mark_notebook_transcript(item.id)
        return item

    def on_workflow_pane_transcript_saved(self, message: WorkflowPane.TranscriptSaved) -> None:
        chat = message.chat
        content = message.content
        item = message.item
        if item is None:
            return
        existing = next((slug for slug, label in self._document_id_by_slug.items() if label == item.id), None)
        transcript_slug = existing or self._next_dynamic_slug("transcript")
        self._document_id_by_slug[transcript_slug] = item.id
        register_document_fixture(
            registry=self.document_registry,
            slug=transcript_slug,
            title=item.label,
            location=item.id,
            summary=f"Saved transcript from {chat.title.lower()} in the notebook pane.",
            content=content,
            document_type="transcript",
            is_transcript=True,
        )
        if existing is None:
            self.query_one(ProjectBrowserTree).add_dynamic_entry(
                category="Transcripts",
                slug=transcript_slug,
                title=item.label,
                location=item.id,
                summary=f"Saved transcript from {chat.title.lower()} in the notebook pane.",
                bullets=(
                    "Saved from the active notebook tab.",
                    f"Context snapshot at save time: {chat.context_available}.",
                    "Opens like any other project document in the document tabs.",
                ),
            )
        else:
            self.query_one(DocumentPane)._apply_editor_state(transcript_slug)
            self._mark_basket_sources(source_document_id=item.id, source_document_slug=transcript_slug, status="changed")
        self._set_status(f"Saved transcript: {item.label}")
        self._show_subject(
            item.label,
            f"Saved transcript from {chat.title.lower()} in the notebook pane.",
            (
                "Transcript saved as markdown from the active notebook chat.",
                f"Context snapshot at save time: {chat.context_available}.",
                "The project browser now lists it under Transcripts.",
            ),
            None,
        )

    def on_workflow_pane_chat_compacted(self, message: WorkflowPane.ChatCompacted) -> None:
        chat = message.chat
        content = message.content
        item = message.item
        if item is None:
            return
        transcript_slug = self._next_dynamic_slug("transcript")
        self._document_id_by_slug[transcript_slug] = item.id
        summary = f"Full raw notebook transcript saved before compacting {chat.title.lower()}."
        register_document_fixture(
            registry=self.document_registry,
            slug=transcript_slug,
            title=item.label,
            location=item.id,
            summary=summary,
            content=content,
            document_type="transcript",
            is_transcript=True,
        )
        self.query_one(ProjectBrowserTree).add_dynamic_entry(
            category="Transcripts",
            slug=transcript_slug,
            title=item.label,
            location=item.id,
            summary=summary,
            bullets=(
                "Saved automatically before notebook compaction.",
                "Double-select or use Restore to start a new chat from the full transcript.",
                f"Context snapshot at compaction: {chat.context_available}.",
            ),
        )
        self._set_status(f"Compacted chat and saved full transcript: {item.id}")

    def _shell_chat_context_model(self) -> ShellChatContext:
        raw = self.shell_chat_context()
        return ShellChatContext(
            project_name=str(raw.get("project_name", "Current Project")),
            document_title=str(raw.get("document_title", "current_draft.md")),
            document_type=str(raw.get("document_type", "draft")),
            document_content=str(raw.get("document_content", "")),
            confidentiality_mode=str(raw.get("confidentiality_mode", "non-confidential")),
            basket_context=str(raw.get("basket_context", "")),
            selected_text=str(raw.get("selected_text", "")),
            selection_start=raw.get("selection_start") if isinstance(raw.get("selection_start"), int) else None,
            selection_end=raw.get("selection_end") if isinstance(raw.get("selection_end"), int) else None,
            basket_contains_transcript=bool(raw.get("basket_contains_transcript", False)),
            remote_basket_context=str(raw.get("remote_basket_context", "")),
        )

    def shell_chat_context(self) -> dict[str, object]:
        document = self.query_one(DocumentPane).active_document
        selection = self.query_one(DocumentPane).current_selection_snapshot()
        confidential = self._current_project_is_confidential()
        is_transcript = fixture_is_transcript(document)
        unavailable = self.query_one(DocumentPane).document_view_status(document.slug) in {"trashed", "source_deleted"}
        if unavailable or (is_transcript and not confidential):
            selection = None
        document_content = "" if unavailable or (is_transcript and not confidential) else document.content
        basket_entries = self._basket_entries_for_context(confidential=confidential)
        basket_has_transcript = confidential and any(self._basket_transcript_flags(
            [entry for entry in basket_entries if entry.content.strip()]
        ))
        return {
            "project_name": self._current_project_name,
            "document_title": document.title,
            "document_type": "transcript" if is_transcript else document.document_type,
            "document_content": document_content,
            "confidentiality_mode": "local-confidential" if confidential else "non-confidential",
            "basket_context": self._serialize_basket_context(basket_entries),
            "remote_basket_context": self._serialize_remote_basket_context(basket_entries) if not confidential else "",
            "basket_contains_transcript": basket_has_transcript,
            "selected_text": selection.selected_text if selection is not None else "",
            "selection_start": selection.start if selection is not None else None,
            "selection_end": selection.end if selection is not None else None,
        }

    def _refresh_notebook_context_meter(self) -> None:
        try:
            self.query_one(WorkflowPane).refresh_context_meter()
        except Exception:
            return

    def _is_compacted_conversation_slug(self, slug: str | None) -> bool:
        if slug is None:
            return False
        document_id = self._document_id_by_slug.get(slug)
        if not document_id:
            return False
        path = Path(document_id)
        return len(path.parts) >= 3 and path.parts[0] == "transcripts" and path.parts[1] == "Compacted Conversations"

    def _restore_selected_compacted_conversation(self) -> bool:
        selected = self.query_one(ProjectBrowserTree).selected_entry_info()
        if selected is None or selected.kind != "entry" or not self._is_saved_notebook_conversation_slug(selected.slug):
            return False
        self._restore_compacted_conversation_chat(selected.slug)
        return True

    def _is_saved_notebook_conversation_slug(self, slug: str | None) -> bool:
        if not self._project_ready or slug is None:
            return False
        document_id = self._document_id_by_slug.get(slug)
        fixture = self.document_registry.get(slug)
        if not document_id or fixture is None or not fixture.is_transcript:
            return False
        if self._engine_adapter.document_deletion_state(document_id) != "active":
            return False
        return self._is_compacted_conversation_slug(slug) or self._engine_adapter.is_notebook_transcript(document_id)

    def _restore_compacted_conversation_chat(self, slug: str | None) -> None:
        if slug is None or not self._is_saved_notebook_conversation_slug(slug):
            self._set_status("Select an available saved notebook conversation first.")
            return
        fixture = self.document_registry.get(slug)
        if fixture is None:
            self._set_status("Compacted conversation transcript is no longer available.")
            return
        self.run_worker(
            self._restore_compacted_conversation_chat_async(slug, fixture.title, fixture.content, fixture.location),
            thread=False,
            exclusive=True,
            group="workflow-restore",
        )

    async def _restore_compacted_conversation_chat_async(
        self,
        slug: str,
        title: str,
        content: str,
        location: str,
    ) -> None:
        workflow = self.query_one(WorkflowPane)
        chat = await workflow.new_chat_from_transcript(title=title, transcript_content=content, location=location)
        self._set_status(f"Started {chat.title} from {title}.")
        self._show_chat_subject(chat)

    def _basket_transcript_flags(self, entries: list[BasketEntry]) -> list[bool]:
        if not entries:
            return []
        with ExitStack() as stack:
            try:
                stack.enter_context(self._engine_adapter.read_snapshot())
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                # Without one shared snapshot, each entry is still checked on
                # its own below, keeping the cloud transcript exclusion.
                pass
            return [self._basket_entry_is_transcript(entry) for entry in entries]

    def _basket_entries_for_context(self, *, confidential: bool | None = None) -> list[BasketEntry]:
        priority = {"draft": 0, "memo": 1, "summary": 2, "transcript": 3, "literature": 4}
        entries = list(self.query_one(BasketPane).entries.values())
        if confidential is None:
            confidential = self._current_project_is_confidential()
        if not confidential:
            entries = [entry for entry, transcript in zip(entries, self._basket_transcript_flags(entries), strict=True) if not transcript]
        entries.sort(
            key=lambda entry: (
                priority.get(entry.source_document_type, 99),
                0 if entry.kind == "excerpt" else 1,
                entry.source.lower(),
                entry.slug,
            )
        )
        return entries

    def _serialize_basket_context(self, entries: list[BasketEntry] | None = None) -> str:
        if entries is None:
            entries = self._basket_entries_for_context()
        chunks: list[str] = []
        for index, entry in enumerate(entries, start=1):
            header = (
                f"[{index}] kind={entry.kind}\n"
                f"source_title={entry.source}\n"
                f"source_slug={entry.source_document_slug or entry.document_slug or ''}\n"
                f"source_type={entry.source_document_type}\n"
                f"source_status={entry.source_status}\n"
                f"captured_at={entry.captured_at or ''}\n"
                "content:\n"
            )
            # Request-budget guards must see the complete captured context.
            chunk = f"{header}{entry.content.strip()}".strip()
            chunks.append(chunk)
        return "\n\n".join(chunks)

    @staticmethod
    def _serialize_remote_basket_context(entries: list[BasketEntry]) -> str:
        """Render the profile-approved passages in order using request-local references."""
        return "\n\n".join(
            f"[Source {index}]\n{entry.content.strip()}"
            for index, entry in enumerate(entries, start=1)
            if entry.content.strip()
        )
