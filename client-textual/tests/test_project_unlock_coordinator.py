from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
for package_root in (REPO_ROOT / "engine" / "src", REPO_ROOT / "shared" / "src", REPO_ROOT / "client-textual" / "src"):
    root_text = str(package_root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)

from exegesis_engine.api.project_credentials import ProjectCredentialTarget
from exegesis_textual.engine_adapter import ShellEngineAdapter
from exegesis_textual.layout.project_unlock import ProjectUnlockCoordinator, RecoveredPassword
from exegesis_textual.layout.trust_modals import ChangeProjectPasswordModal, ChoiceModal, ProjectRecoveryModal, ProjectUnlockModal
from exegesis_textual.services.credentials import CredentialStoreError
from exegesis_textual.services.project_security import ProjectCredentials

ROOT = Path("synthetic-project")


async def _direct_io(function, *args, **kwargs):
    return function(*args, **kwargs)


def _host(**overrides):
    values = dict(_trust_io=_direct_io, _set_status=Mock(), notify=Mock(), push_screen_wait=AsyncMock(),
                  _recover_project_password=AsyncMock(return_value=None))
    values.update(overrides)
    return SimpleNamespace(**values)


class ProjectUnlockCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_unreadable_keyring_becomes_a_prompt_message(self):
        store = SimpleNamespace(remembered=Mock(side_effect=CredentialStoreError("synthetic keyring detail")))
        coordinator = ProjectUnlockCoordinator(_host(), credential_store_factory=lambda: store, service_factory=Mock(), adapter_factory=Mock())
        credentials, message = await coordinator.remembered(ROOT)
        self.assertIsNone(credentials)
        self.assertIn("saved password could not be read", message)
        self.assertNotIn("synthetic keyring detail", message)

    async def test_failed_remembered_access_prompts_once_and_marks_it_for_replacement(self):
        entered = ProjectCredentials(password="synthetic-entered-password", remember=True)
        host = _host(push_screen_wait=AsyncMock(return_value=entered))
        services, adapters = [], []

        def make_service(**kwargs):
            service = Mock(name="service")
            service.profile = kwargs["confidentiality_profile"]
            services.append(service)
            return service

        def make_adapter(service, *, trusted_ui_boundary):
            adapter = Mock(name="adapter")
            if not adapters:
                adapter.open_existing_project_for_unlock.side_effect = RuntimeError("synthetic stale keyring password")
            adapters.append(adapter)
            return adapter

        coordinator = ProjectUnlockCoordinator(host, credential_store_factory=Mock(), service_factory=make_service,
                                               adapter_factory=make_adapter)
        unlocked = await coordinator.unlock(ROOT, existing="synthetic-project-id", policy="confidential",
            credentials=ProjectCredentials(password="synthetic-remembered", remember=True),
            read_error="", ignore_remembered=False)
        self.assertIsNotNone(unlocked)
        self.assertIs(unlocked.service, services[1])
        self.assertIs(unlocked.adapter, adapters[1])
        self.assertIs(unlocked.credentials, entered)
        self.assertTrue(unlocked.replace_remembered)
        self.assertEqual([service.profile for service in services], ["confidential", "confidential"])
        services[0].close.assert_called_once()
        services[1].close.assert_not_called()
        prompt = host.push_screen_wait.await_args.args[0]
        self.assertIsInstance(prompt, ProjectUnlockModal)
        self.assertIn("Remembered access did not unlock this project", prompt.message_text)
        self.assertIs(unlocked.target, adapters[1].open_existing_project_for_unlock.return_value)
        adapters[1].open_existing_project_for_unlock.assert_called_once_with(ROOT, password="synthetic-entered-password",
            recovery_key=None, expected_project_id="synthetic-project-id")

    async def test_cancelled_prompt_returns_none_without_opening(self):
        factory = Mock()
        coordinator = ProjectUnlockCoordinator(_host(push_screen_wait=AsyncMock(return_value=None)),
            credential_store_factory=Mock(), service_factory=factory, adapter_factory=Mock())
        self.assertIsNone(await coordinator.unlock(ROOT, existing=None, policy="non_confidential", credentials=None,
                                                   read_error="", ignore_remembered=False))
        factory.assert_not_called()

    async def test_keyring_write_failure_returns_unremembered_credentials(self):
        store = SimpleNamespace(remember_verified_target=Mock(side_effect=CredentialStoreError("unavailable")))
        host = _host()
        coordinator = ProjectUnlockCoordinator(host, credential_store_factory=lambda: store, service_factory=Mock(), adapter_factory=Mock())
        credentials = ProjectCredentials(password="synthetic-password", remember=True)
        target = Mock(spec=ProjectCredentialTarget)
        result = await coordinator.remember(credentials, target, replace_remembered=True)
        self.assertEqual(result, ProjectCredentials(password="synthetic-password", remember=False))
        store.remember_verified_target.assert_called_once_with(target, credentials, forget_first=True)
        host._set_status.assert_called_once_with("Project unlocked, but access could not be remembered in keyring.")
        host.notify.assert_called_once()

    async def test_successful_keyring_write_keeps_credentials_and_skips_forget(self):
        store = SimpleNamespace(remember_verified_target=Mock())
        coordinator = ProjectUnlockCoordinator(_host(), credential_store_factory=lambda: store, service_factory=Mock(), adapter_factory=Mock())
        credentials = ProjectCredentials(password="synthetic-password", remember=True)
        target = Mock(spec=ProjectCredentialTarget)
        self.assertIs(await coordinator.remember(credentials, target, replace_remembered=False), credentials)
        store.remember_verified_target.assert_called_once_with(target, credentials, forget_first=False)



def _security(host, store_factory=None):
    return ProjectUnlockCoordinator(host, credential_store_factory=store_factory or Mock(side_effect=AssertionError("keyring not expected")),
                                    service_factory=Mock(), adapter_factory=Mock())


class ProjectSecurityCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_reset_retries_a_rejected_key_and_leaves_remembering_to_the_host(self):
        recovery = ProjectCredentials(recovery_key="synthetic-recovery-key")
        new_password = ProjectCredentials(password="synthetic-new-password", remember=True)
        host = _host(push_screen_wait=AsyncMock(side_effect=[recovery, recovery, new_password]))
        target = Mock()
        target.verify_recovery_key.side_effect = [RuntimeError("synthetic open detail"), None]
        with patch("exegesis_textual.layout.project_unlock.ProjectCredentialTarget.capture", return_value=target) as capture:
            recovered = await _security(host).recover_password(ROOT, expected_project_id="synthetic-project-id")
        capture.assert_called_once_with(ROOT, expected_project_id="synthetic-project-id")
        self.assertIs(recovered.credentials, new_password)
        self.assertIs(recovered.target, target.reset_password.return_value)
        target.verify_recovery_key.assert_has_calls([call("synthetic-recovery-key")] * 2)
        target.reset_password.assert_called_once_with("synthetic-recovery-key", "synthetic-new-password", confirmed=True)
        prompts = [call.args[0] for call in host.push_screen_wait.await_args_list]
        self.assertIsInstance(prompts[0], ProjectRecoveryModal)
        self.assertIsInstance(prompts[1], ProjectRecoveryModal)
        self.assertIsInstance(prompts[2], ChangeProjectPasswordModal)
        self.assertNotIn("synthetic open detail", prompts[1].message_text)

    async def test_recovery_uses_only_the_bound_active_reset_if_the_project_changes(self):
        recovery = ProjectCredentials(recovery_key="synthetic-recovery-key")
        new_password = ProjectCredentials(password="synthetic-new-password")
        host = _host(push_screen_wait=AsyncMock(side_effect=[recovery, new_password]))
        target = Mock()
        reset = AsyncMock(return_value=None)
        with patch("exegesis_textual.layout.project_unlock.ProjectCredentialTarget.capture", return_value=target):
            self.assertIsNone(await _security(host).recover_password(ROOT, active_reset=reset))
        reset.assert_awaited_once_with(target, "synthetic-recovery-key", "synthetic-new-password")
        target.reset_password.assert_not_called()

    async def test_recovery_and_password_change_update_the_live_encrypted_store(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            device = Path(directory) / "device.json"
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            self.addCleanup(adapter.service.close)
            adapter.service.open_project(root, password="synthetic-initial-password",
                recovery_key="synthetic-recovery-key", device_identity_path=device)
            document = adapter.create_document(category="Drafts", title="Preserved",
                content="Keep this encrypted draft.", document_type="draft")
            project_id = adapter.project_id()
            adapter.service.close()
            adapter.service.open_project(root, recovery_key="synthetic-recovery-key",
                expected_project_id=project_id, device_identity_path=device, existing_only=True)
            recovery = ProjectCredentials(recovery_key="synthetic-recovery-key")
            first = ProjectCredentials(password="synthetic-recovered-password")
            second = ProjectCredentials(password="synthetic-rewrapped-password")
            host = _host(push_screen_wait=AsyncMock(side_effect=[recovery, first, second]))

            async def reset_active(target, recovery_key, password):
                with adapter.confirmation_context(True, "button", "button"):
                    return adapter.change_unlocked_project_password(project_id, password, recovery_key=recovery_key,
                        credential_target=target)

            coordinator = _security(host)
            self.assertIs((await coordinator.recover_password(root, active_reset=reset_active)).credentials, first)
            entered, changed = await coordinator.change_password(adapter, project_id, still_current=lambda: True)
            self.assertIs(entered, second)
            self.assertEqual(changed.project_id, project_id)
            changed.verify_password(second.password)
            self.assertFalse(adapter.project_database.verify_password(first.password))
            adapter.service.close()
            adapter.service.open_project(root, password=second.password,
                expected_project_id=project_id, device_identity_path=device, existing_only=True)
            self.assertEqual(adapter.read_document(document.id), "Keep this encrypted draft.")
            self.assertTrue(adapter.project_database.verify_recovery_key(recovery.recovery_key))

    def test_recovery_target_rejects_a_symlinked_ancestor_before_authentication(self):
        with tempfile.TemporaryDirectory() as directory:
            real_parent = Path(directory) / "projects"
            root = real_parent / "project"
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            adapter.service.open_project(root, password="synthetic-parent-password", recovery_key="synthetic-recovery-key")
            try:
                project_id = adapter.project_id()
                target = ProjectCredentialTarget.capture(root, expected_project_id=project_id)
                alias = Path(directory) / "alias"
                alias.symlink_to(real_parent, target_is_directory=True)
                with self.assertRaisesRegex(OSError, "symlinked ancestor"):
                    ProjectCredentialTarget.capture(alias / root.name, expected_project_id=project_id)
                with self.assertRaisesRegex(PermissionError, "requires confirmation"):
                    target.reset_password("synthetic-recovery-key", "synthetic-refused-password", confirmed=False)
                target.verify_password("synthetic-parent-password")
            finally:
                adapter.service.close()

    async def test_recovery_reset_cancel_returns_none(self):
        host = _host(push_screen_wait=AsyncMock(return_value=None))
        target = Mock()
        with patch("exegesis_textual.layout.project_unlock.ProjectCredentialTarget.capture", return_value=target):
            self.assertIsNone(await _security(host).recover_password(ROOT))
        self.assertIsInstance(host.push_screen_wait.await_args.args[0], ProjectRecoveryModal)
        target.verify_recovery_key.assert_not_called()
        target.reset_password.assert_not_called()

    async def test_password_change_stops_when_the_project_is_no_longer_current(self):
        adapter = Mock()
        host = _host(push_screen_wait=AsyncMock(return_value=ProjectCredentials(password="synthetic-new-password")))
        result = await _security(host).change_password(adapter, "synthetic-project-id", still_current=lambda: False)
        self.assertIsNone(result)
        adapter.change_unlocked_project_password.assert_not_called()

    async def test_password_change_retries_after_refusal_with_active_project_identity(self):
        first = ProjectCredentials(password="synthetic-first-password")
        second = ProjectCredentials(password="synthetic-second-password")
        host = _host(push_screen_wait=AsyncMock(side_effect=[first, second]))
        adapter = MagicMock()
        target = Mock(spec=ProjectCredentialTarget)
        adapter.change_unlocked_project_password.side_effect = [RuntimeError("synthetic refusal"), target]
        result = await _security(host).change_password(adapter, "synthetic-project-id", still_current=lambda: True)
        self.assertEqual(result, (second, target))
        self.assertEqual(adapter.change_unlocked_project_password.call_args_list, [
            call("synthetic-project-id", "synthetic-first-password"),
            call("synthetic-project-id", "synthetic-second-password"),
        ])
        adapter.confirmation_context.assert_called_with(True, "button", "button")
        retry = host.push_screen_wait.await_args_list[1].args[0]
        self.assertIn("could not be changed", retry.message_text)
        self.assertNotIn("synthetic refusal", retry.message_text)
        host._set_status.assert_called_once_with("Project password changed. Recovery key and document contents are unchanged.")

    async def test_changed_password_keyring_failure_returns_unremembered_credentials(self):
        credentials = ProjectCredentials(password="synthetic-password", remember=True)
        for store_factory in (Mock(side_effect=ValueError("synthetic profile")),
                              Mock(return_value=SimpleNamespace(remember_verified_target=Mock(side_effect=CredentialStoreError("x"))))):
            host = _host()
            result = await _security(host, store_factory).remember_changed(credentials,
                Mock(spec=ProjectCredentialTarget), replace_remembered=True)
            self.assertEqual(result, ProjectCredentials(password="synthetic-password", remember=False))
            host._set_status.assert_called_once_with(
                "Password changed, but keyring could not be updated. Use the new password; retry keyring cleanup.")

    async def test_changed_password_replaces_remembered_access(self):
        store = SimpleNamespace(remember_verified_target=Mock())
        credentials = ProjectCredentials(password="synthetic-password", remember=True)
        target = Mock(spec=ProjectCredentialTarget)
        result = await _security(_host(), lambda: store).remember_changed(credentials, target, replace_remembered=True)
        self.assertIs(result, credentials)
        store.remember_verified_target.assert_called_once_with(target, credentials, forget_first=True)

    async def test_forget_reports_keyring_failure(self):
        adapter = MagicMock()
        target = Mock(spec=ProjectCredentialTarget)
        host = _host()
        store = SimpleNamespace(forget_target=Mock(side_effect=CredentialStoreError("synthetic keyring detail")))
        self.assertFalse(await _security(host, lambda: store).forget(adapter, target))
        host.notify.assert_called_once_with("Could not remove the saved password. Check keyring access and retry.", severity="error")
        host = _host()
        store.forget_target.reset_mock(side_effect=True)
        self.assertTrue(await _security(host, lambda: store).forget(adapter, target))
        adapter.unlocked_project_credential_scope.assert_called_with(target)
        store.forget_target.assert_called_once_with(target)
        host.notify.assert_not_called()

    async def test_rotation_uses_the_password_or_the_recovery_key(self):
        adapter = MagicMock()
        adapter.rotate_unlocked_project_recovery_key.side_effect = [
            "synthetic-key-from-password", "synthetic-key-from-recovery",
        ]
        coordinator = _security(_host())
        target = object()
        self.assertEqual(await coordinator.rotate_recovery_key(adapter, target, ProjectCredentials(password="synthetic-password")),
                         "synthetic-key-from-password")
        self.assertEqual(await coordinator.rotate_recovery_key(adapter, target, ProjectCredentials(recovery_key="synthetic-old-key")),
                         "synthetic-key-from-recovery")
        self.assertEqual(adapter.rotate_unlocked_project_recovery_key.call_args_list, [
            call(target, password="synthetic-password", recovery_key=None),
            call(target, password=None, recovery_key="synthetic-old-key"),
        ])
        self.assertEqual(adapter.confirmation_context.call_args_list, [call(True, "button", "button")] * 2)

    async def test_rotation_prompt_offers_recovery_reset_and_reports_failure_generically(self):
        target = Mock(project_id="synthetic-project-id")
        recovered = RecoveredPassword(ProjectCredentials(password="synthetic-reset-password"), Mock())
        host = _host(push_screen_wait=AsyncMock(side_effect=["forgot", "ok"]), _project_root=ROOT,
                     _recover_project_password=AsyncMock(return_value=recovered))
        coordinator = _security(host)
        adapter = object()
        self.assertEqual(await coordinator.rotation_credentials(adapter, target), (recovered.credentials, recovered.target))
        host._recover_project_password.assert_awaited_once_with(ROOT, expected_project_id="synthetic-project-id",
            target=target, active_adapter=adapter)
        self.assertIsInstance(host.push_screen_wait.await_args_list[0].args[0], ProjectUnlockModal)
        await coordinator.report_rotation_failure()
        failure = host.push_screen_wait.await_args.args[0]
        self.assertIsInstance(failure, ChoiceModal)
        self.assertEqual(failure.title_text, "Recovery Rotation Failed")
        self.assertTrue(failure.has_class("security-failed"))


if __name__ == "__main__":
    unittest.main()
