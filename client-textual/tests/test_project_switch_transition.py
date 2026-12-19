import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import OptionList, Input, Button
from exegesis_engine.storage.project_store import ProjectStore
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.layout.modals import OpenProjectModal
from exegesis_textual.layout.trust_modals import ProjectUnlockModal, ProjectRecoveryModal, ChangeProjectPasswordModal
from exegesis_textual.panes.document_pane import DocumentPane
from exegesis_textual.services import setup
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentials, ProjectCredentialStore, project_envelope_id
from exegesis_textual.workflow.mistral_chat import MistralChatBackend


class ProjectSwitchTransitionTests(unittest.IsolatedAsyncioTestCase):
    async def test_picker_stays_until_editor_ready_and_cancel_preserves_active_project(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json"),
            "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1",
        }):
            root = Path(tmp) / "projects"
            credentials = ProjectCredentialStore(InMemoryCredentialStore())
            for slug in ("a-project", "b-project"):
                store = ProjectStore(root / slug, password="synthetic-password", recovery_key="synthetic-recovery")
                store.create_document("drafts/current_draft.md", slug + " content")
                credentials.remember_verified(root / slug, ProjectCredentials(password="synthetic-password", remember=True), store.db)
            for step in setup.STEPS:
                setup.complete_setup_step(step)
            setup.save_sharing_preference(False)
            app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=root)
            with patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=credentials):
                async with app.run_test(size=(120, 52)) as pilot:
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if app._project_ready:
                            break
                    self.assertTrue(app._project_ready)
                    self.assertEqual(app._current_project_slug, "a-project")
                    initial_access = app._unlocked_project_access
                    self.assertFalse(hasattr(initial_access[1], "password"))
                    self.assertFalse(hasattr(initial_access[1], "recovery_key"))
                    adapter = app._engine_adapter
                    project_id = adapter.project_id()
                    with self.assertRaisesRegex(PermissionError, "trusted confirmation"):
                        adapter.change_unlocked_project_password(project_id, "synthetic-refused")
                    with adapter.confirmation_context(True, "button", "button"):
                        with self.assertRaisesRegex(PermissionError, "unlocked project changed"):
                            adapter.change_unlocked_project_password("different-project", "synthetic-refused")
                    await app.action_open_project_browser()
                    await pilot.pause()
                    browser = app.screen
                    self.assertFalse(browser.query_one("#project-picker-password", Button).disabled)
                    await pilot.click("#project-picker-password")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ChangeProjectPasswordModal)
                    self.assertFalse(list(app.screen.query("#project-current-password")))
                    await pilot.press("escape")
                    self.assertIs(app.screen, browser)
                    await pilot.click("#project-picker-password")
                    await pilot.pause()
                    app.screen.query_one("#project-password", Input).value = "changed-password"
                    await pilot.press("enter")
                    app.screen.query_one("#project-password-confirm", Input).value = "changed-password"
                    await pilot.press("enter")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if app._unlocked_project_access is not initial_access and not browser._opening:
                            break
                    self.assertIsNot(app._unlocked_project_access, initial_access)
                    self.assertFalse(hasattr(app._unlocked_project_access[1], "password"))
                    self.assertIsNone(credentials.remembered(root / "a-project"))
                    db = app._engine_adapter.service._project_store.db
                    self.assertFalse(db.verify_password("synthetic-password"))
                    self.assertTrue(db.verify_password("changed-password"))
                    self.assertTrue(db.verify_recovery_key("synthetic-recovery"))
                    await pilot.click("#project-picker-open")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if app.screen is not browser and app._project_ready:
                            break
                    self.assertIs(app.screen, app.default_screen)
                    self.assertIs(app._engine_adapter, adapter)
                    self.assertIs(app._engine_adapter.project_database, db)
                    self.assertEqual(app._current_project_slug, "a-project")
                    await app.action_open_project_browser()
                    await pilot.pause()
                    browser = app.screen
                    browser.query_one(OptionList).highlighted = 1
                    await pilot.pause()
                    self.assertTrue(browser.query_one("#project-picker-password", Button).disabled)
                    await pilot.click("#project-picker-cancel")
                    entered, release, resetting, finish = (asyncio.Event() for _ in range(4))
                    original_open = app._open_project_interactively
                    original_reset = DocumentPane.reset_for_project

                    async def delayed_open(*args, **kwargs):
                        entered.set()
                        await release.wait()
                        return await original_open(*args, **kwargs)

                    async def delayed_reset(pane):
                        resetting.set()
                        await finish.wait()
                        await original_reset(pane)

                    with patch.object(app, "_open_project_interactively", side_effect=delayed_open), patch.object(DocumentPane, "reset_for_project", delayed_reset):
                        await app.action_open_project_browser()
                        await pilot.pause()
                        browser = app.screen
                        browser.query_one(OptionList).highlighted = 1
                        await pilot.press("enter")
                        await asyncio.wait_for(entered.wait(), 5)
                        self.assertIs(app.screen, browser)
                        self.assertEqual(app._current_project_slug, "a-project")
                        release.set()
                        await asyncio.wait_for(resetting.wait(), 5)
                        self.assertIs(app.screen, browser)
                        self.assertFalse(app._project_ready)
                        finish.set()
                        for _ in range(100):
                            await pilot.pause(0.05)
                            if app.screen is not browser:
                                break
                    self.assertIsNot(app.screen, browser)
                    self.assertTrue(app._project_ready)
                    self.assertEqual(app._current_project_slug, "b-project")
                    pane = app.query_one(DocumentPane)
                    self.assertEqual(pane._editor_for_slug(pane.active_document.slug).text, "b-project content")
                    credentials.store.delete_secret(project_envelope_id(root / "a-project"))
                    await app.action_open_project_browser()
                    await pilot.pause()
                    browser = app.screen
                    browser.query_one(OptionList).highlighted = 0
                    await pilot.click("#project-picker-open")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if isinstance(app.screen, ProjectUnlockModal):
                            break
                    self.assertIsInstance(app.screen, ProjectUnlockModal)
                    self.assertFalse(list(app.screen.query("#project-recovery")))
                    self.assertEqual(app.screen.query_one("#trust-forgot", Button).variant, "error")
                    await pilot.click("#trust-forgot")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ProjectRecoveryModal)
                    await pilot.click("#trust-cancel")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ProjectUnlockModal)
                    await pilot.press("escape")
                    await pilot.pause()
                    self.assertIs(app.screen, browser)
                    self.assertFalse(browser._opening)
                    self.assertIs(app.focused, browser.query_one(OptionList))
                    self.assertEqual(app._current_project_slug, "b-project")
                    self.assertTrue(app._project_ready)
                    await pilot.click("#project-picker-open")
                    await pilot.pause()
                    await pilot.click("#trust-forgot")
                    await pilot.pause()
                    app.screen.query_one("#project-recovery", Input).value = "wrong-key"
                    await pilot.press("enter")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if isinstance(app.screen, ProjectRecoveryModal) and "could not" in app.screen.message_text:
                            break
                    self.assertIsInstance(app.screen, ProjectRecoveryModal)
                    self.assertIn("could not", app.screen.message_text)
                    self.assertEqual(app._current_project_slug, "b-project")
                    app.screen.query_one("#project-recovery", Input).value = "synthetic-recovery"
                    await pilot.press("enter")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if isinstance(app.screen, ChangeProjectPasswordModal):
                            break
                    self.assertIsInstance(app.screen, ChangeProjectPasswordModal)
                    await pilot.press("escape")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ProjectRecoveryModal)
                    self.assertTrue(ProjectStore(root / "a-project", password="changed-password").db.verify_password("changed-password"))
                    app.screen.query_one("#project-recovery", Input).value = "synthetic-recovery"
                    await pilot.press("enter")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if isinstance(app.screen, ChangeProjectPasswordModal):
                            break
                    self.assertIsInstance(app.screen, ChangeProjectPasswordModal)
                    selected_root = root / "a-project"
                    current_root = root / "b-project"
                    selected = ProjectStore(selected_root, password="changed-password")
                    selected.db.rewrap_password("changed-password", "synthetic-concurrent-password")
                    envelope = ".exegesis_trust.envelopes.json"
                    selected_envelope = (selected_root / envelope).read_bytes()
                    current_envelope = (current_root / envelope).read_bytes()
                    app.screen.query_one("#project-password", Input).value = "synthetic-stale-password"
                    await pilot.press("enter")
                    app.screen.query_one("#project-password-confirm", Input).value = "synthetic-stale-password"
                    await pilot.press("enter")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if not isinstance(app.screen, ChangeProjectPasswordModal):
                            break
                    self.assertEqual((selected_root / envelope).read_bytes(), selected_envelope)
                    self.assertEqual((current_root / envelope).read_bytes(), current_envelope)
                    self.assertIsInstance(app.screen, ProjectRecoveryModal)
                    self.assertIn("could not be changed", app.screen.message_text)
                    self.assertEqual(app._current_project_slug, "b-project")
                    self.assertIsNone(credentials.remembered(selected_root))
                    await pilot.click("#trust-cancel")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ProjectUnlockModal)
                    await pilot.click("#trust-forgot")
                    await pilot.pause()
                    app.screen.query_one("#project-recovery", Input).value = "synthetic-recovery"
                    await pilot.press("enter")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if isinstance(app.screen, ChangeProjectPasswordModal):
                            break
                    app.screen.query_one("#project-password", Input).value = "recovered-password"
                    await pilot.press("enter")
                    app.screen.query_one("#project-password-confirm", Input).value = "recovered-password"
                    app.screen.query_one("#project-remember").value = True
                    await pilot.press("enter")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if app.screen is not browser and app._current_project_slug == "a-project":
                            break
                    self.assertEqual(app._current_project_slug, "a-project")
                    self.assertTrue(app._project_ready)
                    self.assertEqual(credentials.remembered(root / "a-project").password, "recovered-password")
                    db = app._engine_adapter.service._project_store.db
                    self.assertFalse(db.verify_password("changed-password"))
                    self.assertFalse(db.verify_password("synthetic-concurrent-password"))
                    self.assertTrue(db.verify_recovery_key("synthetic-recovery"))
                    self.assertEqual(db.read_document("drafts/current_draft.md"), "a-project content")
