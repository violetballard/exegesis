from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from textual.widgets import TabbedContent, Static
from exegesis_textual.widgets import SystemClipboardInput as Input
from exegesis_textual.layout.modals import RenameChatModal
from exegesis_textual.workflow.workflow_pane import (
    WorkflowPane, PRIMARY_CHAT_SLUG, HistoryRewriteEntry, RewriteReviewHistoryCard,
)
from test_terminal_mistral_chat import ShellWorkflowTestApp, FakeBackend


class ChatRenameTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.enterContext(patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(root / "settings.json"),
            "EXEGESIS_TEXTUAL_PROJECTS_DIR": str(root / "projects"),
        }))

    async def test_double_click_routes_persistence_validation_and_main_guard(self):
        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test(size=(150, 80)) as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            tabs = workflow.query_one(TabbedContent)
            main = workflow.chats[PRIMARY_CHAT_SLUG]
            self.assertTrue(await pilot.click(tabs.get_tab(PRIMARY_CHAT_SLUG), times=2))
            await pilot.pause()
            self.assertNotIsInstance(app.screen, RenameChatModal)
            self.assertFalse(main.closable)
            self.assertTrue(await pilot.click("#workflow-new-chat"))
            await pilot.pause()
            chat = workflow.active_chat
            slug, original_title = chat.slug, chat.title
            chat.history_entries.append(HistoryRewriteEntry("rewrite-qa", "draft.md", "Revise", slug, "Original body", "Pending body"))
            workflow._render_chat(slug)
            await pilot.pause()
            self.assertTrue(await pilot.click(tabs.get_tab(slug), times=2))
            await pilot.pause()
            self.assertIsInstance(app.screen, RenameChatModal)
            self.assertEqual(app.focused.id, "chat-rename-name")
            app.screen.query_one(Input).value = " "
            await pilot.press("enter")
            self.assertIsInstance(app.screen, RenameChatModal)
            app.screen.query_one(Input).value = "Main Chat"
            await pilot.press("enter")
            self.assertIsInstance(app.screen, RenameChatModal)
            self.assertTrue(await pilot.click("#chat-rename-cancel"))
            await pilot.pause()
            self.assertEqual(chat.title, original_title)
            for route in ("shortcut", "toolbar", "palette"):
                workflow.focus_editor()
                await pilot.pause()
                if route == "shortcut":
                    await pilot.press("ctrl+shift+u")
                elif route == "toolbar":
                    self.assertTrue(await pilot.click("#top-update-item"))
                else:
                    from textual.command import CommandInput, CommandList
                    self.assertTrue(await pilot.click("#shell-footer-palette"))
                    await pilot.pause()
                    app.screen.query_one(CommandInput).value = "Update item"
                    for _ in range(100):
                        await pilot.pause(0.05)
                        options = app.screen.query_one(CommandList)
                        labels = [str(options.get_option_at_index(i).hit.text) for i in range(options.option_count)]
                        if any("Update item" in label for label in labels):
                            break
                    options.highlighted = next(i for i, label in enumerate(labels) if "Update item" in label)
                    await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, RenameChatModal, route)
                await pilot.press("escape")
                await pilot.pause()
            self.assertTrue(await pilot.click(tabs.get_tab(slug), times=2))
            await pilot.pause()
            app.screen.query_one(Input).value = "Abstract review"
            await pilot.press("enter")
            await pilot.pause(1)
            self.assertEqual(chat.title, "Abstract review")
            self.assertEqual(chat.slug, slug)
            self.assertEqual(chat.transcript_name, slug + ".md")
            self.assertEqual(tabs.get_tab(slug).label_text, chat.title)
            meta = workflow.query_one(RewriteReviewHistoryCard).query_one(".workflow-card-meta", Static)
            self.assertIn("From Abstract review", str(meta.render()))
            snapshot = app._engine_adapter.service.load_project_notebook()
            self.assertEqual(next(row["title"] for row in snapshot["chats"] if row["slug"] == slug), chat.title)
            self.assertIn("# Abstract review", workflow._transcript_markdown(chat))
            await workflow.reset_for_project(snapshot)
            await pilot.pause()
            self.assertEqual(workflow.active_chat.slug, slug)
            self.assertEqual(workflow.active_chat.title, "Abstract review")
            with patch.object(app, "_persist_notebook", AsyncMock(side_effect=OSError("test failure"))):
                workflow.request_chat_rename(slug)
                await pilot.pause()
                app.screen.query_one(Input).value = "Unsaved name"
                await pilot.press("enter")
                await pilot.pause()
            self.assertEqual(workflow.active_chat.title, "Abstract review")
            tabs.active = PRIMARY_CHAT_SLUG
            await pilot.pause()
            workflow.focus_editor()
            await pilot.press("ctrl+shift+u")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, RenameChatModal)
            self.assertFalse(workflow.chats[PRIMARY_CHAT_SLUG].closable)
            from exegesis_textual.panes.document_pane import DocumentPane
            app.query_one(DocumentPane).focus_editor()
            await pilot.pause()
            self.assertEqual(app._item_update_context, "project")

    def test_main_proposal_uses_readable_name_not_slug(self):
        from exegesis_textual.workflow.workflow_pane import chat_display_name
        self.assertEqual(chat_display_name(PRIMARY_CHAT_SLUG), "Main Chat")
