import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from textual.app import App
from textual.widgets import Button
from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.project_controller import ProjectControllerMixin


class TrashHost(ProjectControllerMixin):
    def __init__(self, count=1):
        self._project_root = Path("/synthetic/project")
        self._engine_adapter = SimpleNamespace(resolve_active_document_id=lambda label: f"id:{label}")
        self._unlocked_project_access = object()
        self._dirty_document_slugs = set()
        self.infos = tuple(SimpleNamespace(slug=f"memo-{i}", title=f"memo-{i}.md", kind="entry") for i in range(count))
        self._document_id_by_slug = {item.slug: f"memos/{item.title}" for item in self.infos}
        self.pane = SimpleNamespace(marked_entry_infos=Mock(return_value=self.infos), selected_entry_info=Mock())
        self.query_one = Mock(return_value=self.pane)
        self._save_dirty_documents, self._set_status = Mock(), Mock()
        self._show_document_save_failure = AsyncMock()
        self.dispatch_app_action = AsyncMock(return_value=AppActionResult("completed", "Moved."))
        self.push_screen = AsyncMock()


class ProjectTrashConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_opening_captures_selection_and_requires_confirmation(self):
        host = TrashHost()
        await host._delete_selected_project_document()
        modal = host.push_screen.call_args.args[0]
        self.assertEqual(modal.title_text, "Move to Trash")
        self.assertIn("memo-0.md", modal.message_text)
        self.assertEqual(modal.choices, (("delete", "Move to Trash"), ("cancel", "Cancel")))
        self.assertEqual(modal.button_variants, {"cancel": "default", "delete": "warning"})
        host.dispatch_app_action.assert_not_called()

    async def test_confirm_dispatches_captured_batch_once(self):
        host = TrashHost(2)
        await host._delete_selected_project_document()
        callback = host.push_screen.call_args.kwargs["callback"]
        host.pane.marked_entry_infos.return_value = ()
        await callback("delete")
        await callback("delete")
        self.assertEqual(host.dispatch_app_action.await_count, 2)
        self.assertEqual([call.args for call in host.dispatch_app_action.call_args_list],
            [("move_document_to_trash", {"document": f"memo-{i}",
                "_reviewed_move_to_trash": ("/synthetic/project", f"memos/memo-{i}.md", f"id:memos/memo-{i}.md")})
                for i in range(2)])
        self.assertTrue(all(call.kwargs == {"source": "button", "confirmed": True} for call in host.dispatch_app_action.call_args_list))

    async def test_cancel_or_escape_blocks_a_delayed_confirm(self):
        for choice in (None, "cancel"):
            host = TrashHost()
            await host._delete_selected_project_document()
            callback = host.push_screen.call_args.kwargs["callback"]
            await callback(choice)
            await callback("delete")
            host.dispatch_app_action.assert_not_called()

    async def test_stale_project_unlock_or_source_is_refused(self):
        for key in ("_project_root", "_engine_adapter", "_unlocked_project_access", "source", "canonical_target"):
            with self.subTest(key=key):
                host = TrashHost()
                await host._delete_selected_project_document()
                if key == "source":
                    host._document_id_by_slug["memo-0"] = "memos/different.md"
                elif key == "canonical_target":
                    host._engine_adapter.resolve_active_document_id = lambda label: "replacement"
                else:
                    setattr(host, key, object())
                await host.push_screen.call_args.kwargs["callback"]("delete")
                host.dispatch_app_action.assert_not_called()

    async def test_failed_save_prevents_opening_confirmation(self):
        host = TrashHost()
        host._dirty_document_slugs.add("memo-0")
        await host._delete_selected_project_document()
        host.push_screen.assert_not_called()
        host._show_document_save_failure.assert_awaited_once()

    async def test_default_enter_confirms_captured_file_once(self):
        host, app = TrashHost(), App()
        async with app.run_test(size=(100, 30)) as pilot:
            host.push_screen = app.push_screen
            await host._delete_selected_project_document()
            await pilot.pause()
            self.assertEqual(app.focused.id, "trust-delete")
            self.assertEqual(app.screen.query_one("#trust-cancel", Button).variant, "default")
            self.assertEqual(app.screen.query_one("#trust-delete", Button).variant, "warning")
            self.assertEqual([button.id for button in app.screen.query(Button)], ["trust-delete", "trust-cancel"])
            self.assertLess(app.screen.query_one("#trust-delete", Button).region.x, app.screen.query_one("#trust-cancel", Button).region.x)
            await pilot.press("enter")
            await pilot.pause()
            host.dispatch_app_action.assert_awaited_once_with("move_document_to_trash", {"document": "memo-0",
                "_reviewed_move_to_trash": ("/synthetic/project", "memos/memo-0.md", "id:memos/memo-0.md")},
                source="button", confirmed=True)
            self.assertEqual(len(app.screen_stack), 1)
