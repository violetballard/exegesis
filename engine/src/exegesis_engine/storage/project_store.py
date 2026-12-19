"""Canonical encrypted SQLite project storage; document paths are identifiers, not copies."""
from __future__ import annotations
import errno
import hashlib
import logging
import os
import sqlite3
import stat
import unicodedata
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator
from exegesis_engine.storage._corrupt_artifacts import is_reserved_windows_device_base
from exegesis_engine.storage._document_lookup import DocumentLookup, DocumentSelector, open_document_lookup
from exegesis_engine.storage._regular_file_reads import (
    FileTooLargeError,
    NotRegularFileError,
    is_platform_root_alias,
    open_nonblocking_descriptor,
    read_regular_descriptor,
)
from exegesis_engine.storage.sqlite_store import derive_device_instance_id, validate_device_instance_id
from exegesis_engine.storage.sqlite_store import TrustStoreDB
from exegesis_shared.utils.document_names import DOCUMENT_CATEGORY_FOLDERS
_DOCUMENT_SUFFIXES = {"", ".md", ".txt", ".markdown", ".rst"}
_NONPORTABLE_DOCUMENT_NAME_CHARS = set('<>:"|?*')
INDEXING_SYNC_ERROR_PREFIX = "[indexing-sync] "
logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class ProjectItem:
    id: str
    label: str
    item_type: str
    path: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReviewedTrashBinding:
    document_id: str
    original_label: str


@dataclass(frozen=True)
class CheckpointSessionRootPublication:
    document_id: str
    version_id: str


_MAX_DOCUMENT_LABEL_LENGTH = 250
# The largest file an explicit import reads. The whole text is held in memory,
# encrypted into the store and handed to the index, so an unbounded read let one
# very large file exhaust the worker's memory.
_MAX_IMPORT_SOURCE_BYTES = 64 * 1024 * 1024


def _import_source_too_large_message() -> str:
    return f"Import source is larger than the {_MAX_IMPORT_SOURCE_BYTES // (1024 * 1024)} MiB limit."


def validate_document_name(document_id: object) -> None:
    """Raise unless ``document_id`` is a name the project store accepts for a document.

    The rule reads nothing but the name: the store applies it to every
    document it writes, and the commands layer asks it before an edit.
    """
    if not isinstance(document_id, str):
        raise TypeError("document id must be a string")
    try:
        document_id.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("document id must be valid UTF-8 text") from exc
    if not document_id.strip():
        raise ValueError("document id is required")
    if document_id != document_id.strip():
        raise ValueError("document id cannot contain leading/trailing spaces")
    if "\\" in document_id:
        raise ValueError(f"document path contains an unsupported separator: {document_id!r}")
    if any(unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} for char in document_id):
        raise ValueError(f"document path contains control characters: {document_id!r}")
    path = Path(document_id)
    if path.is_absolute():
        raise ValueError(f"document path must be relative: {document_id!r}")
    if any(part in {"", ".", ".."} for part in document_id.split("/")):
        raise ValueError(f"document path contains non-canonical segments: {document_id!r}")
    for part in path.parts:
        if len(part) > 255:
            raise ValueError(f"document path segment exceeds 255 characters: {document_id!r}")
        if part != part.strip():
            raise ValueError(f"document path contains a whitespace-padded segment: {document_id!r}")
        if part.startswith("."):
            raise ValueError(f"document path contains a reserved metadata segment: {document_id!r}")
        if part.endswith("."):
            raise ValueError(f"document path contains a dot-suffixed segment: {document_id!r}")
        if _is_corrupt_artifact_segment(part):
            raise ValueError(f"document path contains a reserved quarantine segment: {document_id!r}")
        if any(char in _NONPORTABLE_DOCUMENT_NAME_CHARS for char in part):
            raise ValueError(f"document path contains nonportable characters: {document_id!r}")
        if is_reserved_windows_device_base(part):
            raise ValueError(f"document path contains a reserved segment: {document_id!r}")
    # The retrieval layer keys a document by its label, at most 250
    # characters, with every run of whitespace collapsed to one space. A
    # label it cannot hold unchanged made project-wide search raise, or let
    # two labels share one index key. Checked after the rules above, so a
    # label they refuse keeps their message.
    if len(document_id) > _MAX_DOCUMENT_LABEL_LENGTH:
        raise ValueError(f"document path exceeds {_MAX_DOCUMENT_LABEL_LENGTH} characters")
    if " ".join(document_id.split()) != document_id:
        raise ValueError(f"document path contains a run of spaces or a non-standard space: {document_id!r}")


def _is_corrupt_artifact_segment(part: str) -> bool:
    suffixes = Path(part).suffixes
    return ".corrupt" in suffixes or part.endswith(".corrupt")


class ProjectStoreReconciliationError(RuntimeError):
    """Unsupported file-backed project content was preserved, not imported."""

class ProjectStore:
    database_only = True

    def __init__(self, project_root: Path | str, password: str | None = None,
                 recovery_key: str | None = None, db: TrustStoreDB | None = None,
                 device_identity_path: Path | str | None = None,
                 project_id: str | None = None, *, existing_only: bool = False,
                 initial_display_name: str | None = None) -> None:
        if project_id is not None and (not isinstance(project_id, str) or not project_id.strip()):
            raise ValueError("project_id must be a non-empty string when supplied")
        if not isinstance(project_root, (str, Path)):
            raise TypeError("project_root must be a Path or str instance")
        self.project_root = Path(project_root)
        if self._path_uses_symlink_alias(self.project_root):
            raise ValueError("Project root uses a symlink alias")
        if existing_only and db is not None:
            raise ValueError("An existing-only open requires authentication against the project path")
        if isinstance(db, TrustStoreDB) and db.project_root.resolve() != self.project_root.resolve():
            raise ValueError("Project database belongs to a different project")
        self._reject_plaintext_project_content()
        self.db = db if db is not None else TrustStoreDB(
            self.project_root, password=password, recovery_key=recovery_key,
            device_identity_path=device_identity_path, project_id=project_id, existing_only=existing_only,
        )
        if db is not None and device_identity_path is not None:
            self.db._device_identity_path = Path(device_identity_path)
        if existing_only:
            self.db.get_project_id()
        elif initial_display_name is None:
            self.db.create_or_open_project(self.project_root.name, project_id=project_id)
        else:
            self.db.create_or_open_project(self.project_root.name, project_id=project_id,
                initial_display_name=initial_display_name)
        self._ensure_default_device_authorization()
        if self.db.get_project_metadata("content_storage_mode") != "database_only_v1":
            self.db.set_project_metadata("content_storage_mode", "database_only_v1")

    def _reject_plaintext_project_content(self):
        managed = set(DOCUMENT_CATEGORY_FOLDERS.values()) | {"sessions", ".trash", ".retrieval"}
        legacy_stems = ("context_basket", "context_sets", "session", "contextbasketstore_audit", "contextsetstore_audit", "sessionstore_audit")
        text_suffixes = {".md", ".markdown", ".mdown", ".txt", ".rst"}
        for path in self.project_root.rglob("*"):
            relative = path.relative_to(self.project_root)
            name = path.name.lstrip(".").casefold()
            legacy_root = len(relative.parts) == 1 and (
                any(name == stem or name.startswith((stem + ".", stem + "_")) for stem in legacy_stems)
                or name in {"audit_events.jsonl", "audit_v1.key", "audit_v1.db.enc"}
                or any(suffix.lower() in text_suffixes for suffix in path.suffixes)
            )
            if legacy_root or ((relative.parts[0].lower() in managed or path.suffix.lower() in text_suffixes)
                               and (path.is_file() or path.is_symlink())):
                raise ProjectStoreReconciliationError("File-backed project content is no longer supported. Originals were preserved; import into an encrypted project explicitly.")

    def write_document(self, document_id, content, metadata=None, item_type=None):
        if metadata is not None and not isinstance(metadata, dict):
            raise TypeError("metadata must be a dictionary")
        with self.document_write_transaction():
            label = self._get_canonical_label(document_id)
            path = self._resolve(label)
            self._assert_document_writable(document_id)
            effective = dict(metadata or {})
            effective.setdefault("force_new_version", True)
            kind = item_type or effective.get("item_type") or ("session" if document_id.startswith("sessions/") or label.startswith("sessions/") or effective.get("snapshot_kind")=="app_state" else "document")
            self.db.write_document(document_id, content, label=label, item_type=kind, metadata=effective)
            return path

    def _write_session_snapshot_root(self, label: str, content: str, *, event_id: str) -> Path:
        """Publish the first version from a registered Save Session request."""
        with self.document_write_transaction():
            path = self._resolve(label)
            self._assert_document_writable(label)
            self.db._write_session_snapshot_root(label, content, event_id=event_id)
            return path

    def publish_checkpoint_session_snapshot_root(
        self,
        conn: sqlite3.Connection,
        label: str,
        content: str,
        *,
        event_id: str,
        receipt: Mapping[str, object],
    ) -> CheckpointSessionRootPublication:
        """Write and prove a captured first session snapshot in the enlisted write image."""
        self._write_session_snapshot_root(label, content, event_id=event_id)
        document_id = receipt.get("document_id")
        if receipt.get("event_id") != event_id or not isinstance(document_id, str):
            raise RuntimeError("cannot bind the signed receipt to the created session")
        version_id, _ = self.db._failed_create_root(conn, document_id, event_id)
        return CheckpointSessionRootPublication(document_id=document_id, version_id=version_id)

    def restore_document_version(self, document_id, version_id, *, metadata=None):
        with self.document_write_transaction():
            self.db.restore_document_version(document_id, version_id, metadata=metadata)
            return self._resolve(self._get_canonical_label(document_id))

    def ingest_document_mutation_event(self, event, *, content=None, max_pending_events=1000):
        return self.db.ingest_document_mutation_event(event, content=content, max_pending_events=max_pending_events)

    def ingest_document_mutation_events(self, events, *, max_pending_events=1000):
        return self.db.ingest_document_mutation_events(events, max_pending_events=max_pending_events)

    def _ensure_default_device_authorization(self) -> None:
        if not hasattr(self, "db") or self.db is None or not hasattr(self.db, "_connect"):
            return
        with self._document_lookup(write=True) as lookup:
            if not lookup.any_device_authorization():
                lookup.authorize_local_installation()

    def reauthorize_local_device(
        self,
        old_authorization_id: str | None = None,
        *,
        reason: str | None = None,
        label: str | None = None,
        metadata: dict[str, Any] | None = None,
        identity_path: Path | str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Re-authorize the current local installation identity, superseding a stale active authorization."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        return self.db.reauthorize_local_device(
            old_authorization_id=old_authorization_id,
            reason=reason,
            label=label,
            metadata=metadata,
            identity_path=identity_path,
        )

    def authorize_device(
        self,
        author_principal_id: str,
        device_instance_id: str | None = None,
        public_key_fingerprint: str | None = None,
        *,
        label: str | None = None,
        metadata: dict[str, Any] | None = None,
        authorization_id: str | None = None,
        public_key: Any = None,
        signing_key: Any = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Record an authorized device identity bound to an author principal."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        return self.db.authorize_device(
            author_principal_id,
            device_instance_id=device_instance_id,
            public_key_fingerprint=public_key_fingerprint,
            label=label,
            metadata=metadata,
            authorization_id=authorization_id,
            public_key=public_key,
            signing_key=signing_key,
            created_at=created_at,
        )

    def revoke_device_authorization(
        self,
        authorization_id: str,
        *,
        reason: str | None = None,
        metadata: dict[str, Any] | None = None,
        revoked_at: str | None = None,
        cutoff_sequence_number: int | None = None,
        cutoff_hlc: str | None = None,
    ) -> dict[str, Any]:
        """Revoke an active device authorization."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        return self.db.revoke_device_authorization(
            authorization_id,
            reason=reason,
            metadata=metadata,
            revoked_at=revoked_at,
            cutoff_sequence_number=cutoff_sequence_number,
            cutoff_hlc=cutoff_hlc,
        )

    def get_device_authorizations(
        self,
        *,
        author_principal_id: str | None = None,
        device_instance_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve device authorizations with optional filtering."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_device_authorizations(
            author_principal_id=author_principal_id,
            device_instance_id=device_instance_id,
            status=status,
        )

    def get_device_authorization_history(
        self,
        *,
        author_principal_id: str | None = None,
        device_instance_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve immutable device authorization history."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_device_authorization_history(
            author_principal_id=author_principal_id,
            device_instance_id=device_instance_id,
            limit=limit,
        )

    def get_device_authorization(self, authorization_id: str) -> dict[str, Any] | None:
        """Retrieve a device authorization by ID."""
        if not hasattr(self, "db") or self.db is None:
            return None
        return self.db.get_device_authorization(authorization_id)

    def is_device_authorized(
        self,
        device_instance_id: str,
        *,
        author_principal_id: str | None = None,
    ) -> bool:
        """Check if a device instance is currently actively authorized, optionally for a principal."""
        if not hasattr(self, "db") or self.db is None:
            return False
        return self.db.is_device_authorized(
            device_instance_id,
            author_principal_id=author_principal_id,
        )

    def supersede_device_authorization(
        self,
        old_authorization_id: str,
        new_author_principal_id: str,
        new_device_instance_id: str | None = None,
        new_public_key_fingerprint: str | None = None,
        *,
        label: str | None = None,
        metadata: dict[str, Any] | None = None,
        new_authorization_id: str | None = None,
        reason: str | None = None,
        new_public_key: Any = None,
        new_signing_key: Any = None,
        cutoff_sequence_number: int | None = None,
        cutoff_hlc: str | None = None,
        superseded_at: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Supersede an existing device authorization with a new authorized device instance atomically."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        return self.db.supersede_device_authorization(
            old_authorization_id,
            new_author_principal_id,
            new_device_instance_id=new_device_instance_id,
            new_public_key_fingerprint=new_public_key_fingerprint,
            label=label,
            metadata=metadata,
            new_authorization_id=new_authorization_id,
            reason=reason,
            new_public_key=new_public_key,
            new_signing_key=new_signing_key,
            cutoff_sequence_number=cutoff_sequence_number,
            cutoff_hlc=cutoff_hlc,
            superseded_at=superseded_at,
        )

    @staticmethod
    def derive_device_instance_id(public_key_fingerprint: str) -> str:
        """Derive a canonical device_instance_id from a signing public key fingerprint."""
        return derive_device_instance_id(public_key_fingerprint)

    @staticmethod
    def validate_device_instance_id(device_instance_id: str, public_key_fingerprint: str) -> None:
        """Validate device instance ID format and binding."""
        validate_device_instance_id(device_instance_id, public_key_fingerprint)

    def __repr__(self) -> str:
        return "<ProjectStore>"

    def __str__(self) -> str:
        return "<ProjectStore>"

    @property
    def project_id(self) -> str:
        """Return canonical project identifier from encrypted SQLite truth."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        if hasattr(self.db, "get_project_id"):
            return self.db.get_project_id()
        if hasattr(self.db, "_get_project_id"):
            pid = self.db._get_project_id()
            if pid:
                return pid
        raise RuntimeError("Canonical project identifier could not be read from encrypted SQLite store")

    def get_project_id(self) -> str:
        """Return canonical project identifier."""
        return self.project_id

    @property
    def project_name(self) -> str:
        """Return canonical project name from encrypted SQLite truth."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        name = self.db.get_project_name()
        if not name or not isinstance(name, str) or not name.strip():
            raise RuntimeError("Canonical project name could not be read from encrypted SQLite store")
        return name.strip()

    def get_project_name(self) -> str:
        """Return canonical project name."""
        return self.project_name

    def has_password_envelope(self) -> bool:
        """Return True if an authenticated password envelope exists for this project."""
        if not hasattr(self, "db") or self.db is None:
            return False
        fn = getattr(self.db, "has_password_envelope", None)
        return bool(fn()) if callable(fn) else False

    def has_recovery_envelope(self) -> bool:
        """Return True if an authenticated recovery envelope exists for this project."""
        if not hasattr(self, "db") or self.db is None:
            return False
        fn = getattr(self.db, "has_recovery_envelope", None)
        return bool(fn()) if callable(fn) else False

    def get_envelope_metadata(self) -> dict[str, Any] | None:
        """Return support-safe diagnostic metadata about key envelopes (no plaintext keys/secrets)."""
        if not hasattr(self, "db") or self.db is None:
            return None
        fn = getattr(self.db, "get_envelope_metadata", None)
        return fn() if callable(fn) else None

    def _resolve_db_id(self, document_id: str) -> str:
        if not hasattr(self, "db") or self.db is None:
            return document_id
        with self._document_lookup() as lookup:
            return lookup.current_document_id(document_id)

    def resolve_active_document_id(self, document_id: str) -> str | None:
        if not hasattr(self, "db") or self.db is None:
            return document_id
        return self.db.resolve_active_document_id(document_id)

    def get_active_documents_missing_indexing_jobs(self) -> list[str]:
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_active_documents_missing_indexing_jobs()

    def reconcile_missing_indexing_jobs(self) -> list[str]:
        if not hasattr(self, "db") or self.db is None:
            return []
        from exegesis_engine.rag.index_worker import ProjectStoreIndexJobStore

        result = ProjectStoreIndexJobStore(self.db).reconcile_missing_document_jobs()
        return result

    def get_document_history(self, document_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_document_history(document_id, limit=limit)

    def get_exact_document_history(
        self, document_id: str, limit: int | None = None, *, include_content: bool = True,
    ) -> list[dict[str, Any]]:
        """Read history by immutable document ID, optionally omitting version content."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_exact_document_history(document_id, limit=limit, include_content=include_content)

    def get_document_causal_events(self, document_id: str, *, include_content: bool = False) -> list[dict[str, Any]]:
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_document_causal_events(document_id, include_content=include_content)

    def verify_causal_envelope(self, event_id: str) -> bool:
        if not hasattr(self, "db") or self.db is None:
            return False
        return self.db.verify_causal_envelope(event_id)

    def verify_document_causal_dag(self, document_id: str) -> bool:
        if not hasattr(self, "db") or self.db is None:
            return False
        try:
            return self.db.verify_document_causal_dag(document_id)
        except Exception:
            return False

    def get_document_causal_dag(self, document_id: str) -> dict[str, Any]:
        if not hasattr(self, "db") or self.db is None:
            return {
                "document_id": document_id,
                "events": [],
                "roots": [],
                "heads": [],
                "unresolved_parents": {},
                "is_valid": False,
            }
        try:
            return self.db.get_document_causal_dag(document_id)
        except Exception:
            return {
                "document_id": document_id,
                "events": [],
                "roots": [],
                "heads": [],
                "unresolved_parents": {"store": ["malformed_state"]},
                "is_valid": False,
            }

    def get_document_version(self, version_id: str) -> dict[str, Any] | None:
        """Retrieve a specific document version by immutable version ID."""
        if not hasattr(self, "db") or self.db is None:
            return None
        return self.db.get_document_version(version_id)

    def get_document_version_dag(self, document_id: str) -> dict[str, Any]:
        """Inspect the version DAG for a document, returning parent-version sets, roots, heads, and merge nodes."""
        if not hasattr(self, "db") or self.db is None:
            return {
                "document_id": document_id,
                "versions": [],
                "roots": [],
                "heads": [],
                "merge_nodes": [],
                "unresolved_parents": {},
                "is_valid": False,
            }
        try:
            return self.db.get_document_version_dag(document_id)
        except Exception:
            return {
                "document_id": document_id,
                "versions": [],
                "roots": [],
                "heads": [],
                "merge_nodes": [],
                "unresolved_parents": {"store": ["malformed_state"]},
                "is_valid": False,
            }

    def get_pending_mutation_events(self, document_id: str | None = None) -> list[dict[str, Any]]:
        """Retrieve pending mutation events awaiting causal parent events."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_pending_mutation_events(document_id)

    def get_pending_mutation_events_count(self, document_id: str | None = None) -> int:
        """Count pending mutation events awaiting causal parent events."""
        if not hasattr(self, "db") or self.db is None:
            return 0
        return self.db.get_pending_mutation_events_count(document_id)

    def verify_document_mutation_signature(self, event_id: str) -> bool:
        """Verify the cryptographic signature on a document mutation event."""
        if not hasattr(self, "db") or self.db is None:
            return False
        return self.db.verify_document_mutation_signature(event_id)

    def get_document_version_segment_lineage(
        self,
        document_id: str,
        version_id: str,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve the granular segment lineage projection for a specific historical version."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_document_version_segment_lineage(document_id, version_id=version_id, limit=limit)

    def get_document_segment_lineage(
        self,
        document_id: str,
        limit: int | None = None,
        version_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve the granular segment lineage projection for a document."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_document_segment_lineage(document_id, limit=limit, version_id=version_id)

    def get_document_blocks(
        self,
        document_id: str,
        version_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve block projections for a document or specific historical version."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_document_blocks(document_id, version_id=version_id)

    def get_document_version_blocks(
        self,
        document_id: str,
        version_id: str,
    ) -> list[dict[str, Any]]:
        """Retrieve historical block projections frozen for a specific version."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_document_version_blocks(document_id, version_id=version_id)

    def record_segment_lineage(
        self,
        document_id: str,
        spans: list[dict[str, Any]],
        anchor_id: str | None = None,
        metadata: dict | None = None,
    ) -> str:
        """Record or update segment lineage for a document range or span set."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        return self.db.record_segment_lineage(
            document_id,
            spans,
            anchor_id=anchor_id,
            metadata=metadata,
        )

    def _get_canonical_label(self, document_id: str, conn: Any = None) -> str:
        if not hasattr(self, "db") or self.db is None:
            return document_id
        try:
            self._validate_document_id(document_id)
        except Exception:
            return document_id
        ctx = nullcontext(DocumentLookup(self.db, conn)) if conn is not None else self._document_lookup()
        with ctx as lookup:
            # Document reads address the current presentation label.  An older
            # permanently-deleted immutable ID may equal that label, so exact
            # precedence here would hide a live replacement that legitimately
            # reused it.  Forensic callers use the exact-history APIs instead.
            real_id = lookup.current_document_id(document_id)
            if lookup.label_renamed_away(real_id, document_id):
                return document_id
            label = lookup.active_label(real_id)
            if label:
                return label
        return document_id

    def _document_lookup(self, *, write: bool = False):
        """Open one store transaction with typed identity/label/lifecycle queries."""
        return open_document_lookup(self.db, write=write)

    @contextmanager
    def _project_store_lock(self) -> Iterator[None]:
        if hasattr(self, "db") and self.db is not None and hasattr(self.db, "_project_store_lock"):
            with self.db._project_store_lock():
                yield
        else:
            yield

    @contextmanager
    def indexing_queue_lock(self) -> Iterator[None]:
        """Hold the project lock across a queue read and its related writes."""
        with self._project_store_lock():
            yield

    @contextmanager
    def indexing_queue_read_scope(self) -> Iterator[None]:
        """Share one read-only connection across related queue reads."""
        scope = getattr(self.db, "indexing_queue_read_scope", None)
        if not callable(scope):
            scope = getattr(self.db, "_connect_readonly", None)
        with scope() if callable(scope) else nullcontext():
            yield

    @contextmanager
    def document_read_transaction(self) -> Iterator[None]:
        """Use one authenticated image for related document reads."""
        with self.db.store_transaction(readonly=True):
            yield

    @contextmanager
    def document_write_transaction(self) -> Iterator[None]:
        """Wrap operations in an outer document write transaction boundary."""
        transaction = getattr(getattr(self, "db", None), "document_write_transaction", None)
        if transaction is None or not callable(transaction):
            raise RuntimeError(
                "Project trust store does not support atomic document write transactions"
            )
        with transaction():
            yield

    def system_write_document(
        self,
        document_id: str,
        content: str,
        *,
        label: str = "",
        item_type: str = "document",
        metadata: dict | None = None,
    ) -> Path:
        """Write document content as trusted system repair/migration, persisting to canonical encrypted SQLite."""
        return self._trusted_write_document(
            document_id,
            content,
            label=label,
            item_type=item_type,
            metadata=metadata,
            internal_actor="system",
        )

    def model_write_document(
        self,
        document_id: str,
        content: str,
        *,
        label: str = "",
        item_type: str = "document",
        metadata: dict | None = None,
    ) -> Path:
        """Write document content as trusted model output, persisting to canonical encrypted SQLite."""
        return self._trusted_write_document(
            document_id,
            content,
            label=label,
            item_type=item_type,
            metadata=metadata,
            internal_actor="model",
        )

    def _assert_document_writable(self, document_id: str) -> None:
        """Reject writes that would revive a trashed document."""
        if not hasattr(self, "db") or self.db is None:
            return
        with self._document_lookup(write=True) as lookup:
            if lookup.active_label(lookup.current_document_id(document_id)) == document_id:
                return
            real_id = lookup.exact_document_id_first(document_id)
            if lookup.label_renamed_away(real_id, document_id):
                if lookup.newest_other_holder_state(document_id, real_id) == "trashed":
                    raise ValueError("cannot write trashed document; restore it first")
                return
            state = lookup.deletion_state(real_id)
        if state == "trashed":
            raise ValueError("cannot write trashed document; restore it first")

    def _enqueue_document_for_indexing(self, document_id: str) -> str:
        """Publish pending RAG work only after the canonical document save succeeds."""
        from exegesis_engine.rag.index_worker import ProjectStoreIndexJobStore

        return ProjectStoreIndexJobStore(self.db).enqueue_document(document_id)

    def _resolve(self, document_id: str, allow_final_symlink: bool = False) -> Path:
        self._validate_document_id(document_id)
        path = Path(document_id)
        if not path.is_absolute():
            path = self.project_root / path
        try:
            if self._path_uses_symlink_alias(path.parent):
                raise ValueError(f"document path uses a symlink alias: {document_id!r}")
            if not allow_final_symlink and path.is_symlink():
                raise ValueError(f"document path is a symlink: {document_id!r}")
        except OSError as exc:
            raise ValueError(f"document path could not be probed: {document_id!r}") from exc
        if allow_final_symlink and path.is_symlink():
            return path
        resolved = path.resolve()
        try:
            resolved.relative_to(self.project_root.resolve())
        except ValueError as exc:
            raise ValueError(f"document path escapes project root: {document_id!r}") from exc
        return resolved

    def _resolve_trash_document_id(self, trash_id: str) -> Path:
        if not isinstance(trash_id, str):
            raise TypeError("trash id must be a string")
        if not trash_id.startswith(".trash/documents/"):
            raise ValueError(f"trash id must point inside project trash: {trash_id!r}")
        if "\\" in trash_id or "\x00" in trash_id or any(part in {"", ".", ".."} for part in trash_id.split("/")):
            raise ValueError(f"trash id contains an unsafe path: {trash_id!r}")
        path = self.project_root / trash_id
        resolved = path.resolve()
        trash_root = (self.project_root / ".trash" / "documents").resolve()
        try:
            resolved.relative_to(trash_root)
        except ValueError as exc:
            raise ValueError(f"trash path escapes project trash: {trash_id!r}") from exc
        if resolved.suffix.lower() not in _DOCUMENT_SUFFIXES:
            raise ValueError(f"trash id must identify a document: {trash_id!r}")
        if resolved.is_symlink():
            raise ValueError(f"trash path is a symlink: {trash_id!r}")
        return resolved

    def _validate_document_id(self, document_id: object) -> None:
        validate_document_name(document_id)

    def _path_uses_symlink_alias(self, path: Path) -> bool:
        candidates: list[Path] = []
        candidate = Path(path)
        while candidate != candidate.parent:
            candidates.append(candidate)
            candidate = candidate.parent
        candidates.append(candidate)
        for candidate in reversed(candidates):
            try:
                if is_platform_root_alias(candidate):
                    continue
                if candidate.is_symlink():
                    return True
            except OSError:
                return True
        return False

    def record_model_run(
        self,
        model_run_id: str,
        model_id: str,
        *,
        instruction_message_id: str | None = None,
        session_id: str | None = None,
        instruction_hash: str | None = None,
        output_text: str | None = None,
        output_hash: str | None = None,
        metadata: dict | None = None,
    ) -> dict[str, Any]:
        """Record an immutable model producing run identity backed by instruction provenance."""
        return self.db.record_model_run(
            model_run_id,
            model_id,
            instruction_message_id=instruction_message_id,
            session_id=session_id,
            instruction_hash=instruction_hash,
            output_text=output_text,
            output_hash=output_hash,
            metadata=metadata,
        )

    def get_model_run(self, model_run_id: str) -> dict[str, Any] | None:
        """Fetch a model producing run record by ID."""
        return self.db.get_model_run(model_run_id)

    def verify_model_run_link(self, model_run_id: str) -> bool:
        """Verify that a model producing run exists and links to a valid active instruction message."""
        return self.db.verify_model_run_link(model_run_id)

    def record_action_instruction(
        self,
        action_id: str,
        instruction_message_id: str,
        session_id: str,
        metadata: dict | None = None,
        *,
        instruction_text: str | None = None,
        message_hash: str | None = None,
        message_version: str | int = "1",
    ) -> str:
        """Create a canonical encrypted action-instruction event."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        return self.db.record_action_instruction(
            action_id,
            instruction_message_id,
            session_id,
            metadata=metadata,
            instruction_text=instruction_text,
            message_hash=message_hash,
            message_version=message_version,
        )

    def get_instruction_message(self, instruction_message_id: str) -> dict[str, Any] | None:
        """Fetch an instruction message by ID."""
        if not hasattr(self, "db") or self.db is None:
            return None
        return self.db.get_instruction_message(instruction_message_id)

    def link_instruction_message(
        self,
        instruction_message_id: str,
        session_id: str,
        message_hash: str | None = None,
        metadata: dict | None = None,
        *,
        instruction_text: str | None = None,
        message_version: str | int | None = None,
    ) -> dict[str, Any]:
        """Link an immutable encrypted notebook or instruction message in the trust store."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        return self.db.link_instruction_message(
            instruction_message_id,
            session_id,
            message_hash=message_hash,
            metadata=metadata,
            instruction_text=instruction_text,
            message_version=message_version,
        )

    def get_instruction_link(self, instruction_message_id: str) -> dict[str, Any] | None:
        """Retrieve linked instruction metadata by instruction_message_id."""
        if not hasattr(self, "db") or self.db is None:
            return None
        return self.db.get_instruction_link(instruction_message_id)

    def verify_instruction_link(self, instruction_message_id: str) -> bool:
        """Check if an immutable instruction message link exists in the trust store and is active."""
        if not hasattr(self, "db") or self.db is None:
            return False
        return self.db.verify_instruction_link(instruction_message_id)

    def get_all_instruction_links(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Retrieve all instruction message links recorded in the trust store."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_all_instruction_links(limit=limit)

    def tombstone_instruction_message(
        self,
        instruction_message_id: str,
    ) -> dict[str, Any]:
        """Logically delete an instruction message while preserving its immutable audit record."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        return self.db.tombstone_instruction_message(instruction_message_id)

    def record_model_request_instruction_binding(
        self,
        *,
        request_id: str,
        action_id: str,
        instruction_message_id: str,
    ) -> dict[str, Any]:
        """Bind a model request to an immutable instruction message in the trust store."""
        if not hasattr(self, "db") or self.db is None:
            raise RuntimeError("Project store database is not initialized")
        return self.db.record_model_request_instruction_binding(
            request_id=request_id,
            action_id=action_id,
            instruction_message_id=instruction_message_id,
        )

    def get_model_request_instruction_bindings(self) -> list[dict[str, Any]]:
        """Retrieve all model request instruction bindings."""
        if not hasattr(self, "db") or self.db is None:
            return []
        return self.db.get_model_request_instruction_bindings()

    def resolve_model_request_instruction(
        self,
        model_request_record_id: str,
    ) -> dict[str, Any] | None:
        """Resolve the linked instruction message for a model request."""
        if not hasattr(self, "db") or self.db is None:
            return None
        return self.db.resolve_model_request_instruction(model_request_record_id)

    def record_proposal(
        self,
        proposal_id: str,
        document_id: str,
        *,
        base_version_id: str | None = None,
        instruction_message_id: str | None = None,
        model_run_id: str | None = None,
        status: str = "pending",
        proposal_type: str = "patch",
        diff_text: str | None = None,
        proposed_content: str | None = None,
        affected_start_char: int | None = None,
        affected_end_char: int | None = None,
        metadata: dict | None = None,
    ) -> dict[str, Any]:
        """Record an immutable proposal identity linked to instruction, producing run, and document."""
        return self.db.record_proposal(
            proposal_id,
            document_id,
            base_version_id=base_version_id,
            instruction_message_id=instruction_message_id,
            model_run_id=model_run_id,
            status=status,
            proposal_type=proposal_type,
            diff_text=diff_text,
            proposed_content=proposed_content,
            affected_start_char=affected_start_char,
            affected_end_char=affected_end_char,
            metadata=metadata,
        )

    def record_proposal_decision(
        self,
        proposal_id: str,
        decision: str,
        *,
        decision_actor: str | None = "human",
        decision_reason: str | None = None,
        resulting_version_id: str | None = None,
        metadata: dict | None = None,
    ) -> dict[str, Any]:
        """Record a human or system decision on a pending proposal."""
        return self.db.record_proposal_decision(
            proposal_id,
            decision,
            decision_actor=decision_actor,
            decision_reason=decision_reason,
            resulting_version_id=resulting_version_id,
            metadata=metadata,
        )

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        """Fetch a durable proposal record by ID."""
        return self.db.get_proposal(proposal_id)

    def verify_proposal_link(self, proposal_id: str) -> bool:
        """Verify that a proposal links to an active producing run, instruction, and valid resulting version when accepted."""
        return self.db.verify_proposal_link(proposal_id)

    def record_entitlement_snapshot(
        self,
        snapshot_id: str,
        *,
        author_principal_id: str | None = None,
        device_instance_id: str | None = None,
        entitlements: dict[str, Any] | list[str] | str | None = None,
        source: str = "gateway",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an immutable entitlement snapshot as separate audit evidence."""
        return self.db.record_entitlement_snapshot(
            snapshot_id,
            author_principal_id=author_principal_id,
            device_instance_id=device_instance_id,
            entitlements=entitlements,
            source=source,
            metadata=metadata,
        )

    def get_entitlement_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        """Fetch an immutable entitlement snapshot by ID."""
        return self.db.get_entitlement_snapshot(snapshot_id)

    def get_entitlement_snapshots(
        self,
        *,
        author_principal_id: str | None = None,
        device_instance_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve entitlement snapshots with optional filtering."""
        return self.db.get_entitlement_snapshots(
            author_principal_id=author_principal_id,
            device_instance_id=device_instance_id,
            limit=limit,
        )

    def get_entitlement_history(
        self,
        *,
        author_principal_id: str | None = None,
        snapshot_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve the immutable audit timeline of entitlement snapshot events."""
        return self.db.get_entitlement_history(
            author_principal_id=author_principal_id,
            snapshot_id=snapshot_id,
            limit=limit,
        )

    def exists(self, relative: str) -> bool:
        self._resolve(relative)
        # A historic stable ID can resolve after a rename without occupying
        # its former display path. Collision checks must compare live labels.
        with self._document_lookup() as lookup:
            return lookup.name_in_active_use(relative)

    def read_document(self, document_id: str) -> tuple[Path, str]:
        # Resolve label, lifecycle and content in one freshly authenticated
        # snapshot, without caching plaintext or publishing a database image.
        with self._document_lookup() as lookup:
            path = self._resolve(self._get_canonical_label(document_id, conn=lookup.conn))
            resolved_id = lookup.current_document_id(document_id)
            if lookup.label_renamed_away(resolved_id, document_id):
                raise FileNotFoundError("Document is no longer at this project location.")
            content = self.db.read_document(self.db.resolve_active_document_id(document_id) or document_id)
            if content is None:
                raise FileNotFoundError("Document is not active in this project.")
            return path, content

    def _trusted_write_document(self, document_id, content, *, label="", item_type="document", metadata=None, internal_actor="system"):
        if not isinstance(document_id, str) or not isinstance(content, str):
            raise TypeError("document id and content must be strings")
        if not isinstance(label, str):
            raise TypeError("label must be a string")
        if metadata is not None and not isinstance(metadata, dict):
            raise TypeError("metadata must be a dictionary")
        from exegesis_engine.storage.sqlite_store import _extract_operation_id_from_metadata

        clean_label = label.strip()
        with self.document_write_transaction():
            canonical_label = self._get_canonical_label(document_id)
            self._assert_document_writable(document_id)
            with self._document_lookup(write=True) as lookup:
                operation_id = _extract_operation_id_from_metadata(metadata, "write_operation_id")
                replay = bool(operation_id and lookup.operation_recorded(operation_id))
                effective = dict(metadata or {})
                subject_id = document_id
                if not replay and clean_label and clean_label != canonical_label:
                    subject = lookup.current_document_id(canonical_label)
                    found = lookup.label_and_deletion_state(subject)
                    if found and found[1] == "active":
                        effective.update(is_rename=True, original_label=found[0] or canonical_label, rename_target_document_id=subject)
                        subject_id = subject
                resolved_id, target_label, reused = lookup.resolve_write_target(
                    subject_id, label=clean_label, metadata=effective,
                )
                self._resolve(target_label)
                if not replay:
                    for other_id, other_label in lookup.active_holders_of_name(target_label, resolved_id):
                        if other_id == target_label and other_label != target_label and lookup.label_renamed_away(other_id, target_label):
                            continue
                        raise FileExistsError("Document name is already in use.")
            writer = self.db.model_write_document if internal_actor == "model" else self.db.system_write_document
            writer(document_id if reused else resolved_id, content, label=target_label, item_type=item_type, metadata=effective)
            with self._document_lookup() as lookup:
                stored_label = lookup.active_label(resolved_id)
            return self._resolve(stored_label or target_label)

    def list_project_items(self):
        # A row whose name the name rule refuses (written before the rule
        # tightened, or by another writer of the store) is left out, so it no
        # longer hides every other document of the project. It stays refused
        # where it is named directly; path-level failures still raise.
        items = []
        rejected = 0
        for row in self.db.list_documents(item_type=None):
            name = row["label"] or row["document_id"]
            try:
                self._validate_document_id(name)
            except (TypeError, ValueError):
                rejected += 1
                continue
            items.append(ProjectItem(id=name, label=Path(name).name, item_type=row["item_type"] or "document",
                                     path=str(self._resolve(name))))
        if rejected:
            # Counts only: a stored name is project content and stays out of logs.
            logger.warning("%d stored item(s) have a name this version refuses and were left out of the project listing.", rejected)
        return items

    def list_documents(self):
        return [item for item in self.list_project_items() if item.item_type == "document"]

    def create_document(self, relative_path, content="", metadata=None):
        return self._create_document_with_writer(relative_path, content, metadata, writer=self._write_new_document)

    def _write_new_document(self, label, content, *, metadata):
        with self._document_lookup(write=True) as lookup:
            held_in_trash = lookup.deletion_state(lookup.current_document_id(label)) == "trashed"
        if not held_in_trash:
            return self.write_document(label, content, metadata=metadata)
        path = self._resolve(label)
        self.db._write_new_document_at_trashed_label(label, content, metadata=metadata)
        return path

    def _create_notebook_archive(self, relative_path, content, metadata):
        return self._create_document_with_writer(relative_path, content, metadata, writer=self.system_write_document)

    def _replace_notebook_archive(self, relative_path, content, metadata):
        path = self.system_write_document(relative_path, content, metadata=metadata)
        self._enqueue_document_for_indexing(relative_path)
        return ProjectItem(id=relative_path, label=Path(relative_path).name, item_type="document", path=str(path))

    def _create_document_with_writer(self, relative_path, content, metadata, *, writer):
        with self.document_write_transaction():
            if self.exists(relative_path):
                raise FileExistsError("Document name is already in use.")
            path = writer(relative_path, content, metadata=metadata)
            with self._document_lookup() as lookup:
                kind = lookup.active_item_type_for_label(relative_path)
            if kind is None:
                raise RuntimeError("Created document is missing from canonical storage")
        # Consumer queue failure must not undo text already saved successfully.
        # Startup reconstructs missing work from canonical active versions.
        if kind == "document":
            self._enqueue_document_for_indexing(relative_path)
        return ProjectItem(id=relative_path, label=Path(relative_path).name, item_type=kind, path=str(path))

    def ensure_document(self, relative_path, content=""):
        with self._project_store_lock():
            self._resolve(relative_path)
            if not self.db.resolve_active_document_id(relative_path):
                if not content:
                    with self._document_lookup() as lookup:
                        named = lookup.any_row_named(relative_path)
                    if named:
                        raise FileNotFoundError("Document is not active in this project.")
                self._create_document_with_writer(relative_path, content, None, writer=self.write_document)
            return self._resolve(relative_path)

    def import_document(
        self, source_path, relative_path, *, replace_existing=False, _manual_markdown_event_id=None,
        _replacement_binding=None,
    ):
        with self.document_write_transaction():
            if not isinstance(replace_existing, bool):
                raise TypeError("replace_existing must be a boolean")
            self._resolve(relative_path)
            exists = self.exists(relative_path)
            if exists and not replace_existing:
                raise FileExistsError("Document name is already in use.")
            if replace_existing and not exists:
                raise FileNotFoundError("Import replacement requires an active target.")
            # The name the caller chose is the name that is opened. Resolving
            # the whole path first follows a link at that name to another
            # file, and the no-follow open below then applies to that file.
            chosen = Path(source_path)
            source = chosen.parent.resolve() / chosen.name
            # Explicit imports read one regular-file descriptor. Nonblocking open
            # prevents a FIFO from hanging the UI; no project projection is used.
            try:
                descriptor = open_nonblocking_descriptor(source)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EMLINK):
                    raise ValueError("Import source must be a regular file.") from exc
                raise
            # Read bytes, at most one past the limit, so a file that grows after
            # the size check is still refused; decoding them as UTF-8 with no
            # newline translation gives the text a text-mode read gave.
            try:
                raw = read_regular_descriptor(descriptor, max_bytes=_MAX_IMPORT_SOURCE_BYTES)
            except NotRegularFileError:
                # A directory is refused as IsADirectoryError, as opening its
                # descriptor as a stream did; other special nodes are ValueError.
                if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                    raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR)) from None
                raise ValueError("Import source must be a regular file.") from None
            except FileTooLargeError:
                raise ValueError(_import_source_too_large_message()) from None
            finally:
                os.close(descriptor)
            content = raw.decode("utf-8")
            self.db.import_document(
                str(source), relative_path, content, label=relative_path, replace_existing=replace_existing,
                _manual_markdown_event_id=_manual_markdown_event_id, _replacement_binding=_replacement_binding,
            )
            path = self._resolve(relative_path)
        self._enqueue_document_for_indexing(relative_path)
        return ProjectItem(id=relative_path, label=Path(relative_path).name, item_type="document", path=str(path))

    def rename_document(self, document_id, new_relative_path, *, metadata=None):
        with self.document_write_transaction():
            self._resolve(new_relative_path)
            _, content = self.read_document(document_id)
            if new_relative_path != self._get_canonical_label(document_id) and self.exists(new_relative_path):
                raise FileExistsError("Document name is already in use.")
            self.db.rename_document(document_id, new_relative_path, content, metadata=metadata)
            return ProjectItem(id=new_relative_path, label=Path(new_relative_path).name, item_type="document", path=str(self._resolve(new_relative_path)))

    def move_document_folder(self, source: Path, destination: Path, *, metadata: dict[str, object]) -> dict[str, ProjectItem]:
        """Relabel active documents and move their project-owned directory structure."""
        if (len(source.parts) < 2 or len(destination.parts) < 2
                or source.parts[0] not in DOCUMENT_CATEGORY_FOLDERS.values()
                or source.parts[0] != destination.parts[0]
                or destination.is_relative_to(source)):
            raise ValueError("Choose a destination outside the moved folder in the same category.")
        with self._project_store_lock(), ExitStack() as rollback:
            with self.document_write_transaction():
                old_path, new_path = self._resolve(source.as_posix()), self._resolve(destination.as_posix())
                active = {Path(item.id): item for item in self.list_project_items()}
                labels = [label for label in active if label.is_relative_to(source) and label != source]
                if source in active or any(active[label].item_type != "document" for label in labels):
                    raise ValueError("This source does not contain an ordinary document folder.")
                if new_path.exists() or any(label.is_relative_to(destination) or destination.is_relative_to(label)
                                            for label in active):
                    raise FileExistsError("The destination is occupied.")
                if not labels and not old_path.is_dir():
                    raise FileNotFoundError("The source folder is no longer available.")
                parent = destination.parent
                if not new_path.parent.is_dir() and len(parent.parts) > 1 and not any(
                    label.is_relative_to(parent) for label in active
                ):
                    raise FileNotFoundError("The destination parent is no longer available.")

                physical_folders = self._empty_directory_tree(old_path)
                target_labels = {label: destination / label.relative_to(source) for label in labels}
                target_folders = {new_path / path.relative_to(old_path) for path in physical_folders}
                target_folders.update(self._resolve(label.as_posix()).parent for label in target_labels.values())
                self._create_folder_move_directories({new_path.parent}, rollback)
                new_path.mkdir()
                rollback.callback(new_path.rmdir)
                self._create_folder_move_directories(target_folders, rollback)
                moved = {
                    label.as_posix(): self.rename_document(label.as_posix(), target.as_posix(), metadata=metadata)
                    for label, target in target_labels.items()
                }
                for directory in reversed(physical_folders):
                    directory.rmdir()
                    rollback.callback(directory.mkdir)
            rollback.pop_all()
        return moved

    @staticmethod
    def _empty_directory_tree(root: Path) -> list[Path]:
        if not root.exists():
            return []

        def fail(error: OSError) -> None:
            raise error

        if not root.is_dir():
            raise NotADirectoryError("The project folder is occupied by a file.")
        folders = []
        for directory, _, files in root.walk(on_error=fail):
            if files:
                raise ValueError("Move any unmanaged files out of the project folder first.")
            folders.append(directory)
        return folders

    def _create_folder_move_directories(self, paths: set[Path], rollback: ExitStack) -> None:
        missing = set()
        for path in paths:
            while path != self.project_root and not path.is_dir():
                missing.add(path)
                path = path.parent
        for directory in sorted(missing, key=lambda path: (len(path.parts), path)):
            directory.mkdir()
            rollback.callback(directory.rmdir)

    def _trashed_rows(self):
        with self._document_lookup() as lookup:
            return lookup.trashed_rows()

    @staticmethod
    def _trash_document_id(document_id: str) -> str:
        # Opaque identity remains stable when a label is reused by a new document.
        return ".trash/documents/" + hashlib.sha256(document_id.encode()).hexdigest()

    def _resolve_trash_selection(self, selector: DocumentSelector) -> tuple[str, str]:
        with self._document_lookup() as lookup:
            document_id = lookup.resolve_trash_selection(selector)
        return document_id, self._trash_document_id(document_id)

    def _trash_item(self, row):
        trash_id = self._trash_document_id(row["internal_id"])
        label = self.db.get_project_metadata("trash_label:" + row["internal_id"]) or Path(row["original_id"]).name
        return ProjectItem(id=trash_id, label=label, item_type="trash_document", path=str(self._resolve_trash_document_id(trash_id)),
            metadata={"trashed": True, "internal_id": row["internal_id"], "original_id": row["original_id"], "trashed_at": row["trashed_at"], "display_label": label})

    def list_trash_items(self):
        return [self._trash_item(row) for row in self._trashed_rows()]

    def _trash_row(self, trash_id):
        self._resolve_trash_document_id(trash_id)
        for row in self._trashed_rows():
            if self._trash_item(row).id == trash_id:
                return row
        raise FileNotFoundError("Trash item is no longer available.")

    def read_trash_original_document_id(self, trash_id: str) -> str:
        """Resolve the original document label on the current project image."""
        return self._trash_row(trash_id)["original_id"]

    def read_checkpoint_restore_binding(self, trash_id: str, *, conn: sqlite3.Connection) -> ReviewedTrashBinding:
        """Prove the selected Trash identity against the caller's open store image."""
        row = self._trash_row(trash_id)
        document_id, original_label = row["internal_id"], row["original_id"]
        heads = self.db._get_document_causal_heads(conn, document_id)
        if len(heads) != 1 or not self.db.verify_causal_envelope(heads[0], conn=conn):
            raise ValueError("Restore requires an authenticated Trash head.")
        return ReviewedTrashBinding(document_id, original_label)

    def trash_document(self, document_id, *, display_label=None, metadata=None):
        with self.document_write_transaction():
            internal = self.db.resolve_active_document_id(document_id)
            if not internal:
                raise FileNotFoundError("Document is not active.")
            self.db.trash_document(internal, metadata=metadata)
            if display_label:
                self.db.set_project_metadata("trash_label:" + internal, display_label)
            return next(self._trash_item(row) for row in self._trashed_rows() if row["internal_id"] == internal)

    def read_trash_document(self, trash_id):
        row = self._trash_row(trash_id)
        item = self._trash_item(row)
        return Path(item.path), row["content"], item.metadata

    def get_all_trashed_documents(self):
        return [{"document_id": row["original_id"], "label": Path(row["original_id"]).name, "content": row["content"],
                 "item_type": row["item_type"], "created_at": "", "updated_at": row["trashed_at"]} for row in self._trashed_rows()]

    def restore_trash_document(self, trash_id, *, metadata=None):
        with self.document_write_transaction():
            row = self._trash_row(trash_id)
            if self.exists(row["original_id"]):
                raise FileExistsError("Document name is already in use.")
            self.db.restore_document(row["internal_id"], metadata=metadata)
            return next(item for item in self.list_project_items() if item.id == row["original_id"])

    def restore_trash_document_as(self, trash_id, new_relative_path, *, metadata=None):
        if metadata is not None and not isinstance(metadata, dict):
            raise TypeError("metadata must be a dictionary")
        with self.document_write_transaction():
            row = self._trash_row(trash_id)
            if self.exists(new_relative_path):
                raise FileExistsError("Document name is already in use.")
            self.db.restore_document_as(row["internal_id"], new_relative_path, row["content"], label=new_relative_path,
                                        item_type=row["item_type"], metadata=metadata)
            return next(item for item in self.list_project_items() if item.id == new_relative_path)

    def permanently_delete_trash_document(self, trash_id, *, metadata=None):
        with self.document_write_transaction():
            row = self._trash_row(trash_id)
            item = self._trash_item(row)
            self.db.logical_delete_document(row["internal_id"], metadata=metadata, event_type="document.permanently_deleted",
                event_payload={"internal_id": row["internal_id"], "original_id": row["original_id"], "trash_id": trash_id})
            return item


__all__ = ["ProjectItem", "ProjectStore", "ProjectStoreReconciliationError", "derive_device_instance_id", "validate_device_instance_id"]
