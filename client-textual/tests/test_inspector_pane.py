from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import Mock

from textual.app import App, ComposeResult
from textual.geometry import Region
from textual.widgets import Button, Markdown, Static

from exegesis_textual.panes.inspector_pane import (
    INSPECTOR_EXCERPT_TEXT_ID,
    INSPECTOR_DOCUMENT_HISTORY_ID,
    INSPECTOR_RESTORE_CHAT_ID,
    INSPECTOR_SAVE_LONG_SUMMARY_ID,
    INSPECTOR_MARKDOWN_ID,
    INSPECTOR_SAVE_SHORT_SUMMARY_ID,
    INSPECTOR_SUMMARY_ACTIONS_ID,
    InspectorPane,
    default_inspector_markdown,
    render_inspector_markdown,
)


class InspectorPaneRenderTests(unittest.TestCase):
    def test_nested_folder_heading_preserves_literal_underscores(self) -> None:
        output = render_inspector_markdown("round_1", "Folder in memos.", ("Folder path: fieldwork/round_1",))
        self.assertEqual(output, "## round\\_1\n\nFolder in memos.\n\n- Folder path: fieldwork/round_1")
        self.assertFalse(output.startswith("## round_1\n"))

    def test_basket_source_states_use_sentence_case_without_changing_status_values(self) -> None:
        from exegesis_engine.state.models import BasketItem
        from exegesis_textual.layout.basket_controller import BasketControllerMixin
        from exegesis_textual.layout.inspector_controller import InspectorControllerMixin

        class Host(BasketControllerMixin, InspectorControllerMixin):
            _slug_for_document_id = Mock(return_value=None)
            _basket_entry_is_transcript = Mock(return_value=False)
            _current_project_is_confidential = Mock(return_value=False)
            _show_subject = Mock()
            document_registry: dict = {}

        host = Host()
        labels = {"current": "Current", "changed": "Changed", "trashed": "Trashed",
                  "restored": "Restored", "source_deleted": "Source deleted", "needs_review": "Needs review"}
        for kind in ("document", "excerpt"):
            for status, label in labels.items():
                with self.subTest(kind=kind, status=status):
                    item = BasketItem("captured", kind, "Memo", {
                        "document_id": "memos/source.md", "source_document_id": "memos/source.md",
                        "document_type": "memo", "source_document_type": "memo",
                        "content": "Captured text.", "selected_text": "Captured text.", "source_status": status,
                        "captured_at": "2026-10-08T18:00:00Z",
                    })
                    entry = host._basket_entry_from_engine_item(item)
                    self.assertFalse(any(bullet.startswith("Source status:") for bullet in entry.bullets))
                    # Old presentation bullets must not duplicate the new status line.
                    entry = replace(entry, bullets=(*entry.bullets, f"Source status: {status}"))
                    host._show_basket_subject(entry)
                    title, summary, bullets, _note = host._show_subject.call_args.args
                    self.assertIn(f"Source status: **{label}**", summary)
                    self.assertIn("Source file: **memos/source\\.md**", bullets)
                    self.assertIn("Captured at: **2026\\-10\\-08T18:00:00Z**", bullets)
                    self.assertFalse(any(bullet.startswith("Source status:") for bullet in bullets))
                    rendered = render_inspector_markdown(title, summary, bullets)
                    self.assertEqual(rendered.count("Source status:"), 1)
                    self.assertEqual(entry.source_status, status)
                    self.assertEqual(item.payload["source_status"], status)

    def test_renders_selection_type_word_count_and_token_count(self) -> None:
        output = render_inspector_markdown(
            "Excerpt",
            "Selected excerpt from current_draft.md.",
            ("Saved from the current document selection.",),
            selection_type="draft",
            word_count=11,
            token_count=42,
        )
        self.assertIn("Document type: **Draft**", output)
        self.assertIn("Words: **11**", output)
        self.assertIn("Tokens: **~42**", output)
        self.assertNotIn("### Excerpt", output)
        self.assertIn("Selected excerpt from current_draft.md.", output)
        self.assertIn("- Saved from the current document selection.", output)

    def test_renders_without_optional_metadata(self) -> None:
        output = render_inspector_markdown(
            "Document",
            "Primary manuscript for the project.",
            ("The document pane should feel centered around this file first.",),
        )
        self.assertNotIn("Document type:", output)
        self.assertNotIn("Tokens:", output)
        self.assertIn("Primary manuscript for the project.", output)
        self.assertIn("- The document pane should feel centered around this file first.", output)

    def test_renders_token_capacity_when_provided(self) -> None:
        output = render_inspector_markdown(
            "Main chat",
            "Chat state.",
            (),
            token_count=12,
            token_capacity=256 * 1024,
        )
        self.assertIn("Tokens: **~12 / 256k**", output)

    def test_renders_unknown_token_capacity(self) -> None:
        output = render_inspector_markdown("Main chat", "", (), token_count=12, token_capacity=0)
        self.assertIn("Tokens: **~12 / unknown limit**", output)

    def test_default_state_has_no_scaffold_explanation(self) -> None:
        output = default_inspector_markdown()
        self.assertIn("No selection.", output)
        self.assertNotIn("protocol", output.lower())
        self.assertNotIn("scaffold", output.lower())


class InspectorPaneBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_rapid_subject_updates_settle_complete_latest_metadata(self):
        from exegesis_textual.layout.styles import SHELL_CSS
        from scripts.ui_test_native_bulk_excerpts import wait_for_inspector_metadata
        class TestApp(App):
            CSS = SHELL_CSS
            def compose(self):
                yield InspectorPane()
        app = TestApp()
        async with app.run_test(size=(44, 80)) as pilot:
            await pilot.pause()
            inspector = app.query_one(InspectorPane)
            for index in range(24):
                inspector.show_subject(f"Subject{index}", "Source status: **Current**",
                    ("Source file: **memos/qa.md**", "Captured at: **fixture time**"), "Final excerpt",
                    selection_type="excerpt", word_count=index, token_count=index + 5, allow_summary_actions=True)
            await wait_for_inspector_metadata(inspector, pilot, "Subject23")
            svg = app.export_screenshot()
            for text in ("Subject23", "Words:", "23", "Source", "Captured", "Final"):
                self.assertIn(text, svg)

    async def test_restore_is_yellow_below_history_and_clears_with_subject(self):
        from exegesis_textual.layout.styles import SHELL_CSS
        messages = []
        class TestApp(App):
            CSS = SHELL_CSS
            def compose(self):
                yield InspectorPane()
            def on_inspector_pane_restore_chat_requested(self, message):
                messages.append(message.document_slug)
        app = TestApp()
        async with app.run_test(size=(80, 40)) as pilot:
            pane = app.query_one(InspectorPane)
            button = pane.query_one(f"#{INSPECTOR_RESTORE_CHAT_ID}", Button)
            self.assertFalse(button.display)
            for confidential in (False, True):
                pane.show_subject("Saved chat", "", (), "Excerpt", selection_type="transcript", allow_summary_actions=confidential)
                pane.set_restore_chat("saved-chat")
                await pilot.pause()
                self.assertTrue(button.display)
                self.assertEqual(button.label.plain, "Restore Chat")
                self.assertEqual(button.variant, "warning")
                self.assertEqual(button.region.height, 1)
                self.assertGreaterEqual(button.region.y, pane.query_one(f"#{INSPECTOR_DOCUMENT_HISTORY_ID}").region.bottom)
                lines = button.render_lines(Region(0, 0, button.region.width, button.region.height))
                self.assertEqual([i for i, line in enumerate(lines) if "Restore Chat" in line.text], [0])
                self.assertTrue(lines[0].text.startswith("\u258c") and lines[0].text.endswith("\u2590"))
                self.assertTrue(await pilot.click(button))
                await pilot.pause()
            self.assertEqual(messages, ["saved-chat", "saved-chat"])
            pane.show_subject("Memo", "", ())
            self.assertFalse(button.display)
            self.assertTrue(button.disabled)

    async def test_history_button_is_blue_below_summaries_and_has_canonical_action(self):
        from exegesis_textual.layout.shell import TOP_BUTTON_ACTIONS
        from exegesis_textual.layout.styles import SHELL_CSS
        from exegesis_textual.actions.registry import get_app_action_spec
        class TestApp(App):
            CSS = SHELL_CSS
            def compose(self):
                yield InspectorPane()
        app = TestApp()
        async with app.run_test(size=(80, 40)) as pilot:
            pane = app.query_one(InspectorPane)
            pane.show_subject("current_draft.md", "", (), "Excerpt", selection_type="draft", allow_summary_actions=True)
            await pilot.pause()
            button = pane.query_one(f"#{INSPECTOR_DOCUMENT_HISTORY_ID}", Button)
            self.assertEqual(button.label.plain, "Document History")
            self.assertEqual(button.variant, "primary")
            self.assertEqual(button.region.height, 1)
            lines = button.render_lines(Region(0, 0, button.region.width, button.region.height))
            self.assertEqual([i for i, line in enumerate(lines) if "Document History" in line.text], [0])
            self.assertGreaterEqual(button.region.y, pane.query_one(f"#{INSPECTOR_SAVE_LONG_SUMMARY_ID}").region.bottom)
            pane.show_subject("Folder", "", (), allow_summary_actions=False)
            await pilot.pause()
            self.assertTrue(button.display)
        self.assertEqual(TOP_BUTTON_ACTIONS[INSPECTOR_DOCUMENT_HISTORY_ID], "document_history")
        self.assertEqual(get_app_action_spec("document_history").id, "document_history")

    async def test_excerpt_text_is_static_and_summary_buttons_can_be_hidden(self) -> None:
        class TestApp(App[None]):
            def compose(self) -> ComposeResult:
                yield InspectorPane()

        app = TestApp()
        async with app.run_test() as pilot:
            inspector = app.query_one(InspectorPane)
            inspector.show_subject(
                "current_draft.md",
                "",
                (),
                "Actual excerpt text.",
                selection_type="draft",
                word_count=5,
                token_count=42,
                allow_summary_actions=False,
            )
            await pilot.pause()
            self.assertEqual(str(app.query_one(f"#{INSPECTOR_EXCERPT_TEXT_ID}", Static).render()), "Actual excerpt text.")
            self.assertFalse(app.query_one(f"#{INSPECTOR_SUMMARY_ACTIONS_ID}").display)
            self.assertTrue(app.query_one(f"#{INSPECTOR_SAVE_SHORT_SUMMARY_ID}").disabled)

    async def test_document_selection_can_show_summary_buttons(self) -> None:
        class TestApp(App[None]):
            def compose(self) -> ComposeResult:
                yield InspectorPane()

        app = TestApp()
        async with app.run_test() as pilot:
            inspector = app.query_one(InspectorPane)
            inspector.show_subject(
                "current_draft.md",
                "",
                (),
                "Document excerpt.",
                selection_type="draft",
                word_count=5,
                token_count=42,
                allow_summary_actions=True,
            )
            await pilot.pause()
            self.assertTrue(app.query_one(f"#{INSPECTOR_SUMMARY_ACTIONS_ID}").display)
            self.assertFalse(app.query_one(f"#{INSPECTOR_SAVE_SHORT_SUMMARY_ID}").disabled)

    async def test_inspector_markdown_does_not_auto_open_links(self) -> None:
        class TestApp(App[None]):
            def compose(self) -> ComposeResult:
                yield InspectorPane()

        app = TestApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            markdown = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}", Markdown)
            self.assertFalse(markdown._open_links)


if __name__ == "__main__":
    unittest.main()
