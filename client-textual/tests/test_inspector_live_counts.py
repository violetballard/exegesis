from __future__ import annotations

import unittest
from unittest.mock import Mock

from textual.app import App
from textual.widgets import Markdown, Static, TextArea

from exegesis_textual.layout.inspector_controller import InspectorControllerMixin, InspectorSummarySource
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG, DocumentPane, new_document_registry
from exegesis_textual.panes.inspector_pane import InspectorPane


class InspectorEditApp(InspectorControllerMixin, App):
    on_document_pane_content_changed = QualShellApp.on_document_pane_content_changed

    def __init__(self, draft_content: str):
        super().__init__()
        self.document_registry = new_document_registry()
        self.document_registry[CURRENT_DRAFT_SLUG].content = draft_content
        self._dirty_document_slugs = set()
        self._unverified_proposal_document_slugs = set()
        self._document_id_by_slug = {CURRENT_DRAFT_SLUG: "drafts/current_draft.md"}
        self._mark_basket_sources = Mock()
        self._sync_save_controls = Mock()
        self._refresh_notebook_context_meter = Mock()

    def compose(self):
        yield DocumentPane(registry=self.document_registry)
        yield InspectorPane()

    def _current_project_is_confidential(self):
        return False

    def _is_saved_notebook_conversation_slug(self, slug):
        return False


class InspectorLiveCountsTests(unittest.IsolatedAsyncioTestCase):
    async def test_typing_refreshes_visible_words_tokens_excerpt_and_summary_source_without_focus_change(self):
        app = InspectorEditApp("One word.")
        fixture = app.document_registry[CURRENT_DRAFT_SLUG]
        async with app.run_test(size=(120, 60)) as pilot:
            app._show_document_subject(fixture)
            editor = app.query_one(TextArea)
            self.assertTrue(await pilot.click(editor))
            await pilot.press("end", "space", *"Three more words.")
            await pilot.pause()
            expected = "One word. Three more words."
            self.assertEqual(editor.text, expected)
            rendered = app.query_one("#inspector-markdown", Markdown).source
            self.assertIn("Words: **5**", rendered)
            self.assertIn(f"Tokens: **~{app._estimate_tokens(expected)}**", rendered)
            self.assertEqual(str(app.query_one("#inspector-excerpt-text", Static).content), expected)
            self.assertEqual(app._inspector_summary_source.content, expected)
            self.assertIs(app.focused, editor)
            self.assertIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)

    async def test_background_edit_preserves_basket_other_document_or_empty_inspector_context(self):
        for source in (None, InspectorSummarySource("Captured", "memo", "Captured text", is_excerpt=True),
                       InspectorSummarySource("Other", "memo", "Other text", "other-document")):
            with self.subTest(source=source):
                app = InspectorEditApp("Original text.")
                async with app.run_test(size=(120, 60)) as pilot:
                    app._show_subject("Selected elsewhere", "", (), "Preserved context", word_count=2)
                    app._inspector_summary_source = source
                    before = app.query_one("#inspector-markdown", Markdown).source
                    app.query_one(TextArea).load_text("A changed background document.")
                    await pilot.pause()
                    self.assertEqual(app.query_one("#inspector-markdown", Markdown).source, before)
                    self.assertEqual(str(app.query_one("#inspector-excerpt-text", Static).content), "Preserved context")
                    self.assertIs(app._inspector_summary_source, source)
