"""The primary Notebook chat is named "Main Chat" wherever its name is shown."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from exegesis_textual.services.notebook_state import encode
from exegesis_textual.workflow.models import PRIMARY_CHAT_SLUG, _default_workflow_chats, chat_display_name
from exegesis_textual.workflow.workflow_pane import WorkflowPane
from test_terminal_mistral_chat import FakeBackend, ShellWorkflowTestApp

NAME = "Main Chat"


class MainChatCopyTests(unittest.IsolatedAsyncioTestCase):
    def test_default_chat_and_attribution_use_one_name(self) -> None:
        self.assertEqual(_default_workflow_chats()[PRIMARY_CHAT_SLUG].title, NAME)
        self.assertEqual(chat_display_name(PRIMARY_CHAT_SLUG, "anything"), NAME)

    async def test_shell_shows_main_chat_in_title_inspector_transcript_and_close_refusal(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend())
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test(size=(160, 64)) as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            chat = workflow.active_chat
            self.assertEqual(chat.slug, PRIMARY_CHAT_SLUG)
            self.assertEqual(chat.title, NAME)
            self.assertEqual(workflow._chat_display_name(chat.slug), NAME)
            self.assertTrue(workflow._transcript_markdown(chat).startswith(f"# {NAME}\n"))
            with patch.object(app, "_show_subject") as subject:
                app._show_chat_subject(chat)
            self.assertEqual(subject.call_args.args[0], NAME)
            result = await app.dispatch_app_action("close_chat", source="button")
            self.assertEqual((result.status, result.message), ("refused", f"{NAME} stays open as the anchor notebook chat."))

    async def test_a_saved_notebook_without_the_primary_chat_restores_it_as_main_chat(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend())
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test(size=(160, 64)) as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            rows = [{"slug": "chat-renamed", "title": "Field notes", "messages": encode([]), "history": encode([]), "command_history": []}]
            await workflow.reset_for_project({"version": 1, "active_slug": PRIMARY_CHAT_SLUG, "composer_draft": "", "chats": rows})
            await pilot.pause()
            self.assertEqual(workflow.active_chat.slug, PRIMARY_CHAT_SLUG)
            self.assertEqual(workflow.active_chat.title, NAME)
            self.assertEqual(workflow._chats["chat-renamed"].title, "Field notes")
            self.assertEqual([row["title"] for row in workflow.project_snapshot()["chats"]], [NAME, "Field notes"])

    async def test_a_notebook_saved_with_the_old_spelling_restores_main_chat_and_keeps_other_titles(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend())
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test(size=(160, 64)) as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)

            async def restore(primary_title):
                rows = [{"slug": slug, "title": title, "messages": encode([]), "history": encode([]), "command_history": []}
                        for slug, title in ((PRIMARY_CHAT_SLUG, primary_title), ("chat-renamed", "Main chat"))]
                await workflow.reset_for_project({"version": 1, "active_slug": PRIMARY_CHAT_SLUG, "composer_draft": "", "chats": rows})
                await pilot.pause()
                return [row["title"] for row in workflow.project_snapshot()["chats"]]

            # Only the exact title earlier builds saved for the primary chat is replaced.
            self.assertEqual(await restore("Main chat"), [NAME, "Main chat"])
            self.assertEqual(workflow.active_chat.title, NAME)
            # Any other saved title is kept as saved, on the primary chat and on other chats.
            self.assertEqual(await restore("Saved synthetic notebook"), ["Saved synthetic notebook", "Main chat"])
            self.assertEqual(await restore("main chat"), ["main chat", "Main chat"])


if __name__ == "__main__":
    unittest.main()
