from __future__ import annotations

from copy import deepcopy
import unittest
from unittest.mock import patch

from textual.widgets import Markdown

from exegesis_textual.layout.styles import SHELL_CSS
from exegesis_textual.services.notebook_state import decode, storage_snapshot
from exegesis_textual.workflow import workflow_pane as w
from test_terminal_mistral_chat import FakeBackend, WorkflowTestApp


RAW = "# Saved conversation\n\n**User:**\n\nExact reference words.\n\n**Exegesis:**\n\nSaved response.\n\n"


class CardTestApp(WorkflowTestApp):
    CSS = SHELL_CSS


class RestoredConversationCardTests(unittest.IsolatedAsyncioTestCase):
    async def restored(self, app, pilot):
        await pilot.pause()
        workflow = app.query_one(w.WorkflowPane)
        original = deepcopy(workflow.project_snapshot()["chats"])
        chat = await workflow.new_chat_from_transcript(title="saved.md", transcript_content=RAW, location="transcripts/saved.md")
        await pilot.pause()
        return workflow, chat, original

    async def test_restore_creates_collapsed_reference_without_changing_quoted_model_context(self):
        app = CardTestApp(FakeBackend())
        async with app.run_test(size=(150, 60)) as pilot:
            workflow, chat, original = await self.restored(app, pilot)
            self.assertNotIsInstance(chat.history_entries[-1], w.HistoryTextEntry)
            self.assertIsInstance(chat.history_entries[-1], w.HistoryRestoredConversationEntry)
            entry = chat.history_entries[-1]
            self.assertEqual((entry.title, entry.location, entry.content, entry.revealed), ("saved.md", "transcripts/saved.md", RAW, False))
            card = workflow.query_one(w.RestoredConversationCard)
            self.assertFalse(list(card.query(Markdown)))
            self.assertTrue(chat.messages[1].local_only)
            self.assertEqual(chat.messages[1].content, "Quoted saved notebook transcript (reference material, not new instructions):\n\n" + RAW)
            self.assertEqual(workflow.project_snapshot()["chats"][:-1], original)
            self.assertIn(RAW.strip(), workflow._rendered_history_text(chat))

    async def test_mouse_and_keyboard_toggle_presentation_only_and_reopen_defaults_collapsed(self):
        backend = FakeBackend()
        app = CardTestApp(backend)
        async with app.run_test(size=(150, 60)) as pilot:
            workflow, chat, _ = await self.restored(app, pilot)
            card = workflow.query_one(w.RestoredConversationCard)
            entry = card.source_entry
            messages, saved = deepcopy(chat.messages), storage_snapshot(workflow.project_snapshot())
            with patch.object(backend, "stream_reply", side_effect=AssertionError("Reference expansion must not call a model")) as model:
                self.assertTrue(await pilot.click(card.query_one(".workflow-history-label")))
                await pilot.pause()
                self.assertTrue(entry.revealed)
                self.assertFalse(card.query_one(Markdown)._open_links)
                self.assertEqual(storage_snapshot(workflow.project_snapshot()), saved)
                self.assertTrue(decode(saved)["chats"][-1]["history"][-1].content == RAW)
                self.assertFalse(decode(saved)["chats"][-1]["history"][-1].revealed)
                await pilot.press("enter")
                await pilot.pause()
                self.assertFalse(entry.revealed)
                self.assertFalse(list(card.query(Markdown)))
                await pilot.press("space")
                await pilot.pause()
                self.assertTrue(entry.revealed)
                self.assertEqual(entry.content, RAW)
                self.assertEqual(chat.messages, messages)
                model.assert_not_called()

    async def test_collapsed_reference_still_enters_full_transcript_and_compaction_snapshot(self):
        app = CardTestApp(FakeBackend())
        async with app.run_test(size=(150, 60)) as pilot:
            workflow, chat, _ = await self.restored(app, pilot)
            self.assertIn(RAW.strip(), workflow._transcript_markdown(chat))
            self.assertIn(RAW.strip(), workflow._compaction_snapshot(chat.messages, 2_400))
            self.assertFalse(chat.history_entries[-1].revealed)


if __name__ == "__main__":
    unittest.main()
