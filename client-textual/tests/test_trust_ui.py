from __future__ import annotations

import asyncio
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, PropertyMock, patch

from textual.widgets import Input, Button
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.layout.trust_modals import ProjectUnlockModal, RecoveryKeyModal, ChoiceModal, ResearchConsentModal, SearchDownloadModal
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentialStore
from exegesis_textual.services import setup
from exegesis_textual.workflow.mistral_chat import MistralChatBackend
from exegesis_textual.layout.model_settings_controller import ModelSettingsControllerMixin
from exegesis_textual.layout.trust_controller import TrustControllerMixin
from exegesis_textual.engine_adapter import ShellEngineAdapter


class TrustUITests(unittest.IsolatedAsyncioTestCase):
    def test_profile_change_recovers_readiness_from_public_open_state(self):
        for opened, profile, ready in (
            (True, "confidential", True),
            (True, "standard", False),
            (False, "confidential", False),
        ):
            with self.subTest(opened=opened, profile=profile):
                adapter = ShellEngineAdapter(SimpleNamespace(
                    has_project_store=opened,
                    active_confidentiality_profile=profile,
                ))
                pane = Mock()
                host = SimpleNamespace(
                    _current_project_is_confidential=lambda: True,
                    _current_project_name="Review Project",
                    _engine_adapter=adapter,
                    _project_ready=False,
                    _sync_workspace_availability=Mock(),
                    query_one=Mock(return_value=pane),
                    _refresh_basket_from_engine=Mock(),
                )
                with patch.object(
                    ShellEngineAdapter, "project_store", new_callable=PropertyMock,
                    side_effect=AssertionError("profile recovery read the private store"),
                ):
                    ModelSettingsControllerMixin._recover_project_ready_after_profile_change(host)
                self.assertIs(host._project_ready, ready)
                if ready:
                    host._sync_workspace_availability.assert_called_once_with()
                    pane.set_project_name.assert_called_once_with("Review Project")
                    host._refresh_basket_from_engine.assert_called_once_with()
                else:
                    host._sync_workspace_availability.assert_not_called()
                    pane.set_project_name.assert_not_called()
                    host._refresh_basket_from_engine.assert_not_called()

    async def test_indexing_autosave_does_not_overwrite_notebook_while_project_opens(self):
        snapshot = {"version": 1, "active_slug": "chat-02", "composer_draft": "Unsaved synthetic text", "chats": []}
        blank = {"version": 1, "active_slug": "chat-main", "composer_draft": "", "chats": []}
        reset_started = asyncio.Event()
        finish_reset = asyncio.Event()
        current_snapshot = blank

        async def reset_for_project(restored):
            nonlocal current_snapshot
            reset_started.set()
            await finish_reset.wait()
            current_snapshot = restored

        pane = SimpleNamespace(reset_for_project=reset_for_project, project_snapshot=lambda: current_snapshot, chats={})
        host = SimpleNamespace(query_one=lambda _: pane, query=lambda _: [pane], is_mounted=True, _project_ready=False,
            _notebook_digest="", _engine_adapter=ShellEngineAdapter(SimpleNamespace(has_project_store=True, save_project_notebook=Mock())),
            _trust_io=AsyncMock())
        restoring = asyncio.create_task(TrustControllerMixin._restore_notebook(host, snapshot))
        await reset_started.wait()
        try:
            await TrustControllerMixin._persist_notebook(host)
            host._trust_io.assert_not_awaited()
        finally:
            finish_reset.set()
            await restoring
        host._project_ready = True
        await TrustControllerMixin._persist_notebook(host)
        host._trust_io.assert_not_awaited()

    async def test_restored_unchanged_notebook_does_not_rewrite_metadata(self):
        from copy import deepcopy
        snapshot = {"version": 1, "active_slug": "chat-main", "chats": [{"slug": "chat-main", "title": "Main Chat",
            "messages": [], "history": [], "command_history": []}]}
        pane = SimpleNamespace(reset_for_project=AsyncMock(), project_snapshot=lambda: deepcopy(snapshot), chats={})
        host = SimpleNamespace(query_one=lambda _: pane, query=lambda _: [pane], is_mounted=True, _project_ready=True, _notebook_digest="",
            _engine_adapter=ShellEngineAdapter(SimpleNamespace(has_project_store=True, save_project_notebook=Mock())),
            _trust_io=AsyncMock())
        await TrustControllerMixin._restore_notebook(host, snapshot)
        pane.reset_for_project.assert_awaited_once_with(snapshot)
        await TrustControllerMixin._persist_notebook(host)
        await TrustControllerMixin._persist_notebook(host)
        host._trust_io.assert_not_awaited()

    async def test_restored_pending_notebook_is_safely_normalized_and_saved_once(self):
        from copy import deepcopy
        import hashlib
        from exegesis_textual.services.notebook_state import decode, encode, storage_snapshot
        snapshot = {"version": 1, "active_slug": "chat-main", "chats": [{"slug": "chat-main", "title": "Main Chat",
            "messages": [], "history": [{"record_type": "HistoryActionRequestEntry", "fields": {}}], "command_history": []}]}
        restored = deepcopy(snapshot)
        restored["chats"][0]["history"] = [encode(decode(entry)) for entry in snapshot["chats"][0]["history"]]
        self.assertEqual(restored["chats"][0]["history"][0]["record_type"], "HistoryStatusEntry")
        pane = SimpleNamespace(reset_for_project=AsyncMock(), project_snapshot=lambda: restored, chats={})
        host = SimpleNamespace(query_one=lambda _: pane, query=lambda _: [pane], is_mounted=True, _project_ready=True, _notebook_digest="",
            _engine_adapter=ShellEngineAdapter(SimpleNamespace(has_project_store=True, save_project_notebook=Mock())),
            _trust_io=AsyncMock())
        await TrustControllerMixin._restore_notebook(host, snapshot)
        self.assertEqual(host._notebook_digest, hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest())
        await TrustControllerMixin._persist_notebook(host)
        host._trust_io.assert_awaited_once_with(host._engine_adapter.service.save_project_notebook, storage_snapshot(restored))
        await TrustControllerMixin._persist_notebook(host)
        self.assertEqual(host._trust_io.await_count, 1)
        self.assertEqual(snapshot["chats"][0]["history"][0]["record_type"], "HistoryActionRequestEntry")

    async def test_missing_notebook_snapshot_still_saves_initial_state(self):
        snapshot = {"version": 1, "active_slug": "chat-main", "chats": []}
        pane = SimpleNamespace(reset_for_project=AsyncMock(), project_snapshot=lambda: snapshot, chats={})
        host = SimpleNamespace(query_one=lambda _: pane, query=lambda _: [pane], is_mounted=True, _project_ready=True, _notebook_digest="old",
            _engine_adapter=ShellEngineAdapter(SimpleNamespace(has_project_store=True, save_project_notebook=Mock())),
            _trust_io=AsyncMock())
        await TrustControllerMixin._restore_notebook(host, None)
        self.assertEqual(host._notebook_digest, "")
        await TrustControllerMixin._persist_notebook(host)
        host._trust_io.assert_awaited_once_with(host._engine_adapter.service.save_project_notebook, snapshot)

    async def test_lock_settling_stops_index_before_pending_reads(self):
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        order = []
        async def read():
            await stopped.wait()
            order.append("read")
        pending = asyncio.create_task(read())
        def close():
            order.append("close")
            loop.call_soon_threadsafe(stopped.set)
        async def io(function):
            return await asyncio.to_thread(function)
        class Workers(list):
            def cancel_group(self, node, group):
                return []
        screen = object()
        app = SimpleNamespace(workers=Workers(), screen=screen, default_screen=screen,
            query_one=lambda selector: SimpleNamespace(stop_project_requests=AsyncMock()),
            _index_runtime=SimpleNamespace(close=close), _trust_io=io, _trust_io_tasks={pending})
        try:
            await asyncio.wait_for(TrustControllerMixin._settle_project_workers(app), 2)
            self.assertEqual(order, ["close", "read"])
            self.assertIsNone(app._index_runtime)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_unmount_stops_index_worker_before_waiting_for_pending_io(self):
        from exegesis_engine.api import ExegesisAppService
        loop = asyncio.get_running_loop()
        stopped = asyncio.Event()
        steps = []
        async def pending_read():
            await stopped.wait()
            steps.append("read-completed")
        pending = asyncio.create_task(pending_read())
        def stop_index():
            steps.append("index-stopped")
            loop.call_soon_threadsafe(stopped.set)
        async def io(function):
            return await asyncio.to_thread(function)
        service = ExegesisAppService()
        retrieval = Mock()
        retrieval.close.side_effect = lambda: steps.append("retrieval-closed")
        service._retrieval_service = retrieval
        app = SimpleNamespace(_shutting_down=False, _cancel_local_search_download=Mock(), _download_runtime=None,
            _trust_io_tasks={pending}, _trust_io=io, _index_runtime=SimpleNamespace(close=stop_index),
            _engine_adapter=ShellEngineAdapter(service))
        try:
            await asyncio.wait_for(TrustControllerMixin.on_unmount(app), timeout=2)
            self.assertEqual(steps, ["index-stopped", "read-completed", "retrieval-closed"])
            retrieval.close.assert_called_once_with()
            self.assertTrue(app._shutting_down)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_project_security_controller_uses_sentence_case_for_forget_label(self):
        app = SimpleNamespace(
            _engine_adapter=ShellEngineAdapter(SimpleNamespace(has_project_store=True)),
            _handle_project_security_choice=AsyncMock(), push_screen_wait=AsyncMock(),
            _trust_io=AsyncMock(),
        )
        await TrustControllerMixin.action_project_security(app)
        picker = app.push_screen_wait.await_args.args[0]
        self.assertIn(("forget", "Forget saved password"), picker.choices)
        self.assertIn("Forget saved password removes", picker.message_text)
        self.assertTrue(picker.has_class("project-security"))
        app._handle_project_security_choice.assert_not_called()

    async def test_registered_recovery_rotation_keeps_the_reviewed_envelope(self):
        from exegesis_engine.api.project_credentials import ProjectCredentialTarget
        from exegesis_engine.storage.project_store import ProjectStore
        from exegesis_textual.layout.trust_modals import SettingsPickerModal
        from exegesis_textual.services.project_security import ProjectCredentials

        password = "synthetic-project-password"
        reset_password = "synthetic-reset-project-password"
        old_key = "synthetic-recovery-key"
        document = "drafts/current_draft.md"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json"),
            "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1",
        }):
            projects = Path(tmp) / "projects"
            root = projects / "a-project"
            other_root = projects / "b-project"
            remembered = ProjectCredentialStore(InMemoryCredentialStore())
            for project in (root, other_root):
                store = ProjectStore(project, password=password, recovery_key=old_key)
                store.create_document(document, f"synthetic {project.name} content")
                remembered.remember_verified(project, ProjectCredentials(password=password, remember=True), store.db)
            for step in setup.STEPS:
                setup.complete_setup_step(step)
            setup.save_sharing_preference(False)
            initial_target = ProjectCredentialTarget.capture(root)
            unrelated_target = ProjectCredentialTarget.capture(other_root)
            app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=projects)
            with patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=remembered):
                async with app.run_test(size=(120, 52)) as pilot:
                    async def wait_for(predicate):
                        for _ in range(100):
                            await pilot.pause(0.05)
                            if predicate():
                                return
                        self.assertTrue(predicate(), f"Unexpected screen: {type(app.screen).__name__}")

                    await wait_for(lambda: app._project_ready)
                    self.assertEqual(app._project_root, root)
                    await app.dispatch_app_action("project_security", source="palette")
                    await wait_for(lambda: isinstance(app.screen, SettingsPickerModal))
                    picker = app.screen

                    async def click(selector):
                        await wait_for(lambda: any(widget.region.width and widget.region.height
                                                  for widget in app.screen.query(selector)))
                        self.assertTrue(await pilot.click(selector))

                    async def enter_password():
                        await click("#trust-recovery")
                        await wait_for(lambda: bool(app.screen.query("#project-password")))
                        app.screen.query_one("#project-password", Input).value = password

                    await enter_password()
                    await click("#trust-cancel")
                    await wait_for(lambda: app.screen is picker)
                    initial_target.require_current()

                    await enter_password()
                    independent = ProjectStore(root, password=password, existing_only=True)
                    newer_key = independent.db.reset_recovery_key_with_password(password)
                    independent.db.clear_decrypted_cache()
                    newer_target = ProjectCredentialTarget.capture(root)
                    self.assertEqual(newer_target.project_id, initial_target.project_id)
                    await pilot.press("enter")
                    await wait_for(lambda: isinstance(app.screen, (ChoiceModal, RecoveryKeyModal))
                                   and app.screen is not picker and not isinstance(app.screen, ProjectUnlockModal))
                    self.assertEqual(app.screen.title_text, "Recovery Rotation Failed")
                    newer_target.require_current()
                    newer_target.verify_recovery_key(newer_key)
                    await click("#trust-ok")
                    await wait_for(lambda: app.screen is picker)

                    await enter_password()
                    await pilot.press("enter")
                    await wait_for(lambda: bool(app.screen.query("#project-recovery-copy")))
                    new_key = app.screen.query_one("#project-recovery-copy", Input).value
                    self.assertNotIn(new_key, (old_key, newer_key))
                    await click("#trust-ack")
                    await wait_for(lambda: app.screen is picker)
                    await enter_password()
                    await click("#trust-forgot")
                    await wait_for(lambda: bool(app.screen.query("#project-recovery")))
                    app.screen.query_one("#project-recovery", Input).value = new_key
                    await click("#trust-recover")
                    await wait_for(lambda: bool(app.screen.query("#project-password-confirm")))
                    app.screen.query_one("#project-password", Input).value = reset_password
                    app.screen.query_one("#project-password-confirm", Input).value = reset_password
                    await click("#trust-unlock")
                    await wait_for(lambda: bool(app.screen.query("#project-recovery-copy")))
                    final_key = app.screen.query_one("#project-recovery-copy", Input).value
                    self.assertNotIn(final_key, (old_key, newer_key, new_key))
                    await click("#trust-ack")
                    await wait_for(lambda: app.screen is picker)
            unrelated_target.require_current()
            reopened = ProjectStore(root, recovery_key=final_key, existing_only=True)
            self.assertEqual(reopened.project_id, initial_target.project_id)
            self.assertEqual(reopened.read_document(document)[1], "synthetic a-project content")
            self.assertTrue(reopened.db.verify_password(reset_password))
            self.assertFalse(reopened.db.verify_password(password))
            self.assertFalse(reopened.db.verify_recovery_key(old_key))
            self.assertFalse(reopened.db.verify_recovery_key(newer_key))
            self.assertFalse(reopened.db.verify_recovery_key(new_key))

    async def test_rotation_failure_acknowledgement_omits_internal_error_and_credentials(self):
        from exegesis_textual.services.project_security import ProjectCredentials

        async def trust_io(func, *args, **kwargs):
            return func(*args, **kwargs)

        access = (Path("synthetic-project"), ProjectCredentials(password="synthetic-existing-password"))
        adapter = MagicMock()
        target = adapter.capture_recovery_key_rotation_target.return_value
        adapter.rotate_unlocked_project_recovery_key.side_effect = RuntimeError("synthetic-internal-detail /private/research sk-synthetic-secret")
        app = SimpleNamespace(_engine_adapter=adapter, _project_root=access[0], _project_ready=True,
            _trust_io=trust_io, _set_status=Mock(), _unlocked_project_access=access,
            push_screen_wait=AsyncMock(side_effect=[ProjectCredentials(password="synthetic-invalid-password"), "ok"]))
        await TrustControllerMixin._handle_project_security_choice(app, "recovery", adapter)
        self.assertEqual(app._unlocked_project_access, access)
        adapter.rotate_unlocked_project_recovery_key.assert_called_once_with(target, password="synthetic-invalid-password", recovery_key=None)
        self.assertEqual(app.push_screen_wait.await_count, 2)
        failure = app.push_screen_wait.await_args.args[0]
        self.assertIsInstance(failure, ChoiceModal)
        self.assertEqual(failure.title_text, "Recovery Rotation Failed")
        self.assertEqual(failure.choices, (("ok", "OK"),))
        self.assertTrue(failure.has_class("security-failed"))
        for sentinel in ("synthetic-internal-detail", "/private/research", "sk-synthetic-secret", "synthetic-invalid-password"):
            self.assertNotIn(sentinel, failure.message_text)

    async def test_security_picker_colors_and_centered_cancel_are_scoped(self):
        from textual.app import App
        from exegesis_textual.layout.trust_modals import SettingsPickerModal

        for scoped in (False, True):
            modal = SettingsPickerModal("Project Security" if scoped else "Other Settings", "Test settings", (
                ("password", "Change password"), ("recovery", "Rotate recovery key"),
                ("forget", "Forget saved password" if scoped else "Forget Saved Password"), ("lock", "Lock project"), ("close", "Cancel" if scoped else "Close")), {})
            if scoped:
                modal.add_class("project-security")
            app = App()
            async with app.run_test(size=(120, 52)) as pilot:
                await app.push_screen(modal)
                await pilot.pause()
                variants = {button.id: button.variant for button in modal.query(Button)}
                expected = {"trust-password": "warning" if scoped else "primary",
                            "trust-recovery": "error" if scoped else "primary",
                            "trust-forget": "error" if scoped else "primary",
                            "trust-lock": "warning" if scoped else "primary",
                            "trust-close": "default"}
                self.assertEqual(variants, expected)
                self.assertEqual(modal.query_one("#trust-forget", Button).label.plain,
                                 "Forget saved password" if scoped else "Forget Saved Password")
                cancel = modal.query_one("#trust-close", Button)
                self.assertEqual(cancel.label.plain, "Cancel" if scoped else "Close")
                if scoped:
                    row = modal.query_one(".security-cancel-row")
                    self.assertLessEqual(abs(cancel.region.x * 2 + cancel.region.width - row.region.x * 2 - row.region.width), 2)
                    self.assertGreaterEqual(cancel.region.y, modal.query_one("#trust-lock", Button).region.bottom)
                    self.assertEqual(list(row.query(Button)), [cancel])
                else:
                    self.assertFalse(list(modal.query(".security-cancel-row")))
                with patch.object(modal, "dismiss") as dismiss:
                    self.assertTrue(await pilot.click("#trust-close"))
                    dismiss.assert_called_once_with("close")

    async def test_failed_manual_unlock_acknowledges_generic_error_and_closes_temporary_service(self):
        from exegesis_textual.services.project_security import ProjectCredentials

        def fail_open(*args, **kwargs):
            raise RuntimeError("synthetic-private-exception /private/research sk-synthetic-secret")

        async def trust_io(func, *args, **kwargs):
            return func(*args, **kwargs)

        prior = (Path("prior-project"), ProjectCredentials(password="synthetic-prior-password"))
        prior_adapter = Mock()
        app = SimpleNamespace(
            _project_root_for_slug=lambda slug: Path("selected-project"),
            _current_project_is_confidential=lambda: False,
            _manual_unlock_required=False, _project_ready=True, _unlocked_project_access=prior,
            _engine_adapter=prior_adapter,
            _trust_io=trust_io, _set_status=Mock(),
            push_screen_wait=AsyncMock(side_effect=[ProjectCredentials(password="synthetic-wrong-password"), "ok"]),
        )
        store = Mock()
        store.remembered.return_value = None
        service = Mock()
        adapter = Mock()
        adapter.open_existing_project_for_unlock.side_effect = fail_open
        with patch("exegesis_textual.layout.trust_controller.project_envelope_id", return_value="synthetic-project-id"), \
             patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=store), \
             patch("exegesis_textual.layout.trust_controller.ExegesisAppService", return_value=service), \
             patch("exegesis_textual.layout.trust_controller.ShellEngineAdapter", return_value=adapter):
            result = await TrustControllerMixin._open_project_interactively(app, "Selected", created=False, project_slug="selected")
        self.assertFalse(result)
        adapter.open_existing_project_for_unlock.assert_called_once_with(Path("selected-project"),
            password="synthetic-wrong-password", recovery_key=None, expected_project_id="synthetic-project-id")
        self.assertEqual(app._unlocked_project_access, prior)
        self.assertGreaterEqual(service.close.call_count, 1)
        self.assertIs(app._engine_adapter, prior_adapter)
        prior_adapter.service.close.assert_not_called()
        self.assertEqual(app.push_screen_wait.await_count, 2)
        failure = app.push_screen_wait.await_args.args[0]
        self.assertIsInstance(failure, ChoiceModal)
        self.assertEqual(failure.title_text, "Project Unlock Failed")
        self.assertEqual(failure.choices, (("ok", "OK"),))
        self.assertTrue(failure.has_class("unlock-failed"))
        self.assertIn("Existing project data has been preserved.", failure.message_text)
        for sentinel in ("synthetic-private-exception", "/private/research", "sk-synthetic-secret", "synthetic-wrong-password"):
            self.assertNotIn(sentinel, failure.message_text)

    async def test_password_forms_clear_both_fields_on_submit_cancel_and_escape(self):
        from textual.app import App
        from exegesis_textual.layout.trust_modals import ChangeProjectPasswordModal
        for factory in (lambda: ProjectUnlockModal(creating=True), ChangeProjectPasswordModal):
            for action in ("unlock", "cancel", "escape"):
                with self.subTest(form=factory, action=action):
                    app, modal = App(), factory()
                    async with app.run_test(size=(100, 32)) as pilot:
                        await app.push_screen(modal)
                        await pilot.pause()
                        fields = [modal.query_one(s, Input) for s in ("#project-password", "#project-password-confirm")]
                        for field in fields:
                            field.value = "synthetic-form-test-password"
                        with patch.object(modal, "dismiss") as dismiss:
                            if action == "escape":
                                modal.action_cancel()
                            else:
                                modal.choose(action)
                            dismiss.assert_called_once()
                        self.assertTrue(all(field.value == "" for field in fields))

    async def test_recovery_form_clears_key_on_cancel_and_escape(self):
        from textual.app import App
        from exegesis_textual.layout.trust_modals import ProjectRecoveryModal
        for action in ("cancel", "escape"):
            app, modal = App(), ProjectRecoveryModal()
            async with app.run_test(size=(100, 32)) as pilot:
                await app.push_screen(modal)
                await pilot.pause()
                field = modal.query_one("#project-recovery", Input)
                field.value = "synthetic-nonfunctional-key"
                with patch.object(modal, "dismiss") as dismiss:
                    if action == "escape":
                        modal.action_cancel()
                    else:
                        modal.choose(action)
                    dismiss.assert_called_once_with(None)
                self.assertEqual(field.value, "")

    def test_unlock_offers_only_supported_access_actions(self):
        self.assertEqual(ProjectUnlockModal(creating=False).choices,
            (("unlock", "Unlock"), ("forgot", "Forgot Password"), ("cancel", "Cancel")))

    async def test_unlock_cancel_is_centered_below_forgot_and_unlock_without_changing_create(self):
        from textual.app import App
        from exegesis_textual.layout.trust_modals import ChangeProjectPasswordModal
        for modal in (ProjectUnlockModal(), ProjectUnlockModal(creating=True), ChangeProjectPasswordModal()):
            app = App()
            async with app.run_test(size=(120, 52)) as pilot:
                await app.push_screen(modal)
                await pilot.pause()
                if modal.creating:
                    self.assertFalse(list(modal.query(".unlock-cancel-row")))
                    self.assertEqual(modal.query_one("#trust-cancel", Button).variant, "default")
                    continue
                buttons = list(modal.query(Button))
                self.assertEqual([button.id for button in buttons], ["trust-unlock", "trust-forgot", "trust-cancel"])
                unlock, forgot, cancel = buttons
                self.assertEqual([button.variant for button in buttons], ["primary", "error", "default"])
                self.assertEqual(forgot.region.y, unlock.region.y)
                self.assertLess(unlock.region.x, forgot.region.x)
                self.assertGreater(cancel.region.y, unlock.region.y)
                actions = modal.query_one(".trust-actions").region
                self.assertLessEqual(abs((cancel.region.x * 2 + cancel.region.width) - (actions.x * 2 + actions.width)), 1)
                with patch.object(modal, "choose") as choose:
                    await pilot.click("#project-password")
                    await pilot.press("enter")
                    choose.assert_called_once_with("unlock")

    async def test_enter_after_password_submits_unlock_for_open_and_rotation(self):
        from textual.app import App
        from exegesis_textual.services.project_security import ProjectCredentials

        for error in ("", "Authenticate with the project password to generate a replacement recovery key."):
            app = App()
            modal = ProjectUnlockModal(error=error)
            async with app.run_test(size=(120, 52)) as pilot:
                await app.push_screen(modal)
                await pilot.pause()
                field = modal.query_one("#project-password", Input)
                field.value = "synthetic-enter-test-password"
                field.focus()
                with patch.object(modal, "dismiss") as dismiss:
                    await pilot.press("enter")
                    dismiss.assert_called_once()
                    credentials = dismiss.call_args.args[0]
                    self.assertIsInstance(credentials, ProjectCredentials)
                    self.assertEqual(credentials.password, "synthetic-enter-test-password")
                    self.assertFalse(credentials.remember)
                self.assertEqual(field.value, "")

    async def test_fresh_setup_skips_without_creating_placeholder_project(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json"),
            "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1",
        }):
            root = Path(tmp) / "projects"
            app = QualShellApp(MistralChatBackend(credential_store=InMemoryCredentialStore()), projects_base_dir=root)
            self.assertEqual(list(root.iterdir()), [])
            async with app.run_test(size=(120, 52)) as pilot:
                await pilot.pause()
                self.assertIsInstance(app.screen, ChoiceModal)
                self.assertEqual(app.screen.query_one("#trust-ack").variant, "primary")
                self.assertEqual(app.screen.query_one("#trust-quit").variant, "error")
                self.assertFalse(list(app.screen.query("#trust-later")))
                blocked = await app.dispatch_app_action("new_project", source="palette")
                self.assertEqual(blocked.status, "refused")
                await pilot.click("#trust-ack")
                await pilot.pause()
                app.screen.query_one("#model-settings-skip").scroll_visible(animate=False)
                await pilot.pause()
                await pilot.click("#model-settings-skip")
                await pilot.pause()
                await pilot.click("#trust-later")
                await pilot.pause()
                sharing = app.screen
                self.assertEqual(app.focused.id, "trust-dont_share")
                await pilot.press("escape")
                self.assertIs(app.screen, sharing)
                self.assertTrue(setup.needs_setup_step("sharing"))
                blocked = await app.dispatch_app_action("new_project", source="palette")
                self.assertEqual(blocked.status, "refused")
                self.assertEqual(app.screen.query_one("#trust-dont_share").variant, "primary")
                await pilot.click("#trust-dont_share")
                await pilot.pause()
                await pilot.click("#project-name-cancel")
                await pilot.pause()
                self.assertFalse(app._project_ready)
                self.assertFalse(app.query_one("#project-new-project").is_disabled)
                self.assertFalse(app.query_one("#project-open-project").is_disabled)
                self.assertFalse(app.query_one("#document-column").display)
                self.assertEqual(list(root.iterdir()), [])
                self.assertFalse(setup.needs_setup_step("search"))
                result = await app.dispatch_app_action("create_draft", {"title": "No"}, source="button")
                self.assertEqual(result.status, "refused")
                await pilot.click("#project-new-project")
                await pilot.pause()
                self.assertTrue(list(app.screen.query("#project-name-input")))
                self.assertFalse(list(app.screen.query("#project-name-create-confidential")))
                await pilot.click("#project-name-cancel")
                app.run_worker(app.action_privacy_settings())
                await pilot.pause()
                self.assertEqual(app.screen.current_choice, "dont_share")
                await pilot.click("#trust-share")
                await pilot.pause()
                self.assertEqual(setup.view_sharing_choice(), "share")
                self.assertFalse(setup.load_textual_settings()["design_research_consent"]["consented"])
                self.assertIsInstance(app.screen, ResearchConsentModal)
                self.assertEqual(len(list(app.screen.query(Button))), 2)
                self.assertTrue(app.screen.query_one(".trust-title").styles.text_style.bold)
                self.assertEqual(app.focused.id, "trust-decline")
                await pilot.press("escape")
                self.assertIsInstance(app.screen, ResearchConsentModal)
                await pilot.click("#trust-decline")
                await pilot.pause()
                self.assertIs(setup.research_consent_choice(), False)
                self.assertEqual(setup.view_sharing_choice(), "share")
                for button, status in (("consent", "consented"), ("decline", "withdrawn")):
                    app.run_worker(app.action_privacy_settings())
                    await pilot.pause()
                    await pilot.click("#trust-share")
                    await pilot.pause()
                    await pilot.click(f"#trust-{button}")
                    await pilot.pause()
                    self.assertEqual(setup.load_textual_settings()["design_research_consent"]["status"], status)
                    self.assertEqual(setup.view_sharing_choice(), "share")

    async def test_create_password_project_and_show_recovery_key(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json"),
            "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1",
        }):
            for step in setup.STEPS:
                setup.complete_setup_step(step, skipped=step != "privacy")
            setup.save_sharing_preference(False)
            setup.complete_setup_step("sharing")
            app = QualShellApp(MistralChatBackend(credential_store=InMemoryCredentialStore()), projects_base_dir=Path(tmp) / "projects")
            remembered = ProjectCredentialStore(InMemoryCredentialStore())
            with patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=remembered):
                async with app.run_test(size=(120, 52)) as pilot:
                    await pilot.pause()
                    app.screen.query_one("#project-name-input", Input).value = "Test Research"
                    await pilot.click("#project-name-create")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ProjectUnlockModal)
                    app.screen.query_one("#project-password", Input).value = "test-project-password"
                    app.screen.query_one("#project-password-confirm", Input).value = "test-project-password"
                    await pilot.click("#trust-unlock")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if isinstance(app.screen, RecoveryKeyModal):
                            break
                    self.assertIsInstance(app.screen, RecoveryKeyModal)
                    recovery = app.screen.query_one("#project-recovery-copy", Input).value
                    self.assertTrue(recovery)
                    await pilot.click("#trust-ack")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if app._project_ready:
                            break
                    self.assertTrue(app._project_ready)
                    db = app._engine_adapter.service._project_store.db
                    self.assertTrue(db.verify_password("test-project-password"))
                    self.assertTrue(db.verify_recovery_key(recovery))
                    self.assertFalse(app.query_one("#shell-body").disabled)
                    from exegesis_textual.workflow.workflow_pane import WorkflowPane, HistoryTextEntry
                    marker = "SYNTHETIC-NOTEBOOK-MUST-STAY-ENCRYPTED-77819"
                    pane = app.query_one(WorkflowPane)
                    pane.active_chat.history_entries = [HistoryTextEntry("user", marker), HistoryTextEntry("assistant", marker)]
                    from exegesis_textual.workflow import workflow_pane as workflow_pane_module
                    self.assertFalse(hasattr(workflow_pane_module, "WORKFLOW_ARTIFACTS_DIR"))
                    legacy_transcripts = Path(workflow_pane_module.__file__).resolve().parents[3] / ".artifacts" / "transcripts"
                    legacy_before = sorted(legacy_transcripts.rglob("*")) if legacy_transcripts.exists() else []
                    saved = pane.save_active_transcript()
                    compacted = pane.compact_active_chat()
                    await pilot.pause()
                    legacy_after = sorted(legacy_transcripts.rglob("*")) if legacy_transcripts.exists() else []
                    self.assertEqual(legacy_after, legacy_before)
                    self.assertFalse(saved.exists())
                    self.assertIsNotNone(compacted)
                    self.assertFalse(compacted.exists())
                    self.assertIn(marker, app._engine_adapter.read_document(saved.relative_to(app._project_root.resolve()).as_posix()))
                    await app._persist_notebook()
                    for artifact in app._project_root.rglob("*"):
                        if artifact.is_file():
                            self.assertNotIn(marker.encode(), artifact.read_bytes(), artifact)
                    self.assertFalse(list(app._project_root.rglob("*.md")))
                    remembered.store.set_secret(db.get_project_id(), "stale-keyring-password")
                    app._unlocked_project_access = None
                    app._request_project_switch(app._current_project_name, created=False, project_slug=app._current_project_slug)
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if isinstance(app.screen, ProjectUnlockModal):
                            break
                    self.assertIsInstance(app.screen, ProjectUnlockModal)
                    await pilot.press("escape")
                    await pilot.pause()
                    self.assertTrue(app._project_ready)
                    self.assertIs(app._engine_adapter.service._project_store.db, db)
                    remembered.store.set_secret(db.get_project_id(), "test-project-password")
                    from exegesis_textual.services.model_settings import ModelSettings, default_model_settings_for_provider
                    local = ModelSettings(provider="local_openai", model="synthetic-local")
                    await app._handle_model_settings_result(("save", local, ""))
                    self.assertTrue(app._project_ready)
                    self.assertEqual(app._engine_adapter.service.active_confidentiality_profile, "confidential")
                    self.assertTrue(app._current_project_is_confidential())
                    pane.active_chat.history_entries = [HistoryTextEntry("assistant", "LOCAL-ONLY-REPLAY-4182")]
                    await app._persist_notebook()
                    await app._handle_model_settings_result(("save", default_model_settings_for_provider("mistral"), ""))
                    self.assertTrue(app._project_ready)
                    self.assertEqual(app._engine_adapter.service.active_confidentiality_profile, "standard")
                    self.assertIn("LOCAL-ONLY-REPLAY-4182", json.dumps(pane.project_snapshot()))
                    await app._handle_model_settings_result(("save", local, ""))
                    self.assertIn("LOCAL-ONLY-REPLAY-4182", json.dumps(pane.project_snapshot()))

    async def test_quit_or_escape_cannot_acknowledge_data_handling(self):
        for answer in (None, "quit"):
            app = SimpleNamespace(_repo_root=lambda: Path("/unused"),
                push_screen_wait=AsyncMock(return_value=answer), exit=Mock())
            with patch.object(setup, "needs_setup_step", return_value=True), patch.object(setup, "complete_setup_step") as record:
                self.assertFalse(await TrustControllerMixin._run_setup_steps(app))
                record.assert_not_called()
                app.exit.assert_called_once()

    async def test_restart_resumes_pending_research_after_sharing_was_saved(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json"),
            "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1",
        }):
            for step in setup.STEPS:
                setup.complete_setup_step(step)
            setup.save_sharing_preference(True)
            app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=Path(tmp) / "projects")
            async with app.run_test(size=(120, 52)) as pilot:
                await pilot.pause()
                self.assertIsInstance(app.screen, ResearchConsentModal)
                self.assertFalse(app.check_action("show_palette", ()))
                await pilot.click("#trust-decline")
                await pilot.pause()
                self.assertFalse(setup.needs_research_consent())
                self.assertTrue(list(app.screen.query("#project-name-input")))

    async def test_verified_download_screen_only_offers_close(self):
        app = SimpleNamespace(_local_search_status="Nomic Q8 downloaded and verified.",
            _download_runtime=SimpleNamespace(snapshot=lambda: SimpleNamespace(state="ready")),
            _repo_root=lambda: Path("/unused"), _trust_io=AsyncMock(return_value=True),
            push_screen_wait=AsyncMock(return_value="close"))
        with patch("exegesis_engine.rag.downloader.ModelDownloader"):
            await TrustControllerMixin.action_local_search_settings(app)
        self.assertEqual(app.push_screen_wait.call_args.args[0].choices, (("close", "Close"),))
        app._trust_io.return_value = False
        with patch("exegesis_engine.rag.downloader.ModelDownloader"):
            await TrustControllerMixin.action_local_search_settings(app)
        self.assertIsInstance(app.push_screen_wait.call_args.args[0], SearchDownloadModal)
        self.assertEqual(app.push_screen_wait.call_args.args[0].choices[0][0], "download")

    async def test_missing_download_offers_only_download_or_later(self):
        app = SimpleNamespace(_local_search_status="Model missing.", _download_runtime=None,
            _repo_root=lambda: Path("/unused"), _trust_io=AsyncMock(return_value=False),
            push_screen_wait=AsyncMock(return_value=None))
        with patch("exegesis_engine.rag.downloader.ModelDownloader"):
            await TrustControllerMixin.action_local_search_settings(app)
        self.assertEqual(app.push_screen_wait.call_args.args[0].choices,
                         (("download", "Download now (146.1 MB)"), ("later", "Continue with keyword search")))
        self.assertTrue(app.push_screen_wait.call_args.args[0].message_text.startswith("Search by meaning isn't set up yet"))
        with patch("exegesis_engine.rag.downloader.ModelDownloader"):
            await TrustControllerMixin.action_local_search_settings(app, first_launch=True)
        self.assertTrue(app.push_screen_wait.call_args.args[0].message_text.startswith("Download a small model"))
        for state in ("downloading", "verifying"):
            app._download_runtime = SimpleNamespace(snapshot=lambda: SimpleNamespace(state=state))
            app._trust_io.reset_mock()
            await TrustControllerMixin.action_local_search_settings(app)
            app._trust_io.assert_not_awaited()
            self.assertEqual(len(app.push_screen_wait.call_args.args[0].choices), 2)
            self.assertEqual(app.push_screen_wait.call_args.args[0].choices,
                             (("close", "Close"), ("cancel_download", "Cancel Download")))

    async def test_download_progress_close_continues_but_cancel_stops(self):
        app = SimpleNamespace(_download_runtime=SimpleNamespace(snapshot=lambda: SimpleNamespace(state="downloading")),
            _repo_root=lambda: Path("/unused"), push_screen_wait=AsyncMock(return_value="close"),
            _cancel_local_search_download=Mock())
        with patch.object(setup, "set_model_download_allowed") as allow:
            await TrustControllerMixin.action_local_search_settings(app)
            allow.assert_not_called()
            app._cancel_local_search_download.assert_not_called()
            app.push_screen_wait.return_value = "cancel_download"
            await TrustControllerMixin.action_local_search_settings(app)
            allow.assert_called_once_with(False, Path("/unused"))
            app._cancel_local_search_download.assert_called_once()

    async def test_deferred_download_controller_starts_in_place_and_close_does_not_cancel(self):
        runtime = SimpleNamespace(snapshot=lambda: SimpleNamespace(state="downloading"))
        app = SimpleNamespace(_local_search_status="Model missing.", _download_runtime=None,
            _repo_root=lambda: Path("/unused"), _trust_io=AsyncMock(return_value=False),
            _cancel_local_search_download=Mock())
        def start():
            app._download_runtime = runtime
        app._start_local_search_download = Mock(side_effect=start)
        async def show(modal):
            self.assertIsInstance(modal, SearchDownloadModal)
            self.assertIsNone(modal.download)
            self.assertIs(modal._start_download(), runtime)
            return "close"
        app.push_screen_wait = AsyncMock(side_effect=show)
        with patch("exegesis_engine.rag.downloader.ModelDownloader"), patch.object(setup, "set_model_download_allowed") as allow:
            await TrustControllerMixin.action_local_search_settings(app)
            allow.assert_called_once_with(True, Path("/unused"))
        app.push_screen_wait.assert_awaited_once()
        app._start_local_search_download.assert_called_once()
        app._cancel_local_search_download.assert_not_called()

    def test_cloud_basket_serialization_withholds_transcript_and_its_excerpt_but_keeps_memo(self):
        from exegesis_textual.layout.basket_controller import BasketControllerMixin
        from exegesis_textual.layout.notebook_controller import NotebookControllerMixin
        def entry(kind, content, document_type="transcript"):
            return SimpleNamespace(kind=kind, content=content, source="Interview" if document_type == "transcript" else "Anonymized Memo",
                source_document_type=document_type, source_document_id=f"{document_type}s/source.md",
                source_document_slug="qa-source", document_slug="qa-source", slug=kind + document_type, source_status="current", captured_at=None)
        host = SimpleNamespace(query_one=lambda _: SimpleNamespace(entries={
            "full": entry("document", "PRIVATE-FULL-TRANSCRIPT"), "excerpt": entry("excerpt", "PRIVATE-TRANSCRIPT-EXCERPT"),
            "memo": entry("excerpt", "anonymized memo content", "memo")}),
            _current_project_is_confidential=lambda: False, _workflow_context_window_tokens=lambda: 2500,
            _engine_adapter=SimpleNamespace(read_snapshot=nullcontext, is_transcript_basket_item=Mock(return_value=False)),
            document_registry={})
        host._basket_entry_is_transcript = lambda item: BasketControllerMixin._basket_entry_is_transcript(host, item)
        host._basket_transcript_flags = lambda entries: NotebookControllerMixin._basket_transcript_flags(host, entries)
        host._basket_entries_for_context = lambda: NotebookControllerMixin._basket_entries_for_context(host)
        result = NotebookControllerMixin._serialize_basket_context(host)
        self.assertNotIn("PRIVATE-FULL-TRANSCRIPT", result)
        self.assertNotIn("PRIVATE-TRANSCRIPT-EXCERPT", result)
        self.assertIn("anonymized memo content", result)

    def test_cloud_basket_checks_legacy_sources_in_one_read_snapshot(self):
        from exegesis_textual.layout.basket_controller import BasketControllerMixin
        from exegesis_textual.layout.notebook_controller import NotebookControllerMixin
        from exegesis_textual.panes.basket_pane import BasketEntry

        adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        with tempfile.TemporaryDirectory() as tmp, closing(adapter.service):
            adapter.open_project(Path(tmp), password="synthetic-snapshot-password")
            transcript = adapter.create_document(category="Memos", title="Interview", content="Synthetic transcript.",
                document_type="memo")
            adapter.move_document(transcript.id, "memos/transcripts/Interview.md")
            memo = adapter.create_document(category="Memos", title="Memo", content="Synthetic memo.", document_type="memo")
            entries = {
                "excerpt": BasketEntry("excerpt", "excerpt", "Excerpt", "Legacy", None, "unknown", "", (),
                    "Synthetic transcript excerpt.", source_document_id=transcript.id),
                "memo": BasketEntry("memo", "document", "Memo", "Memo", None, "memo", "", (),
                    "Synthetic memo.", source_document_id=memo.id),
            }

            class Host(BasketControllerMixin, NotebookControllerMixin):
                _engine_adapter = adapter
                document_registry: dict = {}

                def query_one(self, _):
                    return SimpleNamespace(entries=entries)

                def _current_project_is_confidential(self):
                    return False

            db = adapter.project_database
            self.assertIsNotNone(db)
            lookup = db.get_document_classification
            observations = []

            def observe_lookup(document_id):
                observations.append((document_id, db.current_transaction_mode()))
                return lookup(document_id)

            with patch.object(db, "get_document_classification", side_effect=observe_lookup):
                for snapshot_opens in (True, False):
                    with self.subTest(snapshot_opens=snapshot_opens):
                        observations.clear()
                        failure = None if snapshot_opens else OSError("synthetic snapshot unavailable")
                        with patch.object(db, "store_transaction", wraps=db.store_transaction, side_effect=failure) as enter:
                            result = Host()._serialize_basket_context()
                        self.assertIn("Synthetic memo.", result)
                        self.assertNotIn("Synthetic transcript excerpt.", result)
                        enter.assert_called_once_with(readonly=True)
                        mode = "read_only" if snapshot_opens else None
                        self.assertEqual(observations, [(transcript.id, mode), (memo.id, mode)])
                        self.assertIsNone(db.current_transaction_mode())

    def test_claude_order_and_legacy_skipped_privacy_requires_acknowledgment(self):
        from exegesis_textual.services.model_settings import model_options_for_provider
        self.assertEqual([m.model for m in model_options_for_provider("claude")],
                         ["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5"])
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json")}):
            setup.complete_setup_step("privacy", skipped=True)
            self.assertTrue(setup.needs_setup_step("privacy"))

    async def test_startup_refreshes_existing_projects_after_onboarding(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json"),
            "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1",
        }):
            root = Path(tmp) / "projects"
            app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=root)
            self.assertTrue(app._prompt_for_initial_project)
            (root / "sqlite-stock-test").mkdir()
            app._run_setup_steps = AsyncMock(return_value=True)
            app._open_project_interactively = AsyncMock(return_value=True)
            app._sync_workspace_availability = Mock()
            app.push_screen_wait = AsyncMock()
            await app._run_startup_prompts()
            app.push_screen_wait.assert_not_awaited()
            self.assertEqual(app._open_project_interactively.call_args.kwargs["project_slug"], "sqlite-stock-test")


if __name__ == "__main__":
    unittest.main()
