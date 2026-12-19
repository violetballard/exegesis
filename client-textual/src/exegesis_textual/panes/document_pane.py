from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping
from dataclasses import asdict, dataclass
from pathlib import Path
from types import MappingProxyType

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.message import Message
from textual.widgets import Button, Static, Tab, TabPane, TabbedContent, TextArea
from textual.document._document import Selection

from exegesis_shared.utils.document_names import is_transcript_document_path
from exegesis_textual.panes import PaneCopy
from exegesis_textual.panes.document_preview import (
    PendingRewritePreview,
    applied_generated_text_range,
    apply_preview_to_content,
    clean_generated_draft_text,
    clean_generated_rewrite_text,
    draft_repeats_neighboring_paragraph,
    generated_text_insert_location,
    insert_generated_text_at_range,
    render_review_document_rich,
    render_review_document_text,
    review_preview_start_location,
)
from exegesis_textual.panes.document_ranges import (
    clamp_range,
    first_excerpt_line,
    generated_insert_range,
    generated_preview_target,
    location_from_offset,
    offset_from_location,
    selection_offsets,
)
from exegesis_textual.panes.document_records import DocumentRecords, READ_ONLY_VIEW_STATUSES
from exegesis_textual.widgets.clipboard_input import SystemClipboardTextArea, sentence_bounds

DOCUMENT_PANE_COPY = PaneCopy(
    pane_id="document-pane",
    title="Document",
    summary="Primary writing viewport for the open document.",
    bullets=(
        "Open documents appear as tabs.",
        "Drafting inserts generated text into the active document.",
        "Rewrite proposals appear inline until applied or rejected.",
    ),
)

DOCUMENT_TABBED_CONTENT_ID = "document-tabs"
DOCUMENT_TOOLBAR_ID = "document-toolbar"
DOCUMENT_ADD_EXCERPT_ID = "document-add-excerpt"
DOCUMENT_ADD_FILE_ID = "document-add-file"
DOCUMENT_SAVE_BUTTON_ID = "document-save"
DOCUMENT_CLOSE_BUTTON_ID = "document-close-tab"
DOCUMENT_APPLY_PROPOSAL_ID = "document-apply-proposal"
DOCUMENT_REJECT_PROPOSAL_ID = "document-reject-proposal"
CURRENT_DRAFT_SLUG = "current-draft"
DEFAULT_DOCUMENT_FIXTURE_DIR = Path(__file__).parents[1] / "workflow" / "prompts"


@dataclass
class DocumentFixture:
    slug: str
    title: str
    location: str
    summary: str
    content: str
    document_type: str
    closable: bool = True
    is_transcript: bool = False


def fixture_is_transcript(fixture: DocumentFixture) -> bool:
    """The shell's one transcript check for a document: flagged as one or typed as one."""
    return bool(fixture.is_transcript) or fixture.document_type == "transcript"


@dataclass(frozen=True)
class DocumentSelectionSnapshot:
    start: int
    end: int
    selected_text: str


DocumentViewStatus = str


def document_fixture_dir() -> Path:
    if os.environ.get("EXEGESIS_TEXTUAL_RELEASE_MODE") == "1":
        return DEFAULT_DOCUMENT_FIXTURE_DIR
    configured = os.environ.get("EXEGESIS_DOCUMENT_FIXTURE_DIR")
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_DOCUMENT_FIXTURE_DIR


def load_document_fixture_content(filename: str) -> str:
    path = document_fixture_dir() / filename
    try:
        content = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Document fixture is unavailable: {path} ({exc})") from exc
    if not content:
        raise RuntimeError(f"Document fixture is empty: {path}")
    return f"{content}\n"


@dataclass(frozen=True)
class DocumentFixtureSeed:
    """The fields of one built-in document, frozen so no pane can edit a default."""

    slug: str
    title: str
    location: str
    summary: str
    content: str
    document_type: str
    closable: bool = True
    is_transcript: bool = False

    def new_fixture(self) -> DocumentFixture:
        return DocumentFixture(**asdict(self))


# The built-in documents every new registry starts from. Read-only: neither the
# mapping nor its seeds can be changed, so editing a registry never edits them.
DEFAULT_DOCUMENT_FIXTURES: Mapping[str, DocumentFixtureSeed] = MappingProxyType({
    CURRENT_DRAFT_SLUG: DocumentFixtureSeed(
        slug=CURRENT_DRAFT_SLUG,
        title="current_draft.md",
        location="current_draft.md",
        summary="The primary manuscript for the project and the default open writing tab.",
        content=load_document_fixture_content("current_draft.md"),
        document_type="draft",
        closable=True,
    ),
    "project-demo-essay": DocumentFixtureSeed(
        slug="project-demo-essay",
        title="Data Memo 1",
        location="data_memo_1.md",
        summary="Browser-first demo manuscript for the core writing flow.",
        content=load_document_fixture_content("data_memo_1.md"),
        document_type="memo",
    ),
    "project-longform-essay": DocumentFixtureSeed(
        slug="project-longform-essay",
        title="Summary 1",
        location="summary_1.md",
        summary="A heavier longform draft for testing multi-document editing.",
        content=load_document_fixture_content("summary_1.md"),
        document_type="summary",
    ),
    "project-notebook": DocumentFixtureSeed(
        slug="project-notebook",
        title="Transcript 1 - Participant 1 - 5.1.26",
        location="transcript_1_participant_1_5_1_26.md",
        summary="Notebook-style research notes that should feel editable and secondary to the main draft.",
        content=load_document_fixture_content("transcript_1_participant_1_5_1_26.md"),
        document_type="transcript",
        is_transcript=True,
    ),
    "project-lit-review": DocumentFixtureSeed(
        slug="project-lit-review",
        title="Article 1 - Last, First - Title",
        location="article_1_last_first_title.md",
        summary="Source-heavy support material for testing tabbed project browsing.",
        content=load_document_fixture_content("article_1_last_first_title.md"),
        document_type="literature",
    ),
})


def new_document_registry() -> dict[str, DocumentFixture]:
    """A fresh, editable registry holding its own copy of every built-in document."""
    return {slug: seed.new_fixture() for slug, seed in DEFAULT_DOCUMENT_FIXTURES.items()}


# The shared registry the shipped shell hands to its panes and controllers when
# no other registry is given. The UI qualification scripts still read it directly.
DOCUMENT_FIXTURES: dict[str, DocumentFixture] = new_document_registry()


def register_document_fixture(
    *,
    slug: str,
    title: str,
    location: str,
    summary: str,
    content: str,
    document_type: str,
    is_transcript: bool = False,
    registry: MutableMapping[str, DocumentFixture] | None = None,
) -> None:
    target = DOCUMENT_FIXTURES if registry is None else registry
    target[slug] = DocumentFixture(
        slug=slug,
        title=title,
        location=location,
        summary=summary,
        content=content,
        document_type=document_type,
        is_transcript=(
            is_transcript
            or document_type == "transcript"
            or slug.startswith("transcript-")
            or is_transcript_document_path(location)
        ),
    )


def store_snapshot_fixture(
    registry: MutableMapping[str, DocumentFixture],
    *,
    slug: str,
    title: str,
    content: str,
    document_type: str,
    source_document_id: str | None,
) -> None:
    """Register a read-only snapshot, or refresh the one already registered.

    A snapshot counts as a transcript when it is typed as one, carries the
    transcript slug prefix, or was taken from a document under transcripts/.
    """
    is_transcript = (
        document_type == "transcript"
        or slug.startswith("transcript-")
        or is_transcript_document_path(source_document_id)
    )
    if slug not in registry:
        register_document_fixture(
            slug=slug,
            title=title,
            location=slug,
            summary="Read-only basket snapshot.",
            content=content,
            document_type=document_type,
            is_transcript=is_transcript,
            registry=registry,
        )
        return
    fixture = registry[slug]
    fixture.title = title
    fixture.content = content
    fixture.document_type = document_type
    fixture.is_transcript = is_transcript


# The proposal controller and UI qualification scripts import these names from here.
_offset_from_location = offset_from_location
_location_from_offset = location_from_offset


class DocumentTabs(TabbedContent):
    def _on_tab_pane_focused(self, event: TabPane.Focused) -> None:
        # Focus notifications can outlive the widget focus that created them.
        # Only a live focus inside this pane may select its document tab.
        focused = self.app.focused if self.app.screen_stack else None
        if focused is None or (focused is not event.tab_pane and event.tab_pane not in focused.ancestors):
            event.stop()
            event.prevent_default()


class DocumentPane(Vertical):
    class ExcerptRequested(Message):
        def __init__(self, document_pane: "DocumentPane", slug: str, excerpt_text: str, start: int, end: int) -> None:
            super().__init__()
            self.document_pane = document_pane
            self.slug = slug
            self.excerpt_text = excerpt_text
            self.start = start
            self.end = end

    class DocumentRequested(Message):
        def __init__(self, document_pane: "DocumentPane", slug: str) -> None:
            super().__init__()
            self.document_pane = document_pane
            self.slug = slug

    class CloseRequested(Message):
        def __init__(self, document_pane: "DocumentPane") -> None:
            super().__init__()
            self.document_pane = document_pane

    class SaveRequested(Message):
        def __init__(self, document_pane: "DocumentPane") -> None:
            super().__init__()
            self.document_pane = document_pane

    class ContentChanged(Message):
        def __init__(self, document_pane: "DocumentPane", slug: str, content: str) -> None:
            super().__init__()
            self.document_pane = document_pane
            self.slug = slug
            self.content = content

    def __init__(self, *, registry: MutableMapping[str, DocumentFixture] | None = None) -> None:
        super().__init__(id=DOCUMENT_PANE_COPY.pane_id, classes="shell-pane")
        self.border_title = DOCUMENT_PANE_COPY.title
        # Every read and write of document state in this pane goes through this
        # registry. The shell passes the registry it owns, so the pane and the
        # shell's controllers share one; with none given it falls back to the
        # shared module registry.
        self._document_registry: MutableMapping[str, DocumentFixture] = (
            DOCUMENT_FIXTURES if registry is None else registry
        )
        self._open_tabs: list[str] = [CURRENT_DRAFT_SLUG]
        self._active_slug = CURRENT_DRAFT_SLUG
        self._records = DocumentRecords()
        self._syncing_slugs: set[str] = set()
        self._save_enabled = False

    def compose(self) -> ComposeResult:
        with Horizontal(id=DOCUMENT_TOOLBAR_ID):
            yield Button("Excerpt to Basket", id=DOCUMENT_ADD_EXCERPT_ID, classes="compact-action-warning")
            yield Button("File to Basket", id=DOCUMENT_ADD_FILE_ID, classes="compact-action-warning")
            yield Static("", classes="toolbar-spacer")
            yield Button("Save", id=DOCUMENT_SAVE_BUTTON_ID, classes="compact-action-warning")
            yield Button("Close tab", id=DOCUMENT_CLOSE_BUTTON_ID, classes="compact-action-primary")
        with Horizontal(id="document-proposal-actions"):
            yield Button("Apply", id=DOCUMENT_APPLY_PROPOSAL_ID, classes="compact-action-warning")
            yield Button("Reject", id=DOCUMENT_REJECT_PROPOSAL_ID, classes="compact-action-primary")
        with DocumentTabs(initial=CURRENT_DRAFT_SLUG, id=DOCUMENT_TABBED_CONTENT_ID):
            yield self._make_pane(CURRENT_DRAFT_SLUG)

    def on_mount(self) -> None:
        self._sync_controls()
        self._apply_editor_state(self._active_slug)

    @property
    def active_document(self) -> DocumentFixture:
        return self._document_registry[self._active_slug]

    @property
    def active_document_is_transcript(self) -> bool:
        return (
            fixture_is_transcript(self.active_document)
            or self.active_document.slug.startswith("transcript-")
            or is_transcript_document_path(self.active_document.location)
            or is_transcript_document_path(self._records.snapshot_source_document_ids.get(self._active_slug))
        )

    def focus_editor(self) -> None:
        self._editor_for_slug(self._active_slug).focus()

    def set_save_enabled(self, enabled: bool) -> None:
        self._save_enabled = enabled
        self._sync_controls()

    def set_document_view_status(self, slug: str, status: DocumentViewStatus | None) -> None:
        self._records.set_view_status(slug, status)
        if slug in self._open_tabs:
            self._apply_editor_state(slug)
            self._sync_tab_label(slug)
            self._sync_controls()

    def document_view_status(self, slug: str) -> DocumentViewStatus | None:
        return self._records.view_statuses.get(slug)

    def current_selection_snapshot(self) -> DocumentSelectionSnapshot | None:
        if self._active_slug in self._records.pending_previews:
            return None
        editor = self._editor_for_slug(self._active_slug)
        text = editor.text
        start, end = selection_offsets(text, editor.selection.start, editor.selection.end)
        if start != end:
            self._records.search_selection_ranges.pop(self._active_slug, None)
            return DocumentSelectionSnapshot(start=start, end=end, selected_text=text[start:end])
        search_range = self._records.search_selection_ranges.get(self._active_slug)
        if search_range is None:
            return None
        start, end = clamp_range(search_range, len(text))
        if start == end:
            return None
        return DocumentSelectionSnapshot(start=start, end=end, selected_text=text[start:end])

    def has_pending_preview(self, slug: str | None = None) -> bool:
        target = slug or self._active_slug
        return target in self._records.pending_previews

    def pending_preview_for(self, slug: str | None = None) -> PendingRewritePreview | None:
        target = slug or self._active_slug
        return self._records.pending_previews.get(target)

    def show_pending_rewrite(self, preview: PendingRewritePreview) -> None:
        self._records.pending_previews[preview.document_slug] = preview
        self._apply_editor_state(preview.document_slug)
        self._sync_controls()

    def apply_pending_rewrite(self, patch_id: str, *, focus_selection: bool = True) -> PendingRewritePreview | None:
        slug, preview = self._find_preview_by_patch_id(patch_id)
        if slug is None or preview is None:
            return None
        fixture = self._document_registry[slug]
        old_content = fixture.content
        replacement_selection_range = applied_generated_text_range(
            old_content,
            preview.proposed_text,
            preview.target_range,
            block_insert=preview.block_insert,
        )
        fixture.content = apply_preview_to_content(old_content, preview)
        self._records.pending_previews.pop(slug, None)
        self._apply_editor_state(slug)
        if replacement_selection_range is not None:
            self._apply_search_selection(slug, replacement_selection_range, focus=focus_selection)
            self.call_after_refresh(lambda: self._apply_search_selection(slug, replacement_selection_range, focus=focus_selection))
        self._sync_controls()
        return preview

    def reject_pending_rewrite(self, patch_id: str) -> PendingRewritePreview | None:
        slug, preview = self._find_preview_by_patch_id(patch_id)
        if slug is None or preview is None:
            return None
        self._records.pending_previews.pop(slug, None)
        self._apply_editor_state(slug)
        self._sync_controls()
        return preview

    async def open_document(self, slug: str, *, focus: bool = True) -> None:
        if slug not in self._document_registry:
            return
        tabbed_content = self.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent)
        if slug not in self._open_tabs:
            self._open_tabs.append(slug)
            await tabbed_content.add_pane(self._make_pane(slug))
            self._sync_tab_label(slug)
        tabbed_content.active = slug
        self._active_slug = slug
        self._apply_editor_state(slug)
        if focus:
            self.focus_editor()
        self._sync_controls()

    async def open_document_with_selection(
        self,
        slug: str,
        target_range: tuple[int, int] | None,
        *,
        focus: bool = True,
    ) -> None:
        await self.open_document(slug, focus=focus)
        self._apply_search_selection(slug, target_range, focus=focus)
        self.call_after_refresh(lambda: self._apply_search_selection(slug, target_range, focus=focus))

    def _apply_search_selection(
        self,
        slug: str,
        target_range: tuple[int, int] | None,
        *,
        focus: bool,
    ) -> None:
        if slug not in self._document_registry or slug not in self._open_tabs:
            return
        self._records.search_selection_ranges.pop(slug, None)
        editor = self._editor_for_slug(slug)
        if target_range is None:
            cursor = editor.selection.end
            editor.selection = Selection(cursor, cursor)
            return
        start, end = clamp_range(target_range, len(self._document_registry[slug].content))
        if start == end:
            return
        self._records.search_selection_ranges[slug] = (start, end)
        start_location = location_from_offset(editor.text, start)
        end_location = location_from_offset(editor.text, end)
        editor.selection = Selection(end_location, end_location)
        editor.move_cursor(end_location, center=True)
        editor.selection = Selection(start_location, end_location)
        editor.scroll_cursor_visible(center=True, animate=False)
        if focus:
            editor.focus()

    async def open_readonly_snapshot(
        self,
        *,
        slug: str,
        title: str,
        content: str,
        document_type: str,
        status: DocumentViewStatus,
        focus: bool = True,
        source_document_id: str | None = None,
    ) -> None:
        self._records.set_snapshot_source(slug, source_document_id)
        store_snapshot_fixture(
            self._document_registry,
            slug=slug,
            title=title,
            content=content,
            document_type=document_type,
            source_document_id=source_document_id,
        )
        self.set_document_view_status(slug, status)
        await self.open_document(slug, focus=focus)

    def snapshot_source_document_id(self, slug: str) -> str | None:
        return self._records.snapshot_source_document_ids.get(slug)

    async def close_active_document(self) -> bool:
        if len(self._open_tabs) <= 1:
            return False
        fixture = self.active_document
        if not fixture.closable or self._active_slug in self._records.pending_previews:
            return False
        closing_slug = self._active_slug
        current_index = self._open_tabs.index(closing_slug)
        self._open_tabs.remove(closing_slug)
        fallback_slug = self._open_tabs[max(0, current_index - 1)]
        tabbed_content = self.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent)
        tabbed_content.active = fallback_slug
        await tabbed_content.remove_pane(closing_slug)
        tabbed_content.active = fallback_slug
        self._active_slug = fallback_slug
        self._apply_editor_state(fallback_slug)
        self._sync_controls()
        self.focus_editor()
        return True

    async def remove_document(self, slug: str) -> bool:
        if slug not in self._document_registry:
            return False
        fixture = self._document_registry[slug]
        if not fixture.closable or slug in self._records.pending_previews:
            return False
        if slug in self._open_tabs:
            tabbed_content = self.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent)
            if len(self._open_tabs) == 1:
                if slug == CURRENT_DRAFT_SLUG or CURRENT_DRAFT_SLUG not in self._document_registry:
                    return False
                self._open_tabs.append(CURRENT_DRAFT_SLUG)
                await tabbed_content.add_pane(self._make_pane(CURRENT_DRAFT_SLUG))
            current_index = self._open_tabs.index(slug)
            self._open_tabs.remove(slug)
            fallback_index = max(0, min(current_index - 1, len(self._open_tabs) - 1))
            fallback_slug = self._open_tabs[fallback_index]
            if slug == self._active_slug:
                tabbed_content.active = fallback_slug
            await tabbed_content.remove_pane(slug)
            if slug == self._active_slug:
                tabbed_content.active = fallback_slug
                self._active_slug = fallback_slug
                self._apply_editor_state(fallback_slug)
                self.focus_editor()
        self._document_registry.pop(slug, None)
        self._records.forget(slug)
        self._sync_controls()
        return True

    def clear_document_contents(self) -> None:
        """Blank the in-memory content of every document in this pane's registry."""
        for document in self._document_registry.values():
            document.content = ""

    async def reset_for_project(self) -> None:
        tabbed_content = self.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent)
        await tabbed_content.clear_panes()
        self._open_tabs = [CURRENT_DRAFT_SLUG]
        self._active_slug = CURRENT_DRAFT_SLUG
        self._records.clear()
        self._syncing_slugs.clear()
        self._save_enabled = False
        await tabbed_content.add_pane(self._make_pane(CURRENT_DRAFT_SLUG))
        tabbed_content.active = CURRENT_DRAFT_SLUG
        self._apply_editor_state(CURRENT_DRAFT_SLUG)
        self._sync_tab_label(CURRENT_DRAFT_SLUG)
        self._sync_controls()

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        pane = getattr(event, "pane", None)
        if pane is None or pane.id is None:
            return
        if pane.id != self.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent).active:
            return
        self._active_slug = pane.id
        self._apply_editor_state(self._active_slug)
        self._sync_controls()

    def on_click(self, event: events.Click) -> None:
        if isinstance(event.widget, Tab) and self.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent) in event.widget.ancestors:
            self.call_after_refresh(self.focus_editor)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        editor_id = event.text_area.id or ""
        if not editor_id.startswith("document-editor-"):
            return
        slug = editor_id.removeprefix("document-editor-")
        if slug in self._syncing_slugs or slug in self._records.pending_previews:
            return
        if slug in self._document_registry:
            if self._records.is_read_only(slug):
                return
            if event.text_area.text == self._document_registry[slug].content:
                return
            self._document_registry[slug].content = event.text_area.text
            self.post_message(self.ContentChanged(self, slug, event.text_area.text))

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == DOCUMENT_ADD_EXCERPT_ID:
            self.request_excerpt()
        elif button_id == DOCUMENT_ADD_FILE_ID:
            self.request_document()
        elif button_id == DOCUMENT_SAVE_BUTTON_ID:
            self.post_message(self.SaveRequested(self))
        elif button_id == DOCUMENT_CLOSE_BUTTON_ID:
            self.post_message(self.CloseRequested(self))

    def _editor_for_slug(self, slug: str) -> TextArea:
        return self.query_one(f"#document-editor-{slug}", TextArea)

    def _editor_selection_offsets(self, slug: str) -> tuple[int, int]:
        editor = self._editor_for_slug(slug)
        return selection_offsets(editor.text, editor.selection.start, editor.selection.end)

    @property
    def selected_text(self) -> str:
        snapshot = self.current_selection_snapshot()
        return snapshot.selected_text if snapshot is not None else ""

    def excerpt_request(self) -> ExcerptRequested:
        snapshot = self.current_selection_snapshot()
        if snapshot is not None:
            excerpt_text = snapshot.selected_text.strip()
            start = snapshot.start
            end = snapshot.end
        else:
            excerpt_text = first_excerpt_line(self.active_document.content, self.active_document.title)
            start = self.active_document.content.find(excerpt_text)
            start = max(0, start)
            end = start + len(excerpt_text)
        return self.ExcerptRequested(self, self._active_slug, excerpt_text, start, end)

    def request_excerpt(self) -> None:
        self.post_message(self.excerpt_request())

    def request_document(self) -> None:
        self.post_message(self.DocumentRequested(self, self._active_slug))

    def rename_document(self, slug: str, title: str, location: str | None = None) -> None:
        fixture = self._document_registry.get(slug)
        if fixture is None:
            return
        fixture.title = title
        fixture.location = location or title
        if slug not in self._open_tabs:
            return
        self._sync_tab_label(slug)

    def insert_generated_text(self, slug: str, generated_text: str) -> str | None:
        fixture = self._document_registry.get(slug)
        if fixture is None:
            return None
        target_range = generated_insert_range(*self._editor_selection_offsets(slug))
        insert_location = generated_text_insert_location(fixture.content, generated_text, target_range)
        fixture.content = insert_generated_text_at_range(fixture.content, generated_text, target_range)
        self._apply_editor_state(slug, reveal_location=insert_location)
        return fixture.content

    def show_pending_generated_text(
        self,
        *,
        slug: str,
        patch_id: str,
        generated_text: str,
        instruction_text: str,
        source_chat_slug: str,
        target_range: tuple[int, int] | None = None,
        block_insert: bool = False,
    ) -> PendingRewritePreview | None:
        fixture = self._document_registry.get(slug)
        if fixture is None:
            return None
        existing_preview = self._records.pending_previews.get(slug)
        if existing_preview is not None and existing_preview.patch_id.startswith("draft-"):
            target_range = existing_preview.target_range
            original_text = existing_preview.original_text
            block_insert = existing_preview.block_insert
        elif target_range is not None:
            target_range = clamp_range(target_range, len(fixture.content))
            original_text = fixture.content[target_range[0]:target_range[1]]
        else:
            target_range, original_text = generated_preview_target(
                fixture.content, *self._editor_selection_offsets(slug)
            )
        preview = PendingRewritePreview(
            patch_id=patch_id,
            document_slug=slug,
            target_range=target_range,
            original_text=original_text,
            proposed_text=clean_generated_draft_text(fixture.content, generated_text),
            instruction_text=instruction_text,
            source_chat_slug=source_chat_slug,
            block_insert=block_insert,
        )
        self.show_pending_rewrite(preview)
        return preview

    def _sync_controls(self) -> None:
        has_pending = self._active_slug in self._records.pending_previews
        is_read_only = self._records.is_read_only(self._active_slug)
        self.query_one("#document-proposal-actions", Horizontal).display = (
            has_pending and self.document_view_status(self._active_slug) not in READ_ONLY_VIEW_STATUSES
        )
        close = self.query_one(f"#{DOCUMENT_CLOSE_BUTTON_ID}", Button)
        close.disabled = len(self._open_tabs) <= 1 or not self.active_document.closable or has_pending
        # Closing saves unsaved changes first: yellow while the active document has a save to make, blue when clean.
        # The shell's dirty state reaches this pane through set_save_enabled.
        close.set_class(self._save_enabled, "compact-action-warning")
        close.set_class(not self._save_enabled, "compact-action-primary")
        self.query_one(f"#{DOCUMENT_ADD_EXCERPT_ID}", Button).disabled = has_pending
        self.query_one(f"#{DOCUMENT_ADD_FILE_ID}", Button).disabled = has_pending or is_read_only
        self.query_one(f"#{DOCUMENT_SAVE_BUTTON_ID}", Button).disabled = has_pending or is_read_only or not self._save_enabled

    def _apply_editor_state(
        self,
        slug: str,
        *,
        reveal_location: tuple[int, int] | None = None,
    ) -> None:
        if slug not in self._document_registry or slug not in self._open_tabs:
            return
        editor = self._editor_for_slug(slug)
        fixture = self._document_registry[slug]
        preview = self._records.pending_previews.get(slug)
        preview_container = self._preview_container_for_slug(slug)
        preview_widget = self._preview_for_slug(slug)
        self._syncing_slugs.add(slug)
        try:
            if editor.text != fixture.content:
                editor.load_text(fixture.content)
            editor.read_only = self._records.is_read_only(slug)
            if preview is not None:
                editor.display = False
                preview_widget.update(render_review_document_rich(fixture.content, preview))
                preview_container.display = True
                preview_container.scroll_home(animate=False)
            else:
                preview_container.display = False
                editor.display = True
                preview_widget.update("")
            if preview is None and reveal_location is not None:
                editor.move_cursor(reveal_location, center=True)
                editor.scroll_cursor_visible(center=True, animate=False)
        finally:
            self._syncing_slugs.discard(slug)

    def _find_preview_by_patch_id(self, patch_id: str) -> tuple[str | None, PendingRewritePreview | None]:
        return self._records.find_preview(patch_id)

    def _make_pane(self, slug: str) -> TabPane:
        fixture = self._document_registry[slug]
        return TabPane(
            self._tab_label_for_slug(slug),
            SystemClipboardTextArea(
                fixture.content,
                language="markdown",
                theme="vscode_dark",
                soft_wrap=True,
                show_line_numbers=True,
                id=f"document-editor-{slug}",
                classes="document-editor",
            ),
            VerticalScroll(
                Static("", id=f"document-preview-{slug}", classes="document-preview", markup=False),
                id=f"document-preview-container-{slug}",
                classes="document-preview-container",
            ),
            id=slug,
        )

    def _preview_container_for_slug(self, slug: str) -> VerticalScroll:
        return self.query_one(f"#document-preview-container-{slug}", VerticalScroll)

    def _preview_for_slug(self, slug: str) -> Static:
        return self.query_one(f"#document-preview-{slug}", Static)

    def _sync_tab_label(self, slug: str) -> None:
        if slug not in self._open_tabs or slug not in self._document_registry:
            return
        tabbed_content = self.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent)
        tab = tabbed_content.get_tab(slug)
        if tab is not None:
            tab.label = self._tab_label_for_slug(slug)
            tab.set_class(self._records.view_statuses.get(slug) == "trashed", "document-tab-trashed")
            tab.set_class(self._records.view_statuses.get(slug) == "source_deleted", "document-tab-deleted")

    def _tab_label_for_slug(self, slug: str) -> Content:
        return Content(self._document_registry[slug].title)


__all__ = [
    "CURRENT_DRAFT_SLUG",
    "DOCUMENT_ADD_EXCERPT_ID",
    "DEFAULT_DOCUMENT_FIXTURES",
    "DOCUMENT_ADD_FILE_ID",
    "DOCUMENT_CLOSE_BUTTON_ID",
    "DOCUMENT_FIXTURES",
    "DOCUMENT_PANE_COPY",
    "DOCUMENT_SAVE_BUTTON_ID",
    "DOCUMENT_TABBED_CONTENT_ID",
    "DocumentFixture",
    "DocumentFixtureSeed",
    "DocumentPane",
    "DocumentSelectionSnapshot",
    "PendingRewritePreview",
    "SystemClipboardTextArea",
    "apply_preview_to_content",
    "clean_generated_rewrite_text",
    "generated_text_insert_location",
    "insert_generated_text_at_range",
    "new_document_registry",
    "register_document_fixture",
    "render_review_document_rich",
    "render_review_document_text",
    "review_preview_start_location",
    "sentence_bounds",
]
