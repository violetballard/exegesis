"""A Rename Chat dialog belongs to its project: a project switch closes it without renaming anything."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import Input, OptionList

from exegesis_engine.api.notebook_metadata import load_shared_notebook
from exegesis_engine.storage.project_store import ProjectStore
from exegesis_textual.layout.modals import OpenProjectModal, RenameChatModal
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.layout.trust_modals import ProjectUnlockModal
from exegesis_textual.services import setup
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentials, ProjectCredentialStore
from exegesis_textual.workflow.mistral_chat import MistralChatBackend
from exegesis_textual.workflow.workflow_pane import WorkflowPane

PASSWORD = "synthetic-password"
STALE = "Stale project name"


class RenameChatProjectSwitchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp = Path(temporary.name)
        env = patch.dict(os.environ, {"EXEGESIS_TEXTUAL_SETTINGS_PATH": str(tmp / "settings.json"),
                                      "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.root = tmp / "projects"
        self.credentials = ProjectCredentialStore(InMemoryCredentialStore())
        self.stores = {}
        for slug in ("a-project", "b-project"):
            store = ProjectStore(self.root / slug, password=PASSWORD, recovery_key="synthetic-recovery")
            store.create_document("drafts/current_draft.md", slug + " content")
            self.stores[slug] = store
        self.remember("a-project")
        credentials_patch = patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=self.credentials)
        credentials_patch.start()
        self.addCleanup(credentials_patch.stop)
        for step in setup.STEPS:
            setup.complete_setup_step(step)
        setup.save_sharing_preference(False)

    def remember(self, slug):
        self.credentials.remember_verified(self.root / slug, ProjectCredentials(password=PASSWORD, remember=True), self.stores[slug].db)

    async def wait_for(self, pilot, predicate, what):
        for _ in range(300):
            await pilot.pause(0.05)
            if predicate():
                await pilot.pause()
                return
        self.fail(f"{what}: screen={type(pilot.app.screen).__name__}, stack={[type(s).__name__ for s in pilot.app.screen_stack]}")

    @staticmethod
    def titles(notebook):
        return sorted(str(row.get("title")) for row in (notebook or {}).get("chats", []))

    def saved_titles(self, app, slug):
        """Saved chat titles: from the open service for the active project, else read back from its closed store."""
        if app._current_project_slug == slug and app._engine_adapter.has_open_project:
            return self.titles(app._engine_adapter.service.load_project_notebook())
        return self.titles(load_shared_notebook(ProjectStore(self.root / slug, password=PASSWORD).db, prefer_confidential=False))

    async def open_rename(self, app, pilot):
        await self.wait_for(pilot, lambda: app._project_ready and app._current_project_slug == "a-project", "project A did not open")
        workflow = app.query_one(WorkflowPane)
        chat = await workflow.new_chat()
        await app._persist_notebook()
        await pilot.pause()
        workflow.request_chat_rename(chat.slug)
        await self.wait_for(pilot, lambda: isinstance(app.screen, RenameChatModal), "Rename Chat did not open")
        modal = app.screen
        modal.query_one("#chat-rename-name", Input).value = STALE
        return workflow, chat, modal

    async def assert_closed_without_rename(self, app, pilot, workflow, chat, modal, titles_a):
        await self.wait_for(pilot, lambda: app._project_ready and app._current_project_slug == "b-project"
                            and app.screen is app.default_screen, "project B did not become the active workspace")
        self.assertNotIn(modal, app.screen_stack, "the Rename Chat dialog of project A stayed open over project B")
        self.assertFalse(any(isinstance(screen, RenameChatModal) for screen in app.screen_stack))
        self.assertFalse(any(worker.group == "chat-rename" and not worker.is_finished for worker in workflow.workers))
        self.assertIsNone(workflow._rename_chat_modal)
        self.assertNotEqual(chat.title, STALE)
        self.assertNotIn(STALE, [c.title for c in workflow.chats.values()])
        self.assertEqual(self.saved_titles(app, "a-project"), titles_a)
        self.assertNotIn(STALE, self.saved_titles(app, "b-project"))
        self.assertIs(app.screen, app.default_screen)

    async def test_switch_with_remembered_access_closes_the_open_rename_dialog(self):
        self.remember("b-project")
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.root)
        async with app.run_test(size=(140, 52)) as pilot:
            workflow, chat, modal = await self.open_rename(app, pilot)
            titles_a = self.saved_titles(app, "a-project")
            app._request_project_switch("b-project", created=False, project_slug="b-project")
            await self.assert_closed_without_rename(app, pilot, workflow, chat, modal, titles_a)

    async def test_switch_through_the_unlock_form_closes_the_open_rename_dialog(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.root)
        async with app.run_test(size=(140, 52)) as pilot:
            workflow, chat, modal = await self.open_rename(app, pilot)
            titles_a = self.saved_titles(app, "a-project")
            app._request_project_switch("b-project", created=False, project_slug="b-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal), "project B did not ask for its password")
            self.assertIn(modal, app.screen_stack)
            app.screen.query_one("#project-password", Input).value = PASSWORD
            await pilot.press("enter")
            await self.assert_closed_without_rename(app, pilot, workflow, chat, modal, titles_a)

    async def test_switch_from_a_browser_opened_over_the_dialog_closes_it_once_uncovered(self):
        self.remember("b-project")
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.root)
        async with app.run_test(size=(140, 52)) as pilot:
            workflow, chat, modal = await self.open_rename(app, pilot)
            titles_a = self.saved_titles(app, "a-project")
            await app.action_open_project_browser()
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal), "the project browser did not open")
            browser = app.screen
            self.assertIn(modal, app.screen_stack)
            options = browser.query_one(OptionList)
            options.highlighted = [record.slug for record in browser._projects].index("b-project")
            await pilot.pause()
            await pilot.press("enter")
            await self.assert_closed_without_rename(app, pilot, workflow, chat, modal, titles_a)

    async def test_lock_leaves_no_rename_dialog_and_clears_the_reference(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.root)
        async with app.run_test(size=(140, 52)) as pilot:
            workflow, chat, modal = await self.open_rename(app, pilot)
            await pilot.press("ctrl+l")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project, "lock did not finish")
            self.assertFalse(any(isinstance(screen, RenameChatModal) for screen in app.screen_stack))
            self.assertIsNone(workflow._rename_chat_modal)

    async def test_a_second_rename_request_does_not_stack_another_dialog(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.root)
        async with app.run_test(size=(140, 52)) as pilot:
            workflow, chat, modal = await self.open_rename(app, pilot)
            workflow.request_chat_rename(chat.slug)
            await pilot.pause(0.3)
            self.assertEqual([screen for screen in app.screen_stack if isinstance(screen, RenameChatModal)], [modal])
            self.assertIs(workflow._rename_chat_modal, modal)

    async def test_cancelled_switch_leaves_the_rename_dialog_working(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.root)
        async with app.run_test(size=(140, 52)) as pilot:
            workflow, chat, modal = await self.open_rename(app, pilot)
            app._request_project_switch("b-project", created=False, project_slug="b-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal), "project B did not ask for its password")
            await pilot.press("escape")
            await self.wait_for(pilot, lambda: app.screen is modal, "the Rename Chat dialog did not return after cancel")
            self.assertEqual(app._current_project_slug, "a-project")
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: chat.title == STALE, "the rename did not apply in the unchanged project")
            self.assertIn(STALE, self.saved_titles(app, "a-project"))


class RenameChatModalDeferredCloseTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_covered_dialog_closes_only_once_it_is_on_top_again(self):
        from textual import events
        from textual.app import App
        from textual.screen import ModalScreen

        class Cover(ModalScreen[None]):
            pass

        app = App()
        async with app.run_test(size=(100, 30)) as pilot:
            results = []
            modal = RenameChatModal("Chat 2")
            await app.push_screen(modal, callback=results.append)
            cover = Cover()
            await app.push_screen(cover)
            await pilot.pause()
            modal.close_without_rename()
            # A resume delivered while another screen is on top must not pop that screen.
            modal.post_message(events.ScreenResume())
            await pilot.pause(0.2)
            self.assertIs(app.screen, cover)
            self.assertIn(modal, app.screen_stack)
            self.assertEqual(results, [])
            app.pop_screen()
            for _ in range(40):
                await pilot.pause(0.05)
                if modal not in app.screen_stack:
                    break
            self.assertNotIn(modal, app.screen_stack)
            self.assertIs(app.screen, app.default_screen)
            self.assertEqual(results, [None])

    async def test_an_uncovered_dialog_closes_at_once_with_no_name(self):
        from textual.app import App
        app = App()
        async with app.run_test(size=(100, 30)) as pilot:
            results = []
            modal = RenameChatModal("Chat 2")
            await app.push_screen(modal, callback=results.append)
            await pilot.pause()
            modal.query_one("#chat-rename-name", Input).value = STALE
            modal.close_without_rename()
            await pilot.pause(0.2)
            self.assertIs(app.screen, app.default_screen)
            self.assertEqual(results, [None])
            modal.close_without_rename()  # already closed: no effect
            await pilot.pause()
            self.assertEqual(results, [None])


if __name__ == "__main__":
    unittest.main()
