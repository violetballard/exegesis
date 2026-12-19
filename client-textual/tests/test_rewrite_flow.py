from __future__ import annotations

import unittest

from exegesis_textual.panes.document_pane import (
    PendingRewritePreview,
    apply_preview_to_content,
    clean_generated_rewrite_text,
    render_review_document_rich,
    render_review_document_text,
    review_preview_start_location,
)
from exegesis_textual.workflow.rewrite_adapter import MockRewriteSessionAdapter


class RewriteFlowTests(unittest.TestCase):
    def test_mock_rewrite_adapter_creates_patch_from_selection(self) -> None:
        adapter = MockRewriteSessionAdapter()
        adapter.set_selection(
            document_id="current-draft",
            start=5,
            end=16,
            selected_text="first draft",
        )
        proposal = adapter.revise_selection(
            document_id="current-draft",
            instruction_text="tighten this phrase",
            source_chat_slug="chat-main",
        )
        self.assertEqual(proposal.document_id, "current-draft")
        self.assertEqual(proposal.target_range, (5, 16))
        self.assertEqual(proposal.original_text, "first draft")
        self.assertNotEqual(proposal.proposed_text, proposal.original_text)

    def test_rewrite_protocol_declares_the_keywords_the_engine_backed_adapter_accepts(self) -> None:
        import inspect

        from exegesis_textual.engine_adapter import ShellEngineRewriteAdapter
        from exegesis_textual.workflow.rewrite_adapter import RewriteSessionAdapter

        for name in ("set_selection", "revise_selection", "apply_patch", "reject_patch"):
            with self.subTest(method=name):
                live = inspect.signature(getattr(ShellEngineRewriteAdapter, name)).parameters
                for implementation in (RewriteSessionAdapter, MockRewriteSessionAdapter):
                    declared = inspect.signature(getattr(implementation, name)).parameters
                    self.assertEqual(list(declared), list(live), implementation.__name__)
                    for parameter, spec in live.items():
                        self.assertEqual(declared[parameter].kind, spec.kind, (implementation.__name__, parameter))
                        self.assertEqual(declared[parameter].default, spec.default, (implementation.__name__, parameter))

    def test_mock_rewrite_adapter_accepts_generation_and_confirmation_keywords(self) -> None:
        adapter = MockRewriteSessionAdapter()
        adapter.set_selection(document_id="current-draft", start=0, end=5, selected_text="alpha")
        applied = adapter.revise_selection(
            document_id="current-draft",
            instruction_text="expand this",
            source_chat_slug="chat-main",
            generation={"model_id": "fixture-model"},
        )
        rejected = adapter.revise_selection(
            document_id="current-draft",
            instruction_text="clarify this",
            source_chat_slug="chat-main",
        )
        update = adapter.apply_patch(applied.patch_id, confirm=True, source="user_ui", confirmation_source="user_ui")
        self.assertEqual(update.patch_id, applied.patch_id)
        self.assertIs(adapter.reject_patch(rejected.patch_id, confirm=True, source="user_ui"), rejected)

    def test_render_review_document_text_replaces_selected_span_with_review_block(self) -> None:
        content = "alpha bravo charlie delta"
        preview = PendingRewritePreview(
            patch_id="patch-1",
            document_slug="current-draft",
            target_range=(6, 13),
            original_text="bravo c",
            proposed_text="better text",
            instruction_text="tighten this phrase",
            source_chat_slug="chat-main",
        )
        rendered = render_review_document_text(content, preview)
        self.assertIn("Revision Proposal", rendered)
        self.assertIn("Original", rendered)
        self.assertIn("Original\nbravo c\n", rendered)
        self.assertIn("Proposed", rendered)
        self.assertIn("alpha better textharlie delta", rendered)
        self.assertNotIn("Instruction:", rendered)

    def test_render_review_document_rich_styles_original_and_proposed_lines(self) -> None:
        content = "alpha bravo charlie delta"
        preview = PendingRewritePreview(
            patch_id="patch-1",
            document_slug="current-draft",
            target_range=(6, 13),
            original_text="bravo c",
            proposed_text="better text",
            instruction_text="tighten this phrase",
            source_chat_slug="chat-main",
        )

        rendered = render_review_document_rich(content, preview)

        self.assertIn("bravo c", rendered.plain)
        self.assertIn("better text", rendered.plain)
        self.assertNotIn("tighten this phrase", rendered.plain)
        self.assertTrue(any(span.style == "white on #14532d" for span in rendered.spans))
        self.assertTrue(any(span.style == "white on #7f1d1d" for span in rendered.spans))

    def test_clean_generated_rewrite_text_removes_proposal_scaffolding(self) -> None:
        document_text = "# Existing Heading\n\nBody"
        generated_text = """Revision Proposal

Instruction: tighten this section

Original
Old text

Proposed
Existing Heading

New text
"""

        self.assertEqual(clean_generated_rewrite_text(document_text, generated_text), "New text")

    def test_clean_generated_rewrite_text_removes_markdown_preamble_and_duplicate_header(self) -> None:
        document_text = "# Paper\n\n## Abstract\n\nOld abstract."
        generated_text = """The following is the rewrite in Markdown:

## Abstract

New abstract.
"""

        self.assertEqual(clean_generated_rewrite_text(document_text, generated_text), "New abstract.")

    def test_clean_generated_rewrite_text_removes_fence_beneath_content_label(self) -> None:
        document_text = "# Paper\n\n## Abstract\n\nOld abstract."
        generated_text = """Proposed revision:
```markdown
## Abstract

New abstract.
```
"""

        self.assertEqual(clean_generated_rewrite_text(document_text, generated_text), "New abstract.")

    def test_clean_generated_rewrite_text_removes_label_wrapped_in_spaced_emphasis(self) -> None:
        document_text = "# Paper\n\nOld text."
        generated_text = "** _Proposed rewrite:_ **\nNew text.\n"

        self.assertEqual(clean_generated_rewrite_text(document_text, generated_text), "New text.")

    def test_apply_preview_to_content_swaps_in_proposed_text(self) -> None:
        content = "alpha bravo charlie delta"
        preview = PendingRewritePreview(
            patch_id="patch-1",
            document_slug="current-draft",
            target_range=(6, 19),
            original_text="bravo charlie",
            proposed_text="revised section",
            instruction_text="rewrite",
            source_chat_slug="chat-main",
        )
        self.assertEqual(apply_preview_to_content(content, preview), "alpha revised section delta")

    def test_inline_preview_matches_applied_document_without_decorative_lines(self) -> None:
        for content, target, proposal, is_draft, block_insert, expected in (
            ("# Draft\n\nExisting body.\n", (8, 8), "First sentence.\n\nSecond paragraph.", True, True,
             "# Draft\n\nFirst sentence.\n\nSecond paragraph.\n\nExisting body.\n"),
            ("Before old text after.\n\n", (7, 15), "new text", False, False, "Before new text after.\n\n"),
            ("", (0, 0), "\n  First line\n\tSecond line\n", True, False, "  First line\n\tSecond line"),
        ):
            with self.subTest(content=content):
                preview = PendingRewritePreview(
                    "draft-test" if is_draft else "patch-test", "current-draft", target,
                    content[slice(*target)], proposal, "", "chat-main", block_insert,
                )
                rendered = render_review_document_rich(content, preview)
                self.assertEqual(apply_preview_to_content(content, preview), expected)
                highlighted = "".join(rendered.plain[span.start:span.end] for span in rendered.spans
                                      if span.style == "white on #7f1d1d")
                self.assertEqual(highlighted, proposal.strip("\n"))
                label = "Draft Proposal" if is_draft else "Revision Proposal"
                before, _, review = rendered.plain.partition(f"┌─ {label}\n")
                if not is_draft:
                    review = review.split("│ Proposed\n", 1)[1]
                proposed_context, _, after = review.partition(f"└─ End {label}")
                self.assertEqual(before + proposed_context + after.removeprefix("\n"),
                                 expected if expected.endswith("\n") else expected + "\n")

    def test_review_preview_start_location_targets_review_block(self) -> None:
        content = "\n".join(f"line {index}" for index in range(30))
        start = content.index("line 20")
        preview = PendingRewritePreview(
            patch_id="patch-1",
            document_slug="current-draft",
            target_range=(start, start + len("line 20")),
            original_text="line 20",
            proposed_text="line twenty",
            instruction_text="rewrite",
            source_chat_slug="chat-main",
        )
        self.assertEqual(review_preview_start_location(content, preview), (21, 0))

    def test_document_pane_reexports_the_preview_helpers_unchanged(self) -> None:
        from exegesis_textual.panes import document_pane, document_preview

        for name in document_preview.__all__:
            with self.subTest(name=name):
                self.assertIs(getattr(document_pane, name), getattr(document_preview, name))


class RewriteSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_applied_rewrite_selects_replacement_without_stealing_notebook_focus(self):
        from textual.app import App, ComposeResult
        from textual.widgets import Input
        from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG, DOCUMENT_FIXTURES, DocumentPane

        class SelectionApp(App):
            def compose(self) -> ComposeResult:
                yield DocumentPane()
                yield Input(id="notebook-composer")

        fixture = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG]
        original = fixture.content
        content = "Before\n\nOriginal passage.\n\nAfter"
        start = content.index("Original passage.")
        replacement = "Shorter\npassage."
        try:
            fixture.content = content
            app = SelectionApp()
            async with app.run_test(size=(100, 35)) as pilot:
                pane = app.query_one(DocumentPane)
                composer = app.query_one("#notebook-composer", Input)
                composer.focus()
                preview = PendingRewritePreview(patch_id="rewrite-selection-qa", document_slug=CURRENT_DRAFT_SLUG,
                    target_range=(start, start + len("Original passage.")), original_text="Original passage.",
                    proposed_text=replacement, instruction_text="Make it shorter", source_chat_slug="chat-main")
                pane.show_pending_rewrite(preview)
                await pilot.pause()
                self.assertIs(pane.apply_pending_rewrite(preview.patch_id, focus_selection=False), preview)
                await pilot.pause()
                selection = pane.current_selection_snapshot()
                self.assertIsNotNone(selection)
                self.assertEqual(selection.selected_text, replacement)
                self.assertEqual((selection.start, selection.end), (start, start + len(replacement)))
                self.assertEqual(fixture.content, "Before\n\n" + replacement + "\n\nAfter")
                self.assertFalse(pane.has_pending_preview(CURRENT_DRAFT_SLUG))
                self.assertIs(app.focused, composer)
        finally:
            fixture.content = original


if __name__ == "__main__":
    unittest.main()
