"""A rename or move that the store refuses must be reported to the person, not only to the hidden status line."""

import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from textual.widgets import Button, Input

from exegesis_engine.storage import sqlite_store
from exegesis_engine.storage.project_store import ProjectStore
from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.modals import PROJECT_UPDATE_CONFIRM_ID, PROJECT_UPDATE_TITLE_INPUT_ID, UpdateProjectItemModal
from exegesis_textual.layout.project_controller import ProjectControllerMixin
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.layout.trust_modals import ChoiceModal
from exegesis_textual.panes.project_pane import ProjectBrowserTree
from exegesis_textual.services import setup
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentials, ProjectCredentialStore
from exegesis_textual.workflow.mistral_chat import MistralChatBackend

SOURCE, TARGET = "memos/source.md", "memos/renamed.md"
PRIVATE = "PRIVATE_RENAME_FAULT /private/research/secret-folder sk-synthetic-secret"
KEEPS = "keeps its current name and location"
CHANGED = "The item was not renamed or moved because its project or document changed. Open Update Item again."


class _Host(ProjectControllerMixin):
    def __init__(self, result: AppActionResult) -> None:
        self._project_root, self._engine_adapter = Path("/synthetic/project"), object()
        self._unlocked_project_access = object()
        self._document_id_by_slug = {"memo": SOURCE}
        self.dispatch_app_action = AsyncMock(return_value=result)
        self._set_status, self.push_screen = Mock(), Mock()
        self._category_for_document_id = Mock(return_value="Memos")
        self._target_document_id = Mock(return_value=TARGET)
        self._active_document_identity_at_label = Mock(side_effect=lambda label: (label, f"id:{label}", f"version:{label}"))


class ManualUpdateFailureNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_manual_update_shows_an_operation_failed_notice_with_the_result(self):
        message = "The item could not be renamed or moved. It keeps its current name and location."
        host = _Host(AppActionResult("failed", message))
        await host._project_update_callback("memo")(("renamed.md", ""))
        host.dispatch_app_action.assert_awaited_once()
        host.push_screen.assert_called_once()
        notice = host.push_screen.call_args.args[0]
        self.assertIsInstance(notice, ChoiceModal)
        self.assertEqual((notice.title_text, notice.message_text, notice.choices), ("Item Not Updated", message, (("ok", "OK"),)))
        self.assertTrue(notice.has_class("operation-failed"))

    async def test_stale_update_form_shows_the_changed_notice_without_dispatching(self):
        for changed in ("root", "adapter", "access", "source"):
            with self.subTest(changed=changed):
                host = _Host(AppActionResult("completed", "Updated memo."))
                callback = host._project_update_callback("memo")
                if changed == "source":
                    host._document_id_by_slug["memo"] = "memos/elsewhere.md"
                else:
                    setattr(host, {"root": "_project_root", "adapter": "_engine_adapter", "access": "_unlocked_project_access"}[changed], object())
                await callback(("renamed.md", ""))
                host.dispatch_app_action.assert_not_called()
                host.push_screen.assert_called_once()
                notice = host.push_screen.call_args.args[0]
                self.assertEqual((notice.title_text, notice.message_text, notice.choices), ("Item Not Updated", CHANGED, (("ok", "OK"),)))
                self.assertTrue(notice.has_class("operation-failed"))

    async def test_completed_or_cancelled_manual_update_shows_no_failure_notice(self):
        for status in ("completed", "refused"):
            with self.subTest(status=status):
                host = _Host(AppActionResult(status, "Done."))
                await host._project_update_callback("memo")(("renamed.md", ""))
                host.push_screen.assert_not_called()


class _EncryptedPublicationFault:
    """Fail the durability step of this store's encrypted image publication with ``error`` while active."""

    def __init__(self, db_path: Path, error: OSError) -> None:
        self.db_path, self.error, self.injections = Path(db_path), error, 0
        self._real = sqlite_store._fsync_sqlite_path

    def __call__(self, path, *args, **kwargs):
        path = Path(path)
        if path.parent == self.db_path.parent and path.name.startswith(f".{self.db_path.name}.") and path.name.endswith(".tmp"):
            self.injections += 1
            raise self.error
        return self._real(path, *args, **kwargs)


class RenameStorageFailureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"EXEGESIS_TEXTUAL_SETTINGS_PATH": str(self.root / "settings.json"),
                                      "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.project = self.root / "projects" / "rename-fault"
        store = ProjectStore(self.project, password="test-password")
        for name, text in (("drafts/current_draft.md", "Draft"), (SOURCE, "Source content")):
            store.create_document(name, text)
        access = ProjectCredentialStore(InMemoryCredentialStore())
        access.remember_verified(self.project, ProjectCredentials(password="test-password", remember=True), store.db)
        credentials = patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=access)
        credentials.start()
        self.addCleanup(credentials.stop)
        for step in setup.STEPS:
            setup.complete_setup_step(step)
        setup.save_sharing_preference(False)
        # No background index job may publish this store while a publication fault is active.
        indexing = patch.object(QualShellApp, "_start_project_indexing", lambda self: None)
        indexing.start()
        self.addCleanup(indexing.stop)

    async def _ready(self, app, pilot):
        for _ in range(120):
            await pilot.pause(0.05)
            if app._project_ready:
                await pilot.pause()
                return
        self.fail("project did not open")

    async def _wait_for(self, pilot, predicate, what, attempts=300):
        for _ in range(attempts):
            await pilot.pause(0.05)
            if predicate():
                return
        self.fail(what)

    async def _submit_rename(self, app, pilot, slug, title, *, settled=None):
        tree = app.query_one(ProjectBrowserTree)
        tree.move_cursor(tree._entry_nodes[slug], animate=False)
        opened = await app.dispatch_app_action("update_selected_project_item", source="button")
        self.assertEqual(opened.status, "completed", opened.message)
        await self._wait_for(pilot, lambda: isinstance(app.screen, UpdateProjectItemModal), "Update Item did not open")
        dialog = app.screen
        dialog.query_one(f"#{PROJECT_UPDATE_TITLE_INPUT_ID}", Input).value = title
        dialog.query_one(f"#{PROJECT_UPDATE_CONFIRM_ID}", Button).press()
        await self._wait_for(pilot, lambda: dialog not in app.screen_stack, "Update Item did not close")
        # Settled once a notice is shown, or once the caller's expected end state holds.
        await self._wait_for(pilot, lambda: isinstance(app.screen, ChoiceModal) or (settled is not None and settled()),
                             "the update neither finished nor showed a notice")
        return dialog

    def _assert_unchanged(self, app, db, slug, source_id, history):
        self.assertEqual(db.resolve_active_document_id(SOURCE), source_id)
        self.assertIsNone(db.resolve_active_document_id(TARGET))
        self.assertEqual(db.read_document(SOURCE), "Source content")
        self.assertEqual(db.get_document_history(source_id), history)
        self.assertEqual(app._document_id_by_slug[slug], SOURCE)
        self.assertEqual(app.document_registry[slug].title, "source.md")
        self.assertIn("source.md", str(app.query_one(ProjectBrowserTree)._entry_nodes[slug].label))
        self.assertTrue(app._project_ready)

    async def _dismiss(self, app, pilot, notice):
        notice.query_one(Button).press()
        await self._wait_for(pilot, lambda: notice not in app.screen_stack, "the failure notice did not close")

    async def test_refused_or_full_store_rename_shows_a_failure_notice_and_keeps_the_item(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent)
        async with app.run_test(size=(120, 52)) as pilot:
            await self._ready(app, pilot)
            db = app._engine_adapter.service._project_store.db
            slug = app._slug_for_document_id(SOURCE)
            source_id = db.resolve_active_document_id(SOURCE)
            history = db.get_document_history(source_id)
            for kind, error, advice in (("write refused", PermissionError(errno.EACCES, PRIVATE), "can be written"),
                                        ("disk full", OSError(errno.ENOSPC, PRIVATE), "Free some disk space")):
                with self.subTest(kind=kind):
                    fault = _EncryptedPublicationFault(db._db_path, error)
                    with patch.object(sqlite_store, "_fsync_sqlite_path", side_effect=fault):
                        await self._submit_rename(app, pilot, slug, "renamed.md")
                    self.assertGreaterEqual(fault.injections, 1, "the rename never reached the encrypted publication")
                    notice = app.screen
                    self.assertIsInstance(notice, ChoiceModal, "a refused rename closed with no visible error")
                    self.assertEqual(notice.title_text, "Item Not Updated")
                    self.assertTrue(notice.has_class("operation-failed"))
                    self.assertIn("could not be renamed or moved because the project could not be saved", notice.message_text)
                    self.assertIn(KEEPS, notice.message_text)
                    self.assertIn(advice, notice.message_text)
                    for private in ("PRIVATE_RENAME_FAULT", "/private/research", "sk-synthetic-secret", str(self.project)):
                        self.assertNotIn(private, notice.message_text)
                    self._assert_unchanged(app, db, slug, source_id, history)
                    await self._dismiss(app, pilot, notice)
                    self.assertIs(app.screen, app.default_screen)
            # With the fault gone the same dialog renames the item, and no failure notice appears.
            await self._submit_rename(app, pilot, slug, "renamed.md",
                                      settled=lambda: db.resolve_active_document_id(TARGET) == source_id)
            self.assertIs(app.screen, app.default_screen)
            self.assertEqual(db.resolve_active_document_id(TARGET), source_id)
            self.assertEqual(db.read_document(TARGET), "Source content")
            self.assertEqual(app._document_id_by_slug[slug], TARGET)

    async def test_conflicting_or_changed_rename_reports_fixed_copy_without_exception_text(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent)
        async with app.run_test(size=(120, 52)) as pilot:
            await self._ready(app, pilot)
            db = app._engine_adapter.service._project_store.db
            slug = app._slug_for_document_id(SOURCE)
            source_id = db.resolve_active_document_id(SOURCE)
            history = db.get_document_history(source_id)
            for error, expected in ((FileExistsError(errno.EEXIST, PRIVATE), "A document already uses that name"),
                                    (ValueError(PRIVATE), "Open Update Item and try again"),
                                    (RuntimeError(PRIVATE), "Open Update Item and try again")):
                with self.subTest(error=type(error).__name__):
                    with patch.object(app, "_move_project_item_in_engine", side_effect=error):
                        await self._submit_rename(app, pilot, slug, "renamed.md")
                    notice = app.screen
                    self.assertIsInstance(notice, ChoiceModal, "a failed rename closed with no visible error")
                    self.assertEqual(notice.title_text, "Item Not Updated")
                    self.assertIn(expected, notice.message_text)
                    self.assertIn("keeps its current name", notice.message_text)
                    self.assertNotIn("PRIVATE_RENAME_FAULT", notice.message_text)
                    self._assert_unchanged(app, db, slug, source_id, history)
                    await self._dismiss(app, pilot, notice)

    async def test_unexpected_update_error_shows_fixed_copy_without_exception_text(self):
        import sqlite3
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent)
        async with app.run_test(size=(120, 52)) as pilot:
            await self._ready(app, pilot)
            db = app._engine_adapter.service._project_store.db
            slug = app._slug_for_document_id(SOURCE)
            source_id = db.resolve_active_document_id(SOURCE)
            history = db.get_document_history(source_id)
            with patch.object(app, "_move_project_item_in_engine", side_effect=sqlite3.OperationalError(PRIVATE)):
                await self._submit_rename(app, pilot, slug, "renamed.md")
            notice = app.screen
            self.assertIsInstance(notice, ChoiceModal, "an unexpected update error closed with no visible error")
            self.assertEqual(notice.title_text, "Item Not Updated")
            self.assertEqual(notice.message_text, "The item update could not be completed. Check the project before trying again.")
            self._assert_unchanged(app, db, slug, source_id, history)
            await self._dismiss(app, pilot, notice)

    async def test_update_form_left_open_while_its_document_moves_shows_the_changed_notice(self):
        action = "update_selected_project_item"
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent)
        async with app.run_test(size=(120, 52)) as pilot:
            await self._ready(app, pilot)
            db = app._engine_adapter.service._project_store.db
            slug = app._slug_for_document_id(SOURCE)
            source_id = db.resolve_active_document_id(SOURCE)
            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._entry_nodes[slug], animate=False)
            opened = await app.dispatch_app_action(action, source="button")
            self.assertEqual(opened.status, "completed", opened.message)
            await self._wait_for(pilot, lambda: isinstance(app.screen, UpdateProjectItemModal), "Update Item did not open")
            dialog = app.screen
            # While the dialog is open, a confirmed model request moves the same document.
            pending = await app.dispatch_app_action(action, {"document": SOURCE, "title": "moved.md"}, source="model_tool")
            self.assertEqual(pending.status, "pending_confirmation", pending.message)
            moved = await app.dispatch_app_action(action, pending.card["payload"], source="model_tool", confirmed=True)
            self.assertEqual(moved.status, "completed", moved.message)
            self.assertEqual(app._document_id_by_slug[slug], "memos/moved.md")
            self.assertIs(app.screen, dialog)
            dialog.query_one(f"#{PROJECT_UPDATE_TITLE_INPUT_ID}", Input).value = "renamed.md"
            dialog.query_one(f"#{PROJECT_UPDATE_CONFIRM_ID}", Button).press()
            await self._wait_for(pilot, lambda: isinstance(app.screen, ChoiceModal), "the stale Update Item form closed with no visible error")
            notice = app.screen
            self.assertEqual((notice.title_text, notice.message_text), ("Item Not Updated", CHANGED))
            self.assertTrue(notice.has_class("operation-failed"))
            self.assertEqual(db.resolve_active_document_id("memos/moved.md"), source_id)
            self.assertIsNone(db.resolve_active_document_id(TARGET))
            self.assertEqual(app._document_id_by_slug[slug], "memos/moved.md")
            await self._dismiss(app, pilot, notice)

    async def test_model_requested_rename_reports_the_safe_reason_without_a_modal(self):
        action = "update_selected_project_item"
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent)
        async with app.run_test(size=(120, 52)) as pilot:
            await self._ready(app, pilot)
            db = app._engine_adapter.service._project_store.db
            slug = app._slug_for_document_id(SOURCE)
            source_id = db.resolve_active_document_id(SOURCE)
            history = db.get_document_history(source_id)
            pending = await app.dispatch_app_action(action, {"document": SOURCE, "title": "renamed.md"}, source="model_tool")
            self.assertEqual(pending.status, "pending_confirmation", pending.message)
            fault = _EncryptedPublicationFault(db._db_path, OSError(errno.ENOSPC, PRIVATE))
            with patch.object(sqlite_store, "_fsync_sqlite_path", side_effect=fault):
                result = await app.dispatch_app_action(action, pending.card["payload"], source="model_tool", confirmed=True)
            await pilot.pause()
            self.assertGreaterEqual(fault.injections, 1)
            self.assertEqual(result.status, "failed")
            self.assertIn(KEEPS, result.message)
            self.assertNotIn("PRIVATE_RENAME_FAULT", result.message)
            self.assertFalse(any(isinstance(screen, ChoiceModal) for screen in app.screen_stack))
            self._assert_unchanged(app, db, slug, source_id, history)


if __name__ == "__main__":
    unittest.main()
