from __future__ import annotations

import inspect

import asyncio
import json
import re
from dataclasses import dataclass, replace
from math import ceil
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Mapping, MutableMapping
from uuid import uuid4

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Tab, TabPane, TabbedContent
from rich.text import Text
from rich.markup import escape
from textual.worker import Worker

from exegesis_shared.contracts.generation_limits import MODEL_REPLY_TOO_LARGE
from exegesis_textual.actions.registry import (
    AppActionResult,
    ToolCallRequest,
    get_app_action_spec,
    provider_tool_specs,
)
from exegesis_textual.cards.patch_card import PatchReviewCardData
from exegesis_textual.panes import PaneCopy
from exegesis_textual.services.model_settings import backend_local_setup_problem
from exegesis_textual.widgets import SystemClipboardInput as Input
from exegesis_textual.widgets.presentation import ViewStatic as Static
from exegesis_textual.workflow.intent_coercion import (
    DirectAppCommand,
    coerce_tool_call_from_prompt,
    direct_app_command_from_prompt,
    direct_file_operation_target,
    document_headings,
    document_section_body_range,
    draft_heading_from_prompt,
    explicit_draft_heading,
    looks_like_file_operation_question,
    looks_like_general_instruction_question,
    normalized_prompt_match_text,
    prompt_adds_to_basket_or_excerpt,
    prompt_contains_phrase,
    prompt_requests_active_document_draft,
    prompt_requests_document_creation,
    prompt_requests_selection_rewrite,
    prompt_targets_draft_cursor,
    sanitize_unconfirmed_tool_arguments,
    tool_payload_requests_excerpt,
    user_prompt_requests_delete_to_trash,
    user_prompt_requests_excerpt,
    user_prompt_requests_permanent_delete,
    user_prompt_requests_restore,
    user_prompt_requests_safe_transcript_file_action,
    user_prompt_requests_search,
)
from exegesis_textual.workflow.mistral_chat import (
    ChatEvent,
    ChatMessage,
    DEFAULT_SYSTEM_PROMPT_PATH,
    MistralChatBackend,
    ProposalFeedback,
    ShellChatContext,
    TerminalChatBackend,
    build_shell_context_prompt,
)
# Notebook records and card widgets live in models.py and cards.py; existing
# callers keep importing them from this module.
from exegesis_textual.workflow.models import (
    EMPTY_CONTEXT_USAGE_TEXT,
    LEGACY_PRIMARY_CHAT_TITLE,
    PRIMARY_CHAT_SLUG,
    PRIMARY_CHAT_TITLE,
    PROVIDER_MODEL_KEYS,
    PROVIDER_RESPONSE_ID_KEYS,
    REWRITE_CARD_TEXT_LIMIT,
    TERMINAL_CONTEXT_WINDOW_TOKENS,
    DraftGenerationProvenance,
    DraftRequestTarget,
    HistoryActionRequestEntry,
    HistoryActionResultEntry,
    HistoryCompactionEntry,
    HistoryCompactionPromptEntry,
    HistoryPromotionEntry,
    HistoryReasoningEntry,
    HistoryRestoredConversationEntry,
    HistoryRewriteEntry,
    HistorySearchEntry,
    HistoryStatusEntry,
    HistoryTextEntry,
    ModelProposalApproval,
    RewriteRequestTarget,
    SearchResultItem,
    SearchResultMatch,
    WorkflowChat,
    _default_workflow_chats,
    _display_chat_role,
    _display_document_type,
    _format_context_usage,
    chat_display_name,
    clipped_rewrite_card_text,
    generation_context_digest,
    generation_context_summary,
    provider_response_field,
)
from exegesis_textual.workflow.cards import (
    FIXED_CONTEXT_REFUSAL_TITLE,
    ActionRequestCard,
    ActionResultCard,
    CompactionHistoryCard,
    CompactionPromptCard,
    HistoryMarkdownEntry,
    PromotionSuggestionCard,
    ReasoningTraceHistoryCard,
    RestoredConversationCard,
    RewriteReviewHistoryCard,
    SearchResultsCard,
    _notebook_error_text,
    _notebook_error_title,
)
from exegesis_textual.workflow.provider_errors import CONTEXT_LIMIT_ERROR
from exegesis_textual.workflow.status import (
    CONTEXT_OVERAGE_TITLE,
    context_overage_message,
    action_progress_message,
    cancelled_action_message, inactive_action_message, manual_action_message,
    INACTIVE_ACTION_LABEL, MANUAL_ACTION_LABEL, action_progress_label, cancelled_action_label,
    notebook_message_text, notebook_status_label, search_count_label,
)

if TYPE_CHECKING:
    from exegesis_engine.api import ProjectItem
    from exegesis_textual.panes.document_pane import DocumentFixture

WORKFLOW_PANE_COPY = PaneCopy(
    pane_id="workflow-pane",
    title="Notebook",
    summary="Tabbed model-facing notebook for prompts, context status, and future A2UI cards.",
    bullets=(
        "This is the Exegesis notebook, not an OS shell.",
        "Chats should feel like task threads around the active draft and available context.",
        "A2UI cards can eventually appear here without changing the notebook mental model.",
    ),
)

WORKFLOW_TABBED_CONTENT_ID = "workflow-tabs"
WORKFLOW_STATUS_ID = "workflow-status"
WORKFLOW_COMPOSER_ROW_ID = "workflow-composer-row"
WORKFLOW_COMPOSER_INPUT_ID = "workflow-composer-input"
# Generation requests a person can type into the Notebook; each is confirmed on an approval card.
_NOTEBOOK_PROPOSAL_ACTIONS = frozenset({"draft_into_document", "rewrite_selection"})
WORKFLOW_SEND_ID = "workflow-send"
WORKFLOW_SEARCH_ID = "workflow-search"
WORKFLOW_DRAFT_ID = "workflow-draft"
WORKFLOW_REWRITE_SELECTION_ID = "workflow-rewrite-selection"
PROPOSAL_FEEDBACK_PATCH_KEY = "_proposal_feedback_patch_id"
WORKFLOW_NEW_CHAT_ID = "workflow-new-chat"
WORKFLOW_SAVE_CHAT_ID = "workflow-save-chat"
WORKFLOW_COMPACT_CHAT_ID = "workflow-compact-chat"
WORKFLOW_CLOSE_CHAT_ID = "workflow-close-chat"
COMMAND_HISTORY_LIMIT = 100
CONTEXT_EARLY_COMPACT_PROMPT_RATIO = 0.75
CONTEXT_STRONG_COMPACT_PROMPT_RATIO = 0.90
CONTEXT_HARD_LIMIT_RATIO = 1.0
NON_CONFIDENTIAL_TRANSCRIPT_WARNING = (
    "Operation denied: Transcript text and excerpts are not loaded into non-confidential model context. "
    "Anonymize the passage and save it in a memo or summary first, or switch to a configured local model."
)


@dataclass(frozen=True)
class _GenerationTargets:
    """Resolved request mode and editor targets for one notebook model request."""
    request_mode: str
    rewrite_target: RewriteRequestTarget | None
    draft_target: DraftRequestTarget | None
    draft_target_range: tuple[int, int] | None
    draft_block_insert: bool


def register_workflow_document(
    *,
    slug: str,
    title: str,
    summary: str,
    location: str,
    content: str,
    registry: MutableMapping[str, DocumentFixture] | None = None,
) -> None:
    from exegesis_textual.panes.document_pane import register_document_fixture

    register_document_fixture(
        registry=registry,
        slug=slug,
        title=title,
        location=location,
        summary=summary,
        content=content,
        document_type="transcript",
        is_transcript=True,
    )


class WorkflowPane(Vertical):
    class GeneratedViewReady(Message):
        def __init__(self, chat_slug: str, response: str) -> None:
            super().__init__()
            self.chat_slug = chat_slug
            self.response = response

    class ChatActivated(Message):
        def __init__(self, workflow_pane: "WorkflowPane", chat: WorkflowChat) -> None:
            super().__init__()
            self.workflow_pane = workflow_pane
            self.chat = chat

    class TranscriptSaved(Message):
        def __init__(self, workflow_pane: "WorkflowPane", chat: WorkflowChat, path: Path, *, item=None, content: str = "") -> None:
            super().__init__()
            self.workflow_pane = workflow_pane
            self.chat = chat
            self.path = path
            self.compacted = False
            self.item = item
            self.content = content

    class ChatCompacted(Message):
        def __init__(
            self,
            workflow_pane: "WorkflowPane",
            chat: WorkflowChat,
            path: Path,
            entry: HistoryCompactionEntry,
            *, item=None, content: str = "",
        ) -> None:
            super().__init__()
            self.workflow_pane = workflow_pane
            self.chat = chat
            self.path = path
            self.entry = entry
            self.item = item
            self.content = content

    class ChatCreated(Message):
        def __init__(self, workflow_pane: "WorkflowPane", chat: WorkflowChat) -> None:
            super().__init__()
            self.workflow_pane = workflow_pane
            self.chat = chat

    class DraftRequested(Message):
        def __init__(
            self,
            workflow_pane: "WorkflowPane",
            chat_slug: str,
            instruction_text: str,
            generated_text: str,
            target_range: tuple[int, int] | None = None,
            block_insert: bool = False,
            generation: DraftGenerationProvenance | None = None,
            request_target: DraftRequestTarget | None = None,
        ) -> None:
            super().__init__()
            self.request_target = request_target
            self.preview_patch_id: str | None = None
            self.workflow_pane = workflow_pane
            self.chat_slug = chat_slug
            self.instruction_text = instruction_text
            self.generated_text = generated_text
            self.target_range = target_range
            self.block_insert = block_insert
            self.generation = generation
            # Set once the notebook controller has turned this generated text
            # into a pending preview, so a repeated dispatch cannot prepare it
            # a second time.
            self.preview_prepared = False

    class SearchResultSelected(Message):
        def __init__(
            self,
            workflow_pane: "WorkflowPane",
            document_slug: str,
            document_title: str,
            match_range: tuple[int, int] | None,
            source_version_id: str = "",
            *,
            source_location: str = "",
        ) -> None:
            super().__init__()
            self.workflow_pane = workflow_pane
            self.document_slug = document_slug
            self.document_title = document_title
            self.match_range = match_range
            self.source_version_id = source_version_id
            self.source_location = source_location

    class SearchResultAddToBasketRequested(Message):
        def __init__(
            self,
            workflow_pane: "WorkflowPane",
            document_slug: str,
            document_title: str,
            document_type: str,
            match_range: tuple[int, int] | None = None,
            source_version_id: str = "",
            excerpt: bool = False,
            *,
            source_location: str = "",
        ) -> None:
            super().__init__()
            self.workflow_pane = workflow_pane
            self.document_slug = document_slug
            self.document_title = document_title
            self.document_type = document_type
            self.match_range = match_range
            self.source_version_id = source_version_id
            self.excerpt = excerpt
            self.source_location = source_location

    class SearchResultsAddToBasketRequested(Message):
        def __init__(self, requests: tuple[tuple[str, tuple[int, int] | None, str, str], ...], *, excerpt: bool) -> None:
            super().__init__()
            self.requests = requests
            self.excerpt = excerpt

    class RewriteProposalReady(Message):
        def __init__(
            self,
            workflow_pane: "WorkflowPane",
            chat_slug: str,
            document_slug: str,
            document_title: str,
            target_range: tuple[int, int],
            original_text: str,
            instruction_text: str,
            proposed_text: str,
            block_insert: bool = False,
            generation: DraftGenerationProvenance | None = None,
            request_target: RewriteRequestTarget | None = None,
        ) -> None:
            super().__init__()
            self.workflow_pane = workflow_pane
            self.chat_slug = chat_slug
            self.document_slug = document_slug
            self.document_title = document_title
            self.target_range = target_range
            self.original_text = original_text
            self.instruction_text = instruction_text
            self.proposed_text = proposed_text
            self.block_insert = block_insert
            self.generation = generation
            self.request_target = request_target

    class PatchDecisionRequested(Message):
        def __init__(
            self, workflow_pane: "WorkflowPane", patch_id: str, decision: str,
            *, generated_card: RewriteReviewHistoryCard | None = None,
            reviewed_action: tuple[str, HistoryRewriteEntry] | None = None,
            rejection_source: str | None = None,
        ) -> None:
            super().__init__()
            self.workflow_pane = workflow_pane
            self.patch_id = patch_id
            self.decision = decision
            self.generated_card = generated_card
            self.reviewed_action = reviewed_action
            self.rejection_source = rejection_source

    def __init__(
        self,
        backend: TerminalChatBackend | None = None,
        *,
        document_registry: MutableMapping[str, DocumentFixture] | None = None,
    ) -> None:
        super().__init__(id=WORKFLOW_PANE_COPY.pane_id, classes="shell-pane")
        self.border_title = WORKFLOW_PANE_COPY.title
        self._backend = backend or MistralChatBackend()
        # Saved transcripts are registered here; None keeps the shared module registry.
        self._document_registry = document_registry
        self._chats: dict[str, WorkflowChat] = _default_workflow_chats()
        self._open_tabs: list[str] = [PRIMARY_CHAT_SLUG]
        self._active_slug = PRIMARY_CHAT_SLUG
        self._chat_counter = 2
        self._request_counter = 0
        self._status_message = ""
        self._status_label = ""
        self._workers: dict[str, Worker[None]] = {}
        self._history_render_versions: dict[str, int] = {}
        self._history_render_locks: dict[str, asyncio.Lock] = {}
        self._context_refusal_view_overrides: dict[str, dict[int, tuple[HistoryStatusEntry, bool]]] = {}
        self._compaction_view_overrides: dict[str, dict[int, tuple[HistoryCompactionEntry, bool]]] = {}
        self._confirming_action_request_ids: set[str] = set()
        self._rename_chat_modal = None
        self.refused_composer_draft: str | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="workflow-header"):
            yield Static("", classes="toolbar-spacer")
            yield Button("New Chat", id=WORKFLOW_NEW_CHAT_ID, classes="compact-action-primary")
            yield Button("Close chat", id=WORKFLOW_CLOSE_CHAT_ID, classes="compact-action-primary")
        with TabbedContent(initial=PRIMARY_CHAT_SLUG, id=WORKFLOW_TABBED_CONTENT_ID):
            yield self._make_pane(PRIMARY_CHAT_SLUG)
        with Horizontal(id=WORKFLOW_COMPOSER_ROW_ID):
            yield Input(placeholder="Search, draft, rewrite, or ask about the current document...", id=WORKFLOW_COMPOSER_INPUT_ID)
            yield Button("Chat", id=WORKFLOW_SEND_ID, variant="primary")
        with Horizontal(id="workflow-toolbar"):
            yield Button("Search", id=WORKFLOW_SEARCH_ID, classes="compact-action-primary")
            yield Button("Draft", id=WORKFLOW_DRAFT_ID, classes="compact-action-warning")
            yield Button("Rewrite", id=WORKFLOW_REWRITE_SELECTION_ID, classes="compact-action-warning")
            yield Button("Save", id=WORKFLOW_SAVE_CHAT_ID, classes="compact-action-warning")
            yield Button("Compact", id=WORKFLOW_COMPACT_CHAT_ID, classes="compact-action-warning")
            yield Static("", id=WORKFLOW_STATUS_ID)

    def on_mount(self) -> None:
        self._sync_status()
        self._render_chat(self._active_slug)

    @property
    def chats(self) -> Mapping[str, WorkflowChat]:
        """Read-only view of this pane's chats, keyed by slug."""
        return MappingProxyType(self._chats)

    @property
    def active_chat(self) -> WorkflowChat:
        return self._chats[self._active_slug]

    def _chat_display_name(self, slug: str) -> str:
        chat = self._chats.get(slug)
        return chat_display_name(slug, chat.title if chat is not None else None)

    def project_snapshot(self, *, for_storage: bool = False) -> dict[str, object]:
        from exegesis_textual.services.notebook_state import encode
        composers = list(self.query(f"#{WORKFLOW_COMPOSER_INPUT_ID}"))
        draft = composers[0].value if composers else ""
        if for_storage and draft == self.refused_composer_draft:
            draft = ""
        return {"version": 1, "active_slug": self._active_slug, "composer_draft": draft, "chats": [
            {"slug": slug, "title": self._chats[slug].title,
             "messages": encode(self._chats[slug].messages),
             "history": encode(self._chats[slug].history_entries),
             "command_history": list(self._chats[slug].command_history)}
            for slug in self._open_tabs if slug in self._chats
        ]}

    async def stop_project_requests(self) -> None:
        # A Rename Chat dialog names a chat of the project being replaced or reopened: close it without renaming.
        modal, self._rename_chat_modal = self._rename_chat_modal, None
        if modal is not None:
            modal.close_without_rename()
        workers = list(self._workers.values())
        search_worker = getattr(self, "_search_worker", None)
        if search_worker is not None:
            workers.append(search_worker)
        for slug, chat in self._chats.items():
            if chat.generating:
                self._backend.cancel(slug)
                self._mark_request_stopped(chat, "The request was interrupted before completion.")
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*(worker.wait() for worker in workers), return_exceptions=True)
        self._workers.clear()
        self._search_worker = None

    async def reset_for_project(self, snapshot=None) -> None:
        from exegesis_textual.services.notebook_state import decode
        await self.stop_project_requests()
        self._request_counter += 1
        self._context_refusal_view_overrides.clear()
        self._compaction_view_overrides.clear()
        self._confirming_action_request_ids.clear()
        self.refused_composer_draft = None
        for slug in self._history_render_versions:
            self._history_render_versions[slug] += 1
        tabs = self.query_one(f"#{WORKFLOW_TABBED_CONTENT_ID}", TabbedContent)
        await tabs.clear_panes()
        self._chats.clear()
        rows = snapshot.get("chats", []) if isinstance(snapshot, dict) and snapshot.get("version") == 1 else []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("slug"), str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", row["slug"]):
                continue
            try:
                title = str(row.get("title", "Chat"))
                if row["slug"] == PRIMARY_CHAT_SLUG and title == LEGACY_PRIMARY_CHAT_TITLE:
                    title = PRIMARY_CHAT_TITLE
                chat = WorkflowChat(row["slug"], title, "Saved notebook", EMPTY_CONTEXT_USAGE_TEXT, "Restored from encrypted project state.",
                    messages=decode(row.get("messages", [])), history_entries=decode(row.get("history", [])),
                    command_history=[str(text) for text in row.get("command_history", [])], closable=row["slug"] != PRIMARY_CHAT_SLUG)
                self._chats[chat.slug] = chat
            except (TypeError, ValueError):
                continue
        if PRIMARY_CHAT_SLUG not in self._chats:
            self._chats[PRIMARY_CHAT_SLUG] = WorkflowChat(PRIMARY_CHAT_SLUG, PRIMARY_CHAT_TITLE, "Project notebook", EMPTY_CONTEXT_USAGE_TEXT, "Ready", closable=False)
        self._open_tabs = [PRIMARY_CHAT_SLUG, *[slug for slug in self._chats if slug != PRIMARY_CHAT_SLUG]]
        for slug in self._open_tabs:
            await tabs.add_pane(self._make_pane(slug))
        requested = snapshot.get("active_slug") if isinstance(snapshot, dict) else None
        self._active_slug = requested if requested in self._open_tabs else PRIMARY_CHAT_SLUG
        tabs.active = self._active_slug
        composer = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        composer.value = snapshot.get("composer_draft", "") if isinstance(snapshot, dict) else ""
        composer.cursor_position = len(composer.value)
        self._chat_counter = 2
        self._sync_status()
        # Inactive histories remain in the notebook snapshot and render when their tabs are selected.
        self._render_chat(self._active_slug)

    def focus_editor(self) -> None:
        composer = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        if not composer.disabled:
            composer.focus()
        else:
            self._history_for_slug(self._active_slug).focus()

    def on_click(self, event: events.Click) -> None:
        if event.button != 1 or event.chain != 2 or not isinstance(event.widget, Tab):
            return
        tabs = self.query_one(f"#{WORKFLOW_TABBED_CONTENT_ID}", TabbedContent)
        for slug in self._open_tabs:
            if event.widget is tabs.get_tab(slug):
                event.stop()
                self.request_chat_rename(slug)
                return

    def request_chat_rename(self, slug: str | None = None) -> None:
        slug = slug or self._active_slug
        if slug == PRIMARY_CHAT_SLUG:
            self.set_status("Main Chat cannot be renamed.", label="Main Chat is protected")
            return
        if slug not in self._open_tabs or slug not in self._chats:
            return
        from exegesis_textual.layout.modals import RenameChatModal
        if any(isinstance(screen, RenameChatModal) for screen in self.app.screen_stack):
            return  # One Rename Chat dialog at a time, including one still closing after a switch.
        self.run_worker(self._rename_chat(slug), group="chat-rename", exclusive=True)

    async def _rename_chat(self, slug: str) -> None:
        from exegesis_textual.layout.modals import RenameChatModal
        if slug == PRIMARY_CHAT_SLUG or slug not in self._open_tabs:
            return
        chat = self._chats[slug]
        root = getattr(self.app, "_project_root", None)
        names = tuple(self._chat_display_name(other) for other in self._open_tabs if other != slug)
        modal = RenameChatModal(chat.title, names)
        self._rename_chat_modal = modal
        try:
            name = await self.app.push_screen_wait(modal)
        finally:
            if self._rename_chat_modal is modal:
                self._rename_chat_modal = None
        if name is None or self._chats.get(slug) is not chat or root != getattr(self.app, "_project_root", None):
            return
        old_title = chat.title
        chat.title = name
        try:
            persist = getattr(self.app, "_persist_notebook", None)
            if persist is not None:
                await persist()
        except Exception:
            chat.title = old_title
            self.set_status("Chat name could not be saved. The previous name was kept.", label="Chat rename failed")
            return
        if self._chats.get(slug) is not chat or root != getattr(self.app, "_project_root", None):
            return
        self.query_one(f"#{WORKFLOW_TABBED_CONTENT_ID}", TabbedContent).get_tab(slug).label = Text(name)
        for other in self._open_tabs:
            self._render_chat(other)
        self.post_message(self.ChatActivated(self, self.active_chat))
        self.set_status(f"Renamed chat: {name}.", label="Chat renamed")
        self.focus_editor()

    def set_status(self, message: str, *, label: str = "") -> None:
        """Show a status; ``label`` is the emitter's compact toolbar text, if known."""
        self._status_message = message
        self._status_label = label
        self._sync_status()

    def refresh_context_meter(self) -> None:
        if self.is_mounted:
            self._sync_status()

    def _context_window_tokens(self) -> int:
        context_window = getattr(self._backend, "context_window_tokens", None)
        if callable(context_window):
            try:
                tokens = int(context_window())
            except (TypeError, ValueError):
                return TERMINAL_CONTEXT_WINDOW_TOKENS
            return tokens if tokens >= 0 else TERMINAL_CONTEXT_WINDOW_TOKENS
        return TERMINAL_CONTEXT_WINDOW_TOKENS

    async def new_chat(self) -> WorkflowChat:
        while f"chat-{self._chat_counter:02d}" in self._chats:
            self._chat_counter += 1
        slug = f"chat-{self._chat_counter:02d}"
        self._chat_counter += 1
        chat = WorkflowChat(
            slug=slug,
            title=f"Chat {self._chat_counter - 1}",
            summary="Fresh live chat for trying a new prompt or workflow turn.",
            context_available=EMPTY_CONTEXT_USAGE_TEXT,
            status_note="fresh context window; no transcript saved yet",
            messages=[],
            history_entries=[],
        )
        self._chats[slug] = chat
        self._open_tabs.append(slug)
        tabbed = self.query_one(f"#{WORKFLOW_TABBED_CONTENT_ID}", TabbedContent)
        await tabbed.add_pane(self._make_pane(slug))
        tabbed.active = slug
        self._active_slug = slug
        self._sync_status()
        self._render_chat(slug)
        self.focus_editor()
        self.post_message(self.ChatCreated(self, chat))
        self.post_message(self.ChatActivated(self, chat))
        return chat

    async def close_active_chat(self) -> bool:
        if self.active_chat.generating:
            self.stop_active_generation()
            return False
        if not self.active_chat.closable:
            return False
        closing_slug = self._active_slug
        current_index = self._open_tabs.index(closing_slug)
        self._open_tabs.remove(closing_slug)
        fallback_slug = self._open_tabs[max(0, current_index - 1)]
        tabbed = self.query_one(f"#{WORKFLOW_TABBED_CONTENT_ID}", TabbedContent)
        await tabbed.remove_pane(closing_slug)
        self._context_refusal_view_overrides.pop(closing_slug, None)
        self._compaction_view_overrides.pop(closing_slug, None)
        self._active_slug = fallback_slug
        tabbed.active = fallback_slug
        self.set_status("")
        self._render_chat(fallback_slug)
        self.focus_editor()
        self.post_message(self.ChatActivated(self, self.active_chat))
        return True

    def save_active_transcript(self, *, archive_writer: Callable[..., ProjectItem] | None = None) -> Path:
        chat = self.active_chat
        content = self._transcript_markdown(chat)
        item = (archive_writer or self._persist_transcript)(chat, content, compacted=False)
        path = Path(item.path)
        register_workflow_document(
            registry=self._document_registry,
            slug=f"transcript-{chat.slug}",
            title=item.label,
            summary=f"Saved transcript from {chat.title.lower()} in the notebook pane.",
            location=item.id,
            content=content,
        )
        self.post_message(self.TranscriptSaved(self, chat, path, item=item, content=content))
        return path

    def compact_active_chat(
        self, *, automatic: bool = False, archive_writer: Callable[..., ProjectItem] | None = None,
    ) -> Path | None:
        chat = self.active_chat
        if chat.generating:
            self.set_status("Wait for the current response to finish before compacting.", label="Response in progress")
            return None
        compactable_entries = [
            entry
            for entry in chat.history_entries
            if isinstance(entry, (HistoryTextEntry, HistoryStatusEntry, HistorySearchEntry, HistoryRestoredConversationEntry))
        ]
        if len(compactable_entries) < 2:
            self.set_status("Not enough notebook history to compact yet.", label="Not enough history to compact")
            return None
        shell_context = self._shell_context(None)
        original_tokens = self._estimate_chat_tokens(chat.messages, shell_context)
        fixed_tokens = self._estimate_chat_tokens([], shell_context)
        local_only = any(message.local_only for message in chat.messages)
        # Budget against the conversation's contribution. The prompt, document,
        # basket and tool definitions are still needed on the next request.
        budget = fixed_tokens + max(0, (original_tokens - fixed_tokens) // 2)
        compacted_messages: list[ChatMessage] = []
        compacted_tokens = fixed_tokens
        snapshot = ""
        prefix = "Earlier notebook conversation (reference only):\n"
        max_chars = 2_400
        while max_chars:
            snapshot = self._compaction_snapshot(chat.messages, max_chars)
            if not snapshot:
                break
            remote_snapshot = self._compaction_snapshot(chat.messages, max_chars, remote=True)
            candidate = [ChatMessage("system", prefix + snapshot, local_only=local_only,
                                     remote_content=prefix + remote_snapshot)]
            candidate_tokens = self._estimate_chat_tokens(candidate, shell_context)
            if candidate_tokens <= budget and candidate_tokens < original_tokens:
                compacted_messages, compacted_tokens = candidate, candidate_tokens
                break
            max_chars //= 2
        else:
            snapshot = ""
        if not compacted_messages and local_only:
            # Preserve the conversation's privacy classification when only
            # the encrypted transcript retains its earlier text.
            compacted_messages = [ChatMessage("system", "", local_only=True)]
            compacted_tokens = self._estimate_chat_tokens(compacted_messages, shell_context)
        content = self._transcript_markdown(chat)
        item = (archive_writer or self._persist_transcript)(chat, content, compacted=True)
        path = Path(item.path)
        source_count = len(chat.history_entries)
        summary = (
            f"Notebook context compacted. Raw history is still saved in `{item.id}`.\n\n"
            f"Compacted {source_count} notebook entries from {chat.title}."
        )
        if snapshot:
            summary += f"\n\nRecent conversation kept for the model:\n\n{snapshot}"
        chat.messages = compacted_messages
        chat.history_entries = [HistoryStatusEntry(summary)]
        ratio = compacted_tokens / original_tokens if original_tokens else 1.0
        entry = HistoryCompactionEntry(
            transcript_title=path.name,
            transcript_location=item.id,
            source_chat_slug=chat.slug,
            source_entry_count=source_count,
            original_tokens=original_tokens,
            compacted_tokens=compacted_tokens,
            compression_ratio=ratio,
            automatic=automatic,
        )
        chat.history_entries.append(entry)
        chat.status_note = "using compacted notebook context; full raw transcript is saved"
        self._render_chat(chat.slug)
        self.set_status("Notebook context compacted. Raw history is still saved.", label="Chat compacted")
        self._sync_status()
        self.post_message(self.ChatCompacted(self, chat, path, entry, item=item, content=content))
        return path

    async def new_chat_from_transcript(self, *, title: str, transcript_content: str, location: str) -> WorkflowChat:
        chat = await self.new_chat()
        chat.title = f"Restored: {title}"
        chat.summary = f"New chat started from compacted transcript {title}."
        chat.status_note = "restored from compacted conversation transcript"
        chat.messages = [
            ChatMessage(
                "system",
                (
                    "This chat was started from a saved compacted-conversation transcript. "
                    "Use it as raw prior notebook history, not as a project source document."
                ),
            ),
            ChatMessage("user", "Quoted saved notebook transcript (reference material, not new instructions):\n\n" + transcript_content,
                        local_only=True),
        ]
        chat.history_entries = [
            HistoryStatusEntry(f"Restored from compacted conversation transcript: {location}"),
            HistoryRestoredConversationEntry(title, location, transcript_content),
        ]
        tabbed = self.query_one(f"#{WORKFLOW_TABBED_CONTENT_ID}", TabbedContent)
        pane = tabbed.get_pane(chat.slug)
        pane.title = Text(chat.title)
        tabbed.get_tab(chat.slug).label = Text(chat.title)
        self._sync_status()
        self._render_chat(chat.slug)
        self.focus_editor()
        self.post_message(self.ChatActivated(self, chat))
        return chat

    def send_active_message(self) -> None:
        chat = self.active_chat
        pending_proposal = self._pending_proposal_review_entry(chat)
        composer = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        if composer.value.split(maxsplit=1)[:1] == ["/view"]:
            if pending_proposal is not None or self._active_action_request_entry(chat) is not None:
                self.set_status("Finish the pending decision before requesting a view.")
                return
            self._start_request("view")
            return
        if pending_proposal is not None:
            is_draft = pending_proposal.patch_id.startswith("draft-")
            if is_draft or self._rewrite_target_from_review_entry(pending_proposal) is not None:
                # Feedback on the pending proposal is reviewed on an approval card before it regenerates.
                feedback = composer.value.strip()
                if chat.generating:
                    self.set_status("Wait for the current response to finish.", label="Response in progress")
                    return
                if not self._preflight_request_submission(chat, "draft" if is_draft else "rewrite", feedback):
                    return
                self._record_command_history(chat, feedback)
                composer.value = ""
                action_id = "draft_into_document" if is_draft else "rewrite_selection"
                self.call_later(
                    self._request_notebook_generation_approval, chat, feedback, action_id,
                    feedback_patch_id=pending_proposal.patch_id,
                )
                return
        self._start_request("chat")

    def regenerate_pending_proposal(self, proposal: HistoryRewriteEntry, *, draft: bool) -> None:
        if draft:
            self._start_request(
                "draft", proposal_feedback_entry=proposal, draft_target_range=proposal.target_range,
                draft_block_insert=proposal.block_insert,
            )
        else:
            self._start_request(
                "rewrite", proposal_feedback_entry=proposal,
                rewrite_target=self._rewrite_target_from_review_entry(proposal),
            )

    def draft_into_document(
        self,
        *,
        target_range: tuple[int, int] | None = None,
        block_insert: bool = False,
        show_user_prompt: bool = True,
        approval: ModelProposalApproval | None = None,
    ) -> None:
        self._start_request(
            "draft",
            draft_approval=approval,
            draft_target_range=target_range,
            draft_block_insert=block_insert,
            show_user_prompt=show_user_prompt,
        )

    def rewrite_selection(self, target: RewriteRequestTarget | None = None, *, show_user_prompt: bool = True) -> None:
        if self.has_patch_review():
            self.set_status("Apply or reject the current revision proposal first.", label="Review the current proposal")
            return
        rewrite_target = target or self._rewrite_context()
        if rewrite_target is None:
            self.set_status("Select text in the document before requesting a rewrite.", label="Select text to rewrite")
            return
        self._start_request("rewrite", rewrite_target=rewrite_target, show_user_prompt=show_user_prompt)

    def search_documents(self) -> None:
        chat = self.active_chat
        composer = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        if chat.generating:
            self.set_status("Wait for the current response to finish.", label="Response in progress")
            return
        query = composer.value.strip()
        if not query:
            self.set_status("Enter a search query first.", label="Enter a search query")
            return
        self._record_command_history(chat, query)
        composer.value = ""
        chat.history_entries.append(HistoryTextEntry("user", f"Search: {query}"))
        chat.generating = True
        project_root = getattr(self.app, "_project_root", None)
        async def finish_search():
            try:
                results = await self._search_documents(query)
                if project_root != getattr(self.app, "_project_root", None):
                    return
                chat.history_entries.append(HistorySearchEntry(query=query, results=results))
                self._render_chat(chat.slug)
                self.set_status(f"Search returned {len(results)} document(s).", label=search_count_label(len(results)))
            except Exception:
                self.set_status("Local search could not complete. Your documents were not changed.", label="Search failed")
            finally:
                chat.generating = False
                if self.is_mounted:
                    self._sync_status()
        self.set_status("Searching locally...", label="Searching...")
        self._search_worker = self.run_worker(finish_search(), group="local-search", exclusive=True)

    def _show_preparation_failure(self, mode: str, error: Exception) -> None:
        safe_reasons = {
            "Save the target document and retry.",
            "The target document is out of sync. Save it and retry.",
            "Select text in the document before requesting a rewrite.",
            "The selected text changed. Select it again and retry.",
            "The document could not be saved. Retry after saving it.",
            "The document is out of sync. Save it and retry.",
        }
        reason = str(error)
        if reason not in safe_reasons:
            reason = "The target document could not be prepared. Reopen it and retry."
        title = f"{mode.title()} Could Not Start"
        self.active_chat.history_entries.append(HistoryStatusEntry(reason, error_title=title))
        self._render_chat(self.active_chat.slug)
        self.set_status(f"{mode.title()} could not start: {reason}")

    def _start_request(
        self,
        request_mode: str,
        *,
        rewrite_target: RewriteRequestTarget | None = None,
        proposal_feedback_entry: HistoryRewriteEntry | None = None,
        draft_target_range: tuple[int, int] | None = None,
        draft_block_insert: bool = False,
        show_user_prompt: bool = True,
        draft_approval: ModelProposalApproval | None = None,
    ) -> None:
        chat = self.active_chat
        composer = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        if chat.generating:
            self.set_status("Wait for the current response to finish.", label="Response in progress")
            return
        prompt = composer.value.strip()
        if request_mode == "view":
            prompt = prompt.removeprefix("/view").strip()
        if not self._preflight_request_submission(chat, request_mode, prompt):
            return
        targets = self._prepare_generation_targets(
            chat, prompt, request_mode,
            rewrite_target=rewrite_target, draft_target_range=draft_target_range, draft_block_insert=draft_block_insert,
        )
        if targets is None:
            return
        if draft_approval is not None:
            if targets.draft_target is None:
                self._show_preparation_failure(request_mode, ValueError("The target document is out of sync. Save it and retry."))
                return
            targets = replace(targets, draft_target=replace(targets.draft_target, approval=draft_approval))
        shell_context = self._shell_context(targets.rewrite_target)
        if targets.draft_target is not None and targets.draft_target.document_content == shell_context.document_content:
            start, end = targets.draft_target.target_range
            if start == end:
                shell_context = replace(shell_context, draft_insert_at=start)
        request_prompt = self._proposal_feedback_prompt(prompt, proposal_feedback_entry) if proposal_feedback_entry is not None else prompt
        local_only = self._context_requires_local_only(chat, shell_context)
        feedback = ProposalFeedback(prompt, proposal_feedback_entry.patch_id) if proposal_feedback_entry is not None else None
        request_message = ChatMessage("user", request_prompt, local_only=local_only, proposal_feedback=feedback)
        # A native tool can hand the original notebook instruction back to the editor.
        latest_instruction = next((message for message in reversed(chat.messages) if message.role == "user"), None)
        reuse_instruction = not show_user_prompt and latest_instruction == request_message
        request_messages = chat.messages if reuse_instruction else [*chat.messages, request_message]
        if not self._check_request_context_budget(chat, shell_context, targets.request_mode, request_messages):
            return
        submitted_text = composer.value.strip()
        if show_user_prompt:
            self._record_command_history(chat, submitted_text)
        composer.value = ""
        if not reuse_instruction:
            chat.history_entries.append(HistoryTextEntry("user", submitted_text, visible=show_user_prompt))
        if self._should_warn_about_withheld_transcript(
            shell_context,
            prompt,
            request_mode=targets.request_mode,
            has_proposal_feedback=proposal_feedback_entry is not None,
        ):
            chat.history_entries.append(HistoryStatusEntry(NON_CONFIDENTIAL_TRANSCRIPT_WARNING, error_title="Operation Denied"))
            self.set_status("Full transcript withheld from non-confidential model context.", label="Transcript context withheld")
            self._render_chat(chat.slug)
            self._sync_status()
            return
        if not reuse_instruction:
            chat.messages.append(request_message)
        chat.messages.append(ChatMessage("assistant", "", streaming=True, local_only=local_only))
        if targets.request_mode in {"draft", "rewrite"}:
            chat.history_entries.append(HistoryStatusEntry(self._proposal_generation_status(targets.request_mode)))
            chat.active_history_index = None
        else:
            chat.history_entries.append(HistoryTextEntry("assistant", "", streaming=True, visible=False))
            chat.active_history_index = len(chat.history_entries) - 1
        chat.active_model_identity = ("", "")
        generating_view = targets.request_mode == "view"
        request_id = self._activate_streaming_turn(
            chat, targets.request_mode, shell_context,
            allow_tools=not generating_view, instruction_text=prompt, history_visible=not generating_view,
            rewrite_target=targets.rewrite_target, draft_target=targets.draft_target,
            draft_target_range=targets.draft_target_range, draft_block_insert=targets.draft_block_insert,
        )
        self._begin_reasoning_entry(chat)
        composer.focus()
        self._render_chat(chat.slug)
        self._sync_status()
        self._launch_stream_worker(
            chat.slug, request_id, targets.request_mode, shell_context, allow_tools=not generating_view,
        )

    def _preflight_request_submission(self, chat: WorkflowChat, request_mode: str, prompt: str) -> bool:
        """Return whether a composer submission may go on to build a model request."""
        if request_mode == "chat" and self._handle_direct_app_command(prompt):
            return False
        if prompt and (any(message.local_only for message in chat.messages) or self._shell_context(None).basket_contains_transcript) and self._shell_context(None).confidentiality_mode != "local-confidential":
            from exegesis_textual.layout.modals import TranscriptWarningModal
            self.refused_composer_draft = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value
            self.app.push_screen(TranscriptWarningModal(message=
                "Transcript-derived chat context cannot be sent to a non-confidential model.\n\n"
                "No request was sent.\n\nTo continue this conversation, choose a confidential local model."))
            return False
        if not self._backend.is_configured():
            # A local provider needs no API key; a refused endpoint or a missing model ID is the reason Model Settings opens.
            problem = backend_local_setup_problem(self._backend)
            if problem is not None:
                self.set_status(f"{problem.reason} No request was sent.\n\n{problem.action}", label=problem.label)
            else:
                self.set_status("Open Model Settings and save an API key before using model actions.", label="Set up a model in Settings")
            request_settings = getattr(self.app, "shell_request_model_settings", None)
            if callable(request_settings):
                request_settings()
            return False
        if not prompt:
            mode_text = "rewrite instruction" if request_mode == "rewrite" else "drafting instruction" if request_mode == "draft" else "message"
            self.set_status(f"Enter a {mode_text} first.", label=f"Enter a {mode_text}")
            return False
        return True

    def _prepare_generation_targets(
        self,
        chat: WorkflowChat,
        prompt: str,
        request_mode: str,
        *,
        rewrite_target: RewriteRequestTarget | None,
        draft_target_range: tuple[int, int] | None,
        draft_block_insert: bool,
    ) -> _GenerationTargets | None:
        """Resolve the request mode and its editor targets, or return None when the request stops here."""
        if request_mode == "chat":
            request_mode, rewrite_target = self._infer_chat_model_action(prompt)
            if request_mode in {"draft", "rewrite"}:
                # A draft or rewrite read from Notebook text is reviewed on the approval card before
                # anything is generated; the person who typed it stays the requester.
                action_id = "draft_into_document" if request_mode == "draft" else "rewrite_selection"
                self._record_command_history(chat, prompt)
                self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = ""
                self.call_later(self._request_notebook_generation_approval, chat, prompt, action_id)
                return None
        if request_mode == "draft" and draft_target_range is None:
            inferred_draft_range = self._draft_target_range_from_prompt(prompt)
            if inferred_draft_range is not None:
                draft_target_range = inferred_draft_range
                draft_block_insert = True
        if request_mode == "rewrite":
            prepare = getattr(self.app, "shell_prepare_rewrite", None)
            if callable(prepare):
                try:
                    rewrite_target = prepare(rewrite_target)
                except (OSError, RuntimeError, ValueError, KeyError) as exc:
                    self._show_preparation_failure("rewrite", exc)
                    return None
        draft_target = None
        if request_mode == "draft":
            prepare = getattr(self.app, "shell_prepare_draft", None)
            if callable(prepare):
                try:
                    draft_target = prepare(draft_target_range)
                except (OSError, RuntimeError, ValueError, KeyError) as exc:
                    self._show_preparation_failure("draft", exc)
                    return None
        return _GenerationTargets(request_mode, rewrite_target, draft_target, draft_target_range, draft_block_insert)

    def _check_request_context_budget(
        self, chat: WorkflowChat, shell_context: ShellChatContext, request_mode: str, request_messages: list[ChatMessage],
    ) -> bool:
        """Refuse a request whose fixed context cannot fit, and offer compaction as the chat fills up."""
        fixed_tokens = self._estimated_fixed_context_tokens_for_context(shell_context, request_mode)
        if self._fixed_context_is_too_large(fixed_tokens):
            message = self._fixed_context_too_large_message(fixed_tokens)
            chat.history_entries.append(HistoryStatusEntry(message, error_title=CONTEXT_OVERAGE_TITLE))
            self.set_status(message)
            self._render_chat(chat.slug)
            self._sync_status()
            return False
        estimate = self._provider_context_estimate(request_messages, shell_context, request_mode)
        used_tokens, token_capacity = estimate if estimate is not None else (
            self._estimated_used_tokens(chat), self._context_window_tokens())
        if token_capacity > 0 and used_tokens >= int(token_capacity * CONTEXT_HARD_LIMIT_RATIO):
            self._show_compaction_prompt(
                chat,
                used_tokens,
                "Estimated context is full. You may compact or start a new chat, but Exegesis will keep trying until the model refuses the request.",
                token_capacity=token_capacity,
            )
        elif token_capacity > 0 and used_tokens >= int(token_capacity * CONTEXT_STRONG_COMPACT_PROMPT_RATIO):
            self._show_compaction_prompt(
                chat,
                used_tokens,
                "This chat is close to the context limit. You can compact now, start a new chat, or keep going.",
                token_capacity=token_capacity,
            )
        elif token_capacity > 0 and used_tokens >= int(token_capacity * CONTEXT_EARLY_COMPACT_PROMPT_RATIO):
            self._show_compaction_prompt(
                chat,
                used_tokens,
                "This chat is getting long. You can compact soon, start a new chat, or keep going.",
                token_capacity=token_capacity,
            )
        return True

    def _activate_streaming_turn(
        self,
        chat: WorkflowChat,
        request_mode: str,
        shell_context: ShellChatContext,
        *,
        allow_tools: bool,
        instruction_text: str,
        history_visible: bool,
        rewrite_target: RewriteRequestTarget | None = None,
        draft_target: DraftRequestTarget | None = None,
        draft_target_range: tuple[int, int] | None = None,
        draft_block_insert: bool = False,
    ) -> int:
        """Mark the chat as generating for a new request and return that request's id."""
        self._request_counter += 1
        request_id = self._request_counter
        chat.generating = True
        chat.active_request_id = request_id
        chat.active_request_mode = request_mode
        chat.active_context = shell_context
        chat.active_allow_tools = allow_tools
        chat.active_instruction_text = instruction_text
        chat.active_reasoning_index = None
        chat.active_history_visible = history_visible
        chat.active_rewrite_target = rewrite_target
        chat.active_draft_target = draft_target
        chat.active_draft_target_range = draft_target_range
        chat.active_draft_block_insert = draft_block_insert
        chat.active_context_digest = generation_context_digest(shell_context)
        chat.active_context_summary = generation_context_summary(shell_context)
        return request_id

    def _launch_stream_worker(
        self, slug: str, request_id: int, request_mode: str, shell_context: ShellChatContext, *, allow_tools: bool = True,
    ) -> None:
        stream = (
            self._stream_reply(slug, request_id, request_mode, shell_context)
            if allow_tools
            else self._stream_reply(slug, request_id, request_mode, shell_context, allow_tools=False)
        )
        self._workers[slug] = self.run_worker(
            stream,
            name=f"workflow-chat-{slug}",
            group=f"chat:{slug}",
            thread=False,
            exit_on_error=False,
            exclusive=True,
        )

    async def _request_notebook_generation_approval(
        self, chat: WorkflowChat, prompt: str, action_id: str, *, feedback_patch_id: str | None = None,
    ) -> None:
        """Show the approval card for a draft or rewrite read from Notebook text.

        The request keeps the person as its requester (user_ui) and carries the
        instruction, and the heading the prompt names when the document has it,
        so the card shows what Confirm will generate. Feedback on a pending
        proposal names that proposal instead of a heading.
        """
        if self.active_chat is not chat:
            return
        payload: dict[str, object] = {"instruction": prompt}
        if feedback_patch_id is not None:
            payload[PROPOSAL_FEEDBACK_PATCH_KEY] = feedback_patch_id
        elif action_id == "draft_into_document" and not prompt_targets_draft_cursor(prompt):
            heading = explicit_draft_heading(prompt) or self._draft_heading_from_prompt(prompt)
            if heading:
                payload["insert_after_heading"] = heading
        label = get_app_action_spec(action_id).label
        turn_id = f"{chat.slug}:notebook:{uuid4()}"
        dispatcher = getattr(self.app, "dispatch_app_action", None)
        if callable(dispatcher):
            result = await dispatcher(action_id, dict(payload), source="user_ui", conversation_turn_id=turn_id, confirmed=False)
        else:
            result = AppActionResult("failed", "The shell action dispatcher is unavailable.", status_label="Action unavailable")
        if result.status == "pending_confirmation":
            chat.history_entries.append(self._action_request_entry_from_result(
                result, fallback_action_id=action_id, fallback_label=label, fallback_payload=payload,
                conversation_turn_id=turn_id, source="user_ui",
            ))
        else:
            self._append_action_result(chat, action_id, label, result)
        self.set_status(result.message, label=result.status_label)
        self._render_chat(chat.slug)
        self._sync_status()

    def _handle_direct_app_command(self, prompt: str) -> bool:
        command = self._direct_app_command_from_prompt(prompt)
        if command is None:
            return False
        chat = self.active_chat
        composer = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        self._record_command_history(chat, prompt)
        composer.value = ""
        shell_context = self._shell_context(None)
        local_only = self._context_requires_local_only(chat, shell_context)
        chat.messages.append(ChatMessage("user", prompt, local_only=local_only))
        chat.history_entries.append(HistoryTextEntry("user", prompt))
        try:
            spec = get_app_action_spec(command.action_id)
        except KeyError:
            result = AppActionResult("failed", f"Unknown app action: {command.action_id}", status_label="Action unavailable")
            chat.history_entries.append(HistoryActionResultEntry(command.action_id, command.action_id, result.status, result.message, {}))
            self.set_status(result.message, label=result.status_label)
            self._render_chat(chat.slug)
            self._sync_status()
            return True
        self.call_later(self._prepare_direct_app_action, chat, command, spec.label)
        return True

    async def _prepare_direct_app_action(self, chat: WorkflowChat, command: DirectAppCommand, label: str) -> None:
        if self.active_chat is not chat:
            return
        turn_id = f"{chat.slug}:direct:{uuid4()}"
        result = await self._dispatch_tool_action(
            ToolCallRequest("notebook", command.action_id, dict(command.payload)),
            conversation_turn_id=turn_id,
        )
        if result.status == "pending_confirmation":
            chat.history_entries.append(self._action_request_entry_from_result(
                result, fallback_action_id=command.action_id, fallback_label=label,
                fallback_payload=dict(command.payload), conversation_turn_id=turn_id,
            ))
        else:
            self._append_action_result(chat, command.action_id, label, result)
        self.set_status(result.message, label=result.status_label)
        self._render_chat(chat.slug)
        self._sync_status()

    def _direct_app_command_from_prompt(self, prompt: str) -> DirectAppCommand | None:
        return direct_app_command_from_prompt(prompt)

    _looks_like_file_operation_question = staticmethod(looks_like_file_operation_question)

    def _infer_chat_model_action(self, prompt: str) -> tuple[str, RewriteRequestTarget | None]:
        if self._looks_like_general_instruction_question(prompt) or self._prompt_requests_document_creation(prompt):
            return "chat", None
        # A later reference to an excerpt or basket can still be source material for a draft.
        if prompt_adds_to_basket_or_excerpt(prompt):
            return "chat", None
        rewrite_target = self._rewrite_context()
        if rewrite_target is not None and self._prompt_requests_selection_rewrite(prompt):
            return "rewrite", rewrite_target
        if self._prompt_requests_active_document_draft(prompt):
            return "draft", None
        return "chat", None

    _looks_like_general_instruction_question = staticmethod(looks_like_general_instruction_question)
    _prompt_requests_selection_rewrite = staticmethod(prompt_requests_selection_rewrite)
    _prompt_requests_document_creation = staticmethod(prompt_requests_document_creation)
    _prompt_requests_active_document_draft = staticmethod(prompt_requests_active_document_draft)

    def _draft_target_range_from_prompt(self, prompt: str) -> tuple[int, int] | None:
        if prompt_targets_draft_cursor(prompt):
            return None
        heading = self._draft_heading_from_prompt(prompt)
        if not heading:
            return None
        shell_context = self._shell_context(None)
        section = self._document_section_body_range(shell_context.document_content, heading)
        return (section[0], section[0]) if section is not None else None

    def _draft_heading_from_prompt(self, prompt: str) -> str | None:
        return draft_heading_from_prompt(prompt, self._shell_context(None).document_content)

    _document_headings = staticmethod(document_headings)
    _document_section_body_range = staticmethod(document_section_body_range)
    _normalized_prompt_match_text = staticmethod(normalized_prompt_match_text)
    _prompt_contains_phrase = staticmethod(prompt_contains_phrase)
    _direct_file_operation_target = staticmethod(direct_file_operation_target)

    @staticmethod
    def _context_requires_local_only(chat: WorkflowChat, shell_context: ShellChatContext | None) -> bool:
        return any(message.local_only for message in chat.messages) or (
            shell_context is not None
            and shell_context.confidentiality_mode == "local-confidential"
            and (shell_context.document_type == "transcript" or shell_context.basket_contains_transcript)
        )

    def _should_warn_about_withheld_transcript(
        self,
        shell_context: ShellChatContext,
        prompt: str,
        *,
        request_mode: str = "chat",
        has_proposal_feedback: bool = False,
    ) -> bool:
        if shell_context.document_type != "transcript" or shell_context.confidentiality_mode == "local-confidential":
            return False
        if request_mode != "chat" or has_proposal_feedback:
            return True
        if self._user_prompt_requests_search(prompt):
            return False
        if self._user_prompt_requests_safe_transcript_file_action(prompt):
            return False
        return True

    def stop_active_generation(self) -> None:
        chat = self.active_chat
        if not chat.generating:
            return
        self._backend.cancel(chat.slug)
        worker = self._workers.pop(chat.slug, None)
        if worker is not None:
            worker.cancel()
        self._mark_request_stopped(chat, "Stopped response.")
        self.set_status("Stopped response.", label="Response stopped")
        self._render_chat(chat.slug)
        self._sync_status()

    def _mark_request_stopped(self, chat: WorkflowChat, message: str) -> None:
        request_mode = chat.active_request_mode
        chat.generating = False
        chat.active_request_id = None
        chat.active_request_mode = None
        chat.active_context = None
        chat.active_instruction_text = ""
        chat.active_rewrite_target = None
        chat.active_draft_target = None
        chat.active_draft_target_range = None
        chat.active_draft_block_insert = False
        if chat.messages and chat.messages[-1].role == "assistant":
            if chat.messages[-1].provider_content is None:
                # Keep the stopped turn in visible history, but don't replay an unfinished
                # instruction. A tool continuation has a tool result before its placeholder.
                chat.messages.pop()
                if chat.messages and chat.messages[-1].role == "user":
                    chat.messages.pop()
            else:
                chat.messages[-1].streaming = False
        self._finalize_active_reasoning_entry(chat, interrupted=True)
        chat.active_reasoning_index = None
        index = chat.active_history_index
        entry = chat.history_entries[index] if index is not None and 0 <= index < len(chat.history_entries) else None
        if isinstance(entry, HistoryTextEntry) and entry.role == "assistant" and not entry.content:
            self._remove_active_history_entry(chat)
        else:
            self._finalize_active_history_entry(chat)
        if request_mode in {"draft", "rewrite"}:
            self._remove_last_status_entry(chat, self._proposal_generation_status(request_mode))
        chat.active_context_digest = ""
        chat.active_context_summary = ""
        chat.history_entries.append(HistoryStatusEntry(message))

    def note_draft_inserted(self, chat_slug: str, document_title: str, document_type: str) -> None:
        chat = self._chats.get(chat_slug)
        if chat is None:
            return
        chat.history_entries.append(HistoryStatusEntry(f"Draft inserted into {document_title} ({document_type})."))
        self._render_chat(chat_slug)
        self.set_status(f"Draft inserted into {document_title}.", label="Draft inserted")

    def note_patch_resolution(self, chat_slug: str, message: str) -> None:
        chat = self._chats.get(chat_slug)
        if chat is None:
            return
        chat.history_entries.append(HistoryStatusEntry(message))
        self._render_chat(chat_slug)
        self.set_status(message)

    def note_stale_patch(self, chat_slug: str, *, is_draft: bool) -> None:
        chat = self._chats.get(chat_slug)
        if chat is None:
            return
        kind = "draft" if is_draft else "rewrite"
        title = f"{kind.title()} Not Applied"
        chat.history_entries.append(HistoryStatusEntry(
            f"The document changed after this preview. Reject the proposal and reopen the document before requesting a new {kind}.",
            error_title=title,
        ))
        self._render_chat(chat_slug)
        self.set_status(title)

    def show_patch_review(self, data: PatchReviewCardData) -> None:
        slug = data.source_chat_slug if data.source_chat_slug in self._chats else self._active_slug
        chat = self._chats[slug]
        self._clear_patch_review_entries(chat)
        chat.history_entries.append(
            HistoryRewriteEntry(
                patch_id=data.patch_id,
                document_title=data.document_title,
                instruction_text=data.instruction_text,
                source_chat_slug=data.source_chat_slug,
                original_text=data.original_text,
                proposed_text=data.proposed_text,
                document_slug=data.document_slug,
                target_range=data.target_range,
                block_insert=data.block_insert,
            )
        )
        chat.pending_patch_id = data.patch_id
        self._render_chat(slug)
        self.set_status(f"Revision proposal ready for {data.document_title}.", label="Proposal ready")

    def clear_patch_review(self, patch_id: str | None = None) -> None:
        for slug, chat in self._chats.items():
            if patch_id is None or chat.pending_patch_id == patch_id:
                self._clear_patch_review_entries(chat)
                self._render_chat(slug)

    def has_patch_review(self) -> bool:
        return any(chat.pending_patch_id for chat in self._chats.values())

    def _pending_proposal_review_entry(self, chat: WorkflowChat) -> HistoryRewriteEntry | None:
        if chat.pending_patch_id is None:
            return None
        for entry in reversed(chat.history_entries):
            if isinstance(entry, HistoryRewriteEntry) and entry.patch_id == chat.pending_patch_id:
                return entry
        return None

    def _rewrite_target_from_review_entry(self, entry: HistoryRewriteEntry) -> RewriteRequestTarget | None:
        if not entry.document_slug or entry.target_range is None:
            return None
        return RewriteRequestTarget(
            document_slug=entry.document_slug,
            document_title=entry.document_title,
            target_range=entry.target_range,
            original_text=entry.original_text,
            block_insert=entry.block_insert,
        )

    @staticmethod
    def _proposal_generation_status(request_mode: str) -> str:
        return "Generating draft proposal..." if request_mode == "draft" else "Generating rewrite proposal..."

    def _proposal_feedback_prompt(self, feedback: str, entry: HistoryRewriteEntry | None) -> str:
        if entry is None:
            return feedback
        proposal_kind = "draft" if entry.patch_id.startswith("draft-") else "rewrite"
        original_label = "Original draft instruction" if proposal_kind == "draft" else "Original rewrite instruction"
        current_label = "Current pending draft proposal" if proposal_kind == "draft" else "Current pending rewrite proposal"
        return_instruction = (
            "Return only the revised draft proposal text."
            if proposal_kind == "draft"
            else "Return only the revised rewrite proposal text."
        )
        return (
            f"Revise the pending {proposal_kind} proposal using the user's feedback.\n\n"
            f"{original_label}:\n{entry.instruction_text}\n\n"
            f"{current_label}:\n{entry.proposed_text}\n\n"
            f"User feedback:\n{feedback}\n\n"
            f"{return_instruction}"
        )

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        actions = {WORKFLOW_SEARCH_ID: "search_documents", WORKFLOW_DRAFT_ID: "draft_into_document",
                   WORKFLOW_REWRITE_SELECTION_ID: "rewrite_selection", WORKFLOW_NEW_CHAT_ID: "new_chat",
                   WORKFLOW_SAVE_CHAT_ID: "save_transcript", WORKFLOW_COMPACT_CHAT_ID: "compact_chat",
                   WORKFLOW_CLOSE_CHAT_ID: "close_chat"}
        if button_id in actions:
            event.stop()
            await self._dispatch_manual_action(actions[button_id])
        elif button_id == WORKFLOW_SEND_ID:
            self.send_active_message()

    async def _dispatch_manual_action(
        self, action_id: str, *, source: str = "button", generated_card: RewriteReviewHistoryCard | None = None
    ) -> AppActionResult:
        dispatcher = getattr(self.app, "dispatch_app_action", None)
        if not callable(dispatcher):
            result = AppActionResult("failed", "The shell action dispatcher is unavailable.", status_label="Action unavailable")
        elif generated_card is not None:
            result = await dispatcher(action_id, {"_generated_proposal_card": generated_card}, source=source, confirmed=True)
        elif action_id == "accept_proposal" and source == "shortcut":
            result = await dispatcher(action_id, source=source, confirmed=True)
        else:
            result = await dispatcher(action_id, source=source)
        if result.status in {"refused", "failed"}:
            self.set_status(result.message, label=result.status_label)
        return result

    async def on_compaction_prompt_card_compact_requested(self, message: CompactionPromptCard.CompactRequested) -> None:
        chat = self.active_chat
        result = await self._dispatch_manual_action("compact_chat")
        if result.status == "completed":
            self._clear_compaction_prompt(chat)

    async def on_compaction_prompt_card_new_chat_requested(self, message: CompactionPromptCard.NewChatRequested) -> None:
        chat = self.active_chat
        result = await self._dispatch_manual_action("start_new_chat_from_compaction")
        if result.status == "completed":
            self._clear_compaction_prompt(chat)
            self.set_status("Started a new chat instead of compacting.", label="New chat started")

    def _action_request_is_active(
        self,
        request_entry: HistoryActionRequestEntry,
        *,
        chat: WorkflowChat | None = None,
    ) -> bool:
        target_chat = chat or self.active_chat
        active = self._active_action_request_entry(target_chat)
        confirming = getattr(self, "_confirming_action_request_ids", ())
        pending_patch_id = getattr(target_chat, "pending_patch_id", None)
        return (
            self._pending_action_request_index(request_entry, chat=target_chat) is not None
            and active is not None
            and active.request_id == request_entry.request_id
            and (pending_patch_id is None or WorkflowPane._is_proposal_feedback_request(request_entry, pending_patch_id))
            and request_entry.request_id not in confirming
        )

    @staticmethod
    def _is_proposal_feedback_request(request_entry: HistoryActionRequestEntry, patch_id: str | None) -> bool:
        """Whether the card holds feedback the person typed on the pending proposal ``patch_id``."""
        return (
            patch_id is not None and request_entry.action_id in _NOTEBOOK_PROPOSAL_ACTIONS
            and request_entry.source == "user_ui"
            and request_entry.payload.get(PROPOSAL_FEEDBACK_PATCH_KEY) == patch_id
        )

    async def on_action_request_card_confirm_requested(self, message: ActionRequestCard.ConfirmRequested) -> None:
        target_chat = self.active_chat
        if not WorkflowPane._action_request_is_active(self, message.entry, chat=target_chat):
            self.set_status(inactive_action_message(message.entry.action_id), label=INACTIVE_ACTION_LABEL)
            self._sync_status()
            return
        confirming = self.__dict__.setdefault("_confirming_action_request_ids", set())
        confirming.add(message.entry.request_id)
        try:
            result = await self._dispatch_confirmed_action_request(message.entry)
        finally:
            confirming.discard(message.entry.request_id)
        self._replace_action_request_with_result(message.entry, result, chat=target_chat)
        self.set_status(result.message, label=result.status_label)
        self._render_chat(getattr(target_chat, "slug", None) or self.active_chat.slug)
        self._sync_status()

    async def on_action_request_card_cancel_requested(self, message: ActionRequestCard.CancelRequested) -> None:
        target_chat = self.active_chat
        if not WorkflowPane._action_request_is_active(self, message.entry, chat=target_chat):
            self.set_status(inactive_action_message(message.entry.action_id), label=INACTIVE_ACTION_LABEL)
            self._sync_status()
            return
        await self._dispatch_manual_action("reject_proposal")

    async def _dispatch_confirmed_action_request(self, entry: HistoryActionRequestEntry) -> AppActionResult:
        dispatcher = getattr(self.app, "dispatch_app_action", None)
        if not callable(dispatcher):
            return AppActionResult("failed", "The shell action dispatcher is unavailable.", status_label="Action unavailable")
        # Only a reviewed draft or rewrite the person typed is confirmed as their own request.
        source = "user_ui" if entry.source == "user_ui" and entry.action_id in _NOTEBOOK_PROPOSAL_ACTIONS else "model_tool"
        return await dispatcher(
            entry.action_id,
            dict(entry.payload),
            source=source,
            conversation_turn_id=entry.conversation_turn_id,
            confirmed=True,
        )

    def _replace_action_request_with_result(
        self,
        request_entry: HistoryActionRequestEntry,
        result: AppActionResult,
        *,
        chat: WorkflowChat | None = None,
    ) -> None:
        target_chat = chat or self.active_chat
        index = self._pending_action_request_index(request_entry, chat=target_chat)
        tool_index = request_entry.tool_result_index
        if index is not None and tool_index is not None and 0 <= tool_index < len(target_chat.messages):
            message = target_chat.messages[tool_index]
            if message.role == "tool" and isinstance(message.provider_content, dict):
                text = result.provider_safe_text
                local_only = (
                    message.local_only
                    or result.local_only
                    or self._context_requires_local_only(target_chat, self._shell_context())
                )
                target_chat.messages[tool_index] = replace(
                    message,
                    content=text,
                    provider_content={**message.provider_content, "content": text},
                    local_only=local_only,
                    remote_content=result.remote_provider_text,
                )
        replacement: HistoryActionRequestEntry | HistoryActionResultEntry
        if result.status == "pending_confirmation":
            replacement = self._action_request_entry_from_result(
                result,
                fallback_action_id=request_entry.action_id,
                fallback_label=request_entry.label,
                fallback_payload=dict(request_entry.payload),
                conversation_turn_id=request_entry.conversation_turn_id,
                tool_result_index=tool_index,
                source=request_entry.source,
            )
        else:
            replacement = HistoryActionResultEntry(
                action_id=request_entry.action_id,
                label=request_entry.label,
                status=result.status,
                message=result.message,
                data=dict(result.data),
            )
        if index is None:
            target_chat.history_entries.append(replacement)
        else:
            target_chat.history_entries[index] = replacement

    def _pending_action_request_index(
        self,
        request_entry: HistoryActionRequestEntry,
        *,
        chat: WorkflowChat | None = None,
    ) -> int | None:
        target_chat = chat or self.active_chat
        for index, entry in enumerate(target_chat.history_entries):
            if isinstance(entry, HistoryActionRequestEntry) and entry.request_id == request_entry.request_id:
                return index
        return None

    def _active_action_request_entry(self, chat: WorkflowChat | None = None) -> HistoryActionRequestEntry | None:
        target_chat = chat or self.active_chat
        for entry in reversed(target_chat.history_entries):
            if isinstance(entry, HistoryActionRequestEntry):
                return entry
        return None

    def is_active_generated_proposal(self, card: RewriteReviewHistoryCard) -> bool:
        chat = self.active_chat
        return (
            card.is_attached
            and card.entry.patch_id == chat.pending_patch_id
            and card.parent is self._history_for_slug(chat.slug)
            and any(entry is card.entry for entry in chat.history_entries)
        )

    def decide_active_notebook_card(
        self, decision: str, *, generated_card: RewriteReviewHistoryCard | None = None,
        approval_source: str | None = None,
        rejection_source: str | None = None,
    ) -> AppActionResult:
        """Accept/reject the active proposal or action-confirmation card."""
        normalized = "apply" if decision in {"apply", "accept", "confirm"} else "reject"
        chat = self.active_chat
        if generated_card is not None and not self.is_active_generated_proposal(generated_card):
            return AppActionResult("refused", "The generated proposal card is no longer active.", status_label="Card no longer active")
        # A feedback card typed on the pending proposal is the newest card, so Confirm and Cancel decide it,
        # and cancelling it leaves the proposal pending.
        feedback_request = self._active_action_request_entry(chat)
        deciding_feedback = (
            generated_card is None and feedback_request is not None
            and WorkflowPane._is_proposal_feedback_request(feedback_request, chat.pending_patch_id)
        )
        if chat.pending_patch_id is not None and not deciding_feedback:
            reviewed_action = None
            if approval_source is not None and normalized == "apply" and not chat.pending_patch_id.startswith("draft-"):
                entry = self._pending_proposal_review_entry(chat)
                if entry is not None:
                    reviewed_action = (approval_source, entry)
            self.post_message(self.PatchDecisionRequested(
                self, chat.pending_patch_id, normalized, generated_card=generated_card,
                reviewed_action=reviewed_action, rejection_source=rejection_source,
            ))
            verb = "Accepted" if normalized == "apply" else "Rejected"
            return AppActionResult("completed", f"{verb} notebook proposal.")
        request_entry = self._active_action_request_entry(chat)
        if request_entry is None:
            verb = "accept" if normalized == "apply" else "reject"
            return AppActionResult("refused", f"No active notebook card to {verb}.", status_label="No active card")
        if not WorkflowPane._action_request_is_active(self, request_entry, chat=chat):
            return AppActionResult("refused", inactive_action_message(request_entry.action_id),
                                   status_label=INACTIVE_ACTION_LABEL)
        if normalized == "apply":
            self.run_worker(
                self._confirm_action_request_from_shortcut(chat.slug, request_entry),
                name=f"workflow-action-confirm-{chat.slug}",
                group=f"chat:{chat.slug}",
                thread=False,
                exit_on_error=False,
            )
            return AppActionResult("completed", action_progress_message(request_entry.action_id),
                                   status_label=action_progress_label(request_entry.action_id))
        result = AppActionResult("refused", cancelled_action_message(request_entry.action_id),
                                 status_label=cancelled_action_label(request_entry.action_id))
        self._replace_action_request_with_result(request_entry, result, chat=chat)
        self.set_status(result.message, label=result.status_label)
        self._render_chat(chat.slug)
        self._sync_status()
        return AppActionResult("completed", result.message, status_label=result.status_label)

    async def _confirm_action_request_from_shortcut(self, chat_slug: str, request_entry: HistoryActionRequestEntry) -> None:
        target_chat = self._chats.get(chat_slug)
        if target_chat is None:
            return
        if not WorkflowPane._action_request_is_active(self, request_entry, chat=target_chat):
            self.set_status(inactive_action_message(request_entry.action_id), label=INACTIVE_ACTION_LABEL)
            self._sync_status()
            return
        confirming = self.__dict__.setdefault("_confirming_action_request_ids", set())
        confirming.add(request_entry.request_id)
        try:
            result = await self._dispatch_confirmed_action_request(request_entry)
        finally:
            confirming.discard(request_entry.request_id)
        self._replace_action_request_with_result(request_entry, result, chat=target_chat)
        self.set_status(result.message, label=result.status_label)
        self._render_chat(chat_slug)
        self._sync_status()

    @staticmethod
    def _action_request_entry_from_result(
        result: AppActionResult,
        *,
        fallback_action_id: str,
        fallback_label: str,
        fallback_payload: dict[str, object],
        conversation_turn_id: str | None,
        tool_result_index: int | None = None,
        source: str = "model_tool",
    ) -> HistoryActionRequestEntry:
        card = result.card if isinstance(result.card, dict) else {}
        action_id = str(card.get("action_id") or fallback_action_id)
        payload = dict(card["payload"] if isinstance(card.get("payload"), dict) else fallback_payload)
        raw_options = card.get("options")
        options: tuple[dict[str, object], ...] = ()
        if isinstance(raw_options, list):
            options = tuple(option for option in raw_options if isinstance(option, dict))
        raw_input = card.get("input")
        input_name = None
        input_placeholder = ""
        if isinstance(raw_input, dict):
            raw_name = raw_input.get("name")
            input_name = str(raw_name) if raw_name else None
            input_placeholder = str(raw_input.get("placeholder") or "")
        raw_turn_id = card.get("conversation_turn_id") or conversation_turn_id
        return HistoryActionRequestEntry(
            action_id=action_id,
            label=str(card.get("label") or fallback_label),
            message=result.message,
            payload=payload,
            conversation_turn_id=str(raw_turn_id) if raw_turn_id else None,
            options=options,
            input_name=input_name,
            input_placeholder=input_placeholder,
            tool_result_index=tool_result_index,
            source=source,
        )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == WORKFLOW_COMPOSER_INPUT_ID:
            self.send_active_message()

    async def on_key(self, event: events.Key) -> None:
        key_aliases = {event.key, *(getattr(event, "aliases", ()) or ())}
        modifiers = {str(modifier).casefold() for modifier in (getattr(event, "modifiers", ()) or ())}
        if "shift+enter" in key_aliases or (event.key == "enter" and "shift" in modifiers):
            result = await self._dispatch_manual_action("accept_proposal", source="shortcut")
            self.set_status(result.message, label=result.status_label)
            event.stop()
            event.prevent_default()
            return
        if "escape" in key_aliases:
            result = await self._dispatch_manual_action("reject_proposal", source="shortcut")
            self.set_status(result.message, label=result.status_label)
            event.stop()
            event.prevent_default()
            return
        if event.key not in {"up", "down"}:
            return
        composer = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        if self.app.focused is not composer or composer.disabled:
            return
        direction = -1 if event.key == "up" else 1
        if self._recall_command_history(direction):
            event.stop()
            event.prevent_default()

    def _record_command_history(self, chat: WorkflowChat, prompt: str) -> None:
        command = prompt.strip()
        if not command:
            return
        if not chat.command_history or chat.command_history[-1] != command:
            chat.command_history.append(command)
            if len(chat.command_history) > COMMAND_HISTORY_LIMIT:
                del chat.command_history[: len(chat.command_history) - COMMAND_HISTORY_LIMIT]
        chat.command_history_index = None
        chat.command_history_draft = ""

    def _recall_command_history(self, direction: int) -> bool:
        chat = self.active_chat
        if not chat.command_history:
            return False
        composer = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        if chat.command_history_index is None:
            if direction > 0:
                return False
            chat.command_history_draft = composer.value
            chat.command_history_index = len(chat.command_history) - 1
        else:
            next_index = chat.command_history_index + direction
            if next_index < 0:
                next_index = 0
            if next_index >= len(chat.command_history):
                chat.command_history_index = None
                self._set_composer_history_value(chat.command_history_draft)
                chat.command_history_draft = ""
                return True
            chat.command_history_index = next_index
        self._set_composer_history_value(chat.command_history[chat.command_history_index])
        return True

    def _set_composer_history_value(self, value: str) -> None:
        composer = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        composer.value = value
        composer.cursor_position = len(value)

    def on_search_results_card_result_selected(self, message: SearchResultsCard.ResultSelected) -> None:
        match = message.result.match_at(message.match_index)
        self.post_message(
            self.SearchResultSelected(
                self,
                message.result.document_slug,
                message.result.title,
                match.match_range if match is not None else message.result.match_range,
                message.result.source_version_id,
                source_location=message.result.location,
            )
        )

    def on_search_results_card_add_to_basket_requested(self, message: SearchResultsCard.AddToBasketRequested) -> None:
        match = message.result.match_at(message.match_index)
        self.post_message(
            self.SearchResultAddToBasketRequested(
                self,
                message.result.document_slug,
                message.result.title,
                message.result.document_type,
                (match.excerpt_range or match.match_range) if match is not None else None,
                message.result.source_version_id,
                message.excerpt,
                source_location=message.result.location,
            )
        )

    def on_search_results_card_bulk_add_to_basket_requested(self, message: SearchResultsCard.BulkAddToBasketRequested) -> None:
        requests = []
        for result, index in message.requests:
            match = result.match_at(index)
            requests.append((result.document_slug, (match.excerpt_range or match.match_range) if match else None,
                             result.source_version_id, result.location))
        self.post_message(self.SearchResultsAddToBasketRequested(tuple(requests), excerpt=message.excerpt))

    async def on_rewrite_review_history_card_apply_requested(self, message: RewriteReviewHistoryCard.ApplyRequested) -> None:
        if message.patch_id == self.active_chat.pending_patch_id:
            await self._dispatch_manual_action("accept_proposal", generated_card=message.card)

    async def on_rewrite_review_history_card_reject_requested(self, message: RewriteReviewHistoryCard.RejectRequested) -> None:
        if message.patch_id == self.active_chat.pending_patch_id:
            await self._dispatch_manual_action("reject_proposal", generated_card=message.card)

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if event.tabbed_content.id != WORKFLOW_TABBED_CONTENT_ID:
            return
        pane = getattr(event, "pane", None)
        if pane is None or pane.id is None:
            return
        self._active_slug = pane.id
        self._sync_status()
        self._render_chat(self._active_slug)
        self.post_message(self.ChatActivated(self, self.active_chat))

    def _apply_chat_delta(self, slug: str, request_id: int, text: str) -> None:
        chat = self._chats.get(slug)
        if chat is None or chat.active_request_id != request_id:
            return
        assistant = self._active_assistant_message(chat)
        assistant.content += text
        if chat.active_request_mode not in {"draft", "rewrite", "view"}:
            self._update_active_history_text(chat, text)
            if chat.active_history_visible:
                self._render_chat(slug)

    def _apply_reasoning_delta(self, slug: str, request_id: int, text: str) -> None:
        chat = self._chats.get(slug)
        if chat is None or chat.active_request_id != request_id:
            return
        if chat.active_reasoning_index is None:
            self._begin_reasoning_entry(chat)
        else:
            entry = chat.history_entries[chat.active_reasoning_index]
            if isinstance(entry, HistoryReasoningEntry):
                entry.content += text
                return
        if chat.active_reasoning_index is not None:
            entry = chat.history_entries[chat.active_reasoning_index]
            if isinstance(entry, HistoryReasoningEntry):
                entry.content += text

    def _complete_chat_stream(self, slug: str, request_id: int, replay_content: object | None = None) -> None:
        chat = self._chats.get(slug)
        if chat is None or chat.active_request_id != request_id:
            return
        request_mode = chat.active_request_mode or "chat"
        instruction_text = chat.active_instruction_text
        rewrite_target = chat.active_rewrite_target
        rewrite_block_insert = rewrite_target.block_insert if rewrite_target is not None else False
        draft_target = chat.active_draft_target
        draft_target_range = chat.active_draft_target_range
        draft_block_insert = chat.active_draft_block_insert
        context_digest = chat.active_context_digest
        context_summary = chat.active_context_summary
        assistant = self._active_assistant_message(chat)
        assistant.streaming = False
        reveal_active_history = chat.active_history_visible
        should_render_history = True
        if request_mode == "view":
            self.post_message(self.GeneratedViewReady(slug, assistant.content))
            assistant.content = "Read-only view response received."
            replay_content = None
            self._update_active_history_text(chat, assistant.content)
            reveal_active_history = True
        if replay_content is not None:
            assistant.provider_content = replay_content
        elif assistant.provider_content is None:
            assistant.provider_content = assistant.content
        self._finalize_active_reasoning_entry(chat)
        if request_mode == "draft":
            generated_text = assistant.content.strip()
            if not generated_text:
                self._fail_chat_stream(slug, request_id, "Draft request returned no text to insert.")
                return
        elif request_mode == "rewrite":
            generated_text = assistant.content.strip()
            if not generated_text:
                self._fail_chat_stream(slug, request_id, "Rewrite request returned no proposal text.")
                return
            if rewrite_target is None:
                self._fail_chat_stream(slug, request_id, "Rewrite request lost its document selection context.")
                return
        chat.generating = False
        chat.active_request_id = None
        chat.active_request_mode = None
        chat.active_context = None
        chat.active_instruction_text = ""
        chat.active_reasoning_index = None
        chat.active_history_visible = True
        draft_generation = (
            self._draft_generation_provenance(
                slug,
                request_id,
                instruction_text,
                assistant.provider_content,
                context_digest,
                context_summary,
                chat.active_model_identity,
            )
            if request_mode in {"draft", "rewrite"}
            else None
        )
        chat.active_rewrite_target = None
        chat.active_draft_target = None
        chat.active_draft_target_range = None
        chat.active_draft_block_insert = False
        chat.active_context_digest = ""
        chat.active_context_summary = ""
        self._workers.pop(slug, None)
        if request_mode == "rewrite":
            self._remove_last_status_entry(chat, self._proposal_generation_status("rewrite"))
            self.post_message(
                self.RewriteProposalReady(
                    self,
                    slug,
                    rewrite_target.document_slug,
                    rewrite_target.document_title,
                    rewrite_target.target_range,
                    rewrite_target.original_text,
                    instruction_text,
                    generated_text,
                    rewrite_block_insert,
                    generation=draft_generation,
                    request_target=rewrite_target,
                )
            )
        else:
            if request_mode == "draft":
                self._remove_last_status_entry(chat, self._proposal_generation_status("draft"))
                self.post_message(
                    self.DraftRequested(
                        self,
                        slug,
                        instruction_text,
                        generated_text,
                        draft_target_range,
                        draft_block_insert,
                        draft_generation,
                        request_target=draft_target,
                    )
                )
            else:
                self._reveal_active_history_entry(chat, reveal=reveal_active_history)
                self._finalize_active_history_entry(chat)
                if not reveal_active_history:
                    should_render_history = False
                if slug == self._active_slug:
                    self.set_status("")
                else:
                    self._sync_status()
        if should_render_history:
            self._render_chat(slug)
        self._sync_status()

    def _fail_chat_stream(self, slug: str, request_id: int, error: str, *, error_kind: str = "") -> None:
        chat = self._chats.get(slug)
        if chat is None or chat.active_request_id != request_id:
            return
        fixed_tokens = self._estimated_fixed_context_tokens(
            chat,
            request_mode=chat.active_request_mode or "chat",
            rewrite_target=chat.active_rewrite_target,
        )
        chat.generating = False
        chat.active_request_id = None
        chat.active_request_mode = None
        chat.active_context = None
        chat.active_instruction_text = ""
        chat.active_history_visible = True
        chat.active_rewrite_target = None
        chat.active_draft_target = None
        chat.active_draft_target_range = None
        chat.active_draft_block_insert = False
        if chat.messages and chat.messages[-1].role == "assistant":
            # Unfinished plain output must not become completed model context.
            if chat.messages[-1].provider_content is None:
                chat.messages.pop()
            else:
                chat.messages[-1].streaming = False
        self._remove_active_history_entry(chat)
        trace = chat.history_entries[chat.active_reasoning_index] if chat.active_reasoning_index is not None and chat.active_reasoning_index < len(chat.history_entries) else None
        if isinstance(trace, HistoryReasoningEntry) and trace.content and error_kind != MODEL_REPLY_TOO_LARGE:
            self._finalize_active_reasoning_entry(chat, interrupted=True)
            chat.active_reasoning_index = None
        else:
            self._remove_active_reasoning_entry(chat)
        chat.active_context_digest = ""
        chat.active_context_summary = ""
        self._remove_last_status_entry(chat, self._proposal_generation_status("draft"))
        self._remove_last_status_entry(chat, self._proposal_generation_status("rewrite"))
        chat.history_entries.append(HistoryStatusEntry(error, error_title="Request Failed"))
        self._workers.pop(slug, None)
        # A classified provider failure says so; the wording check covers unclassified errors.
        context_limit = error_kind == CONTEXT_LIMIT_ERROR or self._is_context_limit_error(error)
        if context_limit and self._fixed_context_is_too_large(fixed_tokens):
            message = self._fixed_context_too_large_message(fixed_tokens)
            chat.history_entries.append(HistoryStatusEntry(message, error_title=CONTEXT_OVERAGE_TITLE))
            self.set_status(message)
        elif context_limit:
            estimate = self._chat_context_estimate(chat)
            used_tokens, token_capacity = estimate if estimate is not None else (
                self._estimated_used_tokens(chat), self._context_window_tokens())
            self._show_compaction_prompt(
                chat,
                used_tokens,
                "The model reported that this chat is out of context. Compact to continue or start a new chat.",
                token_capacity=token_capacity,
            )
            self.set_status("Model reported context limit. Compact to continue or start a new chat.", label="Context full: compact chat")
        else:
            self.set_status(error)
        self._render_chat(slug)
        self._sync_status()

    @staticmethod
    def _is_context_limit_error(error: str) -> bool:
        lowered = error.casefold()
        return any(
            phrase in lowered
            for phrase in (
                "context length",
                "context limit",
                "context window",
                "maximum context",
                "too many tokens",
                "token limit",
                "input too long",
                "request too large",
            )
        )

    def _sync_status(self) -> None:
        chat = self.active_chat
        chat.context_available = self._context_available_text(chat)
        self.border_subtitle = chat.context_available
        status = self._status_message
        if not status and not self._backend.is_configured():
            status = "Search works locally. Open Model Settings to enable Draft, Rewrite, and Chat."
        status = notebook_message_text(status)
        status_widget = self.query_one(f"#{WORKFLOW_STATUS_ID}", Static)
        label = (self._status_label if self._status_message else "") or notebook_status_label(status)
        pending = self._active_action_request_entry(chat)
        if pending is not None and status == notebook_message_text(pending.message):
            try:
                label = get_app_action_spec(pending.action_id).label
            except KeyError:
                pass
        status_widget.update(Text(label, no_wrap=True, overflow="ellipsis"))
        status_widget.tooltip = Text(status) if status else None

        search_button = self.query_one(f"#{WORKFLOW_SEARCH_ID}", Button)
        draft_button = self.query_one(f"#{WORKFLOW_DRAFT_ID}", Button)
        rewrite_button = self.query_one(f"#{WORKFLOW_REWRITE_SELECTION_ID}", Button)
        new_chat_button = self.query_one(f"#{WORKFLOW_NEW_CHAT_ID}", Button)
        save_button = self.query_one(f"#{WORKFLOW_SAVE_CHAT_ID}", Button)
        compact_button = self.query_one(f"#{WORKFLOW_COMPACT_CHAT_ID}", Button)
        close_button = self.query_one(f"#{WORKFLOW_CLOSE_CHAT_ID}", Button)
        composer_input = self.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        send_button = self.query_one(f"#{WORKFLOW_SEND_ID}", Button)

        composer_input.disabled = False
        search_button.disabled = chat.generating
        send_button.disabled = chat.generating
        draft_button.disabled = chat.generating
        rewrite_button.disabled = chat.generating or self.has_patch_review()
        new_chat_button.disabled = chat.generating
        save_button.disabled = chat.generating
        compact_button.disabled = chat.generating
        close_button.label = "Stop" if chat.generating else "Close chat"
        close_button.disabled = not chat.generating and not chat.closable

    def _history_for_slug(self, slug: str) -> VerticalScroll:
        return self.query_one(f"#workflow-history-{slug}", VerticalScroll)

    def _render_chat(self, slug: str) -> None:
        if not self.is_mounted:
            return
        version = self._history_render_versions.get(slug, 0) + 1
        self._history_render_versions[slug] = version
        asyncio.create_task(self._refresh_history_view(slug, version))

    async def _refresh_history_view(self, slug: str, version: int) -> None:
        try:
            history = self._history_for_slug(slug)
        except Exception:
            return
        lock = self._history_render_locks.setdefault(slug, asyncio.Lock())
        async with lock:
            if version != self._history_render_versions.get(slug):
                return
            chat = self._chats[slug]
            overrides = self._context_refusal_view_overrides.setdefault(slug, {})
            compaction_overrides = self._compaction_view_overrides.setdefault(slug, {})
            alive = {id(entry) for entry in chat.history_entries}
            for states in (overrides, compaction_overrides):
                for key in tuple(states):
                    if key not in alive:
                        del states[key]
            # Fold the existing two-record compaction display without rewriting saved history.
            summaries = {id(following): entry for entry, following in zip(chat.history_entries, chat.history_entries[1:])
                         if isinstance(entry, HistoryStatusEntry) and isinstance(following, HistoryCompactionEntry)
                         and entry.content.startswith("Notebook context compacted. Raw history is still saved in ")}
            folded = {id(entry) for entry in summaries.values()}
            latest_user = max((index for index, entry in enumerate(chat.history_entries)
                               if isinstance(entry, HistoryTextEntry) and entry.role == "user" and entry.visible), default=-1)
            widgets = []
            for index, entry in enumerate(chat.history_entries):
                if not self._history_entry_is_visible(entry) or id(entry) in folded:
                    continue
                if isinstance(entry, HistoryCompactionEntry):
                    summary = summaries.get(id(entry))
                    widgets.append(CompactionHistoryCard(entry, summary=summary.content if summary else "",
                        source_chat_name=self._chat_display_name(entry.source_chat_slug),
                        details_revealed=compaction_overrides.get(id(entry), (entry, False))[1],
                        on_details_changed=lambda value, source=entry: compaction_overrides.__setitem__(id(source), (source, value))))
                elif isinstance(entry, HistoryStatusEntry) and entry.content.startswith(FIXED_CONTEXT_REFUSAL_TITLE + "\n"):
                    revealed = overrides.get(id(entry), (entry, index > latest_user))[1]
                    widgets.append(HistoryMarkdownEntry(entry, context_details_revealed=revealed,
                        on_context_details_changed=lambda value, source=entry: overrides.__setitem__(id(source), (source, value))))
                else:
                    widgets.append(self._widget_for_history_entry(entry))
            if not widgets:
                widgets = [Static("Live notebook history will appear here...", classes="workflow-history-placeholder")]
            # Do not expose an empty notebook between unmount and replacement,
            # even when a newer streaming render arrives during this refresh.
            with self.app.batch_update():
                await history.remove_children()
                await history.mount_all(widgets)
            acknowledged = getattr(self.app, "shell_history_rendered", None)
            if callable(acknowledged):
                await acknowledged(chat.history_entries)
            history.scroll_end(animate=False)

    def _widget_for_history_entry(self, entry: object):
        if isinstance(entry, HistoryPromotionEntry):
            return PromotionSuggestionCard(entry)
        if isinstance(entry, HistoryReasoningEntry):
            return ReasoningTraceHistoryCard(entry)
        if isinstance(entry, HistoryRestoredConversationEntry):
            return RestoredConversationCard(entry)
        if isinstance(entry, (HistoryTextEntry, HistoryStatusEntry)):
            return HistoryMarkdownEntry(entry)
        if isinstance(entry, HistorySearchEntry):
            return SearchResultsCard(entry)
        if isinstance(entry, HistoryRewriteEntry):
            return RewriteReviewHistoryCard(entry, source_chat_name=self._chat_display_name(entry.source_chat_slug))
        if isinstance(entry, HistoryCompactionEntry):
            return CompactionHistoryCard(entry, source_chat_name=self._chat_display_name(entry.source_chat_slug))
        if isinstance(entry, HistoryCompactionPromptEntry):
            return CompactionPromptCard(entry)
        if isinstance(entry, HistoryActionRequestEntry):
            return ActionRequestCard(entry)
        if isinstance(entry, HistoryActionResultEntry):
            return ActionResultCard(entry)
        return Static(str(entry), classes="workflow-history-block", markup=False)

    def _history_entry_is_visible(self, entry: object) -> bool:
        if isinstance(entry, HistoryReasoningEntry) and entry.interrupted and not entry.content.strip():
            return False
        if isinstance(entry, HistoryPromotionEntry):
            from exegesis_textual.services import setup
            return entry.interaction_completed is True and setup.view_sharing_choice(self.app._repo_root()) == "share"
        return bool(getattr(entry, "visible", True))

    def _rendered_history_text(self, chat: WorkflowChat) -> str:
        blocks: list[str] = []
        for entry in chat.history_entries:
            if isinstance(entry, HistoryTextEntry):
                blocks.append(f"**{_display_chat_role(entry.role)}:**\n\n{entry.content}")
            elif isinstance(entry, HistoryRestoredConversationEntry):
                blocks.append(f"### Restored Conversation: {entry.title}\n\n{entry.content}")
            elif isinstance(entry, HistoryReasoningEntry):
                content = entry.content.strip() or "(No provider-exposed thinking text was captured.)"
                blocks.append(f"### Reasoning Trace\n\n{content}")
            elif isinstance(entry, HistoryStatusEntry):
                blocks.append(f"> {entry.content}")
            elif isinstance(entry, HistorySearchEntry):
                header = [f'### Search: "{entry.query}"']
                if entry.results:
                    for label, rows in entry.result_groups():
                        header.append(f"#### {label}")
                        header.extend(
                            f"- {result.title} ({result.document_type}, ~{result.token_count:,} tokens): {result.snippet}"
                            for _, result in rows
                        )
                else:
                    header.append("- No matching documents found.")
                blocks.append("\n".join(header))
            elif isinstance(entry, HistoryRewriteEntry):
                blocks.append(
                    "\n".join(
                        [
                            f"### Rewrite Proposal for {entry.document_title}",
                            f"- Source: {entry.source_chat_slug}",
                            f"- Instruction: {entry.instruction_text}",
                            "#### Original",
                            entry.original_text,
                            "#### Proposed",
                            entry.proposed_text,
                        ]
                    )
                )
            elif isinstance(entry, HistoryCompactionEntry):
                blocks.append(
                    "\n".join(
                        [
                            "### Compacted Context",
                            f"- Transcript: {entry.transcript_location}",
                            f"- Source chat: {entry.source_chat_slug}",
                            f"- Source entries: {entry.source_entry_count}",
                            f"- Original tokens: ~{entry.original_tokens:,}",
                            f"- Compacted tokens: ~{entry.compacted_tokens:,}",
                            f"- Compression ratio: {entry.compression_ratio:.0%}",
                        ]
                    )
                )
            elif isinstance(entry, HistoryCompactionPromptEntry):
                capacity = f"{entry.token_capacity:,}" if entry.token_capacity > 0 else "Unknown"
                blocks.append(
                    "\n".join(
                        [
                            "### Context Limit",
                            f"- Used tokens: ~{entry.used_tokens:,}",
                            f"- Capacity: {capacity}",
                            f"- Reason: {entry.reason}",
                            "- Options: Compact to Continue; Start New Chat",
                        ]
                    )
                )
            elif isinstance(entry, HistoryActionRequestEntry):
                blocks.append(
                    "\n".join(
                        [
                            "### App Action Request",
                            f"- Action: {entry.action_id}",
                            f"- Label: {entry.label}",
                            f"- Status: pending confirmation",
                            entry.message,
                        ]
                    )
                )
            elif isinstance(entry, HistoryActionResultEntry):
                blocks.append(
                    "\n".join(
                        [
                            "### App Action Result",
                            f"- Action: {entry.action_id}",
                            f"- Label: {entry.label}",
                            f"- Status: {entry.status}",
                            entry.message,
                        ]
                    )
                )
        return "\n\n".join(blocks).strip()

    def _show_compaction_prompt(
        self, chat: WorkflowChat, used_tokens: int, reason: str, *, token_capacity: int | None = None,
    ) -> None:
        self._clear_compaction_prompt(chat)
        chat.history_entries.append(
            HistoryCompactionPromptEntry(
                used_tokens=used_tokens,
                token_capacity=self._context_window_tokens() if token_capacity is None else token_capacity,
                reason=reason,
            )
        )
        self._render_chat(chat.slug)
        self.set_status("Choose Compact to Continue or Start New Chat.", label="Compact or start a new chat")

    def _clear_compaction_prompt(self, chat: WorkflowChat) -> None:
        chat.history_entries = [entry for entry in chat.history_entries if not isinstance(entry, HistoryCompactionPromptEntry)]

    def _transcript_markdown(self, chat: WorkflowChat) -> str:
        transcript = self._rendered_history_text(chat)
        header = "\n".join(
            [
                f"# {chat.title}",
                "",
                f"- Source: {chat.slug}",
                f"- Context available: {chat.context_available}",
                f"- Status: {chat.status_note}",
            ]
        )
        return f"{header}\n\n{transcript}\n"

    def _persist_transcript(self, chat: WorkflowChat, content: str, *, compacted: bool):
        save = getattr(self.app, "shell_store_notebook_transcript", None)
        if not callable(save):
            raise RuntimeError("Open an encrypted project before saving or compacting notebook history.")
        return save(chat, content, compacted=compacted)

    @staticmethod
    def _compaction_snapshot(messages: list[ChatMessage], max_chars: int, *, remote: bool = False) -> str:
        # Reasoning traces, UI status and provider replay data belong in the archive.
        remaining = max_chars
        excerpts: list[str] = []
        for message in reversed(messages):
            if message.streaming or message.role not in {"user", "assistant", "tool"}:
                continue
            content = message.content
            if remote and (message.role == "tool" or message.remote_content is not None):
                content = message.remote_content or ""
            content = content.strip()
            if not content:
                continue
            excerpt = f"{_display_chat_role(message.role)}: {content[:remaining]}"[:remaining].rstrip()
            excerpts.append(excerpt)
            remaining -= len(excerpt) + 2
            if remaining <= 0:
                break
        return "\n\n".join(reversed(excerpts))

    def _context_available_text(self, chat: WorkflowChat) -> str:
        estimate = self._chat_context_estimate(chat)
        if estimate is not None:
            return _format_context_usage(*estimate)
        return _format_context_usage(self._estimated_used_tokens(chat), self._context_window_tokens())

    def _estimated_used_tokens(self, chat: WorkflowChat) -> int:
        context = (chat.active_context if chat.generating else None) or self._shell_context(chat.active_rewrite_target)
        return self._estimate_chat_tokens(chat.messages, context, chat.active_request_mode or "chat",
                                          allow_tools=not chat.generating or chat.active_allow_tools)

    def _estimate_chat_tokens(
        self, messages: list[ChatMessage], context: ShellChatContext, request_mode: str = "chat", *, allow_tools: bool = True,
    ) -> int:
        messages = [message for message in messages if not message.streaming]
        estimate = self._provider_context_estimate(messages, context, request_mode, allow_tools=allow_tools)
        if estimate is not None:
            return estimate[0]
        total_chars = self._fixed_context_chars(context, request_mode, allow_tools=allow_tools)
        total_chars += sum(len(message.content) for message in messages)
        structural_overhead = sum(12 for message in messages if message.content)
        # Approximate fixed message framing for the system prompt and shell context.
        return max(0, ceil((total_chars / 4) + structural_overhead + 24))

    def _chat_context_estimate(self, chat: WorkflowChat) -> tuple[int, int] | None:
        context = (chat.active_context if chat.generating else None) or self._shell_context(chat.active_rewrite_target)
        messages = [message for message in chat.messages if not message.streaming]
        return self._provider_context_estimate(
            messages, context, chat.active_request_mode or "chat",
            allow_tools=not chat.generating or chat.active_allow_tools,
        )

    def _provider_context_estimate(self, messages, context, request_mode, *, allow_tools=True) -> tuple[int, int] | None:
        estimator = getattr(self._backend, "estimate_context", None)
        if not callable(estimator):
            return None
        tools = provider_tool_specs() if allow_tools and request_mode == "chat" else None
        try:
            tokens, input_limit = estimator(messages, context, request_mode, tools)
        except (RuntimeError, ValueError, TypeError, KeyError):
            return None
        return tokens, input_limit if input_limit is not None else 0

    def _estimated_fixed_context_tokens(
        self,
        chat: WorkflowChat,
        *,
        request_mode: str = "chat",
        rewrite_target: RewriteRequestTarget | None = None,
    ) -> int:
        shell_context = self._shell_context(rewrite_target)
        return self._estimated_fixed_context_tokens_for_context(shell_context, request_mode)

    def _estimated_fixed_context_tokens_for_context(self, shell_context: ShellChatContext, request_mode: str) -> int:
        estimate = self._provider_context_estimate([], shell_context, request_mode)
        if estimate is not None:
            return estimate[0]
        total_chars = self._fixed_context_chars(shell_context, request_mode)
        # Fixed context includes the system prompt and shell context framing before chat history is added.
        return max(0, ceil((total_chars / 4) + 24))

    def _fixed_context_chars(self, shell_context: ShellChatContext, request_mode: str, *, allow_tools: bool = True) -> int:
        context_parts = [
            self._system_prompt_text(),
            self._shell_context_prompt_text(shell_context, request_mode, allow_tools=allow_tools),
        ]
        return sum(len(part) for part in context_parts)

    def _fixed_context_is_too_large(self, fixed_tokens: int) -> bool:
        limit = self._fixed_context_input_limit()
        return limit is not None and fixed_tokens > limit

    def _fixed_context_input_limit(self) -> int | None:
        input_limit = getattr(self._backend, "context_input_limit", None)
        if callable(input_limit):
            try:
                return input_limit()
            except (RuntimeError, ValueError, TypeError, KeyError):
                pass
        token_capacity = self._context_window_tokens()
        return token_capacity - 1 if token_capacity > 0 else None

    def _fixed_context_too_large_message(self, fixed_tokens: int) -> str:
        token_capacity = self._fixed_context_input_limit()
        if not callable(getattr(self._backend, "context_input_limit", None)) or token_capacity is None:
            token_capacity = self._context_window_tokens()
        return context_overage_message(f"~{fixed_tokens:,} / {token_capacity:,} tokens before chat history.")

    def _system_prompt_text(self) -> str:
        try:
            return DEFAULT_SYSTEM_PROMPT_PATH.read_text(encoding="utf-8").strip()
        except OSError:
            return "Exegesis writer system prompt."

    def _shell_context_prompt_text(
        self, shell_context: ShellChatContext, request_mode: str, *, allow_tools: bool = True,
    ) -> str:
        return build_shell_context_prompt(shell_context, request_mode, allow_tools=allow_tools)

    def _active_assistant_message(self, chat: WorkflowChat) -> ChatMessage:
        if chat.messages and chat.messages[-1].role == "assistant":
            return chat.messages[-1]
        assistant = ChatMessage("assistant", "", streaming=True)
        chat.messages.append(assistant)
        return assistant

    def _update_active_history_text(self, chat: WorkflowChat, text: str) -> None:
        index = chat.active_history_index
        if index is None or index >= len(chat.history_entries):
            return
        entry = chat.history_entries[index]
        if isinstance(entry, HistoryTextEntry):
            entry.content += text

    def _finalize_active_history_entry(self, chat: WorkflowChat) -> None:
        index = chat.active_history_index
        if index is None or index >= len(chat.history_entries):
            chat.active_history_index = None
            return
        entry = chat.history_entries[index]
        if isinstance(entry, HistoryTextEntry):
            entry.streaming = False
        chat.active_history_index = None

    def _reveal_active_history_entry(self, chat: WorkflowChat, *, reveal: bool | None = None) -> None:
        if reveal is None:
            reveal = chat.active_history_visible
        if not reveal:
            return
        index = chat.active_history_index
        if index is None or index >= len(chat.history_entries):
            return
        entry = chat.history_entries[index]
        if isinstance(entry, HistoryTextEntry):
            entry.visible = True

    def _begin_reasoning_entry(self, chat: WorkflowChat) -> None:
        if chat.active_reasoning_index is not None:
            return
        insert_at = chat.active_history_index if chat.active_history_index is not None else len(chat.history_entries)
        chat.history_entries.insert(insert_at, HistoryReasoningEntry("", streaming=True, visible=chat.active_history_visible))
        chat.active_reasoning_index = insert_at
        if chat.active_history_index is not None and chat.active_history_index >= insert_at:
            chat.active_history_index += 1

    def _finalize_active_reasoning_entry(self, chat: WorkflowChat, *, interrupted: bool = False) -> None:
        index = chat.active_reasoning_index
        if index is None or index >= len(chat.history_entries):
            chat.active_reasoning_index = None
            return
        entry = chat.history_entries[index]
        if isinstance(entry, HistoryReasoningEntry):
            entry.streaming = False
            if interrupted:
                entry.interrupted = True

    def _remove_active_history_entry(self, chat: WorkflowChat) -> None:
        index = chat.active_history_index
        if index is None or index >= len(chat.history_entries):
            chat.active_history_index = None
            return
        chat.history_entries.pop(index)
        chat.active_history_index = None

    def _remove_active_reasoning_entry(self, chat: WorkflowChat) -> None:
        index = chat.active_reasoning_index
        if index is None or index >= len(chat.history_entries):
            chat.active_reasoning_index = None
            return
        chat.history_entries.pop(index)
        chat.active_reasoning_index = None

    def _hide_active_turn_display(self, chat: WorkflowChat) -> None:
        """Keep provider scaffolding transcript-only once a tool call starts."""
        if chat.active_history_index is not None and chat.active_history_index < len(chat.history_entries):
            entry = chat.history_entries[chat.active_history_index]
            if isinstance(entry, HistoryTextEntry):
                entry.visible = False
        if chat.active_reasoning_index is not None and chat.active_reasoning_index < len(chat.history_entries):
            entry = chat.history_entries[chat.active_reasoning_index]
            if isinstance(entry, HistoryReasoningEntry):
                entry.visible = False
        chat.active_history_visible = False

    def _remove_last_status_entry(self, chat: WorkflowChat, content: str) -> None:
        for index in range(len(chat.history_entries) - 1, -1, -1):
            entry = chat.history_entries[index]
            if isinstance(entry, HistoryStatusEntry) and entry.content == content:
                chat.history_entries.pop(index)
                return

    def _clear_patch_review_entries(self, chat: WorkflowChat) -> None:
        chat.history_entries = [entry for entry in chat.history_entries if not isinstance(entry, HistoryRewriteEntry)]
        chat.pending_patch_id = None

    async def _stream_reply(
        self, slug: str, request_id: int, request_mode: str,
        shell_context: ShellChatContext, *, allow_tools: bool = True,
    ) -> None:
        # ShellChatContext is frozen and contains only immutable values. Use the
        # submission snapshot that was fingerprinted, even if the UI changes.
        chat = self._chats[slug]
        tools = provider_tool_specs() if allow_tools and request_mode == "chat" else None
        chat.active_instruction_message_id = None
        completed = False
        buffer_assistant_text = allow_tools and request_mode == "chat"
        buffered_assistant_text: list[str] = []
        try:
            # The backend reads settings on entering the async iterator, before
            # its first await. Snapshot in the same event-loop turn so settings
            # changes during generation cannot relabel the completed response.
            chat.active_model_identity = self._backend_model_identity()
            async for event in self._stream_backend_reply(
                slug,
                chat.messages,
                shell_context,
                request_mode=request_mode,
                tools=tools,
            ):
                if event.instruction_message_id:
                    chat.active_instruction_message_id = event.instruction_message_id
                if event.kind == "assistant_delta":
                    if buffer_assistant_text:
                        buffered_assistant_text.append(event.text)
                    else:
                        self.call_later(self._apply_chat_delta, slug, request_id, event.text)
                elif event.kind == "reasoning_delta":
                    self.call_later(self._apply_reasoning_delta, slug, request_id, event.text)
                elif event.kind == "assistant_done":
                    completed = True
                    if buffered_assistant_text:
                        self.call_later(
                            self._complete_chat_stream_with_buffer,
                            slug,
                            request_id,
                            "".join(buffered_assistant_text),
                            event.replay_content,
                        )
                    else:
                        self.call_later(self._complete_chat_stream, slug, request_id, event.replay_content)
                    return
                elif event.kind == "tool_call" and event.tool_call is not None:
                    if allow_tools:
                        self.call_later(self._start_tool_call_worker, slug, request_id, event.tool_call)
                    elif request_mode == "view":
                        self.call_later(self._fail_chat_stream, slug, request_id, "The model returned an action instead of a read-only view.")
                    else:
                        self.call_later(self._suppress_recursive_tool_call, slug, request_id)
                    return
                elif event.kind == "error":
                    self.call_later(self._fail_chat_stream, slug, request_id, event.error, error_kind=event.error_kind)
                    return
            if not completed:
                if buffered_assistant_text:
                    self.call_later(
                        self._complete_chat_stream_with_buffer,
                        slug,
                        request_id,
                        "".join(buffered_assistant_text),
                        None,
                    )
                else:
                    self.call_later(self._complete_chat_stream, slug, request_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            from exegesis_textual.workflow.provider_streams import INCOMPLETE_RESPONSE_MESSAGE

            self.call_later(self._fail_chat_stream, slug, request_id, INCOMPLETE_RESPONSE_MESSAGE)

    def _backend_model_identity(self) -> tuple[str, str]:
        settings_reader = getattr(self._backend, "model_settings", None)
        if not callable(settings_reader):
            return ("", "")
        try:
            settings = settings_reader()
        except Exception:
            return ("", "")
        return (
            str(getattr(settings, "provider", "") or ""),
            str(getattr(settings, "model", "") or ""),
        )

    def _draft_generation_provenance(
        self,
        slug: str,
        request_id: int,
        instruction_text: str,
        provider_content: object,
        context_digest: str,
        context_summary: str,
        model_identity: tuple[str, str],
    ) -> DraftGenerationProvenance:
        provider, configured_model_id = model_identity
        return DraftGenerationProvenance(
            chat_slug=slug,
            request_id=request_id,
            instruction_text=instruction_text,
            provider=provider,
            configured_model_id=configured_model_id,
            producing_model_id=provider_response_field(provider_content, PROVIDER_MODEL_KEYS),
            response_id=provider_response_field(provider_content, PROVIDER_RESPONSE_ID_KEYS),
            context_digest=context_digest,
            context_summary=context_summary,
            instruction_message_id=self._chats[slug].active_instruction_message_id or "",
        )

    def _complete_chat_stream_with_buffer(
        self,
        slug: str,
        request_id: int,
        buffered_text: str,
        replay_content: object | None = None,
    ) -> None:
        if buffered_text:
            self._apply_chat_delta(slug, request_id, buffered_text)
        self._complete_chat_stream(slug, request_id, replay_content)

    async def _stream_backend_reply(
        self,
        slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        *,
        request_mode: str,
        tools: tuple[object, ...] | None,
    ):
        try:
            stream = self._backend.stream_reply(slug, messages, shell_context, request_mode=request_mode, tools=tools)
        except TypeError:
            stream = self._backend.stream_reply(slug, messages, shell_context, request_mode=request_mode)
        async for event in stream:
            yield event

    def _start_tool_call_worker(self, slug: str, request_id: int, tool_call: ToolCallRequest) -> None:
        chat = self._chats.get(slug)
        if chat is None or chat.active_request_id != request_id:
            return
        self._hide_active_turn_display(chat)
        self._render_chat(slug)
        self.run_worker(
            self._handle_tool_call(slug, request_id, tool_call),
            name=f"workflow-tool-{slug}",
            group=f"chat:{slug}",
            thread=False,
            exit_on_error=False,
            exclusive=True,
        )

    def _suppress_recursive_tool_call(self, slug: str, request_id: int) -> None:
        chat = self._chats.get(slug)
        if chat is None or chat.active_request_id != request_id:
            return
        chat.generating = False
        chat.active_request_id = None
        chat.active_request_mode = None
        chat.active_context = None
        chat.active_instruction_text = ""
        chat.active_rewrite_target = None
        chat.active_draft_target = None
        chat.active_draft_target_range = None
        chat.active_draft_block_insert = False
        if chat.messages and chat.messages[-1].role == "assistant" and not chat.messages[-1].content:
            chat.messages.pop()
        self._remove_active_history_entry(chat)
        self._remove_active_reasoning_entry(chat)
        chat.active_history_visible = True
        self._workers.pop(slug, None)
        self._render_chat(slug)
        self._sync_status()

    async def _handle_tool_call(self, slug: str, request_id: int, tool_call: ToolCallRequest) -> None:
        chat = self._chats.get(slug)
        if chat is None or chat.active_request_id != request_id:
            return
        self._finish_tool_call_turn(chat)
        original_tool_call = tool_call
        tool_call = self._coerce_tool_call_from_prompt(chat, tool_call)
        try:
            spec = get_app_action_spec(tool_call.action_id)
        except KeyError:
            result = AppActionResult("refused", "Exegesis requested an unavailable action. Please try again.")
            self._append_action_result(chat, tool_call.action_id, "Unavailable Action", result)
            self.set_status(result.message, label=result.status_label)
            self._render_chat(slug)
            self._sync_status()
            return
        if spec.safety == "system_only" or not spec.tool_visible:
            result = AppActionResult("refused", manual_action_message(spec.id), status_label=MANUAL_ACTION_LABEL)
            self._append_action_result(chat, spec.id, spec.label, result)
            self.set_status(result.message, label=result.status_label)
            self._render_chat(slug)
            self._sync_status()
            return

        if spec.safety == "confirm_required":
            result = await self._dispatch_tool_action(tool_call, conversation_turn_id=f"{slug}:{request_id}")
            # Keep the provider's signed call beside its result in the original turn.
            self._append_tool_result_messages(chat, original_tool_call, result)
            if result.status == "pending_confirmation":
                chat.history_entries.append(
                    self._action_request_entry_from_result(
                        result,
                        fallback_action_id=spec.id,
                        fallback_label=spec.label,
                        fallback_payload=dict(tool_call.arguments),
                        conversation_turn_id=f"{slug}:{request_id}",
                        tool_result_index=len(chat.messages) - 1,
                    )
                )
            else:
                self._append_action_result(chat, spec.id, spec.label, result)
            self.set_status(result.message, label=result.status_label)
            self._render_chat(slug)
            self._sync_status()
            return
        if spec.safety == "proposal_auto":
            result = await self._dispatch_tool_action(tool_call, conversation_turn_id=f"{slug}:{request_id}")
            self.set_status(result.message, label=result.status_label)
            if result.status != "completed":
                self._append_action_result(chat, spec.id, spec.label, result)
                self._render_chat(slug)
                self._sync_status()
                return
            self._render_chat(slug)
            self._sync_status()
            return
        if spec.id == "open_search_result" and self.active_chat is not chat:
            result = AppActionResult("failed", "Return to the chat with the search results and try again.")
        else:
            result = await self._dispatch_tool_action(tool_call, conversation_turn_id=f"{slug}:{request_id}")
        if spec.id == "search_documents" and result.status == "completed":
            query = str(tool_call.arguments.get("query") or "")
            results = self._search_result_items(result.data.get("results", []))
            search = HistorySearchEntry(query=query, results=results, reference_scope=uuid4().hex if results else "")
            chat.history_entries.append(search)
            if results:
                references = [f"Result {ordinal} ({search.result_reference(ordinal)})"
                              for ordinal in range(1, len(results) + 1)]
                result = replace(result, remote_provider_context="\n".join([result.remote_provider_context or "", *references]).strip())
            self._append_tool_result_messages(chat, tool_call, result)
            self._start_follow_up_after_tool(slug)
            self._render_chat(slug)
            self._sync_status()
            return
        self._append_action_result(chat, spec.id, spec.label, result)
        self._append_tool_result_messages(chat, original_tool_call if spec.id == "open_search_result" else tool_call, result)
        if result.status == "completed":
            self._start_follow_up_after_tool(slug, reveal_response=spec.id == "document_history")
            self._render_chat(slug)
        else:
            self.set_status(result.message, label=result.status_label)
            self._render_chat(slug)
            self._sync_status()

    _sanitize_unconfirmed_tool_arguments = staticmethod(sanitize_unconfirmed_tool_arguments)

    def _coerce_tool_call_from_prompt(self, chat: WorkflowChat, tool_call: ToolCallRequest) -> ToolCallRequest:
        return coerce_tool_call_from_prompt(self._latest_user_message_content(chat), tool_call)

    @staticmethod
    def _latest_user_message_content(chat: WorkflowChat) -> str:
        return next((message.content for message in reversed(chat.messages) if message.role == "user"), "")

    _tool_payload_requests_excerpt = staticmethod(tool_payload_requests_excerpt)
    _user_prompt_requests_excerpt = staticmethod(user_prompt_requests_excerpt)
    _user_prompt_requests_safe_transcript_file_action = staticmethod(user_prompt_requests_safe_transcript_file_action)
    _user_prompt_requests_search = staticmethod(user_prompt_requests_search)
    _user_prompt_requests_restore = staticmethod(user_prompt_requests_restore)
    _user_prompt_requests_permanent_delete = staticmethod(user_prompt_requests_permanent_delete)
    _user_prompt_requests_delete_to_trash = staticmethod(user_prompt_requests_delete_to_trash)

    def _finish_tool_call_turn(self, chat: WorkflowChat) -> None:
        chat.generating = False
        chat.active_request_id = None
        chat.active_request_mode = None
        chat.active_context = None
        chat.active_instruction_text = ""
        chat.active_rewrite_target = None
        chat.active_draft_target = None
        chat.active_draft_target_range = None
        chat.active_draft_block_insert = False
        if chat.messages and chat.messages[-1].role == "assistant":
            chat.messages.pop()
        self._remove_active_history_entry(chat)
        if chat.active_reasoning_index is not None and chat.active_reasoning_index < len(chat.history_entries):
            entry = chat.history_entries[chat.active_reasoning_index]
            if isinstance(entry, HistoryReasoningEntry):
                entry.visible = False
        self._finalize_active_reasoning_entry(chat)
        chat.active_reasoning_index = None
        chat.active_history_visible = True
        self._workers.pop(chat.slug, None)

    async def _dispatch_tool_action(
        self,
        tool_call: ToolCallRequest,
        *,
        conversation_turn_id: str,
        confirmed: bool = False,
    ) -> AppActionResult:
        dispatcher = getattr(self.app, "dispatch_app_action", None)
        if not callable(dispatcher):
            return AppActionResult("failed", "The shell action dispatcher is unavailable.", status_label="Action unavailable")
        arguments = (
            dict(tool_call.arguments)
            if confirmed
            else WorkflowPane._sanitize_unconfirmed_tool_arguments(tool_call.arguments)
        )
        return await dispatcher(
            tool_call.action_id,
            arguments,
            source="model_tool",
            conversation_turn_id=conversation_turn_id,
            confirmed=confirmed,
        )

    def _append_action_result(
        self,
        chat: WorkflowChat,
        action_id: str,
        label: str,
        result: AppActionResult,
    ) -> None:
        chat.history_entries.append(
            HistoryActionResultEntry(
                action_id=action_id,
                label=label,
                status=result.status,
                message=result.message,
                data=dict(result.data),
            )
        )

    def _append_tool_result_messages(
        self,
        chat: WorkflowChat,
        tool_call: ToolCallRequest,
        result: AppActionResult,
    ) -> None:
        call_id = tool_call.raw_call_id or f"exegesis-{chat.slug}-{len(chat.messages) + 1}"
        arguments = {key: value for key, value in tool_call.arguments.items() if not str(key).casefold().endswith("key")}
        raw = tool_call.raw_provider_content if isinstance(tool_call.raw_provider_content, dict) else {}
        saved_replay = raw.get("_exegesis_replay")
        native_replay = saved_replay if isinstance(saved_replay, dict) else {}
        provider_tool_name = raw.get("_exegesis_tool_name") or tool_call.tool_name
        shell_context = self._shell_context() if self is not None and callable(getattr(self, "_shell_context", None)) else None
        local_only = result.local_only or WorkflowPane._context_requires_local_only(chat, shell_context)
        chat.messages.append(
            ChatMessage(
                "assistant",
                "",
                provider_content={
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": provider_tool_name,
                                "arguments": json.dumps(arguments, sort_keys=True),
                            },
                        }
                    ],
                    **native_replay,
                },
                local_only=local_only,
            )
        )
        chat.messages.append(
            ChatMessage(
                "tool",
                result.provider_safe_text,
                provider_content={
                    "role": "tool",
                    "name": provider_tool_name,
                    "content": result.provider_safe_text,
                    "tool_call_id": call_id,
                },
                local_only=local_only,
                remote_content=result.remote_provider_text,
            )
        )

    def _start_follow_up_after_tool(self, slug: str, *, reveal_response: bool = False) -> None:
        chat = self._chats[slug]
        if chat.generating:
            return
        shell_context = self._shell_context()
        local_only = self._context_requires_local_only(chat, shell_context)
        chat.messages.append(ChatMessage("assistant", "", streaming=True, local_only=local_only))
        chat.history_entries.append(HistoryTextEntry("assistant", "", streaming=True, visible=reveal_response))
        chat.active_history_index = len(chat.history_entries) - 1
        request_id = self._activate_streaming_turn(
            chat, "chat", shell_context, allow_tools=False, instruction_text="", history_visible=reveal_response,
        )
        self._sync_status()
        self._launch_stream_worker(slug, request_id, "chat", shell_context, allow_tools=False)

    async def _search_documents(self, query: str) -> list[SearchResultItem]:
        if hasattr(self.app, "shell_search_documents"):
            raw_results = self.app.shell_search_documents(query)
            if inspect.isawaitable(raw_results):
                raw_results = await raw_results
        else:
            raw_results = []
        return self._search_result_items(raw_results)

    def _search_result_items(self, raw_results) -> list[SearchResultItem]:
        results: list[SearchResultItem] = []
        for item in raw_results:
            snippet = str(item.get("snippet", "")).strip()
            raw_matches = item.get("matches") or []
            matches: list[SearchResultMatch] = []
            for raw_match in raw_matches:
                match_range = raw_match.get("match_range") if isinstance(raw_match, dict) else None
                if match_range is None:
                    continue
                match_snippet = str(raw_match.get("snippet", "")).strip() if isinstance(raw_match, dict) else ""
                matches.append(
                    SearchResultMatch(
                        snippet=match_snippet or snippet,
                        match_range=tuple(match_range),
                        excerpt_range=tuple(raw_match["excerpt_range"]) if isinstance(raw_match, dict) and raw_match.get("excerpt_range") is not None else None,
                    )
                )
            fallback_range = tuple(item["match_range"]) if item.get("match_range") is not None else None
            if not matches and fallback_range is not None:
                matches.append(SearchResultMatch(snippet=snippet, match_range=fallback_range))
            results.append(
                SearchResultItem(
                    document_slug=str(item["document_slug"]),
                    title=str(item["title"]),
                    document_type=str(item["document_type"]),
                    snippet=snippet,
                    token_count=int(item["token_count"]),
                    location=str(item.get("location", "")),
                    match_range=fallback_range,
                    matches=tuple(matches),
                    source_version_id=str(item.get("source_version_id") or ""),
                    match_kind=item.get("match_kind") if item.get("match_kind") in ("term", "related") else "",
                )
            )
        return results

    def _rewrite_context(self) -> RewriteRequestTarget | None:
        if not hasattr(self.app, "shell_rewrite_context"):
            return None
        raw = self.app.shell_rewrite_context()
        if not raw:
            return None
        return RewriteRequestTarget(
            document_slug=str(raw["document_slug"]),
            document_title=str(raw["document_title"]),
            target_range=tuple(raw["target_range"]),
            original_text=str(raw["original_text"]),
        )

    def _shell_context(self, rewrite_target: RewriteRequestTarget | None = None) -> ShellChatContext:
        if hasattr(self.app, "shell_chat_context"):
            raw = self.app.shell_chat_context()
            document_type = str(raw.get("document_type", "draft"))
            confidentiality_mode = str(raw.get("confidentiality_mode", "non-confidential"))
            withhold_transcript = document_type == "transcript" and confidentiality_mode != "local-confidential"
            selected_text = "" if withhold_transcript else (
                rewrite_target.original_text if rewrite_target is not None else str(raw.get("selected_text", ""))
            )
            selection_start = None if withhold_transcript else (
                rewrite_target.target_range[0]
                if rewrite_target is not None
                else self._coerce_optional_int(raw.get("selection_start"))
            )
            selection_end = None if withhold_transcript else (
                rewrite_target.target_range[1]
                if rewrite_target is not None
                else self._coerce_optional_int(raw.get("selection_end"))
            )
            return ShellChatContext(
                project_name=str(raw.get("project_name", "Current Project")),
                document_title=str(raw.get("document_title", "current_draft.md")),
                document_type=document_type,
                document_content=str(raw.get("document_content", "")),
                confidentiality_mode=confidentiality_mode,
                basket_context=str(raw.get("basket_context", "")),
                selected_text=selected_text,
                selection_start=selection_start,
                selection_end=selection_end,
                basket_contains_transcript=bool(raw.get("basket_contains_transcript", False)),
                remote_basket_context=str(raw.get("remote_basket_context", "")),
            )
        return ShellChatContext(
            project_name="Current Project",
            document_title="current_draft.md",
            document_type="draft",
            document_content="",
            confidentiality_mode="non-confidential",
            basket_context="",
            selected_text=rewrite_target.original_text if rewrite_target is not None else "",
            selection_start=rewrite_target.target_range[0] if rewrite_target is not None else None,
            selection_end=rewrite_target.target_range[1] if rewrite_target is not None else None,
        )

    @staticmethod
    def _coerce_optional_int(value: object) -> int | None:
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _make_pane(self, slug: str) -> TabPane:
        chat = self._chats[slug]
        return TabPane(
            escape(self._chat_display_name(slug)),
            VerticalScroll(id=f"workflow-history-{slug}", classes="workflow-history"),
            id=slug,
        )


__all__ = [
    "PRIMARY_CHAT_SLUG",
    "WORKFLOW_CLOSE_CHAT_ID",
    "WORKFLOW_COMPOSER_INPUT_ID",
    "WORKFLOW_COMPOSER_ROW_ID",
    "WORKFLOW_DRAFT_ID",
    "WORKFLOW_NEW_CHAT_ID",
    "WORKFLOW_COMPACT_CHAT_ID",
    "WORKFLOW_PANE_COPY",
    "WORKFLOW_REWRITE_SELECTION_ID",
    "WORKFLOW_SAVE_CHAT_ID",
    "WORKFLOW_SEARCH_ID",
    "WORKFLOW_SEND_ID",
    "WORKFLOW_STATUS_ID",
    "WORKFLOW_TABBED_CONTENT_ID",
    "ActionRequestCard",
    "ActionResultCard",
    "HistoryActionRequestEntry",
    "HistoryActionResultEntry",
    "HistoryCompactionEntry",
    "HistoryCompactionPromptEntry",
    "HistoryReasoningEntry",
    "HistorySearchEntry",
    "WorkflowChat",
    "WorkflowPane",
    "clipped_rewrite_card_text",
]
