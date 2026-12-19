from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Container, Iterator, Literal, Mapping, TypedDict

from exegesis_engine.audit.image_store import (
    LOCAL_AUDIT_IMAGE_OWNER,
    DirectoryLock,
    EncryptedSQLiteImage,
    publish_atomically,
)
from exegesis_engine.audit.redaction import (
    _redacted_value,
    audit_fingerprint as _redaction_fingerprint,
    identifier_reference_candidates,
    sanitize_audit_payload,
    sanitize_audit_event_name,
    sanitize_audit_event_id,
)

# One lock per audit directory, shared by every open AuditLog for it.  Each
# AuditLog holds its lock strongly, so an entry lives exactly as long as some
# log for that directory does and is dropped once the last one is gone.  The
# shared object is also what makes nested use from one thread safe: its
# directory flock is taken once per thread, however many logs enter it.
_project_audit_locks: "weakref.WeakValueDictionary[Path, DirectoryLock]" = weakref.WeakValueDictionary()
_project_audit_locks_mutex = threading.Lock()

def _get_audit_lock(directory: Path) -> DirectoryLock:
    try:
        resolved = directory.resolve()
    except Exception:
        resolved = directory
    with _project_audit_locks_mutex:
        lock = _project_audit_locks.get(resolved)
        if lock is None:
            lock = DirectoryLock(resolved)
            _project_audit_locks[resolved] = lock
        return lock

UTC = timezone.utc
_LOGGER = logging.getLogger(__name__)


_DB_FILENAME = "audit_v1.db.enc"
_KEY_FILENAME = "audit_v1.key"
_RETRIEVAL_EVIDENCE_DIGEST_SQL = (
    "CASE WHEN json_valid(metadata) "
    "THEN json_extract(metadata, '$.retrieval_evidence_fingerprint') END"
)

# Decision events whose metadata gains ``resulting_version_id`` when the
# patch they resolved is saved.  Both sinks are filtered by this one list.
_PATCH_DECISION_EVENT_NAMES = (
    "patch.applied",
    "patch.rejected",
    "workflow.apply_patch",
    "workflow.reject_patch",
    "workflow.resolve_patch",
)


_PATCH_DECISION_AUDIT_EVENT_SQL = repr(_PATCH_DECISION_EVENT_NAMES)


def _audit_value_fingerprint(value: Any) -> str | None:
    """The fingerprint the audit redaction stores in place of a value, or None.

    It is None when the value cannot be encoded, as with a string holding an
    unpaired surrogate; a caller then matches the value as written only.
    """
    try:
        return _redaction_fingerprint(value)
    except Exception:
        return None


def _patch_id_audit_spellings(patch_id: str) -> list[str]:
    """The forms a patch id takes in a stored audit payload: as written, its
    value fingerprint and its SHA-256, each whole and cut to 16 characters."""
    spellings = [patch_id]
    value_fp = _audit_value_fingerprint(patch_id)
    if value_fp is None:
        return spellings
    try:
        raw_fp = hashlib.sha256(patch_id.encode("utf-8")).hexdigest()
    except Exception:
        return spellings
    return [patch_id, value_fp, value_fp[:16], raw_fp, raw_fp[:16]]


def _audit_target_filter(
    patch_ids: set[str],
    values: list[str],
    *,
    name_column: str,
    payload_column: str,
    with_fingerprints: bool,
) -> tuple[list[str], list[str]]:
    """The OR clauses that find the audit rows naming an operation's targets, and their parameters.

    The trust store's audit trail and the audit log keep the same events in
    differently named columns; both snapshots take their match from here. A
    patch id matches only a patch-decision event, under each spelling
    ``_patch_id_audit_spellings`` gives. Every other value matches a row whose
    payload holds it as written and, ``with_fingerprints``, by its value
    fingerprint as well, unless it has none.
    """
    clauses: list[str] = []
    params: list[str] = []
    for patch_id in patch_ids:
        for spelling in _patch_id_audit_spellings(patch_id):
            clauses.append(f"({name_column} IN {_PATCH_DECISION_AUDIT_EVENT_SQL} AND {payload_column} LIKE ?)")
            params.append(f"%{spelling}%")
    for value in values:
        spellings = [value]
        if with_fingerprints:
            value_fp = _audit_value_fingerprint(value)
            if value_fp is not None:
                spellings.append(value_fp)
        for spelling in spellings:
            clauses.append(f"{payload_column} LIKE ?")
            params.append(f"%{spelling}%")
    return clauses, params


class _AuditEventSnapshot(TypedDict):
    name: str
    timestamp: str
    metadata: str | dict[str, Any]


# Container nesting below this depth is replaced by an opaque redaction
# envelope, so neither the walk below nor the sanitizer after it can recurse
# without bound.
_MAX_METADATA_DEPTH = 32
_CYCLE_MARKER = "[audit metadata: cyclic reference]"
_DEPTH_MARKER = "[audit metadata: nested too deeply]"
_OBJECT_MARKER = "[audit metadata: undeclared object]"


def _json_shaped_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Return ``metadata`` as plain JSON-shaped data for the audit sanitizer.

    Mappings become dicts with string keys and lists, tuples and sets become
    lists.  An object is unwrapped only through a declared shape: its
    ``to_dict()`` or its dataclass fields.  Any other object with instance
    attributes is replaced by the redaction envelope of a fixed marker, so
    neither its undeclared (including private) attributes nor anything derived
    from them reaches storage; objects without attributes, such as paths,
    datetimes and UUIDs, are stringified as before.  A reference back to an
    enclosing value, or a container nested deeper than
    ``_MAX_METADATA_DEPTH``, is likewise replaced by a marker envelope instead
    of raising ``RecursionError``.
    """
    ancestors: set[int] = set()

    def walk(value: Any, depth: int, in_dataclass: bool) -> Any:
        if isinstance(value, (str, int, float, bool, type(None))):
            return value
        is_dataclass = dataclasses.is_dataclass(value) and not isinstance(value, type)
        has_to_dict = callable(getattr(value, "to_dict", None))
        is_container = isinstance(value, (dict, list, tuple, set))
        if not (is_container or is_dataclass or has_to_dict):
            if hasattr(value, "__dict__"):
                return _redacted_value(_OBJECT_MARKER)
            return str(value)
        if id(value) in ancestors:
            return _redacted_value(_CYCLE_MARKER)
        if depth >= _MAX_METADATA_DEPTH:
            return _redacted_value(_DEPTH_MARKER)
        ancestors.add(id(value))
        try:
            if isinstance(value, dict):
                return {str(k): walk(v, depth + 1, in_dataclass) for k, v in value.items()}
            if is_container:
                return [walk(item, depth + 1, in_dataclass) for item in value]
            # Inside a dataclass its nested dataclasses are read by field, as
            # dataclasses.asdict would; elsewhere to_dict() is preferred.
            if is_dataclass and (in_dataclass or not has_to_dict):
                return {
                    field.name: walk(getattr(value, field.name), depth + 1, True)
                    for field in dataclasses.fields(value)
                }
            return walk(value.to_dict(), depth + 1, False)
        finally:
            ancestors.discard(id(value))

    return walk(metadata, 0, False)


def _is_listed_event_id(event_id: Any, event_ids: set[str]) -> bool:
    return isinstance(event_id, str) and event_id in event_ids


def _note_modified_id(modified_ids: set[str] | list[str] | None, event_id: Any) -> None:
    if isinstance(modified_ids, set):
        modified_ids.add(event_id)
    elif isinstance(modified_ids, list):
        modified_ids.append(event_id)


@dataclass(frozen=True)
class AuditEvent:
    event_id: str
    name: str
    timestamp: str
    metadata: dict[str, Any]


@dataclass(frozen=True)
class AuditReadResult:
    """Events and their source, with damage counted across the whole mirror."""

    events: list[AuditEvent]
    source: Literal["encrypted_store", "legacy_mirror", "missing"]
    damaged_line_count: int = 0


class AuditLog:
    """Local audit sink. Stores event name + timestamp + metadata in encrypted SQLite only.

    Events are no longer mirrored to a plaintext ``audit_events.jsonl``: digests
    and counts recorded for short texts could be confirmed offline from that
    file without the project's key.  An existing legacy mirror is still read
    when no encrypted database exists, and is kept in step by delete and
    backfill, but nothing new is appended to it. Mirror reads are unverified.

    The decrypted SQLite image is cached only while this log is open to avoid
    repeated decrypt/deserialize cycles, and only while the file on disk is the
    one it was read from or last written to.  Each write publishes a new
    encrypted image durably (fsync, rename, directory flush).  Call
    :meth:`close` when its owning project service closes so the plaintext
    in-memory image is released.  The lock serializes every read, write and
    mirror rewrite on the directory across threads and, through an exclusive
    ``flock`` on the directory itself, across processes, so no publication can
    overwrite events another process published after this one loaded its
    image.
    """

    def __init__(
        self,
        app_data_dir: Path,
        *,
        encryption_key: bytes | None = None,
        project_id: str | None = None,
    ) -> None:
        if project_id is not None and (
            not isinstance(project_id, str) or not project_id.strip() or encryption_key is None
        ):
            raise ValueError("A project audit log requires a project ID and project encryption key.")
        self._path = app_data_dir / "audit_events.jsonl"
        self._db_path = app_data_dir / _DB_FILENAME
        self._key_path = app_data_dir / _KEY_FILENAME
        app_data_dir.mkdir(parents=True, exist_ok=True)
        if encryption_key is not None and (not isinstance(encryption_key, bytes) or len(encryption_key) != 32):
            raise ValueError("Audit encryption key must be 32 bytes.")
        self._key = encryption_key if encryption_key is not None else self._load_or_create_key()
        self._lock = _get_audit_lock(app_data_dir)
        self._image = EncryptedSQLiteImage(
            self._db_path, self._key, project_id or LOCAL_AUDIT_IMAGE_OWNER, self._initialize_schema
        )

    @property
    def _mem_conn(self) -> sqlite3.Connection | None:
        """The cached decrypted SQLite image, or ``None`` when none is open."""
        return self._image.cached_connection

    def close(self) -> None:
        """Release the cached decrypted SQLite image, if one is open."""
        # Only in-memory state changes here, so the directory need not be
        # locked (or even still exist).
        with self._lock.thread_lock:
            self._image.discard()

    def __enter__(self) -> "AuditLog":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def _load_or_create_key(self) -> bytes:
        if self._key_path.exists():
            raw = self._key_path.read_bytes()
            if len(raw) < 32:
                raise ValueError("audit key file is invalid")
            return raw[:32]
        key = secrets.token_bytes(32)
        tmp_key_path = self._key_path.with_name(f".{self._key_path.name}.{secrets.token_hex(8)}.tmp")
        fd = os.open(tmp_key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(key)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(tmp_key_path, self._key_path)
            except FileExistsError:
                pass
        finally:
            tmp_key_path.unlink(missing_ok=True)
        raw = self._key_path.read_bytes()
        if len(raw) < 32:
            raise ValueError("audit key file is invalid")
        return raw[:32]

    @contextmanager
    def _connect(self, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if not readonly:
                self._lock.require_held()
            conn = self._image.connection()
            try:
                yield conn
                if not readonly:
                    self._image.publish(conn)
            except BaseException:
                self._image.discard()
                raise

    def _initialize_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE,
                name TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                metadata TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_events_name ON audit_events (name)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_events_timestamp ON audit_events (timestamp)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_events_retrieval_evidence "
            f"ON audit_events ({_RETRIEVAL_EVIDENCE_DIGEST_SQL}, id) "
            "WHERE name = 'retrieval_executed'"
        )

    def _read_legacy_mirror(self) -> list[tuple[bytes, dict[str, Any] | None]]:
        """Pair nonblank JSONL lines with parsed events, keeping their original bytes."""
        entries: list[tuple[bytes, dict[str, Any] | None]] = []
        with self._path.open("rb") as handle:
            for raw in handle:
                trimmed = raw.strip()
                if not trimmed:
                    continue
                try:
                    data = json.loads(trimmed.decode("utf-8"))
                except (ValueError, RecursionError):
                    data = None
                if not isinstance(data, dict) or not (
                    all(isinstance(data.get(key, ""), str) for key in ("event_id", "name", "timestamp"))
                    and isinstance(data.get("metadata", {}), dict)
                ):
                    data = None
                entries.append((raw, data))
        return entries

    def _rewrite_legacy_mirror(self, lines: list[bytes]) -> None:
        """Atomically and durably replace the legacy JSONL mirror with ``lines``."""
        self._lock.require_held()
        publish_atomically(self._path, b"".join(lines))

    def record(
        self,
        *,
        name: str,
        when: datetime | None = None,
        metadata: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> AuditEvent:
        if not isinstance(name, str):
            raise TypeError("name must be a string")
        if not name.strip():
            raise ValueError("name cannot be empty or whitespace only")
        if "\x00" in name:
            raise ValueError("name cannot contain null bytes")
        if when is not None and not isinstance(when, datetime):
            raise TypeError("when must be a datetime or None")
        if metadata is not None and not isinstance(metadata, dict):
            raise TypeError("metadata must be a dictionary or None")
        if event_id is not None and not isinstance(event_id, str):
            raise TypeError("event_id must be a string or None")
        instant = when if when is not None else datetime.now(UTC)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=UTC)
        payload = metadata if metadata is not None else {}

        serializable_payload = _json_shaped_metadata(payload)
        safe_event_id = sanitize_audit_event_id(event_id if event_id is not None else payload.get("event_id"))
        if "event_id" in serializable_payload:
            serializable_payload["event_id"] = safe_event_id
        safe_name = sanitize_audit_event_name(name)
        sanitized_payload = sanitize_audit_payload(serializable_payload, event_type=safe_name)
        if "event_id" in sanitized_payload:
            sanitized_payload["event_id"] = safe_event_id
        event = AuditEvent(
            event_id=safe_event_id,
            name=safe_name,
            timestamp=instant.isoformat(),
            metadata=sanitized_payload,
        )

        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO audit_events (event_id, name, timestamp, metadata)
                    VALUES (?, ?, ?, ?)
                    """,
                    (event.event_id, event.name, event.timestamp, json.dumps(event.metadata)),
                )

            return event

    def read_events(self, *, name_filter: str | None = None) -> list[AuditEvent]:
        """Return persisted audit events in append order, optionally filtered by name."""
        return self.read_events_with_status(name_filter=name_filter).events

    def _read_retrieval_run_evidence(self, evidence_fingerprint: str) -> dict[str, object] | None:
        """Read one current retrieval record from this authenticated audit image."""

        with self._lock:
            if not self._db_path.exists():
                return None
            with self._connect(readonly=True) as conn:
                row = conn.execute(
                    "SELECT metadata FROM audit_events WHERE name = 'retrieval_executed' "
                    f"AND {_RETRIEVAL_EVIDENCE_DIGEST_SQL} = ? ORDER BY id DESC LIMIT 1",
                    (evidence_fingerprint,),
                ).fetchone()
            if row is None:
                return None
            metadata = json.loads(row[0])
            if not isinstance(metadata, dict):
                return None
            schema_version = metadata.get("schema_version")
            if type(schema_version) is not int or schema_version != 2:
                return None
            return metadata

    def read_events_with_status(self, *, name_filter: str | None = None) -> AuditReadResult:
        """Return authenticated history or an explicitly identified diagnostic mirror read."""
        # Support filtered reads of both historical raw event names and newly
        # canonicalized names. This preserves lookup compatibility for historical
        # records without weakening redaction of new writes.
        filter_names: list[str] = []
        if name_filter is not None:
            raw_filter = str(name_filter)
            filter_names.append(raw_filter)
            stripped = raw_filter.strip()
            if stripped and stripped not in filter_names:
                filter_names.append(stripped)
            safe_filter = sanitize_audit_event_name(raw_filter)
            if safe_filter and safe_filter not in filter_names:
                filter_names.append(safe_filter)
        with self._lock:
            if not self._db_path.exists():
                if not self._path.exists():
                    return AuditReadResult([], "missing")
                events: list[AuditEvent] = []
                damaged_line_count = 0
                for _raw, data in self._read_legacy_mirror():
                    if data is None:
                        damaged_line_count += 1
                        continue
                    name = data.get("name", "")
                    if filter_names and name not in filter_names:
                        continue
                    events.append(
                        AuditEvent(
                            event_id=data.get("event_id", ""),
                            name=name,
                            timestamp=data.get("timestamp", ""),
                            metadata=data.get("metadata", {}),
                        )
                    )
                if damaged_line_count:
                    _LOGGER.warning(
                        "Legacy audit mirror is incomplete and unverified. Skipped %d damaged line(s).",
                        damaged_line_count,
                    )
                return AuditReadResult(events, "legacy_mirror", damaged_line_count)

            # Read from encrypted SQLite
            with self._connect(readonly=True) as conn:
                if filter_names:
                    placeholders = ",".join("?" for _ in filter_names)
                    rows = conn.execute(
                        f"SELECT event_id, name, timestamp, metadata FROM audit_events WHERE name IN ({placeholders}) ORDER BY id ASC",
                        filter_names,
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT event_id, name, timestamp, metadata FROM audit_events ORDER BY id ASC"
                    ).fetchall()

            events = []
            for row in rows:
                events.append(
                    AuditEvent(
                        event_id=str(row[0]),
                        name=str(row[1]),
                        timestamp=str(row[2]),
                        metadata=json.loads(row[3]),
                    )
                )
            return AuditReadResult(events, "encrypted_store")

    def delete_events(self, event_ids: Container[str]) -> None:
        """Remove specified audit events from both SQLite database and JSONL log file."""
        if not event_ids:
            return
        event_ids_set: set[str] = set()
        for raw_id in event_ids:
            if raw_id is not None:
                cleaned = str(raw_id).strip()
                if cleaned:
                    event_ids_set.add(cleaned)
                    event_ids_set.add(sanitize_audit_event_id(cleaned))
        if not event_ids_set:
            return

        with self._lock:
            if self._db_path.exists():
                with self._connect() as conn:
                    placeholders = ",".join("?" for _ in event_ids_set)
                    conn.execute(
                        f"DELETE FROM audit_events WHERE event_id IN ({placeholders})",
                        list(event_ids_set),
                    )

            if self._path.exists():
                # Only a parsed event with a requested ID is removed.
                retained_lines = [
                    raw
                    for raw, data in self._read_legacy_mirror()
                    if not (data is not None and _is_listed_event_id(data.get("event_id"), event_ids_set))
                ]
                self._rewrite_legacy_mirror(retained_lines)

    def snapshot_captured_event_ids(self, event_ids: set[str]) -> set[str]:
        """Return the captured IDs present in the encrypted image for a rollback fence."""
        if not event_ids or not self._db_path.exists():
            return set()
        lookup_ids = event_ids | {
            sanitize_audit_event_id(event_id)
            for event_id in event_ids
            if isinstance(event_id, str) and event_id.strip()
        }
        with self._connect() as conn:
            placeholders = ",".join("?" for _ in lookup_ids)
            rows = conn.execute(
                f"SELECT event_id FROM audit_events WHERE event_id IN ({placeholders})",
                list(lookup_ids),
            ).fetchall()
            return {row[0] for row in rows}

    @property
    def has_encrypted_history(self) -> bool:
        """Whether a diagnostic audit image has already been published."""
        return self._db_path.exists()

    def snapshot_existing_events(
        self,
        patch_ids: set[str],
        values: list[str],
    ) -> dict[str, _AuditEventSnapshot]:
        """Capture exact encrypted diagnostic rows matching the checkpoint targets.

        The caller checks ``has_encrypted_history`` before opening the image.
        """
        clauses, params = _audit_target_filter(
            patch_ids,
            values,
            name_column="name",
            payload_column="metadata",
            with_fingerprints=False,
        )
        if not clauses:
            return {}
        with self._connect() as conn:
            sql = f"SELECT event_id, name, timestamp, metadata FROM audit_events WHERE {' OR '.join(clauses)}"
            rows = conn.execute(sql, params).fetchall()
            return {
                event_id: {"name": name, "timestamp": timestamp, "metadata": metadata}
                for event_id, name, timestamp, metadata in rows
            }

    def restore_existing_events(
        self,
        rows: Mapping[str, _AuditEventSnapshot],
        *,
        deleted_event_ids: Container[str],
    ) -> None:
        """Restore captured rows that still exist, encrypted before the diagnostic mirror."""
        if not rows:
            return
        if self._db_path.exists():
            with self._lock:
                with self._connect() as conn:
                    for event_id, row in rows.items():
                        conn.execute(
                            "UPDATE audit_events SET name = ?, timestamp = ?, metadata = ? WHERE event_id = ?",
                            (row["name"], row["timestamp"], row["metadata"], event_id),
                        )

        if self._path.exists():
            with self._lock:
                restored_lines: list[bytes] = []
                for raw, data in self._read_legacy_mirror():
                    event_id = data.get("event_id") if data is not None else None
                    if event_id in deleted_event_ids:
                        continue
                    restored = rows.get(event_id) if event_id is not None else None
                    if restored is not None:
                        metadata = restored["metadata"]
                        raw = json.dumps({
                            "event_id": event_id,
                            "name": restored["name"],
                            "timestamp": restored["timestamp"],
                            "metadata": json.loads(metadata) if isinstance(metadata, str) else metadata,
                        }, sort_keys=True).encode("utf-8") + b"\n"
                    restored_lines.append(raw)
                self._rewrite_legacy_mirror(restored_lines)

    def backfill_patch_audit_version(
        self,
        patch_id: str,
        version_id: str,
        *,
        modified_ids: set[str] | list[str] | None = None,
    ) -> int:
        """Backfill resulting_version_id into audit events for an accepted or rejected patch upon save."""
        if not patch_id or not version_id:
            return 0
        raw_patch_id = str(patch_id)
        clean_patch_id = sanitize_audit_payload({"patch_id": raw_patch_id})["patch_id"]
        clean_version_id = sanitize_audit_payload(
            {"resulting_version_id": str(version_id)}
        )["resulting_version_id"]

        # Audit envelopes hash the JSON value; application identifiers hash
        # the UTF-8 label. Match only complete canonical representations.
        target_fps, canonical_ids = identifier_reference_candidates("patch", raw_patch_id)

        def _matches_patch(stored_patch: Any) -> bool:
            if stored_patch == clean_patch_id or stored_patch == raw_patch_id:
                return True
            if isinstance(stored_patch, dict):
                fingerprint = stored_patch.get("value_fingerprint")
                return isinstance(fingerprint, str) and fingerprint in target_fps
            if isinstance(stored_patch, str):
                return stored_patch in canonical_ids
            return False

        sql_tokens: list[str] = []
        if isinstance(clean_patch_id, str) and clean_patch_id:
            sql_tokens.append(clean_patch_id)
        if raw_patch_id and raw_patch_id not in sql_tokens:
            sql_tokens.append(raw_patch_id)
        for tfp in list(target_fps):
            if tfp and tfp not in sql_tokens:
                sql_tokens.append(tfp)
            if tfp and len(tfp) >= 16 and tfp[:16] not in sql_tokens:
                sql_tokens.append(tfp[:16])

        def _backfill(meta: Any) -> bool:
            """Set the version on matching decision metadata; True when it changed."""
            if not isinstance(meta, dict) or not _matches_patch(meta.get("patch_id")):
                return False
            if meta.get("resulting_version_id") == clean_version_id:
                return False
            meta["resulting_version_id"] = clean_version_id
            return True

        updated_count = 0

        with self._lock:
            if self._db_path.exists():
                with self._connect() as conn:
                    name_placeholders = ",".join("?" for _ in _PATCH_DECISION_EVENT_NAMES)
                    like_clauses = " OR ".join(["metadata LIKE ?" for _ in sql_tokens])
                    query = (
                        "SELECT event_id, name, timestamp, metadata FROM audit_events "
                        f"WHERE name IN ({name_placeholders}) "
                        f"AND ({like_clauses})"
                    )
                    params = [*_PATCH_DECISION_EVENT_NAMES, *(f"%{tok}%" for tok in sql_tokens)]
                    rows = conn.execute(query, params).fetchall()
                    for event_id, name, timestamp, meta_str in rows:
                        meta = json.loads(meta_str) if meta_str else {}
                        if not _backfill(meta):
                            continue
                        cursor = conn.execute(
                            "UPDATE audit_events SET metadata = ? WHERE event_id = ?",
                            (json.dumps(meta), event_id),
                        )
                        if cursor.rowcount == 0:
                            raise RuntimeError(f"Failed to update audit_events for event {event_id}")
                        updated_count += 1
                        _note_modified_id(modified_ids, event_id)

            if self._path.exists():
                updated_lines: list[bytes] = []
                jsonl_updated_count = 0
                for raw, data in self._read_legacy_mirror():
                    if data is not None and data.get("name") in _PATCH_DECISION_EVENT_NAMES:
                        meta = data.get("metadata", {})
                        if _backfill(meta):
                            data["metadata"] = meta
                            jsonl_updated_count += 1
                            updated_lines.append(json.dumps(data, sort_keys=True).encode("utf-8") + b"\n")
                            eid = data.get("event_id")
                            if eid:
                                _note_modified_id(modified_ids, eid)
                            continue
                    updated_lines.append(raw)

                if jsonl_updated_count:
                    self._rewrite_legacy_mirror(updated_lines)
                if not self._db_path.exists():
                    updated_count = jsonl_updated_count

        return updated_count


__all__ = ["AuditEvent", "AuditLog", "AuditReadResult"]
