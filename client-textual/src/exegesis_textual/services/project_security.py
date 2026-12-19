"""Project credentials, separate from provider credentials and the future vault."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path

from exegesis_engine.api.project_credentials import (
    ENVELOPE_FILE as ENVELOPE_FILE,
    ProjectCredentialTarget,
    credentials_were_rejected as credentials_were_rejected,
    project_envelope_identity as project_envelope_identity,
    store_image_was_damaged as store_image_was_damaged,
)
from exegesis_textual.services.credentials import CredentialStore, KeyringCredentialStore

PROJECT_KEYRING_SERVICE = "exegesis.projects.unlock"


def project_device_identity_path(repo: Path | None = None) -> Path | None:
    """Keep Developer app and fixture signing identities in the same profile."""
    from exegesis_textual.services.projects import is_local_developer_mode, textual_settings_path
    if is_local_developer_mode() and os.environ.get("EXEGESIS_HERMETIC_TESTS") != "1" and os.environ.get("EXEGESIS_TEST_RUNNER_ACTIVE") != "1":
        return textual_settings_path(repo).parent / "device_identity.json"
    return None


@dataclass(frozen=True)
class ProjectCredentials:
    password: str | None = field(default=None, repr=False)
    recovery_key: str | None = field(default=None, repr=False)
    remember: bool = False

    def __post_init__(self) -> None:
        if bool(self.password) == bool(self.recovery_key):
            raise ValueError("Enter either a password or a recovery key.")


def project_envelope_id(root: Path) -> str | None:
    envelope = project_envelope_identity(root)
    return envelope[0] if envelope is not None else None


class ProjectCredentialStore:
    def __init__(self, store: CredentialStore | None = None) -> None:
        self.store = store or KeyringCredentialStore(PROJECT_KEYRING_SERVICE)

    def remembered(self, root: Path) -> ProjectCredentials | None:
        project_id = project_envelope_id(root)
        if project_id is None:
            return None
        secret = self.store.get_secret(project_id)
        return ProjectCredentials(password=secret, remember=True) if secret else None

    def remember_verified(self, root: Path, credentials: ProjectCredentials, db) -> None:
        # Recovery keys are never cached. Validate through the opened database,
        # not through an untrusted envelope ID supplied by a folder alone.
        if not credentials.remember or not credentials.password:
            return
        if not db.verify_password(credentials.password):
            raise ValueError("Project password could not be verified; access was not remembered.")
        project_id = project_envelope_id(root)
        if not project_id or db.get_project_id() != project_id:
            raise ValueError("Project identity changed; access was not remembered.")
        self.store.set_secret(project_id, credentials.password)

    def remember_verified_target(self, target: ProjectCredentialTarget, credentials: ProjectCredentials, *,
                                 forget_first: bool) -> None:
        if credentials.password is None:
            raise ValueError("A project password is required.")
        with target.verified_password(credentials.password):
            if forget_first or not credentials.remember:
                self.store.delete_secret(target.project_id)
            if credentials.remember:
                self.store.set_secret(target.project_id, credentials.password)

    def forget(self, root: Path) -> None:
        project_id = project_envelope_id(root)
        if project_id:
            self.store.delete_secret(project_id)

    def forget_target(self, target: ProjectCredentialTarget) -> None:
        """Remove the saved password for the target held by the engine."""
        self.store.delete_secret(target.project_id)
