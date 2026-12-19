from copy import deepcopy
import unittest
from unittest.mock import patch

from textual.widgets import Markdown

from exegesis_textual.layout.styles import SHELL_CSS
from exegesis_textual.services.notebook_state import storage_snapshot
from exegesis_textual.workflow import workflow_pane as w
from exegesis_textual.workflow.mistral_chat import ChatMessage
from test_terminal_mistral_chat import FakeBackend, WorkflowTestApp


SUMMARY = "Notebook context compacted. Raw history is still saved in `Transcripts/Compacted Conversations/saved.md`.\n\nRecent useful context snapshot:\n\nExact saved excerpt.\n\n"


class CardTestApp(WorkflowTestApp):
    CSS = SHELL_CSS


class CompactedContextCardTests(unittest.IsolatedAsyncioTestCase):
    async def setup_card(self, app, pilot, *, automatic=False, summary=SUMMARY):
        await pilot.pause()
        workflow = app.query_one(w.WorkflowPane)
        chat = workflow.active_chat
        chat.messages = [ChatMessage("system", "Compacted notebook context:\n" + summary, local_only=True)]
        chat.history_entries = [w.HistoryStatusEntry(summary), w.HistoryCompactionEntry(
            "saved.md", "transcripts/Compacted Conversations/saved.md", chat.slug, 3, 100, 50, 0.5, automatic)]
        before = deepcopy(workflow.project_snapshot())
        rendered = workflow._rendered_history_text(chat)
        workflow._render_chat(chat.slug)
        await pilot.pause()
        return workflow, chat, before, rendered

    async def test_existing_summary_and_metadata_render_as_one_collapsed_card(self):
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                app = CardTestApp(FakeBackend())
                async with app.run_test(size=(150, 60)) as pilot:
                    workflow, chat, before, rendered = await self.setup_card(app, pilot, automatic=automatic)
                    self.assertFalse(list(workflow.query(w.HistoryMarkdownEntry)))
                    cards = list(workflow.query(w.CompactionHistoryCard))
                    self.assertEqual(len(cards), 1)
                    self.assertFalse(cards[0].details_revealed)
                    self.assertFalse(list(cards[0].query(Markdown)))
                    self.assertLessEqual(cards[0].region.height, 3)
                    self.assertEqual(workflow.project_snapshot(), before)
                    self.assertEqual(workflow._rendered_history_text(chat), rendered)
                    self.assertIn(SUMMARY.strip(), rendered)
                    self.assertTrue(chat.messages[0].local_only)

    async def test_expansion_is_transient_and_survives_rerender_not_project_reopen(self):
        backend = FakeBackend()
        app = CardTestApp(backend)
        async with app.run_test(size=(150, 60)) as pilot:
            workflow, chat, before, rendered = await self.setup_card(app, pilot)
            saved = storage_snapshot(before)
            with patch.object(backend, "stream_reply", side_effect=AssertionError("Expansion must remain local")) as model:
                card = workflow.query_one(w.CompactionHistoryCard)
                self.assertTrue(await pilot.click(card.query_one(".workflow-history-label")))
                await pilot.pause()
                self.assertTrue(card.details_revealed)
                self.assertEqual(card.query_one(Markdown).source, SUMMARY.rstrip())
                self.assertFalse(card.query_one(Markdown)._open_links)
                self.assertEqual(storage_snapshot(workflow.project_snapshot()), saved)
                workflow._render_chat(chat.slug)
                await pilot.pause()
                card = workflow.query_one(w.CompactionHistoryCard)
                self.assertTrue(card.details_revealed)
                card.focus()
                await pilot.press("enter")
                await pilot.pause()
                self.assertFalse(card.details_revealed)
                await pilot.press("space")
                await pilot.pause()
                self.assertTrue(card.details_revealed)
                self.assertEqual(workflow._rendered_history_text(chat), rendered)
                await workflow.reset_for_project(saved)
                await pilot.pause()
                self.assertFalse(workflow.query_one(w.CompactionHistoryCard).details_revealed)
                self.assertEqual(storage_snapshot(workflow.project_snapshot()), saved)
                model.assert_not_called()

    async def test_unrelated_status_before_compaction_metadata_is_not_hidden(self):
        app = CardTestApp(FakeBackend())
        async with app.run_test(size=(150, 60)) as pilot:
            workflow, _, before, _ = await self.setup_card(app, pilot, summary="An unrelated notice.")
            self.assertEqual(len(list(workflow.query(w.HistoryMarkdownEntry))), 1)
            self.assertEqual(workflow.project_snapshot(), before)

    async def test_space_from_scrolled_details_keeps_the_collapsed_card_visible(self):
        app = CardTestApp(FakeBackend())
        async with app.run_test(size=(150, 30)) as pilot:
            workflow, chat, before, _ = await self.setup_card(app, pilot, summary=SUMMARY + "\n\nLong retained paragraph." * 35)
            card = workflow.query_one(w.CompactionHistoryCard)
            self.assertTrue(await pilot.click(card.query_one(".workflow-history-label")))
            await pilot.pause()
            viewport = workflow._history_for_slug(chat.slug)
            self.assertGreater(viewport.max_scroll_y, 0)
            viewport.scroll_end(animate=False)
            await pilot.pause()
            self.assertGreater(viewport.scroll_offset.y, 0)
            self.assertTrue(card.has_focus)
            await pilot.press("space")
            await pilot.pause()
            self.assertFalse(card.details_revealed)
            self.assertFalse(list(card.query(Markdown)))
            self.assertEqual((viewport.max_scroll_y, viewport.scroll_offset.y), (0, 0))
            self.assertLessEqual(card.region.height, 3)
            self.assertTrue(card.has_focus)
            self.assertEqual(workflow.project_snapshot(), before)


if __name__ == "__main__":
    unittest.main()
