"""Read-only path selection for the project database and diagnostics."""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path


def _has_store_artifact(path: Path) -> bool:
    try:
        return path.is_symlink() or path.exists()
    except OSError:
        return False


# Project writers and diagnostic readers share these artifact names.
_TRUST_DB_FILENAME = ".exegesis_trust.db.enc"
_LEGACY_TRUST_DB_FILENAME = "trust_store.sqlite3"
_TRUST_ENVELOPE_FILENAME = ".exegesis_trust.envelopes.json"
_LEGACY_TRUST_KEY_FILENAME = ".exegesis_trust.key"
_UI_AUDIT_DIRNAME = ".exegesis-ui-audit"
_AUDIT_V1_DB_FILENAME = "audit_v1.db.enc"
_AUDIT_V1_KEY_FILENAME = "audit_v1.key"
_LEGACY_AUDIT_DB_FILENAME = "audit_events.sqlite3"


@dataclass(frozen=True)
class ProjectStoreArtifacts:
    """A project's trust-store paths and the database diagnostics should read."""

    canonical_db: Path
    legacy_db: Path
    envelope: Path
    legacy_key: Path

    @classmethod
    def at(cls, project_root: Path) -> ProjectStoreArtifacts:
        return cls(
            canonical_db=project_root / _TRUST_DB_FILENAME,
            legacy_db=project_root / _LEGACY_TRUST_DB_FILENAME,
            envelope=project_root / _TRUST_ENVELOPE_FILENAME,
            legacy_key=project_root / _LEGACY_TRUST_KEY_FILENAME,
        )

    def has_canonical_store(self) -> bool:
        """Whether any canonical encrypted-store artifact (database or key) exists."""
        return (
            _has_store_artifact(self.canonical_db)
            or _has_store_artifact(self.envelope)
            or _has_store_artifact(self.legacy_key)
        )

    def has_regular_encrypted_artifacts(self) -> bool:
        """Check for both current store files without opening or authenticating them."""
        return (
            _is_regular_diagnostic_artifact(self.canonical_db)
            and _is_regular_diagnostic_artifact(self.envelope)
        )

    def selected_db(self) -> tuple[Path, bool]:
        """Return ``(database path, is_legacy)`` for read-only diagnostics.

        Any canonical artifact selects the canonical encrypted database, even
        when the database itself is missing; otherwise an existing legacy
        ``trust_store.sqlite3`` is selected; otherwise the canonical path.
        """
        if self.has_canonical_store():
            return self.canonical_db, False
        if _has_store_artifact(self.legacy_db):
            return self.legacy_db, True
        return self.canonical_db, False


class ApplicationProjectSelectionError(ValueError):
    """An explicitly selected application project is unavailable."""


def resolve_application_project(project_root: Path, *, project_name: str | None = None) -> Path:
    """Select the exact existing canonical project without following symlinks."""
    from exegesis_engine.config import validate_project_name
    from exegesis_engine.storage.sqlite_store import TrustStoreOpenError, _verify_not_symlink

    if project_name is not None:
        raise ApplicationProjectSelectionError("Select only one existing application project (invalid_project)")
    if not isinstance(project_root, Path) or not project_root.is_absolute() or ".." in project_root.parts:
        raise ApplicationProjectSelectionError("Use an absolute application project directory (invalid_project)")
    try:
        validate_project_name(project_root.name)
        _verify_not_symlink(project_root)
    except (ValueError, OSError, TrustStoreOpenError) as exc:
        raise ApplicationProjectSelectionError(
            "Application project path could not be inspected safely (unsafe_project_path)"
        ) from exc
    artifacts = ProjectStoreArtifacts.at(project_root)
    if not artifacts.has_regular_encrypted_artifacts():
        raise ApplicationProjectSelectionError(
            "Application project requires an existing encrypted database and envelope (missing_project)"
        )
    return project_root


@dataclass(frozen=True)
class ProjectAuditArtifacts:
    """A project's UI audit-log paths and the ones diagnostics should read."""

    project_root: Path
    ui_dir: Path

    @classmethod
    def at(cls, project_root: Path) -> ProjectAuditArtifacts:
        return cls(project_root=project_root, ui_dir=project_root / _UI_AUDIT_DIRNAME)

    def log_dir(self) -> Path:
        """The UI audit subdirectory when it exists, else the project root."""
        return self.ui_dir if self.ui_dir.exists() else self.project_root

    def selected_db(self) -> Path:
        """The audit database in the UI subdirectory when it exists, else at the root."""
        sub_audit_db = self.ui_dir / _AUDIT_V1_DB_FILENAME
        return sub_audit_db if sub_audit_db.exists() else self.project_root / _AUDIT_V1_DB_FILENAME

    def auxiliary_db_paths(
        self, app_data_dir: Path | None, candidate_store_path: Path | None
    ) -> list[Path]:
        """Return the alternative audit databases in closeout scan order."""
        roots = [self.ui_dir, self.project_root]
        if app_data_dir is not None:
            roots.append(app_data_dir)
        paths = [directory / _AUDIT_V1_DB_FILENAME for directory in roots]
        paths.extend(directory / _LEGACY_AUDIT_DB_FILENAME for directory in roots)
        if candidate_store_path:
            paths.extend((
                candidate_store_path.parent / _AUDIT_V1_DB_FILENAME,
                candidate_store_path.parent / _LEGACY_AUDIT_DB_FILENAME,
            ))
        return paths

    def selected_db_and_key(self) -> tuple[Path, Path]:
        """Return ``(audit database, audit key)`` paths.

        The key is taken beside the chosen database when present, else from
        the project root.
        """
        audit_db_path = self.selected_db()
        beside_db = audit_db_path.parent / _AUDIT_V1_KEY_FILENAME
        audit_key_path = beside_db if beside_db.exists() else self.project_root / _AUDIT_V1_KEY_FILENAME
        return audit_db_path, audit_key_path


def _is_regular_diagnostic_artifact(path: Path) -> bool:
    from exegesis_engine.storage.sqlite_store import _verify_not_symlink

    try:
        _verify_not_symlink(path)
        if path.is_symlink() or not path.exists():
            return False
        st_mode = getattr(path.stat(), "st_mode", None)
        if isinstance(st_mode, int) and not stat.S_ISREG(st_mode):
            return False
        return True
    except Exception:
        return False
