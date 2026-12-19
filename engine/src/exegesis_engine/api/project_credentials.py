"""Engine operations and results for project credentials."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from typing import Callable, Iterator

from exegesis_engine.storage._regular_file_reads import (
    open_nonblocking_descriptor,
    read_regular_descriptor,
)
from exegesis_engine.storage.sqlite_store import (
    EnvelopeAuthenticationError,
    TrustStoreDB,
    TrustStoreOpenError,
    _ENVELOPE_FILENAME,
    _verify_not_symlink,
)

ENVELOPE_FILE = _ENVELOPE_FILENAME


def credentials_were_rejected(exc: BaseException) -> bool:
    """True only when opening failed because the envelope rejected the credentials."""
    return isinstance(exc, TrustStoreOpenError) and isinstance(exc.__cause__, EnvelopeAuthenticationError)


def store_image_was_damaged(exc: BaseException) -> bool:
    """True only when the credentials were accepted but the store file did not decrypt or load.

    The database key exists only after the envelope accepted the credentials,
    so this never describes a wrong password or recovery key.  A store file
    that could not be read (an ``OSError`` cause) is not reported as damaged.
    """
    return (isinstance(exc, TrustStoreOpenError) and exc.store_image_damaged is True
            and not credentials_were_rejected(exc) and not isinstance(exc.__cause__, OSError))


@dataclass(frozen=True)
class ProjectRelocationReopener:
    """Reopen and complete one confirmed workspace move within its scope."""

    reopen: Callable[[bool], None]
    complete: Callable[[], None]

    def __call__(self, rollback: bool) -> None:
        self.reopen(rollback)


def project_envelope_identity(root: Path) -> tuple[str, str] | None:
    """Read the declared identity and digest of the same opaque envelope snapshot."""
    path = root / ENVELOPE_FILE
    if path.is_symlink():
        raise ValueError("Project envelope must not be a symbolic link.")
    try:
        descriptor = open_nonblocking_descriptor(path)
        try:
            encoded = read_regular_descriptor(descriptor, max_bytes=65_536)
        finally:
            os.close(descriptor)
        project_id = json.loads(encoded).get("project_id")
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("Project identity is missing.")
        return project_id, sha256(encoded).hexdigest()
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError):
        raise ValueError("Project security metadata could not be read. Original files were not changed.") from None


@dataclass(frozen=True)
class ProjectCredentialTarget:
    """Bind a credential prompt to one directory and envelope without retaining secrets."""

    root: Path
    project_id: str
    directory_identity: tuple[int, int]
    envelope_digest: str

    @classmethod
    def capture(cls, root: Path, *, expected_project_id: str | None = None) -> ProjectCredentialTarget:
        _verify_not_symlink(root.absolute())
        root = root.parent.resolve() / root.name
        directory = root.lstat()
        envelope = project_envelope_identity(root) if stat.S_ISDIR(directory.st_mode) else None
        if envelope is None or (expected_project_id is not None and envelope[0] != expected_project_id):
            raise ValueError("The selected project's security metadata is unavailable.")
        return cls(root, envelope[0], (directory.st_dev, directory.st_ino), envelope[1])

    def require_current(self) -> None:
        """Refuse if the directory or opaque envelope has changed since selection."""
        if self.capture(self.root, expected_project_id=self.project_id) != self:
            raise ValueError("The selected project changed during credential entry.")

    @contextmanager
    def _authenticated_store(self, *, password: str | None = None, recovery_key: str | None = None) -> Iterator[TrustStoreDB]:
        if bool(password) == bool(recovery_key):
            raise ValueError("Enter either a password or a recovery key.")
        self.require_current()
        db = TrustStoreDB(self.root, password=password, recovery_key=recovery_key, project_id=self.project_id,
                          existing_only=True, _required_root_identity=self.directory_identity)
        try:
            with db._project_store_lock():
                self.require_current()
                db._require_existing_canonical_store()
                if db.get_project_metadata("project_id") != self.project_id:
                    raise ValueError("The encrypted project identity could not be verified.")
                yield db
        finally:
            db.clear_decrypted_cache()

    def verify_recovery_key(self, recovery_key: str) -> None:
        """Authenticate the supplied recovery key against the bound encrypted project."""
        with self._authenticated_store(recovery_key=recovery_key):
            pass

    @contextmanager
    def verified_password(self, password: str) -> Iterator[None]:
        """Keep the selected envelope bound while the caller remembers verified access."""
        with ExitStack() as stack:
            try:
                stack.enter_context(self._authenticated_store(password=password))
            except Exception:
                raise ValueError("The selected project password could not be verified.") from None
            yield

    def verify_password(self, password: str) -> None:
        """Verify a supplied password for this target."""
        with self.verified_password(password):
            pass

    def reset_password(self, recovery_key: str, new_password: str, *, confirmed: bool) -> ProjectCredentialTarget:
        """Reset the bound project after confirmation and return its updated identity."""
        if confirmed is not True:
            raise PermissionError("Changing the project password requires confirmation.")
        with self._authenticated_store(recovery_key=recovery_key) as db:
            db.reset_password_with_recovery_key(recovery_key, new_password)
            return self.after_password_change()

    def after_password_change(self) -> ProjectCredentialTarget:
        target = self.capture(self.root, expected_project_id=self.project_id)
        if target.directory_identity != self.directory_identity:
            raise ValueError("The selected project directory changed.")
        return target


@dataclass(frozen=True)
class CreatedProjectRecovery:
    """Recovery material returned to the one confirmed creation caller."""

    target: ProjectCredentialTarget
    recovery_key: str = field(repr=False)
