"""Shell outcomes of "Move All Projects" for each way the folder mover can end.

The mover itself is replaced by a stand-in that copies the folder and calls the
shell's activate/persist callbacks the way relocate_projects does, so every
commit and rollback branch of the shell runs even where directory renames are
denied. The real mover's own fault handling is covered in test_project_relocation.
"""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from exegesis_engine.storage.project_store import ProjectStore
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.services import project_relocation, setup
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentialStore, ProjectCredentials
from exegesis_textual.workflow.mistral_chat import MistralChatBackend
from scripts.ui_test_history_model_switch import click_visible_control


class ProjectsMoveOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        environment = patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(tmp / "settings.json"), "EXEGESIS_TEXTUAL_PROJECTS_DIR": "",
            "EXEGESIS_HERMETIC_TESTS": "1", "EXEGESIS_TEST_RUNNER_ACTIVE": "1", "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.source, self.target = tmp / "old", tmp / "new"
        store = ProjectStore(self.source / "active", password="active-password", recovery_key="active-recovery")
        store.create_document("drafts/current_draft.md", "Active draft stays readable.")
        self.project_id = store.project_id
        self.keyring = ProjectCredentialStore(InMemoryCredentialStore())
        self.keyring.remember_verified(self.source / "active", ProjectCredentials(password="active-password", remember=True), store.db)
        for step in setup.STEPS:
            setup.complete_setup_step(step)
        setup.save_sharing_preference(False)

    async def wait_for(self, pilot, predicate, timeout=30):
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("Timed out waiting for the shell")
            await pilot.pause(0.05)

    async def run_move(self, mover, *, exercise, refresh_failure=False):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.source)
        with patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=self.keyring), \
                patch.object(app, "_start_project_indexing") as indexing:
            async with app.run_test(size=(180, 80)) as pilot:
                await self.wait_for(pilot, lambda: app._project_ready and len(app.screen_stack) == 1)
                self.old_root = app._project_root
                self.access = app._unlocked_project_access[1]
                indexing.reset_mock()
                refresh = (patch.object(app, "_refresh_project_names", side_effect=RuntimeError("synthetic refresh failure"))
                           if refresh_failure else contextlib.nullcontext())
                with patch.object(project_relocation, "relocate_projects", side_effect=mover) as moved, \
                        patch.object(app._engine_adapter.service, "_open_project_locked",
                            wraps=app._engine_adapter.service._open_project_locked) as opened, \
                        patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch, \
                        patch.object(app, "notify", wraps=app.notify) as notified, refresh:
                    app._handle_projects_directory_result(self.target)
                    await self.wait_for(pilot, lambda: getattr(app.screen, "title_text", None) == "Move All Projects")
                    self.assertTrue(await click_visible_control(pilot, lambda: app.screen.query_one("#trust-move")))
                    await self.wait_for(pilot, lambda: moved.called and not app._locking_project)
                    actions = [call for call in dispatch.await_args_list if call.args[0] == "change_projects_directory"]
                    self.assertEqual(len(actions), 1)
                    [confirmed] = actions
                    self.assertEqual(confirmed.kwargs, {"source": "button", "confirmed": True})
                    reviewed = confirmed.args[1]["_reviewed_projects_move"]
                    self.assertEqual((reviewed.source, reviewed.selected), (self.source.resolve(), self.target.resolve()))
                    await exercise(app, pilot, indexing=indexing, opened=opened, notified=notified)
        return app

    def copy_then(self, *steps):
        """A mover stand-in: copy the workspace, then run steps with (source, destination, activate, persist)."""
        def mover(source, destination, *, activate, persist, progress=lambda message: None):
            shutil.copytree(source, destination, symlinks=True)
            progress("Copying all projects and hidden project data...")
            result = None
            for step in steps:
                result = step(source, destination, activate, persist)
            return result
        return mover

    def store(self, app):
        return app._engine_adapter.service._project_store

    def saved_projects_dir(self):
        settings = Path(self._tmp.name) / "settings.json"
        return json.loads(settings.read_text()).get("projects_dir") if settings.exists() else None

    async def test_cancelled_move_leaves_the_unlocked_project_and_files_untouched(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.source)
        with patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=self.keyring), \
                patch.object(app, "_start_project_indexing"):
            async with app.run_test(size=(180, 80)) as pilot:
                await self.wait_for(pilot, lambda: app._project_ready and len(app.screen_stack) == 1)
                store = self.store(app)
                with patch.object(app._engine_adapter, "relocate_project_reopener") as reopen, \
                        patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                    app._handle_projects_directory_result(self.target)
                    await self.wait_for(pilot, lambda: getattr(app.screen, "title_text", None) == "Move All Projects")
                    self.assertTrue(await click_visible_control(pilot, lambda: app.screen.query_one("#trust-cancel")))
                    await app._projects_relocation_worker.wait()
                    self.assertFalse([call for call in dispatch.await_args_list if call.args[0] == "change_projects_directory"])
                reopen.assert_not_called()
                self.assertIs(self.store(app), store)
                self.assertEqual(store.project_id, self.project_id)
                self.assertEqual(store.db.get_audit_events("project.relocated"), [])
                self.assertIsNone(self.saved_projects_dir())
                self.assertTrue(self.source.is_dir())
                self.assertFalse(self.target.exists())

    async def test_move_confirmation_refuses_a_stale_workspace_and_a_caller_supplied_destination(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.source)
        with patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=self.keyring), \
                patch.object(app, "_start_project_indexing"):
            async with app.run_test(size=(180, 80)) as pilot:
                await self.wait_for(pilot, lambda: app._project_ready and len(app.screen_stack) == 1)
                store = self.store(app)
                with patch.object(project_relocation, "relocate_projects") as moved:
                    for source in ("button", "model"):
                        response = await app.dispatch_app_action("change_projects_directory",
                            {"destination": str(self.target)}, source=source, confirmed=True)
                        self.assertEqual(response.status, "refused")
                    app._handle_projects_directory_result(self.target)
                    await self.wait_for(pilot, lambda: getattr(app.screen, "title_text", None) == "Move All Projects")
                    access = app._unlocked_project_access
                    app._unlocked_project_access = (access[0], access[1])
                    try:
                        self.assertTrue(await click_visible_control(pilot, lambda: app.screen.query_one("#trust-move")))
                        await app._projects_relocation_worker.wait()
                    finally:
                        app._unlocked_project_access = access
                moved.assert_not_called()
                self.assertFalse(app._locking_project)
                self.assertIs(self.store(app), store)
                self.assertIsNone(self.saved_projects_dir())
                self.assertFalse(self.target.exists())

    async def test_committed_move_adopts_the_new_folder_and_reports_the_retained_copy(self):
        mover = self.copy_then(lambda s, d, activate, persist: activate(d), lambda s, d, activate, persist: persist(d),
                               lambda s, d, activate, persist: s)

        async def exercise(app, pilot, *, indexing, opened, notified):
            await app._projects_relocation_worker.wait()
            target = self.target.resolve()
            self.assertIs(app.screen, app.screen_stack[0])
            self.assertEqual(app._projects_base_dir, target)
            self.assertEqual(app._project_root, target / self.old_root.name)
            self.assertEqual(app._unlocked_project_access, (app._project_root, self.access))
            self.assertEqual(self.store(app).project_id, self.project_id)
            self.assertEqual(self.store(app).project_root.resolve(), target / "active")
            [event] = self.store(app).db.get_audit_events("project.relocated")
            self.assertEqual(event["payload"]["source"], "button")
            self.assertEqual(self.saved_projects_dir(), str(target))
            self.assertEqual(opened.call_count, 1)
            indexing.assert_called_once_with()
            self.assertTrue(app._project_ready)
            self.assertFalse(app.query_one("#shell-body").disabled)
            warnings = [c for c in notified.call_args_list if c.kwargs.get("severity") == "warning"]
            self.assertEqual(len(warnings), 1)
            self.assertIn("Old recovery files may remain at", warnings[0].args[0])

        await self.run_move(mover, exercise=exercise)

    async def test_failure_after_the_mover_reopened_the_original_keeps_that_store(self):
        def roll_back(source, destination, activate, persist):
            activate(destination)
            activate(source)
            raise OSError("synthetic verification failure")

        async def exercise(app, pilot, *, indexing, opened, notified):
            await self.wait_for(pilot, lambda: getattr(app.screen, "title_text", None) == "Project Move Failed")
            self.assertIn("operation-failed", app.screen.classes)
            self.assertIn("The originals were kept.", app.screen.message_text)
            self.assertEqual(opened.call_count, 2)
            self.assertEqual(opened.call_args.args[0].resolve(), self.old_root.resolve())
            self.assertEqual(self.store(app).project_id, self.project_id)
            self.assertEqual(self.store(app).project_root.resolve(), self.old_root.resolve())
            self.assertEqual((app._projects_base_dir, app._project_root), (self.source, self.old_root))
            self.assertIsNone(self.saved_projects_dir())
            self.assertTrue(app._project_ready)
            self.assertFalse(app.query_one("#shell-body").disabled)
            indexing.assert_called_once_with()
            self.assertTrue(await click_visible_control(pilot, lambda: app.screen.query_one("#trust-ok")))

        await self.run_move(self.copy_then(roll_back), exercise=exercise)

    async def test_failure_before_activation_reopens_the_original_project(self):
        def fail(source, destination, activate, persist):
            raise OSError("synthetic copy failure")

        async def exercise(app, pilot, *, indexing, opened, notified):
            await self.wait_for(pilot, lambda: getattr(app.screen, "title_text", None) == "Project Move Failed")
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(opened.call_args.args[0].resolve(), self.old_root.resolve())
            self.assertEqual(opened.call_args.kwargs["expected_project_id"], self.project_id)
            self.assertEqual(self.store(app).project_root.resolve(), self.old_root.resolve())
            self.assertEqual(self.store(app).read_document("drafts/current_draft.md")[1], "Active draft stays readable.")
            self.assertTrue(app._project_ready)
            indexing.assert_called_once_with()
            self.assertTrue(await click_visible_control(pilot, lambda: app.screen.query_one("#trust-ok")))

        await self.run_move(self.copy_then(fail), exercise=exercise)

    async def test_uncertain_rollback_requires_quitting_without_reopening(self):
        def uncertain(source, destination, activate, persist):
            activate(destination)
            raise project_relocation.RelocationRecoveryRequired("synthetic uncertain rollback")

        async def exercise(app, pilot, *, indexing, opened, notified):
            await self.wait_for(pilot, lambda: getattr(app.screen, "title_text", None) == "Project Move Needs Recovery")
            self.assertIn("Both project folders were preserved", app.screen.message_text)
            self.assertEqual(app.screen.choices, (("quit", "Quit"),))
            self.assertEqual(opened.call_count, 1)
            self.assertFalse(app._project_ready)
            self.assertTrue(app.query_one("#shell-body").disabled)
            self.assertEqual(app._projects_base_dir, self.source)
            indexing.assert_not_called()
            self.assertTrue(self.source.is_dir() and self.target.is_dir())

        await self.run_move(self.copy_then(uncertain), exercise=exercise)

    async def test_refresh_failure_after_commit_requires_quitting_at_the_new_location(self):
        mover = self.copy_then(lambda s, d, activate, persist: activate(d), lambda s, d, activate, persist: persist(d))

        async def exercise(app, pilot, *, indexing, opened, notified):
            await self.wait_for(pilot, lambda: getattr(app.screen, "title_text", None) == "Project Move Needs Recovery")
            self.assertIn("The verified projects were moved", app.screen.message_text)
            self.assertEqual(app._projects_base_dir, self.target.resolve())
            self.assertEqual(self.saved_projects_dir(), str(self.target.resolve()))
            self.assertEqual(opened.call_count, 1)
            self.assertFalse(app._project_ready)
            self.assertTrue(app.query_one("#shell-body").disabled)
            indexing.assert_not_called()

        await self.run_move(mover, exercise=exercise, refresh_failure=True)


if __name__ == "__main__":
    unittest.main()
