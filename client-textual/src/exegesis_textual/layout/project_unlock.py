"""Interactive project access: unlock, password recovery and change, recovery-key rotation and keyring sync."""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

from exegesis_engine.api.project_credentials import CreatedProjectRecovery, ProjectCredentialTarget
from exegesis_textual.layout.trust_modals import ChangeProjectPasswordModal, ChoiceModal, ProjectRecoveryModal, ProjectUnlockModal
from exegesis_textual.services.credentials import CredentialStoreError
from exegesis_textual.services.project_security import ProjectCredentials, credentials_were_rejected, store_image_was_damaged
from exegesis_textual.services.projects import CONFIDENTIALITY_CONFIDENTIAL


@dataclass(frozen=True)
class UnlockedProject:
    service: Any
    adapter: Any
    credentials: ProjectCredentials
    target: ProjectCredentialTarget
    # True when remembered access failed and the entered credentials must replace it.
    replace_remembered: bool
    creation_recovery: CreatedProjectRecovery | None = None


@dataclass(frozen=True)
class RecoveredPassword:
    credentials: ProjectCredentials
    target: ProjectCredentialTarget


class ProjectUnlockCoordinator:
    """Owns credential verification, recovery-key reset and rotation, and keyring writes for project access.

    The host supplies the modal, status and background-I/O primitives and keeps
    the session's unlocked status; the coordinator returns verified
    credentials for the immediate open or keyring operation. The credential store, service and
    adapter factories are injected so the caller decides which classes an
    operation constructs. The store factory is called inside each keyring
    operation's error handling, so a store that cannot be built is reported
    like any other keyring failure.
    """

    def __init__(self, host, *, credential_store_factory: Callable[[], Any], service_factory: Callable[..., Any],
                 adapter_factory: Callable[..., Any]) -> None:
        self._host = host
        self._credential_store_factory = credential_store_factory
        self._service_factory = service_factory
        self._adapter_factory = adapter_factory

    async def remembered(self, root: Path) -> tuple[ProjectCredentials | None, str]:
        """Read keyring access; a keyring failure becomes a prompt message, never an error."""
        try:
            return await self._host._trust_io(self._credential_store_factory().remembered, root), ""
        except CredentialStoreError:
            return None, ("The saved password could not be read. Enter your project password to unlock it, "
                          "or check keyring access and retry.")

    async def unlock(self, root: Path, *, existing: str | None, policy: str, credentials: ProjectCredentials | None,
                     read_error: str, ignore_remembered: bool,
                     creation_display_name: str | None = None) -> UnlockedProject | None:
        """Prompt until a temporary service opens the project, or return None when the user stops."""
        host = self._host
        used_remembered = credentials is not None
        while True:
            if credentials is None:
                credentials = await host.push_screen_wait(ProjectUnlockModal(creating=not existing,
                    error=read_error or ("Remembered access did not unlock this project. Enter its password or choose Forgot Password." if ignore_remembered else "")))
                if credentials == "forgot":
                    recovered = await host._recover_project_password(root, expected_project_id=existing)
                    credentials = recovered.credentials if recovered is not None else None
                    if credentials is None:
                        continue
            if not isinstance(credentials, ProjectCredentials):
                return None
            service = self._service_factory(confidentiality_profile="confidential" if policy == CONFIDENTIALITY_CONFIDENTIAL else "standard")
            adapter = self._adapter_factory(service, trusted_ui_boundary=True)
            try:
                host._set_status("Unlocking project and preparing local state...")
                creation_recovery = None
                if existing is not None:
                    target = await host._trust_io(adapter.open_existing_project_for_unlock, root,
                        password=credentials.password, recovery_key=credentials.recovery_key, expected_project_id=existing)
                else:
                    if credentials.password is None:
                        raise ValueError("A password is required to protect the new project.")
                    with adapter.confirmation_context(True, "button", "button"):
                        creation_recovery = await host._trust_io(adapter.create_password_protected_project, root,
                            password=credentials.password, display_name=creation_display_name)
                    target = creation_recovery.target
            except BaseException as exc:
                service.close()
                if not isinstance(exc, Exception):
                    raise
                if store_image_was_damaged(exc):
                    # The credentials were accepted, so neither a retry nor Forgot Password can help.
                    await self._report_damaged_store()
                    return None
                if used_remembered:
                    used_remembered = False
                    ignore_remembered = True
                    credentials = None
                    read_error = ""
                    continue
                host._set_status("Project could not be unlocked. Check the password or recovery key. Existing data was preserved.")
                failure = ChoiceModal(
                    "Project Unlock Failed",
                    "The project could not be unlocked. Check the password or choose Forgot Password.\n\n"
                    "Existing project data has been preserved.",
                    (("ok", "OK"),),
                )
                failure.add_class("unlock-failed")
                await host.push_screen_wait(failure)
                # Only retry rejected credentials, never an unrelated storage/identity error.
                if not (existing and credentials.password and credentials_were_rejected(exc)):
                    return None
                credentials = None
                read_error = ""
            else:
                return UnlockedProject(service, adapter, credentials, target, ignore_remembered, creation_recovery)

    async def _report_damaged_store(self) -> None:
        host = self._host
        host._set_status("Project could not be opened. The project file appears to be damaged. Existing data was preserved.")
        failure = ChoiceModal(
            "Project Could Not Be Opened",
            "The project file appears to be damaged and could not be opened.\n\n"
            "Existing project data has been preserved.",
            (("ok", "OK"),),
        )
        failure.add_class("unlock-failed")
        await host.push_screen_wait(failure)

    async def remember(self, credentials: ProjectCredentials, target: ProjectCredentialTarget, *,
                       replace_remembered: bool) -> ProjectCredentials:
        """Store verified access; on keyring failure return credentials that are no longer remembered."""
        host = self._host
        if not (credentials.remember or replace_remembered):
            return credentials
        if await self._store_verified(credentials, target, forget_first=replace_remembered):
            return credentials
        host._set_status("Project unlocked, but access could not be remembered in keyring.")
        host.notify("Project unlocked, but the password could not be saved. Check keyring access before enabling Remember again.",
            severity="warning", timeout=10, markup=False)
        return replace(credentials, remember=False)

    async def remember_changed(self, credentials: ProjectCredentials, target: ProjectCredentialTarget, *,
                               replace_remembered: bool) -> ProjectCredentials:
        """Replace remembered access after a password change; on failure return unremembered credentials."""
        if await self._store_verified(credentials, target, forget_first=replace_remembered):
            return credentials
        self._host._set_status("Password changed, but keyring could not be updated. Use the new password; retry keyring cleanup.")
        return replace(credentials, remember=False)

    async def forget(self, adapter, target: ProjectCredentialTarget) -> bool:
        """Remove remembered access from the keyring; the open session is left unlocked."""
        def forget_target() -> None:
            with adapter.unlocked_project_credential_scope(target):
                self._credential_store_factory().forget_target(target)

        try:
            await self._host._trust_io(forget_target)
        except CredentialStoreError:
            self._host.notify("Could not remove the saved password. Check keyring access and retry.", severity="error")
            return False
        except (OSError, RuntimeError, ValueError):
            self._host.notify("The selected project changed. Reopen Project Security and retry.", severity="error")
            return False
        return True

    async def _store_verified(self, credentials: ProjectCredentials, target: ProjectCredentialTarget, *,
                              forget_first: bool) -> bool:
        try:
            store = self._credential_store_factory()
            await self._host._trust_io(store.remember_verified_target, target, credentials, forget_first=forget_first)
        except (CredentialStoreError, ValueError):
            return False
        return True

    async def recover_password(
        self, root: Path, *, expected_project_id: str | None = None,
        target: ProjectCredentialTarget | None = None,
        active_reset: Callable[[ProjectCredentialTarget, str, str], Awaitable[ProjectCredentialTarget | None]] | None = None,
    ) -> RecoveredPassword | None:
        """Reset the password with the recovery key, or return None when the user stops.

        The caller handles any keyring update after the password is set.
        """
        host = self._host
        try:
            if target is None:
                target = await host._trust_io(ProjectCredentialTarget.capture, root, expected_project_id=expected_project_id)
            else:
                await host._trust_io(target.require_current)
        except (OSError, ValueError):
            host._set_status("The selected project is unavailable. Choose it again to reset its password.")
            return None
        error = ""
        while True:
            access = await host.push_screen_wait(ProjectRecoveryModal(error=error))
            if not isinstance(access, ProjectCredentials) or access.recovery_key is None:
                return None
            try:
                await host._trust_io(target.verify_recovery_key, access.recovery_key)
            except Exception as exc:
                if store_image_was_damaged(exc):
                    # The recovery key was accepted; a new password cannot repair the file.
                    await self._report_damaged_store()
                    return None
                error = "Recovery key could not unlock this project. Check the key and try again."
                continue
            credentials = await host.push_screen_wait(ChangeProjectPasswordModal())
            if not isinstance(credentials, ProjectCredentials) or credentials.password is None:
                error = ""
                continue
            try:
                if active_reset is None:
                    updated_target = await host._trust_io(target.reset_password, access.recovery_key, credentials.password, confirmed=True)
                else:
                    updated_target = await active_reset(target, access.recovery_key, credentials.password)
                    if updated_target is None:
                        return None
            except Exception:
                error = "Password could not be changed. Check access and retry."
                continue
            return RecoveredPassword(credentials, updated_target)

    async def change_password(self, adapter, project_id: str, *,
                              still_current: Callable[[], bool]) -> tuple[ProjectCredentials, ProjectCredentialTarget] | None:
        """Rewrap the open project and return the refreshed target for the keyring."""
        host = self._host
        modal = ChangeProjectPasswordModal()
        while True:
            credentials = await host.push_screen_wait(modal)
            if not isinstance(credentials, ProjectCredentials):
                return None
            if not still_current():
                return None
            try:
                with adapter.confirmation_context(True, "button", "button"):
                    target = await host._trust_io(adapter.change_unlocked_project_password, project_id, credentials.password)
            except Exception:
                modal = ChangeProjectPasswordModal()
                modal.message_text = "Password could not be changed. Unlock the project again if its access has changed."
                continue
            host._set_status("Project password changed. Recovery key and document contents are unchanged.")
            return credentials, target

    async def rotation_credentials(
        self, adapter, target: ProjectCredentialTarget,
    ) -> tuple[ProjectCredentials, ProjectCredentialTarget] | None:
        """Ask for explicit access to rotate the recovery key at the selected target."""
        host = self._host
        root = host._project_root
        credentials = await host.push_screen_wait(ProjectUnlockModal(error="Authenticate with the project password to generate a replacement recovery key."))
        if credentials == "forgot":
            recovered = await host._recover_project_password(root, expected_project_id=target.project_id,
                target=target, active_adapter=adapter)
            return (recovered.credentials, recovered.target) if recovered is not None else None
        return (credentials, target) if isinstance(credentials, ProjectCredentials) else None

    async def rotate_recovery_key(self, adapter, target: ProjectCredentialTarget, credentials: ProjectCredentials) -> str:
        """Replace the recovery key using the credential accepted by the prompt."""
        with adapter.confirmation_context(True, "button", "button"):
            return await self._host._trust_io(adapter.rotate_unlocked_project_recovery_key, target,
                password=credentials.password, recovery_key=credentials.recovery_key)

    async def report_rotation_failure(self) -> None:
        host = self._host
        host._set_status("Recovery rotation failed. Check the current recovery key and retry.")
        failure = ChoiceModal(
            "Recovery Rotation Failed",
            "Recovery-key rotation could not be completed. Check the password or use Forgot Password before trying again.",
            (("ok", "OK"),),
        )
        failure.add_class("security-failed")
        await host.push_screen_wait(failure)
