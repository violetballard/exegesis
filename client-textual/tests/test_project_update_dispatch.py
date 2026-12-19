import unittest
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.project_controller import ProjectControllerMixin
from exegesis_textual.layout.modals import DuplicateDocumentModal
from exegesis_textual.layout.modals import UpdateProjectItemModal
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.services.imports import document_filename_error
from textual.app import App
from textual.widgets import Button, Input, Static


class UpdateHost(ProjectControllerMixin):
    def __init__(self):
        self._project_root, self._engine_adapter = Path("/synthetic/project"), object()
        self._unlocked_project_access = object()
        self._document_id_by_slug = {"memo": "memos/source.md"}
        self.dispatch_app_action = AsyncMock(return_value=AppActionResult("completed", "Updated memo."))
        self._set_status, self.push_screen = Mock(), Mock()
        self._category_for_document_id = Mock(return_value="Memos")
        self._target_document_id = Mock(return_value="memos/round_1/occupied.md")
        self._active_document_identity_at_label = Mock(side_effect=lambda label: (label, f"id:{label}", f"version:{label}"))


class ProjectUpdateDispatchTests(unittest.IsolatedAsyncioTestCase):
    def test_registered_update_rejects_invalid_names_before_resolving_or_mutating(self):
        for title in ("", "   ", "../outside.md", "folder/memo.md", r"..\outside.md", "bad?.md", ".hidden.md", "NUL.md", "x" * 256):
            for alternate in (False, True):
                with self.subTest(title=title, alternate=alternate):
                    host = SimpleNamespace(
                        _find_project_document_slug=Mock(return_value="memo"), _document_id_by_slug={"memo": "memos/source.md"},
                        _folder_path_for_document_id=Mock(return_value=""), _category_for_document_id=Mock(return_value="Memos"),
                        _resolve_model_document_folder_path=Mock(), _target_document_id=Mock(), _update_project_item=Mock(),
                        document_registry={})
                    payload = {"document": "memo", "title": title, "folder": ""}
                    if alternate:
                        payload.update(title="occupied.md", duplicate_action="rename", duplicate_title=title)
                    result = QualShellApp._dispatch_update_project_item_from_payload(host, payload, source="button")
                    self.assertEqual(result.status, "failed")
                    expected = "Rename needs an alternate file name." if alternate and not title.strip() else document_filename_error(title, default_suffix_bytes=0)
                    self.assertEqual(result.message, expected)
                    host._target_document_id.assert_not_called()
                    host._resolve_model_document_folder_path.assert_not_called()
                    host._update_project_item.assert_not_called()

    async def test_update_modal_invalid_name_keeps_form_open_and_allows_correction(self):
        app = App()
        async with app.run_test(size=(140, 50)) as pilot:
            for title, route in (("../outside.md", "button"), ("   ", "enter"), ("bad?.md", "button")):
                with self.subTest(title=title, route=route):
                    results = []
                    modal = UpdateProjectItemModal("memo.md", "Memos")
                    await app.push_screen(modal, callback=results.append)
                    await pilot.pause()
                    field = modal.query_one("#project-update-title-input", Input)
                    field.value = title
                    await pilot.pause()
                    if route == "button":
                        await pilot.click("#project-update-confirm")
                    else:
                        await pilot.press("enter")
                    await pilot.pause()
                    self.assertIs(app.screen, modal)
                    error = modal.query_one("#project-update-modal-subtitle", Static).content
                    self.assertEqual(error.plain, document_filename_error(title, default_suffix_bytes=0))
                    self.assertEqual(error.style, "red")
                    self.assertIs(app.focused, field)
                    self.assertFalse(modal._action_dispatched)
                    self.assertEqual(results, [])
                    field.value = "  corrected.md  "
                    await pilot.pause()
                    self.assertIn("Rename the item", str(modal.query_one("#project-update-modal-subtitle", Static).content))
                    button = modal.query_one("#project-update-confirm", Button)
                    deadline = asyncio.get_running_loop().time() + 2
                    while button.has_class("-active"):
                        self.assertLess(asyncio.get_running_loop().time(), deadline, "Update Item stayed in its pressed state")
                        await pilot.pause(0.02)
                    self.assertTrue(await pilot.click(button))
                    await pilot.pause()
                    self.assertEqual(results, [("corrected.md", "")])

    def test_registered_update_preserves_trimmed_names_and_omitted_move_title(self):
        for payload, expected in (({"title": "  updated.md  "}, "updated.md"), ({}, "source.md"),
                                  ({"title": "x" * 255}, "x" * 255),
                                  ({"title": "occupied.md", "duplicate_action": "rename", "duplicate_title": " alternate.md "}, "alternate.md")):
            with self.subTest(payload=payload):
                host = SimpleNamespace(
                    _find_project_document_slug=Mock(return_value="memo"), _document_id_by_slug={"memo": "memos/source.md"},
                    _folder_path_for_document_id=Mock(return_value=""), _category_for_document_id=Mock(return_value="Memos"),
                    _target_document_id=Mock(return_value="memos/target.md"), _project_document_exists=Mock(return_value=False),
                    _update_project_item=Mock(return_value=True), document_registry={"memo": SimpleNamespace(title="source.md")})
                result = QualShellApp._dispatch_update_project_item_from_payload(host, {"document": "memo", **payload}, source="button")
                self.assertEqual(result.status, "completed")
                host._target_document_id.assert_called_once_with("Memos", expected, "", allow_extensionless=True)
                self.assertEqual(host._update_project_item.call_args.args, ("memo", expected, ""))

    def trash_host(self):
        host = UpdateHost()
        host._trash_id_by_slug = {"trash-a": "retained-a", "trash-b": "retained-b"}
        host._trash_title_for_confirm = Mock(return_value="Retained memo")
        host._permanently_delete_trash_item = Mock(side_effect=AssertionError("User confirmations must use the dispatcher"))
        host._sync_project_context_actions, host._show_document_subject, host.call_after_refresh = Mock(), Mock(), Mock()
        host.query_one = Mock(return_value=SimpleNamespace(active_document=object()))
        async def dispatch(action, payload, **kwargs):
            host._trash_id_by_slug.pop(payload["trash_item"])
            return AppActionResult("completed", "Deleted retained item.")
        host.dispatch_app_action.side_effect = dispatch
        return host

    async def test_permanent_delete_confirmation_dispatches_each_exact_captured_source(self):
        host = self.trash_host()
        host._confirm_permanent_delete_trash_items(tuple(host._trash_id_by_slug))
        await host.push_screen.call_args.kwargs["callback"](True)
        self.assertEqual(host.dispatch_app_action.await_count, 2)
        for slug in ("trash-a", "trash-b"):
            host.dispatch_app_action.assert_any_await("permanently_delete_trash_item", {"trash_item": slug}, source="button", confirmed=True)
        host._permanently_delete_trash_item.assert_not_called()
        host._sync_project_context_actions.assert_called_once()
        self.assertEqual(host._trash_id_by_slug, {})

    async def test_permanent_delete_confirmation_decisions_are_single_use(self):
        for first in (False, True):
            with self.subTest(first=first):
                host = self.trash_host()
                host._confirm_permanent_delete_trash_items(tuple(host._trash_id_by_slug))
                callback = host.push_screen.call_args.kwargs["callback"]
                await callback(first)
                await callback(not first)
                self.assertEqual(host.dispatch_app_action.await_count, 2 if first else 0)
                self.assertEqual(len(host._trash_id_by_slug), 0 if first else 2)
                host._permanently_delete_trash_item.assert_not_called()
                if not first:
                    host._set_status.assert_called_once_with("Permanent delete cancelled.")

    async def test_permanent_delete_confirmation_revalidates_project_access_and_trash_ids(self):
        for changed in ("root", "adapter", "access", "replaced", "removed"):
            with self.subTest(changed=changed):
                host = self.trash_host()
                host._confirm_permanent_delete_trash_items(tuple(host._trash_id_by_slug))
                if changed == "root": host._project_root = Path("/other/project")
                elif changed == "adapter": host._engine_adapter = object()
                elif changed == "access": host._unlocked_project_access = object()
                elif changed == "replaced": host._trash_id_by_slug["trash-a"] = "replacement"
                else: host._trash_id_by_slug.pop("trash-a")
                await host.push_screen.call_args.kwargs["callback"](True)
                host.dispatch_app_action.assert_not_awaited()
                host._permanently_delete_trash_item.assert_not_called()
                self.assertIn("changed", host._set_status.call_args.args[0])

    async def test_permanent_delete_failed_dispatch_does_not_claim_bulk_success(self):
        host = self.trash_host()
        host.dispatch_app_action.side_effect = None
        host.dispatch_app_action.return_value = AppActionResult("failed", "Retained source is unavailable.")
        host._confirm_permanent_delete_trash_items(tuple(host._trash_id_by_slug))
        await host.push_screen.call_args.kwargs["callback"](True)
        self.assertEqual(len(host._trash_id_by_slug), 2)
        host._sync_project_context_actions.assert_not_called()
        host.call_after_refresh.assert_not_called()
        host._permanently_delete_trash_item.assert_not_called()
        host._set_status.assert_called_with("Retained source is unavailable.")

    async def test_folder_form_dispatches_confirmed_manual_creation_in_captured_parent(self):
        for parent in ("", "fieldwork/round_1"):
            with self.subTest(parent=parent):
                host = UpdateHost()
                host._selected_project_folder_path = Mock(return_value=parent)
                host._create_project_folder = Mock(side_effect=AssertionError("Must use registered executor"))
                await host._folder_create_callback("Memos")("new_round")
                host.dispatch_app_action.assert_awaited_once_with("create_folder",
                    {"category": "Memos", "name": "new_round", "parent_folder": parent}, source="button", confirmed=True)
                host._create_project_folder.assert_not_called()
                host.push_screen.assert_not_called()

    async def test_folder_cancel_does_not_dispatch_or_mutate(self):
        host = UpdateHost()
        host._selected_project_folder_path = Mock(return_value="fieldwork")
        host._create_project_folder = Mock(side_effect=AssertionError("Cancel must not create"))
        await host._folder_create_callback("Memos")(None)
        host.dispatch_app_action.assert_not_called()
        host._create_project_folder.assert_not_called()
        host._set_status.assert_not_called()
        host.push_screen.assert_not_called()

    async def test_stale_folder_form_refuses_changed_project_unlock_or_parent(self):
        for changed in ("root", "adapter", "access", "cleared_access", "parent"):
            with self.subTest(changed=changed):
                host = UpdateHost()
                host._selected_project_folder_path = Mock(return_value="fieldwork")
                callback = host._folder_create_callback("Memos")
                if changed == "parent":
                    host._selected_project_folder_path.return_value = "another_parent"
                elif changed == "cleared_access":
                    host._unlocked_project_access = None
                else:
                    setattr(host, {"root": "_project_root", "adapter": "_engine_adapter", "access": "_unlocked_project_access"}[changed], object())
                await callback("new_round")
                host.dispatch_app_action.assert_not_called()
                self.assertIn("project or destination changed", host._set_status.call_args.args[0])
                host.push_screen.assert_called_once()
                self.assertTrue(host.push_screen.call_args.args[0].has_class("operation-failed"))

    async def test_folder_dispatch_refusal_is_reported_without_mutation(self):
        for status, message in (("refused", "Open and unlock a project first."), ("failed", "Folder creation needs a valid folder name.")):
            with self.subTest(status=status):
                host = UpdateHost()
                host._selected_project_folder_path = Mock(return_value="")
                host.dispatch_app_action.return_value = AppActionResult(status, message)
                await host._folder_create_callback("Memos")("new_round")
                host.dispatch_app_action.assert_awaited_once_with("create_folder",
                    {"category": "Memos", "name": "new_round", "parent_folder": ""}, source="button", confirmed=True)
                host._set_status.assert_called_once_with(message)
                host.push_screen.assert_called_once()
                notice = host.push_screen.call_args.args[0]
                self.assertEqual((notice.title_text, notice.message_text, notice.choices), ("Folder Not Created", message, (("ok", "OK"),)))
                self.assertTrue(notice.has_class("operation-failed"))

    async def test_form_callback_dispatches_exact_confirmed_manual_update(self):
        host = UpdateHost()
        callback = host._project_update_callback("memo")
        self.assertEqual(callback.__defaults__, ("memo",))
        await callback(("updated.md", "round_1"))
        host.dispatch_app_action.assert_awaited_once_with("update_selected_project_item",
            {"document": "memo", "title": "updated.md", "folder": "round_1"}, source="button", confirmed=True)
        host.push_screen.assert_not_called()
        host._set_status.assert_called_once_with("Updated memo.")

    async def test_cancel_does_not_dispatch_or_change_status(self):
        host = UpdateHost()
        await host._project_update_callback("memo")(None)
        host.dispatch_app_action.assert_not_called()
        host._set_status.assert_not_called()

    async def test_authenticated_host_without_optional_password_cache_still_dispatches(self):
        host = UpdateHost()
        del host._unlocked_project_access
        await host._project_update_callback("memo")(("updated.md", "round_1"))
        self.assertEqual(host.dispatch_app_action.await_count, 1)

    async def test_old_form_refuses_project_unlock_or_source_replacement(self):
        for changed in ("root", "adapter", "access", "cleared_access", "source"):
            with self.subTest(changed=changed):
                host = UpdateHost()
                callback = host._project_update_callback("memo")
                if changed == "source":
                    host._document_id_by_slug["memo"] = "memos/different.md"
                elif changed == "cleared_access":
                    host._unlocked_project_access = None
                else:
                    setattr(host, {"root": "_project_root", "adapter": "_engine_adapter", "access": "_unlocked_project_access"}[changed], object())
                await callback(("updated.md", "round_1"))
                host.dispatch_app_action.assert_not_called()
                host.push_screen.assert_called_once()
                notice = host.push_screen.call_args.args[0]
                self.assertEqual((notice.title_text, notice.has_class("operation-failed")), ("Item Not Updated", True))
                self.assertIn("project or document changed", host._set_status.call_args.args[0])

    async def test_native_conflict_choices_also_use_dispatcher(self):
        for choice in ("rename", "replace", "cancel"):
            with self.subTest(choice=choice):
                host = UpdateHost()
                host.dispatch_app_action.side_effect = [AppActionResult("pending_confirmation", "Name conflict.",
                    card={"action_id": "update_selected_project_item"}), AppActionResult("completed", "Handled choice.")]
                await host._project_update_callback("memo")(("occupied.md", "round_1"))
                self.assertIsInstance(host.push_screen.call_args.args[0], DuplicateDocumentModal)
                callback = host.push_screen.call_args.kwargs["callback"]
                await callback((choice, "alternate.md" if choice == "rename" else None))
                payload = {"document": "memo", "title": "occupied.md", "folder": "round_1", "duplicate_action": choice}
                if choice == "rename":
                    payload["duplicate_title"] = "alternate.md"
                if choice != "cancel":
                    payload["_reviewed_update_source"] = ("memos/source.md", "id:memos/source.md", "version:memos/source.md")
                if choice == "replace":
                    target = "memos/round_1/occupied.md"
                    payload["_reviewed_update_replacement"] = (target, f"id:{target}", f"version:{target}")
                host.dispatch_app_action.assert_awaited_with("update_selected_project_item", payload, source="button", confirmed=True)
                self.assertEqual(host.dispatch_app_action.await_count, 2)

    async def test_refused_dispatch_does_not_open_another_modal(self):
        host = UpdateHost()
        host.dispatch_app_action.return_value = AppActionResult("refused", "Open and unlock a project first.")
        await host._project_update_callback("memo")(("updated.md", "round_1"))
        host.push_screen.assert_not_called()
        host._set_status.assert_called_once_with("Open and unlock a project first.")
