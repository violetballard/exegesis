"""Private readers for authenticated, in-memory diagnostic database images."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from exegesis_engine.storage.cipher import ProjectImageKey
from exegesis_engine.storage.diagnostic_artifacts import (
    _AUDIT_V1_DB_FILENAME,
    _AUDIT_V1_KEY_FILENAME,
    _LEGACY_AUDIT_DB_FILENAME,
    _LEGACY_TRUST_KEY_FILENAME,
    _TRUST_ENVELOPE_FILENAME,
    _has_store_artifact,
    _is_regular_diagnostic_artifact,
)

if TYPE_CHECKING:
    from exegesis_engine.storage.sqlite_store import TrustStoreDB


def _validate_diagnostic_db_path(store_path: Path) -> None:
    """Reject symlinked database paths before diagnostics open them."""
    if store_path == Path(":memory:"):
        return
    if store_path.is_symlink():
        raise ValueError("A2UI candidate store path is not safe")
    for parent in store_path.parents:
        if parent.is_symlink():
            if parent.parent == Path("/") and parent.name in ("var", "tmp", "etc", "private"):
                continue
            raise ValueError("A2UI candidate store path is not safe")


@dataclass(frozen=True)
class _AuthenticatedDiagnosticImage:
    plaintext: bytes | None = field(repr=False)


def _read_only_db_source(
    path: Path, *, authenticate_envelope: bool = True,
) -> _AuthenticatedDiagnosticImage | bytes | None:
    """Select the authenticated project image or the auxiliary audit key.

    ``None`` selects a plaintext SQLite database.  A reader can decline to
    authenticate project envelopes.
    """
    from exegesis_engine.storage.sqlite_store import (
        _read_regular_diagnostic_file,
        _verify_not_symlink,
    )

    if path.name == _AUDIT_V1_DB_FILENAME:
        key_path = path.parent / _AUDIT_V1_KEY_FILENAME
        _verify_not_symlink(key_path)
        if not key_path.exists():
            raise RuntimeError(
                f"encrypted trust store at {path} has no key; existing store was preserved"
            )
        try:
            key = _read_regular_diagnostic_file(key_path)
        except Exception as exc:
            raise RuntimeError(
                f"key file at {key_path} is invalid; existing store was preserved"
            ) from exc
        if len(key) < 32:
            raise RuntimeError(
                f"key file at {key_path} is invalid; existing store was preserved"
            )
        return key[:32]
    if path.name.endswith(".db.enc") or (
        path.name == _LEGACY_AUDIT_DB_FILENAME
        and (
            _has_store_artifact(path.parent / _TRUST_ENVELOPE_FILENAME)
            or _has_store_artifact(path.parent / _LEGACY_TRUST_KEY_FILENAME)
        )
    ):
        envelope_path = path.parent / _TRUST_ENVELOPE_FILENAME
        legacy_key_path = path.parent / _LEGACY_TRUST_KEY_FILENAME
        if _has_store_artifact(envelope_path):
            if not authenticate_envelope:
                raise RuntimeError("Project envelope authentication is disabled for this diagnostic read")
            from exegesis_engine.storage.sqlite_store import (
                _read_authenticated_diagnostic_database_image,
            )
            try:
                _, plaintext = _read_authenticated_diagnostic_database_image(
                    path.parent,
                    database_path=path,
                )
                return _AuthenticatedDiagnosticImage(plaintext)
            except Exception as exc:
                raise RuntimeError(
                    f"key file at {envelope_path} is invalid; existing store was preserved"
                ) from exc
        if _has_store_artifact(legacy_key_path):
            raise RuntimeError("Legacy project encryption is unsupported; preserving existing files.")
        raise RuntimeError(
            f"encrypted trust store at {path} has no key; existing store was preserved"
        )
    return None


@contextlib.contextmanager
def _decrypted_db_conn(
    db_path: Path, source: _AuthenticatedDiagnosticImage | ProjectImageKey | bytes,
) -> Iterator[sqlite3.Connection]:
    """Yield an in-memory copy of the encrypted database at ``db_path``.

    A verified snapshot can be loaded directly.  When a caller supplies a
    key, the file is read once with regular-file and symlink checks.  A missing
    or zero-length file yields an empty connection.  The connection closes on exit.
    """
    from exegesis_engine.storage.sqlite_store import (
        _read_regular_diagnostic_file,
        _verify_not_symlink,
    )
    from exegesis_engine.audit.image_store import AUDIT_IMAGE_DOMAIN, LOCAL_AUDIT_IMAGE_OWNER
    from exegesis_engine.storage.cipher import decrypt_artifact

    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("PRAGMA temp_store = MEMORY")
        if isinstance(source, _AuthenticatedDiagnosticImage) or _has_store_artifact(db_path):
            try:
                if isinstance(source, _AuthenticatedDiagnosticImage):
                    plaintext = source.plaintext
                else:
                    _verify_not_symlink(db_path)
                    content = _read_regular_diagnostic_file(db_path)
                    plaintext = None
                    if content:
                        if isinstance(source, ProjectImageKey):
                            plaintext = source.open(content)
                        elif db_path.name == _AUDIT_V1_DB_FILENAME:
                            plaintext = decrypt_artifact(
                                content, source, domain=AUDIT_IMAGE_DOMAIN, owner=LOCAL_AUDIT_IMAGE_OWNER
                            )
                        else:
                            raise ValueError("Project image decryption requires an authenticated project envelope")
                if plaintext is not None:
                    if not plaintext:
                        raise ValueError("decrypted payload is empty")
                    conn.deserialize(plaintext)
            except Exception as exc:
                raise RuntimeError(
                    f"failed to decrypt encrypted trust store at {db_path}: {exc}"
                ) from exc
        yield conn


@contextlib.contextmanager
def _read_only_db_conn(
    db_or_path: Path | TrustStoreDB, *, authenticate_envelope: bool = True,
) -> Iterator[sqlite3.Connection]:
    from exegesis_engine.storage.sqlite_store import TrustStoreDB, _verify_not_symlink

    if isinstance(db_or_path, TrustStoreDB):
        with _decrypted_db_conn(db_or_path._db_path, db_or_path._project_image_key()) as conn:
            yield conn
        return

    path = Path(db_or_path)
    if path != Path(":memory:"):
        _verify_not_symlink(path)
    source = _read_only_db_source(path, authenticate_envelope=authenticate_envelope)
    if source is not None:
        with _decrypted_db_conn(path, source) as conn:
            yield conn
        return

    if path == Path(":memory:"):
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA temp_store = MEMORY")
    else:
        _validate_diagnostic_db_path(path)
        if not _is_regular_diagnostic_artifact(path):
            raise RuntimeError(
                f"SQLite diagnostic database at {path} is missing or not a regular file"
            )
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    try:
        yield conn
    finally:
        conn.close()


@dataclass(frozen=True)
class DatabaseArtifactStatus:
    path: Path
    exists: bool
    size_bytes: int
    key_exists: bool
    key_valid: bool
    key_size_bytes: int
    key_hardened: bool | None
    key_permissions: str | None
    key_authenticated: bool | None
    key_validation_error: str | None


def inspect_database_artifacts(db_or_path: Path | TrustStoreDB) -> DatabaseArtifactStatus:
    """Inspect database and key health and expose only artifact status."""
    from exegesis_engine.storage.sqlite_store import TrustStoreDB

    if isinstance(db_or_path, TrustStoreDB):
        trust_db_path = db_or_path._db_path
        key_path = db_or_path._key_path
    else:
        trust_db_path = Path(db_or_path)
        # Report the password/recovery envelope file, falling back to the
        # older raw key file only when an envelope is absent and that key
        # file exists.  A legacy trust_store.sqlite3 is selected only when
        # neither artifact exists, so for it key_path names the absent
        # envelope file and the report shows no key file.
        envelope_path = trust_db_path.parent / _TRUST_ENVELOPE_FILENAME
        legacy_key_path = trust_db_path.parent / _LEGACY_TRUST_KEY_FILENAME
        key_path = (
            envelope_path
            if (_has_store_artifact(envelope_path) or not _has_store_artifact(legacy_key_path))
            else legacy_key_path
        )

    from exegesis_engine.storage.sqlite_store import (
        _read_regular_diagnostic_file,
        _verify_not_symlink,
    )

    if _has_store_artifact(trust_db_path) and not _is_regular_diagnostic_artifact(trust_db_path):
        raise RuntimeError(
            f"SQLite trust database at {trust_db_path} is not a regular file; existing store was preserved"
        )
    if not isinstance(db_or_path, TrustStoreDB):
        _verify_not_symlink(trust_db_path)

    db_exists = _is_regular_diagnostic_artifact(trust_db_path)
    db_size = 0
    if db_exists:
        try:
            db_size = trust_db_path.stat().st_size
        except OSError:
            db_exists = False

    key_exists = _has_store_artifact(key_path)
    key_regular = _is_regular_diagnostic_artifact(key_path)
    key_valid = False
    key_size_bytes = 0
    key_hardened = None
    key_permissions = None
    key_authenticated = None
    key_validation_error = None
    if key_exists and not key_regular:
        key_valid = False
        if key_path.name.endswith(".json"):
            key_validation_error = "malformed_envelope"
    elif key_exists and key_regular:
        try:
            st = key_path.stat()
            key_size_bytes = st.st_size
            key_hardened = (st.st_mode & 0o077) == 0
            key_permissions = oct(st.st_mode & 0o777)
            if key_path.name.endswith(".json"):
                if key_size_bytes >= 10:
                    from exegesis_engine.storage.sqlite_store import (
                        _resolve_project_credentials_for_diagnostics,
                        _validate_envelopes_payload,
                    )

                    raw_data = _read_regular_diagnostic_file(key_path)
                    data_env = json.loads(raw_data.decode("utf-8"))
                    _validate_envelopes_payload(data_env)
                    key_valid = True
                    password, recovery_key = _resolve_project_credentials_for_diagnostics(
                        trust_db_path.parent,
                        data_env,
                    )
                    if password is not None or recovery_key is not None:
                        try:
                            _validate_envelopes_payload(
                                data_env,
                                password=password,
                                recovery_key=recovery_key,
                            )
                            key_authenticated = True
                        except Exception:
                            key_valid = False
                            key_authenticated = False
                            key_validation_error = "envelope_authentication_failed"
            elif key_size_bytes >= 32:
                key_valid = True
        except Exception:
            key_valid = False
            if key_path.name.endswith(".json") and key_validation_error is None:
                key_validation_error = "malformed_envelope"

    return DatabaseArtifactStatus(
        path=trust_db_path,
        exists=db_exists,
        size_bytes=db_size,
        key_exists=key_exists,
        key_valid=key_valid,
        key_size_bytes=key_size_bytes,
        key_hardened=key_hardened,
        key_permissions=key_permissions,
        key_authenticated=key_authenticated,
        key_validation_error=key_validation_error,
    )
