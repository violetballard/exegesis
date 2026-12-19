from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Button
from exegesis_textual.widgets.presentation import ViewMarkdown as Markdown, ViewStatic as Static

from exegesis_textual.panes import PaneCopy

INSPECTOR_PANE_COPY = PaneCopy(
    pane_id="inspector-pane",
    title="Inspector",
    summary="Details for the selected project item, document, basket entry, or notebook card.",
    bullets=(),
)

INSPECTOR_MARKDOWN_ID = "inspector-markdown"
INSPECTOR_GO_TO_EXCERPT_ID = "inspector-go-to-excerpt"
INSPECTOR_EXCERPT_TITLE_ID = "inspector-excerpt-title"
INSPECTOR_EXCERPT_TEXT_ID = "inspector-excerpt-text"
INSPECTOR_SUMMARY_ACTIONS_ID = "inspector-summary-actions"
INSPECTOR_SAVE_SHORT_SUMMARY_ID = "inspector-save-short-summary"
INSPECTOR_SAVE_MEDIUM_SUMMARY_ID = "inspector-save-medium-summary"
INSPECTOR_SAVE_LONG_SUMMARY_ID = "inspector-save-long-summary"
INSPECTOR_DOCUMENT_HISTORY_ID = "inspector-document-history"
INSPECTOR_RESTORE_CHAT_ID = "inspector-restore-chat"


def escape_markdown_heading(text: str) -> str:
    """Escape heading text so filenames are displayed, not parsed."""
    return "".join(f"\\{char}" if char in r"\`*_{}[]<>()#+-.!|" else char for char in text)


def default_inspector_markdown() -> str:
    return "## Inspector\n\nNo selection."


def format_token_capacity(token_capacity: int) -> str:
    if token_capacity <= 0:
        return "unknown limit"
    if token_capacity >= 1024 and token_capacity % 1024 == 0:
        return f"{token_capacity // 1024}k"
    return f"{token_capacity:,}"


def render_inspector_markdown(
    title: str,
    summary: str,
    bullets: tuple[str, ...],
    *,
    title_href: str | None = None,
    selection_type: str | None = None,
    word_count: int | None = None,
    token_count: int | None = None,
    token_capacity: int | None = None,
) -> str:
    escaped_title = escape_markdown_heading(title)
    if title_href:
        sections = [f"## [{escaped_title}]({title_href})"]
    else:
        sections = [f"## {escaped_title}"]
    metadata_lines: list[str] = []
    if selection_type:
        metadata_lines.append(f"- Document type: **{selection_type.title()}**")
    if word_count is not None:
        metadata_lines.append(f"- Words: **{word_count:,}**")
    if token_count is not None:
        if token_capacity is not None:
            metadata_lines.append(f"- Tokens: **~{token_count:,} / {format_token_capacity(token_capacity)}**")
        else:
            metadata_lines.append(f"- Tokens: **~{token_count:,}**")
    if metadata_lines:
        sections.append("\n".join(metadata_lines))
    if summary:
        sections.append(summary)
    if bullets:
        sections.append("\n".join(f"- {bullet}" for bullet in bullets))
    return "\n\n".join(sections)


class InspectorPane(VerticalScroll):
    """Inspector details with non-activating focus navigation."""

    # Summary button id -> (requested size, target word count).
    _SUMMARY_BUTTONS = {
        INSPECTOR_SAVE_SHORT_SUMMARY_ID: ("short", 100),
        INSPECTOR_SAVE_MEDIUM_SUMMARY_ID: ("medium", 500),
        INSPECTOR_SAVE_LONG_SUMMARY_ID: ("long", 1000),
    }

    class RestoreChatRequested(Message):
        def __init__(self, document_slug: str) -> None:
            super().__init__()
            self.document_slug = document_slug

    class GoToExcerptRequested(Message):
        def __init__(self, entry_id: str) -> None:
            super().__init__()
            self.entry_id = entry_id

    class SummaryRequested(Message):
        def __init__(self, inspector_pane: "InspectorPane", size: str, word_count: int) -> None:
            super().__init__()
            self.inspector_pane = inspector_pane
            self.size = size
            self.word_count = word_count

    def __init__(self) -> None:
        super().__init__(id=INSPECTOR_PANE_COPY.pane_id, classes="shell-pane")
        self.border_title = INSPECTOR_PANE_COPY.title
        self._has_excerpt = False
        self._restore_chat_slug: str | None = None
        self._excerpt_entry_id: str | None = None

    def compose(self) -> ComposeResult:
        yield Markdown(default_inspector_markdown(), id=INSPECTOR_MARKDOWN_ID, open_links=False)
        yield Button("Go to excerpt", id=INSPECTOR_GO_TO_EXCERPT_ID, variant="primary",
                     classes="inspector-summary-button")
        yield Static("Excerpt", id=INSPECTOR_EXCERPT_TITLE_ID, markup=False)
        yield Static("", id=INSPECTOR_EXCERPT_TEXT_ID, markup=False)
        with Vertical(id=INSPECTOR_SUMMARY_ACTIONS_ID, classes="inspector-summary-actions"):
            yield Button(
                "Short Summary",
                id=INSPECTOR_SAVE_SHORT_SUMMARY_ID,
                variant="warning",
                classes="inspector-summary-button",
                tooltip="Save a short summary of about 100 words.",
            )
            yield Button(
                "Medium Summary",
                id=INSPECTOR_SAVE_MEDIUM_SUMMARY_ID,
                variant="warning",
                classes="inspector-summary-button",
                tooltip="Save a medium summary of about 500 words.",
            )
            yield Button(
                "Long Summary",
                id=INSPECTOR_SAVE_LONG_SUMMARY_ID,
                variant="warning",
                classes="inspector-summary-button",
                tooltip="Save a long summary of about 1,000 words.",
            )

        yield Button("Document History", id=INSPECTOR_DOCUMENT_HISTORY_ID, variant="primary",
                     classes="inspector-summary-button", tooltip="View saved versions of the active document.")
        yield Button("Restore Chat", id=INSPECTOR_RESTORE_CHAT_ID, variant="warning",
                     classes="inspector-summary-button", tooltip="Start a new notebook chat from this saved conversation.")

    def on_mount(self) -> None:
        # Textual's stylesheet parser does not accept zero for line-pad.
        for button in self.query(Button):
            button.styles.line_pad = 0
        self._sync_summary_actions()
        self.set_restore_chat(None)
        self._set_go_to_excerpt(None)

    def on_resize(self) -> None:
        history = self.query_one(f"#{INSPECTOR_DOCUMENT_HISTORY_ID}", Button)
        history.set_class(self.scrollable_content_region.width < history.label.cell_length + 2, "wrap-history-label")

    def focus_primary(self) -> None:
        for button in self.query(Button):
            if button.focusable and all(node.display for node in button.ancestors_with_self):
                button.focus()
                return
        self.focus()

    def _show_target_button(self, button_id: str, available: bool) -> None:
        """Show and enable a target button only while its target exists."""
        button = self.query_one(f"#{button_id}", Button)
        button.display = available
        button.disabled = not available

    def set_restore_chat(self, document_slug: str | None) -> None:
        self._restore_chat_slug = document_slug
        self._show_target_button(INSPECTOR_RESTORE_CHAT_ID, document_slug is not None)

    def _set_go_to_excerpt(self, entry_id: str | None) -> None:
        self._excerpt_entry_id = entry_id
        self._show_target_button(INSPECTOR_GO_TO_EXCERPT_ID, entry_id is not None)

    def show_subject(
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
        self.set_restore_chat(None)
        self._set_go_to_excerpt(excerpt_entry_id)
        self.query_one(f"#{INSPECTOR_MARKDOWN_ID}", Markdown).update(
            render_inspector_markdown(
                title,
                summary,
                bullets,
                title_href=title_href,
                selection_type=selection_type,
                word_count=word_count,
                token_count=token_count,
                token_capacity=token_capacity,
            )
        )
        excerpt_title = self.query_one(f"#{INSPECTOR_EXCERPT_TITLE_ID}", Static)
        excerpt_text = self.query_one(f"#{INSPECTOR_EXCERPT_TEXT_ID}", Static)
        excerpt_title.display = bool(note)
        excerpt_text.display = bool(note)
        excerpt_text.update(note or "")
        self._has_excerpt = bool(note and selection_type and allow_summary_actions)
        self._sync_summary_actions()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == INSPECTOR_GO_TO_EXCERPT_ID and self._excerpt_entry_id is not None:
            self.post_message(self.GoToExcerptRequested(self._excerpt_entry_id))
        elif event.button.id == INSPECTOR_RESTORE_CHAT_ID and self._restore_chat_slug is not None:
            self.post_message(self.RestoreChatRequested(self._restore_chat_slug))
        elif event.button.id in self._SUMMARY_BUTTONS:
            size, word_count = self._SUMMARY_BUTTONS[event.button.id]
            self.post_message(self.SummaryRequested(self, size, word_count))

    def _sync_summary_actions(self) -> None:
        if not self.is_mounted:
            return
        for button_id in self._SUMMARY_BUTTONS:
            self.query_one(f"#{button_id}", Button).disabled = not self._has_excerpt
        self.query_one(f"#{INSPECTOR_SUMMARY_ACTIONS_ID}", Vertical).display = self._has_excerpt


__all__ = [
    "INSPECTOR_RESTORE_CHAT_ID",
    "INSPECTOR_DOCUMENT_HISTORY_ID",
    "INSPECTOR_EXCERPT_TEXT_ID",
    "INSPECTOR_EXCERPT_TITLE_ID",
    "INSPECTOR_MARKDOWN_ID",
    "INSPECTOR_PANE_COPY",
    "INSPECTOR_SAVE_LONG_SUMMARY_ID",
    "INSPECTOR_SAVE_MEDIUM_SUMMARY_ID",
    "INSPECTOR_SAVE_SHORT_SUMMARY_ID",
    "InspectorPane",
    "default_inspector_markdown",
    "render_inspector_markdown",
]
