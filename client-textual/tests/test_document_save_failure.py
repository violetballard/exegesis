from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch, sentinel

from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.layout.trust_controller import TrustControllerMixin


class DocumentSaveFailureTests(unittest.IsolatedAsyncioTestCase):
    def host(self):
        app = Mock(_dirty_document_slugs={"memo"}, _unverified_proposal_document_slugs=set(), document_registry={})
        app.query_one.return_value.active_document = SimpleNamespace(slug="memo", title="Memo")
        app._save_dirty_documents.return_value = False
        app._show_document_save_failure.return_value = sentinel.dialog
        return app

    async def test_direct_save_command_uses_the_registered_affirmative_shortcut(self):
        app = self.host()
        app.dispatch_app_action = AsyncMock()
        await QualShellApp.action_save_current_document(app)
        app.dispatch_app_action.assert_awaited_once_with("save_current_document", source="shortcut", confirmed=True)
        app._save_dirty_documents.assert_not_called()

    def test_shell_saves_name_the_document_they_opened(self):
        content = SimpleNamespace(content="unsaved")
        app = self.host()
        app.document_registry = {"memo": content}
        app._document_id_by_slug = {"memo": "memos/private.md"}
        self.assertTrue(QualShellApp._save_dirty_documents(app))
        app._engine_adapter.open_document.assert_called_once_with("memos/private.md")
        app._engine_adapter.save_document.assert_called_once_with(
            "unsaved", document_id="memos/private.md", _autosave=True
        )

        app = self.host()
        app.document_registry = {"memo": content}
        app._document_id_by_slug = {"memo": "memos/private.md"}
        result = QualShellApp._dispatch_save_current_document(
            app, confirmed=True, source="palette", confirmation_source="user_ui"
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(
            app._engine_adapter.save_document.call_args.kwargs["document_id"], "memos/private.md"
        )

    def test_passive_save_keeps_unpersisted_proposal_out_of_editor_autosave(self):
        app = self.host()
        app.document_registry = {"memo": SimpleNamespace(content="unverified proposal")}
        app._document_id_by_slug = {"memo": "memos/private.md"}
        app._unverified_proposal_document_slugs.add("memo")
        app._engine_adapter.read_document.return_value = "last saved text"

        self.assertFalse(QualShellApp._save_dirty_documents(app))
        self.assertEqual(app._dirty_document_slugs, {"memo"})

        app._engine_adapter.read_document.return_value = "unverified proposal"
        self.assertFalse(QualShellApp._save_dirty_documents(app))
        self.assertFalse(app._dirty_document_slugs)
        app._engine_adapter.save_document.assert_not_called()

    def test_registry_save_only_saves_the_active_dirty_document(self):
        app = self.host()
        app._dirty_document_slugs.add("draft")
        app.document_registry = {"memo": SimpleNamespace(content="unsaved")}
        app._document_id_by_slug = {"memo": "memos/private.md"}
        for expected_status in ("Saved", "No unsaved changes"):
            result = QualShellApp._dispatch_save_current_document(
                app, confirmed=True, source="shortcut", confirmation_source="shortcut",
            )
            self.assertEqual((result.status, result.status_label), ("completed", expected_status))
            self.assertEqual(app._dirty_document_slugs, {"draft"})
        app._engine_adapter.save_document.assert_called_once_with(
            "unsaved", document_id="memos/private.md", confirm=True, source="shortcut", confirmation_source="shortcut",
        )

    async def test_failure_dialog_is_safe_standard_red_alert(self):
        app = Mock(push_screen=AsyncMock())
        await TrustControllerMixin._show_document_save_failure(app)
        modal = app.push_screen.call_args.args[0]
        self.assertEqual(modal.title_text, "Save Failed")
        self.assertTrue(modal.has_class("operation-failed"))
        self.assertEqual(modal.choices, (("ok", "OK"),))
        self.assertIn("changes are still open", modal.message_text)

    async def test_failure_dialog_mounts_without_worker_context(self):
        from textual.app import App
        from exegesis_textual.layout.trust_modals import ChoiceModal

        app = App()
        async with app.run_test() as pilot:
            await TrustControllerMixin._show_document_save_failure(app)
            await pilot.pause()
            self.assertIsInstance(app.screen, ChoiceModal)
            self.assertEqual(app.screen.title_text, "Save Failed")
            self.assertGreater(app.screen.query_one("#trust-ok").region.width, 0)

    async def test_failed_save_blocks_quit_and_document_close(self):
        for operation in (QualShellApp._save_and_exit, QualShellApp.action_close_document_tab):
            with self.subTest(operation=operation.__name__):
                app = self.host()
                app._focus_is_inside.return_value = False
                app.query_one.return_value.stop_project_requests = AsyncMock()
                app.query_one.return_value.close_active_document = AsyncMock(return_value=True)
                app._show_document_save_failure = AsyncMock()
                async def dispatch(action_id, *, source):
                    return await QualShellApp._execute_app_action(app, SimpleNamespace(id=action_id), {}, source=source, confirmed=False)
                app.dispatch_app_action = AsyncMock(side_effect=dispatch)
                await operation(app)
                app._show_document_save_failure.assert_awaited_once()
                app.exit.assert_not_called()
                app.query_one.return_value.close_active_document.assert_not_awaited()

    async def test_registry_close_refuses_to_remove_tab_after_failed_save(self):
        app = self.host()
        app.query_one.return_value.close_active_document = AsyncMock(return_value=True)
        app._show_document_save_failure = AsyncMock()
        result = await QualShellApp._execute_app_action(app, SimpleNamespace(id="close_document_tab"), {}, source="button", confirmed=False)
        self.assertEqual(result.status, "failed")
        app._save_dirty_documents.assert_called_once_with()
        app._show_document_save_failure.assert_awaited_once()
        app.query_one.return_value.close_active_document.assert_not_awaited()
        self.assertEqual(app._dirty_document_slugs, {"memo"})
        self.assertIn("remains open", result.message)

    async def test_registry_save_failure_uses_safe_alert_and_preserves_dirty_edit(self):
        from functools import partial
        for failure_at in ("open_document", "save_document"):
            with self.subTest(failure_at=failure_at):
                app = self.host()
                app._locking_project = False
                app._data_handling_acknowledged = app._sharing_choice_recorded = app._project_ready = True
                app._document_id_by_slug = {"memo": "memos/private.md"}
                app._engine_adapter.configure_mock(**{f"{failure_at}.side_effect": PermissionError("PRIVATE_WRITE_ERROR /private/research sk-synthetic-secret")})
                app._dispatch_save_current_document = partial(QualShellApp._dispatch_save_current_document, app)
                app._execute_app_action = AsyncMock(side_effect=partial(QualShellApp._execute_app_action, app))
                app._show_document_save_failure = AsyncMock()
                app.document_registry = {"memo": SimpleNamespace(content="unsaved")}
                result = await QualShellApp.dispatch_app_action(app, "save_current_document", source="palette", confirmed=True)
                self.assertEqual(result.status, "failed")
                app._show_document_save_failure.assert_awaited_once()
                self.assertEqual(app._dirty_document_slugs, {"memo"})
                app._mark_basket_sources.assert_not_called()
                app._sync_save_controls.assert_not_called()
                self.assertEqual(result.audit_metadata, {"action_id": "save_current_document", "source": "palette"})
                self.assertIn("remain open", result.message)
                self.assertFalse(any(value in result.message for value in ("PRIVATE", "/private", "sk-synthetic-secret")))

    async def test_document_toolbar_delegates_to_registry_as_a_button(self):
        app = self.host()
        app.dispatch_app_action = AsyncMock()
        await QualShellApp.on_document_pane_close_requested(app, sentinel.message)
        app.dispatch_app_action.assert_awaited_once_with("close_document_tab", source="button")

    async def test_close_shortcut_dispatches_chat_in_notebook_context(self):
        app = self.host()
        app._focus_is_inside.return_value = True
        app.action_close_notebook_chat = AsyncMock()
        app.dispatch_app_action = AsyncMock()
        await QualShellApp.action_close_document_tab(app)
        app.action_close_notebook_chat.assert_not_awaited()
        app.dispatch_app_action.assert_awaited_once_with("close_chat", source="shortcut")

    async def test_manual_close_can_stop_main_chat_generation_without_model_access(self):
        for source in ("shortcut", "model"):
            with self.subTest(source=source):
                app = self.host()
                pane = app.query_one.return_value
                pane.active_chat = SimpleNamespace(title="Main Chat", closable=False, generating=True)
                pane.close_active_chat = AsyncMock(return_value=False)
                result = await QualShellApp._execute_app_action(app, SimpleNamespace(id="close_chat"), {}, source=source, confirmed=True)
                self.assertEqual(result.status, "completed" if source == "shortcut" else "refused")
                self.assertEqual(pane.close_active_chat.await_count, int(source == "shortcut"))

    async def test_notebook_save_failure_does_not_exit(self):
        app = self.host()
        app._dirty_document_slugs.clear()
        app.query_one.return_value.stop_project_requests = AsyncMock()
        app._persist_notebook = AsyncMock(side_effect=OSError("PRIVATE_WRITE_ERROR"))
        app._show_document_save_failure = AsyncMock()
        await QualShellApp._save_and_exit(app)
        app._show_document_save_failure.assert_awaited_once()
        app.exit.assert_not_called()

    def test_write_refusal_keeps_dirty_state_and_hides_exception_details(self):
        app = self.host()
        app._document_id_by_slug = {"memo": "memos/private.md"}
        app._engine_adapter.save_document.side_effect = PermissionError("PRIVATE_WRITE_ERROR /private/research")
        app.document_registry = {"memo": SimpleNamespace(content="unsaved")}
        self.assertFalse(QualShellApp._save_dirty_documents(app, {"memo"}))
        self.assertEqual(app._dirty_document_slugs, {"memo"})
        self.assertNotIn("PRIVATE", app._set_status.call_args.args[0])
        self.assertNotIn("/private", app._set_status.call_args.args[0])
        app._mark_basket_sources.assert_not_called()
