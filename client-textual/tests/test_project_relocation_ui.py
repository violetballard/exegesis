import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from textual.widgets import Button
from exegesis_engine.storage.project_store import ProjectStore
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.panes.document_pane import DocumentPane
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentialStore, ProjectCredentials
from exegesis_textual.services.projects import textual_projects_dir
from exegesis_textual.services import setup
from exegesis_textual.workflow.mistral_chat import MistralChatBackend
from exegesis_textual.workflow.workflow_pane import WorkflowPane
from scripts.ui_test_history_model_switch import click_visible_control


class ProjectRelocationUITests(unittest.IsolatedAsyncioTestCase):
    async def wait_title(self, app, pilot, title):
        deadline = asyncio.get_running_loop().time() + 20
        while getattr(app.screen, "title_text", None) != title:
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("Expected relocation dialog did not appear: " + title)
            await pilot.pause(0.05)

    async def test_confirmation_cancel_failure_and_complete_move_preserve_all_projects(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json"), "EXEGESIS_TEXTUAL_PROJECTS_DIR": "",
            "EXEGESIS_HERMETIC_TESTS": "1", "EXEGESIS_TEST_RUNNER_ACTIVE": "1", "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0",
        }):
            source, target = (Path(tmp) / n for n in ("old", "new"))
            first = ProjectStore(source / "active", password="active-password", recovery_key="active-recovery")
            first.create_document("drafts/current_draft.md", "Active draft stays readable.")
            other = ProjectStore(source / "second", password="other-password", recovery_key="other-recovery")
            other.create_document("memos/kept.md", "Second project stays readable.")
            keyring = ProjectCredentialStore(InMemoryCredentialStore())
            keyring.remember_verified(source / "active", ProjectCredentials(password="active-password", remember=True), first.db)
            keyring.remember_verified(source / "second", ProjectCredentials(password="other-password", remember=True), other.db)
            archive = source / ".removed-projects" / "retained.bin"
            archive.parent.mkdir()
            archive.write_bytes(b"retained encrypted history")
            for step in setup.STEPS:
                setup.complete_setup_step(step)
            setup.save_sharing_preference(False)
            app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=source)
            with patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=keyring), patch.object(app, "_start_project_indexing") as indexing:
                async with app.run_test(size=(180, 80)) as pilot:
                    deadline = asyncio.get_running_loop().time() + 30
                    while not app._project_ready or len(app.screen_stack) != 1:
                        self.assertLess(asyncio.get_running_loop().time(), deadline)
                        await pilot.pause(0.05)
                    old_root = app._project_root
                    old_id = app._engine_adapter.service._project_store.project_id
                    access = app._unlocked_project_access[1]
                    indexing.reset_mock()
                    workflow = app.query_one(WorkflowPane)
                    self.assertTrue(await click_visible_control(pilot, lambda: app.query_one("#workflow-composer-input")))
                    await pilot.press(*"Unsent project-move note.")
                    notebook = workflow.project_snapshot()
                    tabs = tuple(app.query_one(DocumentPane)._open_tabs)
                    documents = app._engine_adapter.service._project_store.db.list_documents()
                    history = app._engine_adapter.service._project_store.get_document_history("drafts/current_draft.md")
                    app._handle_projects_directory_result(target)
                    await self.wait_title(app, pilot, "Move All Projects")
                    self.assertEqual(app.screen.query_one("#trust-move", Button).variant, "warning")
                    self.assertNotIn("Choose an empty folder", app.screen.message_text)
                    self.assertIn("Nothing is overwritten.", app.screen.message_text)
                    await pilot.click("#trust-cancel")
                    await app._projects_relocation_worker.wait()
                    self.assertEqual(app._project_root, old_root)
                    self.assertFalse(target.exists())
                    indexing.assert_not_called()
                    from exegesis_textual.services.project_relocation import tree_manifest
                    occupied = Path(tmp) / "occupied"
                    occupied.mkdir()
                    (occupied / "keep.txt").write_bytes(b"Existing destination remains intact.")
                    await app._persist_notebook()
                    original_files, destination_files = tree_manifest(source), tree_manifest(occupied)
                    active_store = app._engine_adapter.service._project_store
                    with patch.object(app._engine_adapter.service, "close", wraps=app._engine_adapter.service.close) as closed, patch("exegesis_textual.services.project_relocation.relocate_projects") as move:
                        app._handle_projects_directory_result(occupied)
                        await self.wait_title(app, pilot, "Move All Projects")
                        await pilot.click("#trust-move")
                        await app._projects_relocation_worker.wait()
                        self.assertEqual(app.screen.title_text, "Project Move Failed")
                        closed.assert_not_called()
                        move.assert_not_called()
                        indexing.assert_not_called()
                        self.assertIs(app._engine_adapter.service._project_store, active_store)
                        self.assertEqual(tree_manifest(source), original_files)
                        self.assertEqual(tree_manifest(occupied), destination_files)
                    await pilot.click("#trust-ok")
                    with patch.object(app, "_save_dirty_documents"), patch("exegesis_textual.layout.project_controller.save_textual_projects_dir") as save:
                        app._dirty_document_slugs.add("simulated-unsaved")
                        app._handle_projects_directory_result(target)
                        await self.wait_title(app, pilot, "Move All Projects")
                        await pilot.click("#trust-move")
                        await app._projects_relocation_worker.wait()
                        self.assertEqual(app.screen.title_text, "Project Move Failed")
                        self.assertTrue(source.exists())
                        self.assertFalse(target.exists())
                        self.assertIn("simulated-unsaved", app._dirty_document_slugs)
                        save.assert_not_called()
                    app._dirty_document_slugs.clear()
                    await pilot.click("#trust-ok")
                    app._handle_projects_directory_result(target)
                    await self.wait_title(app, pilot, "Move All Projects")
                    await pilot.click("#trust-move")
                    await app._projects_relocation_worker.wait()
                    self.assertFalse(source.exists())
                    self.assertEqual(app._projects_base_dir, target.resolve())
                    self.assertEqual(app._project_root, target.resolve() / old_root.name)
                    self.assertEqual(app._unlocked_project_access, (app._project_root, access))
                    self.assertEqual(app._engine_adapter.service._project_store.project_id, old_id)
                    self.assertTrue(app._engine_adapter.service._project_store.db.verify_password("active-password"))
                    self.assertTrue(app._engine_adapter.service._project_store.db.verify_recovery_key("active-recovery"))
                    self.assertEqual(app._engine_adapter.service._project_store.db.list_documents(), documents)
                    self.assertEqual(workflow.project_snapshot(), notebook)
                    self.assertEqual(tuple(app.query_one(DocumentPane)._open_tabs), tabs)
                    self.assertEqual(app._engine_adapter.service._project_store.get_document_history("drafts/current_draft.md"), history)
                    self.assertEqual(len(app._engine_adapter.service._project_store.db.get_audit_events("project.relocated")), 1)
                    self.assertEqual((target / ".removed-projects/retained.bin").read_bytes(), b"retained encrypted history")
                    reopened = ProjectStore(target / "second", password="other-password")
                    self.assertEqual(reopened.read_document("memos/kept.md")[1], "Second project stays readable.")
                    self.assertTrue(reopened.db.verify_recovery_key("other-recovery"))
                    self.assertEqual(keyring.remembered(target / "second").password, "other-password")
                    self.assertEqual(textual_projects_dir(), target.resolve())
                    self.assertEqual(json.loads((Path(tmp) / "settings.json").read_text())["projects_dir"], str(target.resolve()))

    async def test_failed_save_blocks_directory_picker(self):
        host = type("SaveFailureHost", (), {})()
        host._save_dirty_documents, host._dirty_document_slugs = Mock(), {"memo"}
        host._show_document_save_failure, host.push_screen = AsyncMock(), AsyncMock()
        self.assertFalse(await QualShellApp.action_change_projects_directory(host))
        host._show_document_save_failure.assert_awaited_once()
        host.push_screen.assert_not_called()
