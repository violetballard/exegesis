"""Notebook history and review card widgets rendered inside the workflow pane.

Each card renders one history record from ``workflow/models.py`` and reports user
decisions by posting a Textual message; the pane owns every state change.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Callable

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, LoadingIndicator

from exegesis_shared.contracts.app_action_registry import get_app_action_spec
from exegesis_textual.cards.promotion_preview import PromotionPreview
from exegesis_textual.widgets import SystemClipboardInput as Input
from exegesis_textual.widgets.presentation import ViewMarkdown as Markdown, ViewStatic as Static
from exegesis_textual.workflow.models import (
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
    SearchResultItem,
    _display_chat_role,
    _display_document_type,
    _format_context_usage,
    chat_display_name,
    clipped_rewrite_card_text,
)
from exegesis_textual.workflow.status import (
    CONTEXT_OVERAGE_TITLE,
    action_confirmation_label,
    action_confirmation_message,
    action_result_message,
    notebook_message_text,
)

FIXED_CONTEXT_REFUSAL_TITLE = CONTEXT_OVERAGE_TITLE


def _notebook_error_title(text: str) -> str:
    """Title for a status entry saved without a typed ``error_title``.

    Current emitters set ``error_title`` where they record the failure; this
    wording check only keeps older saved notebooks looking the same.
    """
    if text.startswith(CONTEXT_OVERAGE_TITLE + "\n"):
        return CONTEXT_OVERAGE_TITLE
    if text.casefold().startswith("operation denied:"):
        return "Operation Denied"
    # Older saved status records have no typed error title. Do not rewrite them.
    if re.match(r"^.{1,70} (request failed|rate limit reached|context window exceeded|rejected this API key|billing or credit quota is exhausted)", text, re.IGNORECASE) or text.startswith(("The model request could not", "Could not ", "Secure credential storage is unavailable", "Restored transcript context requires", "The local server rejected")):
        return "Request Failed"
    return ""


def _notebook_error_text(widget: Widget, title: str, body: str) -> Text:
    return Text.assemble((title, f"bold {widget.app.get_css_variables()['error']}"), "\n", body)


class HistoryMarkdownEntry(Vertical):
    def __init__(self, entry: HistoryTextEntry | HistoryStatusEntry, *, context_details_revealed: bool = True,
                 on_context_details_changed: Callable[[bool], None] | None = None) -> None:
        self.source_entry = entry
        self._context_details_revealed = context_details_revealed
        self._on_context_details_changed = on_context_details_changed
        if isinstance(entry, HistoryStatusEntry):
            self._status_text = notebook_message_text(entry.content)
            self._error_title = entry.error_title or _notebook_error_title(self._status_text)
            self._role_label = ""
            self._content_markdown = ""
            classes = "workflow-history-block workflow-history-status"
        else:
            self._error_title = ""
            content = entry.content or ("…" if entry.streaming else "")
            self._status_text = ""
            self._role_label = f"{_display_chat_role(entry.role)}:"
            self._content_markdown = content
            classes = f"workflow-history-block workflow-history-text workflow-history-{entry.role}"
        super().__init__(classes=classes)
        self.can_focus = self._status_text.startswith(FIXED_CONTEXT_REFUSAL_TITLE + "\n")
        if self.can_focus:
            self.tooltip = "Click or press Enter or Space to show or hide context details."

    @property
    def context_details_revealed(self) -> bool:
        return self._context_details_revealed

    def _toggle_context_details(self) -> None:
        self._context_details_revealed = not self._context_details_revealed
        if self._on_context_details_changed is not None:
            self._on_context_details_changed(self._context_details_revealed)
        self.refresh(recompose=True)

    def on_click(self, event: events.Click) -> None:
        if self.can_focus:
            event.stop()
            self.focus()
            self._toggle_context_details()

    def on_key(self, event: events.Key) -> None:
        if self.can_focus and self.has_focus and event.key in {"enter", "space"}:
            event.stop()
            event.prevent_default()
            self._toggle_context_details()

    def compose(self) -> ComposeResult:
        if isinstance(self.source_entry, HistoryStatusEntry):
            if self._status_text.startswith(FIXED_CONTEXT_REFUSAL_TITLE + "\n"):
                title, _, body = self._status_text.partition("\n")
                if self._context_details_revealed:
                    yield Static(_notebook_error_text(self, title, body), classes="workflow-history-status-content workflow-notebook-error")
                else:
                    with Vertical(classes="workflow-history-status-content workflow-context-overage-summary workflow-notebook-error"):
                        yield Static(title, classes="workflow-history-label workflow-error-label", markup=False)
                        summary = body.rstrip().rsplit("\n\n", 1)[-1]
                        if summary:
                            yield Static(summary, classes="workflow-reasoning-summary", markup=False)
            elif self._error_title:
                body = self._status_text.partition(":")[2].lstrip() if self._status_text.casefold().startswith("operation denied:") else self._status_text
                with Vertical(classes="workflow-history-status-content workflow-notebook-error"):
                    yield Static(self._error_title, classes="workflow-history-label workflow-error-label", markup=False)
                    yield Static(body, classes="workflow-error-body", markup=False)
            elif self._status_text == "Generating draft proposal...":
                with Horizontal(classes="workflow-history-status-content workflow-history-loading-row"):
                    yield LoadingIndicator(classes="workflow-history-loading")
                    yield Static(self._status_text, classes="workflow-history-loading-text", markup=False)
            else:
                yield Static(self._status_text, classes="workflow-history-status-content", markup=False)
            return
        yield Static(self._role_label, classes="workflow-history-label", markup=False)
        yield Markdown(self._content_markdown, open_links=False, classes="workflow-history-message")


class ReasoningTraceHistoryCard(Vertical):
    def __init__(self, entry: HistoryReasoningEntry) -> None:
        self.source_entry = entry
        super().__init__(classes="workflow-history-block workflow-history-status")

    def compose(self) -> ComposeResult:
        with Vertical(classes="workflow-history-status-content workflow-reasoning-card"):
            yield Static("Reasoning Trace", classes="workflow-history-label workflow-reasoning-label")
            if self.source_entry.streaming:
                with Horizontal(classes="workflow-history-loading-row"):
                    yield LoadingIndicator(classes="workflow-history-loading")
                    yield Static("Thinking...", classes="workflow-history-loading-text")
            else:
                yield Static("Thinking stopped" if self.source_entry.interrupted else "Thinking complete", classes="workflow-reasoning-summary")
            if self.source_entry.revealed and not self.source_entry.streaming:
                yield Markdown(self.source_entry.content or "(no reasoning text captured)", open_links=False, classes="workflow-history-message")
            elif not self.source_entry.streaming:
                yield Static("Click to reveal reasoning trace.", classes="workflow-reasoning-summary")

    def on_click(self, event: events.Click) -> None:
        event.stop()
        if self.source_entry.streaming:
            return
        self.source_entry.revealed = not self.source_entry.revealed
        self.refresh(recompose=True)


class RestoredConversationCard(Vertical):
    can_focus = True

    def __init__(self, entry: HistoryRestoredConversationEntry) -> None:
        self.source_entry = entry
        super().__init__(classes="workflow-history-block workflow-history-status")
        self.tooltip = "Click or press Enter or Space to show or hide the restored conversation."

    def compose(self) -> ComposeResult:
        with Vertical(classes="workflow-history-status-content"):
            yield Static("Restored Conversation", classes="workflow-history-label", markup=False)
            yield Static(self.source_entry.title, classes="workflow-reasoning-summary", markup=False)
            if self.source_entry.revealed:
                yield Markdown(self.source_entry.content.rstrip(), open_links=False, classes="workflow-history-message")
            else:
                yield Static("Click to expand the restored conversation.", classes="workflow-reasoning-summary", markup=False)

    def _toggle(self) -> None:
        self.source_entry.revealed = not self.source_entry.revealed
        self.refresh(recompose=True)

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.focus()
        self._toggle()

    def on_key(self, event: events.Key) -> None:
        if self.has_focus and event.key in {"enter", "space"}:
            event.stop()
            event.prevent_default()
            self._toggle()


class PromotionSuggestionCard(Vertical):
    can_focus = True
    class DecisionRequested(Message):
        def __init__(self, card, decision: str) -> None:
            super().__init__()
            self.card, self.decision = card, decision

    def __init__(self, entry: HistoryPromotionEntry) -> None:
        self.source_entry = entry
        super().__init__(classes="workflow-promotion-card")
        self.styles.height = "auto"

    def compose(self) -> ComposeResult:
        with Vertical(classes="workflow-history-block workflow-history-status"):
            with Vertical(classes="workflow-history-status-content workflow-reasoning-card workflow-view-suggestion-card"):
                yield Static("Suggest a Permanent View", classes="workflow-history-label")
                yield Static("Suggest this view for a future version of Exegesis, for everyone.", classes="workflow-reasoning-summary")
                if self.source_entry.revealed:
                    yield PromotionPreview(self.source_entry.details)
                else:
                    yield Static("Click to preview the redacted view.", classes="workflow-reasoning-summary")
        if self.source_entry.decision == "pending":
            with Horizontal(classes="workflow-history-card-actions"):
                yield Button("Save", id="promotion-save", classes="compact-action-warning")
                yield Button("Reject", id="promotion-reject", classes="compact-action-error")
        else:
            yield HistoryMarkdownEntry(HistoryStatusEntry(
                "Saved view suggestion locally. Nothing was uploaded." if self.source_entry.decision == "save"
                else "Rejected view suggestion."))

    def on_click(self, event: events.Click) -> None:
        if isinstance(event.widget, Button):
            return
        event.stop()
        self.source_entry.revealed = not self.source_entry.revealed
        self.refresh(recompose=True)

    def on_key(self, event: events.Key) -> None:
        if self.has_focus and event.key in {"enter", "space"}:
            event.stop()
            event.prevent_default()
            self.source_entry.revealed = not self.source_entry.revealed
            self.refresh(recompose=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id in {"promotion-save", "promotion-reject"}:
            event.stop()
            if self.source_entry.decision == "pending":
                for button in self.query(Button):
                    button.disabled = True
                self.post_message(self.DecisionRequested(self, "save" if event.button.id == "promotion-save" else "reject"))


class SearchResultsCard(Vertical):
    class ResultControl(Static):
        can_focus = True
        # Action labels must not clear an unrelated editor selection on mouse-down.
        ALLOW_SELECT = False

        def __init__(self, card: "SearchResultsCard", result_index: int, action: str, label: str, *, id: str, classes: str) -> None:
            super().__init__(label, id=id, classes=classes, markup=False)
            self.card = card
            self.result_index = result_index
            self.action = action

        def on_click(self, event: events.Click) -> None:
            event.stop()
            if not self.disabled:
                self.card.select_result(self.result_index, self.action)

        def on_key(self, event: events.Key) -> None:
            if event.key in {"enter", "space"} and not self.disabled:
                event.stop()
                event.prevent_default()
                self.card.select_result(self.result_index, self.action)

    class ResultSelected(Message):
        def __init__(self, card: "SearchResultsCard", result: SearchResultItem, match_index: int) -> None:
            super().__init__()
            self.card = card
            self.result = result
            self.match_index = match_index

    class BulkAddToBasketRequested(Message):
        def __init__(self, requests: tuple[tuple[SearchResultItem, int], ...], *, excerpt: bool) -> None:
            super().__init__()
            self.requests = requests
            self.excerpt = excerpt

    class AddToBasketRequested(Message):
        def __init__(self, card: "SearchResultsCard", result: SearchResultItem, match_index: int, *, excerpt: bool = False) -> None:
            super().__init__()
            self.card = card
            self.result = result
            self.match_index = match_index
            self.excerpt = excerpt

    def __init__(self, entry: HistorySearchEntry) -> None:
        super().__init__(classes="workflow-card workflow-search-card")
        self._entry = entry
        self._selected_match_index: dict[int, int] = {}
        self.border_title = "Search Results"

    def compose(self) -> ComposeResult:
        yield Static(f'Search: "{self._entry.query}"', classes="workflow-card-title", markup=False)
        if not self._entry.results:
            yield Static("No matching documents found.", classes="workflow-card-meta")
            return
        for group_index, (label, rows) in enumerate(self._entry.result_groups()):
            heading = Static(f"{label} ({len(rows)})", classes="workflow-card-meta")
            if group_index:
                heading.styles.margin = (1, 0, 0, 0)
            yield heading
            yield from self._compose_results(rows)
        with Horizontal(classes="workflow-search-bulk-actions"):
            yield Button("Add all excerpts to basket", id="search-add-all-excerpts", variant="warning")
            yield Button("Add all documents to basket", id="search-add-all-documents", variant="warning")

    def _compose_results(self, rows) -> ComposeResult:
        for index, result in rows:
            add_id = f"search-result-add-{index}"
            excerpt_id = f"search-result-excerpt-{index}"
            button_id = f"search-result-{index}"
            prev_id = f"search-result-prev-{index}"
            next_id = f"search-result-next-{index}"
            initial_match_index = self._entry.selected_match_indices.get(result.document_slug, 0)
            self._selected_match_index.setdefault(index - 1, initial_match_index)
            with Vertical(classes="workflow-search-result"):
                with Horizontal(classes="workflow-search-result-row"):
                    yield self.ResultControl(self, index - 1, "open", f"Open {result.title}", id=button_id, classes="workflow-search-result-title")
                    yield Static(self._match_label(result, initial_match_index), id=f"search-result-count-{index}", classes="workflow-card-meta workflow-search-result-count")
                    if result.match_count() > 1:
                        yield self.ResultControl(self, index - 1, "prev", "‹", id=prev_id, classes="workflow-search-result-arrow")
                        yield self.ResultControl(self, index - 1, "next", "›", id=next_id, classes="workflow-search-result-arrow")
                yield Static(
                    f"{_display_document_type(result.document_type)} • ~{result.token_count:,} tokens",
                    classes="workflow-card-meta",
                )
                yield Static(self._match_snippet(result, initial_match_index), id=f"search-result-snippet-{index}", classes="workflow-card-body workflow-search-result-snippet", markup=False)
                with Horizontal(classes="workflow-search-result-row"):
                    excerpt_control = self.ResultControl(self, index - 1, "excerpt", "Add excerpt to basket", id=excerpt_id, classes="workflow-search-result-add")
                    excerpt_control.disabled = result.match_at(initial_match_index) is None
                    yield excerpt_control
                    yield self.ResultControl(self, index - 1, "basket", "Add document to basket", id=add_id, classes="workflow-search-result-add")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id in {"search-add-all-excerpts", "search-add-all-documents"}:
            event.stop()
            excerpt = event.button.id == "search-add-all-excerpts"
            requests = tuple((result, index) for result in self._entry.results
                             for index in (range(max(1, result.match_count())) if excerpt else (0,)))
            self.post_message(self.BulkAddToBasketRequested(requests, excerpt=excerpt))

    def select_result(self, result_index: int, action: str) -> None:
        result = self._entry.results[result_index]
        match_count = max(1, result.match_count())
        current_index = self._selected_match_index.get(result_index, 0)
        if action == "prev":
            current_index = (current_index - 1) % match_count
        elif action == "next":
            current_index = (current_index + 1) % match_count
        self._selected_match_index[result_index] = current_index
        self._entry.selected_match_indices[result.document_slug] = current_index
        self._refresh_match_display(result_index, result, current_index)
        if action in {"basket", "excerpt"}:
            self.post_message(self.AddToBasketRequested(self, result, current_index, excerpt=action == "excerpt"))
            return
        self.post_message(self.ResultSelected(self, result, current_index))

    def _refresh_match_display(self, result_index: int, result: SearchResultItem, match_index: int) -> None:
        display_index = result_index + 1
        self.query_one(f"#search-result-count-{display_index}", Static).update(self._match_label(result, match_index))
        self.query_one(f"#search-result-snippet-{display_index}", Static).update(self._match_snippet(result, match_index))

    def _match_label(self, result: SearchResultItem, match_index: int) -> str:
        match_count = result.match_count()
        if match_count <= 1:
            return "1/1" if match_count == 1 else ""
        return f"{(match_index % match_count) + 1}/{match_count}"

    def _match_snippet(self, result: SearchResultItem, match_index: int) -> str:
        match = result.match_at(match_index)
        if match is not None and match.snippet.strip():
            return match.snippet
        return result.snippet or "No passage preview available."


class RewriteReviewHistoryCard(Vertical):
    class ApplyRequested(Message):
        def __init__(self, card: "RewriteReviewHistoryCard", patch_id: str) -> None:
            super().__init__()
            self.card = card
            self.patch_id = patch_id

    class RejectRequested(Message):
        def __init__(self, card: "RewriteReviewHistoryCard", patch_id: str) -> None:
            super().__init__()
            self.card = card
            self.patch_id = patch_id

    def __init__(self, entry: HistoryRewriteEntry, *, source_chat_name: str | None = None) -> None:
        super().__init__(classes="workflow-card workflow-rewrite-card")
        self._entry = entry
        self._source_chat_name = source_chat_name or chat_display_name(entry.source_chat_slug)
        self._is_draft = entry.patch_id.startswith("draft-")
        self.border_title = "Draft Review" if self._is_draft else "Rewrite Review"

    @property
    def entry(self) -> HistoryRewriteEntry:
        return self._entry

    def compose(self) -> ComposeResult:
        if self._is_draft:
            yield Static(self._entry.proposed_text, markup=False, classes="workflow-card-body")
        else:
            yield Static(self._entry.document_title, classes="workflow-card-title", markup=False)
            yield Static(f"From {self._source_chat_name}\nInstruction: {self._entry.instruction_text}",
                         markup=False, classes="workflow-card-meta")
            yield Static(clipped_rewrite_card_text("Original", self._entry.original_text), classes="workflow-card-body", markup=False)
            yield Static(clipped_rewrite_card_text("Proposed", self._entry.proposed_text), classes="workflow-card-body", markup=False)
        with Horizontal(classes="workflow-history-card-actions"):
            yield Button("Apply", id="rewrite-apply", classes="compact-action-warning")
            yield Button("Reject", id="rewrite-reject", classes="compact-action-error")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "rewrite-apply":
            self.post_message(self.ApplyRequested(self, self._entry.patch_id))
        elif event.button.id == "rewrite-reject":
            self.post_message(self.RejectRequested(self, self._entry.patch_id))


class CompactionHistoryCard(Vertical):
    can_focus = True

    def __init__(self, entry: HistoryCompactionEntry, *, summary: str = "", details_revealed: bool = False,
                 on_details_changed: Callable[[bool], None] | None = None, source_chat_name: str | None = None) -> None:
        super().__init__(classes="workflow-history-block workflow-history-status workflow-compaction-card")
        self._entry = entry
        self._source_chat_name = source_chat_name or chat_display_name(entry.source_chat_slug)
        self._summary = summary
        self.details_revealed = details_revealed
        self._on_details_changed = on_details_changed
        self.tooltip = "Click or press Enter or Space to show or hide the compacted context."

    def compose(self) -> ComposeResult:
        trigger = "Automatic" if self._entry.automatic else "Manual"
        with Vertical(classes="workflow-history-status-content"):
            yield Static("Compacted Context", classes="workflow-history-label", markup=False)
            caption = Static(f"{trigger} compaction from {self._source_chat_name} • "
                             f"{self._entry.source_entry_count} source entries", classes="workflow-card-meta", markup=False)
            caption.styles.margin = 0
            yield caption
            if not self.details_revealed:
                yield Static("Click to expand compaction details.", classes="workflow-reasoning-summary", markup=False)
            else:
                if self._summary:
                    yield Markdown(self._summary.rstrip(), open_links=False, classes="workflow-history-message")
                yield Static(
                    f"Original: ~{self._entry.original_tokens:,} tokens\n"
                    f"Compacted active context: ~{self._entry.compacted_tokens:,} tokens\n"
                    f"Compression ratio: {self._entry.compression_ratio:.0%}\n"
                    f"Full transcript: {self._entry.transcript_location}\n\n"
                    "Raw history was saved before compaction. Double-select that transcript or use Restore "
                    "while it is selected to start a new chat from the full transcript.",
                    classes="workflow-reasoning-summary", markup=False)

    def _toggle(self) -> None:
        self.details_revealed = not self.details_revealed
        if self._on_details_changed is not None:
            self._on_details_changed(self.details_revealed)
        self.refresh(recompose=True)

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.focus()
        self._toggle()

    def on_key(self, event: events.Key) -> None:
        if self.has_focus and event.key in {"enter", "space"}:
            event.stop()
            event.prevent_default()
            self._toggle()


class CompactionPromptCard(Vertical):
    class CompactRequested(Message):
        def __init__(self, card: "CompactionPromptCard") -> None:
            super().__init__()
            self.card = card

    class NewChatRequested(Message):
        def __init__(self, card: "CompactionPromptCard") -> None:
            super().__init__()
            self.card = card

    def __init__(self, entry: HistoryCompactionPromptEntry) -> None:
        super().__init__(classes="workflow-card workflow-compaction-card")
        self._entry = entry
        self.border_title = "Context Limit"

    def compose(self) -> ComposeResult:
        yield Static("Compaction needed to continue", classes="workflow-card-title")
        yield Static(
            _format_context_usage(self._entry.used_tokens, self._entry.token_capacity),
            classes="workflow-card-meta",
            markup=False,
        )
        yield Static(
            (
                f"{self._entry.reason}\n\n"
                "Exegesis will save the full raw transcript before compacting. "
                "You can compact this chat or start a fresh chat instead."
            ),
            classes="workflow-card-body",
            markup=False,
        )
        with Horizontal(classes="workflow-history-card-actions"):
            yield Button("Compact to Continue", id="compaction-compact", classes="compact-action-warning")
            yield Button("Start New Chat", id="compaction-new-chat", classes="compact-action-primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "compaction-compact":
            self.post_message(self.CompactRequested(self))
        elif event.button.id == "compaction-new-chat":
            self.post_message(self.NewChatRequested(self))


# The app action registry has no permanence flag, so the one permanent model action is named here.
_PERMANENT_ACTION_IDS = frozenset({"permanently_delete_trash_item"})


def action_confirm_classes(action_id: str) -> str:
    """The Confirm colour of the action it confirms: red when permanent, blue when it changes nothing, yellow otherwise.

    The registry's safety and result kind decide what changes nothing: read-only actions and
    proposal generation (the proposal still needs Apply) are blue; every other action is yellow.
    """
    if action_id in _PERMANENT_ACTION_IDS:
        return "compact-action-error"
    try:
        spec = get_app_action_spec(action_id, include_local_developer=True)
    except KeyError:
        return "compact-action-primary"
    if spec.safety in {"read_only_auto", "proposal_auto"} or spec.result_kind.endswith("_proposal"):
        return "compact-action-primary"
    return "compact-action-warning"


class ActionRequestCard(Vertical):
    class ConfirmRequested(Message):
        def __init__(self, card: "ActionRequestCard", entry: HistoryActionRequestEntry) -> None:
            super().__init__()
            self.card = card
            self.entry = entry

    class CancelRequested(Message):
        def __init__(self, card: "ActionRequestCard", entry: HistoryActionRequestEntry) -> None:
            super().__init__()
            self.card = card
            self.entry = entry

    def __init__(self, entry: HistoryActionRequestEntry) -> None:
        super().__init__(classes="workflow-card workflow-action-card")
        self._entry = entry
        self.border_title = "Action Request"
        self._input_error = False

    def compose(self) -> ComposeResult:
        yield Static(self._entry.label, classes="workflow-card-title", markup=False)
        yield Static(Text(self._confirmation_body()), classes="workflow-card-body")
        if self._entry.action_id in {"create_draft", "create_memo", "create_summary", "create_transcript", "create_literature"}:
            content = self._entry.payload.get("content")
            if isinstance(content, str) and content.strip():
                yield Static(Text(content), classes="workflow-card-body")
        elif self._entry.action_id == "add_excerpt_to_basket":
            excerpt = self._entry.payload.get("_basket_excerpt")
            if isinstance(excerpt, tuple) and excerpt:
                yield Static(Text(f"Excerpt:\n{excerpt[0]}"), classes="workflow-card-body")
        if self._entry.input_name:
            yield Input(
                placeholder=self._entry.input_placeholder or self._entry.input_name.replace("_", " ").title(),
                id="action-request-input",
            )
        with Horizontal(classes="workflow-history-card-actions"):
            if self._entry.options:
                for index, option in enumerate(self._entry.options):
                    label = str(option.get("label") or f"Option {index + 1}")
                    classes = str(option.get("classes") or "compact-action-primary")
                    yield Button(Text(label), id=f"action-request-option-{index}", classes=classes)
            else:
                yield Button(Text(action_confirmation_label(self._entry.action_id)), id="action-request-confirm",
                             classes=action_confirm_classes(self._entry.action_id))
                yield Button("Cancel", id="action-request-cancel", classes="compact-action-default")

    def _confirmation_body(self) -> str:
        entry = self._entry
        if entry.action_id in {"draft_into_document", "rewrite_selection"}:
            note = entry.payload.get("_reviewed_proposal_note")
            if isinstance(note, str):
                return note
        message = entry.message
        if message == f"{entry.label} requires confirmation before Exegesis changes project state.":
            return action_confirmation_message(entry.action_id)
        # Saved cards from earlier builds can still contain imperative questions.
        if message.endswith("?") and entry.action_id in {"save_summary", "add_document_to_basket", "add_excerpt_to_basket", "compact_chat"}:
            return message[:-1] + "."
        return message

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "action-request-confirm":
            self.post_message(self.ConfirmRequested(self, self._entry))
        elif event.button.id == "action-request-cancel":
            self.post_message(self.CancelRequested(self, self._entry))
        elif event.button.id and event.button.id.startswith("action-request-option-"):
            index_text = event.button.id.removeprefix("action-request-option-")
            try:
                option = self._entry.options[int(index_text)]
            except (IndexError, ValueError):
                return
            payload = dict(self._entry.payload)
            payload.update(dict(option.get("payload") or {}))
            if self._entry.input_name:
                input_field = None
                try:
                    input_field = self.query_one("#action-request-input", Input)
                    input_value = input_field.value.strip()
                except Exception:
                    input_value = ""
                if payload.get("duplicate_action") == "rename" and not input_value:
                    self._input_error = True
                    kind = "project" if self._entry.action_id == "rename_project" else "file"
                    body = self.query_one(".workflow-card-body", Static)
                    body.add_class("workflow-notebook-error")
                    body.update(_notebook_error_text(self, "Invalid Name", f"Enter an alternate {kind} name."))
                    if input_field is not None:
                        input_field.focus()
                    return
                if input_value:
                    payload[self._entry.input_name] = input_value
            if option.get("cancel"):
                self.post_message(self.CancelRequested(self, self._entry))
                return
            self.post_message(self.ConfirmRequested(self, replace(self._entry, payload=payload)))

    def on_input_changed(self, event: Input.Changed) -> None:
        if self._input_error and event.input.id == "action-request-input" and event.value.strip():
            self._input_error = False
            body = self.query_one(".workflow-card-body", Static)
            body.remove_class("workflow-notebook-error")
            body.update(Text(self._confirmation_body()))


class ActionResultCard(Vertical):
    def __init__(self, entry: HistoryActionResultEntry) -> None:
        message = action_result_message(entry.action_id, entry.message, label=entry.label)
        self._error_title = "Operation Failed" if entry.status == "failed" else "Operation Denied" if entry.status == "refused" and not message.casefold().startswith(("cancelled ", "canceled ")) else ""
        super().__init__(classes="workflow-history-block workflow-history-status workflow-history-status-content workflow-notebook-error" if self._error_title else "workflow-card workflow-action-card")
        self._entry = entry
        if not self._error_title:
            self.border_title = "Action Result"

    def compose(self) -> ComposeResult:
        if self._error_title:
            yield Static(self._error_title, classes="workflow-card-title workflow-error-label", markup=False)
            yield Static(action_result_message(self._entry.action_id, self._entry.message, label=self._entry.label), classes="workflow-card-body workflow-action-result-body", markup=False)
            return
        yield Static(self._entry.label, classes="workflow-card-title", markup=False)
        message = action_result_message(self._entry.action_id, self._entry.message, label=self._entry.label)
        body: str | Text = message
        if self._entry.action_id == "show_context_status" and self._entry.status == "completed":
            body = Text(message)
            usage = self._entry.data.get("context_available")
            title = self._entry.data.get("document_title")
            if isinstance(usage, str) and isinstance(title, str):
                body = Text.assemble(("Context Status: ", "bold"), usage, "\n", ("Active Document: ", "bold"), title)
                selection = self._entry.data.get("has_selection")
                excerpts = self._entry.data.get("basket_excerpts")
                documents = self._entry.data.get("basket_documents")
                if isinstance(selection, bool):
                    body.append("\n").append("Selection: ", style="bold").append("Text selected" if selection else "None")
                if type(excerpts) is int and type(documents) is int:
                    body.append("\n").append("Basket: ", style="bold").append(f"{excerpts} excerpts, {documents} documents")
        yield Static(body, classes="workflow-card-body workflow-action-result-body", markup=False)
