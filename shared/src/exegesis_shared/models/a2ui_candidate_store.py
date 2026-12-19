"""Local SQLite store for versioned A2UI promotion candidates."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from pathlib import Path
from typing import Any

from exegesis_shared.models.a2ui_candidate import (
    _PROMOTION_STATUSES,
    _VALIDATION_STATUSES,
    A2UICandidateRecord,
    _json_dumps,
    candidate_review_bundle,
    get_candidate_adapter,
)


def _prepare_candidate_store_path(db_path: str | Path) -> str:
    if isinstance(db_path, Path):
        if db_path == Path(":memory:"):
            return ":memory:"
        raw_path = str(db_path)
    elif isinstance(db_path, str):
        if db_path == ":memory:":
            return ":memory:"
        raw_path = db_path
    else:
        raise TypeError("db_path must be a string or Path")
    if not raw_path.strip() or "\x00" in raw_path or raw_path.lstrip().lower().startswith("file:"):
        raise ValueError("A2UI candidate store path is not safe")
    store_path = Path(raw_path)
    if store_path.is_symlink():
        raise ValueError("A2UI candidate store path is not safe")
    for parent in store_path.parents:
        if parent.is_symlink():
            if parent.parent == Path("/") and parent.name in ("var", "tmp", "etc", "private"):
                continue
            raise ValueError("A2UI candidate store path is not safe")
    if store_path.parent != Path("."):
        store_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if store_path.is_symlink():
        raise ValueError("A2UI candidate store path is not safe")
    flags = os.O_RDONLY | os.O_CREAT | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(store_path, flags, 0o600)
    except OSError as exc:
        raise ValueError("A2UI candidate store path is not safe") from exc
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_uid != os.getuid():
            raise ValueError("A2UI candidate store path is not safe")
        if file_stat.st_mode & 0o077:
            try:
                os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
            except OSError as exc:
                raise ValueError("A2UI candidate store path is not safe") from exc
    finally:
        os.close(fd)
    return str(store_path)


# Columns added after the first candidate-store release, in migration order.
_CANDIDATE_STORE_LEGACY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("validation_errors", "TEXT NOT NULL DEFAULT '[]'"),
    ("schema_ids", "TEXT NOT NULL DEFAULT '{}'"),
    ("promotion_history", "TEXT NOT NULL DEFAULT '[]'"),
    ("usage_outcome", "TEXT"),
    ("feedback", "TEXT"),
    ("promotion_status", "TEXT NOT NULL DEFAULT 'draft'"),
)


class A2UICandidateStore:
    """Local SQLite store for versioned A2UI promotion candidates."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = _prepare_candidate_store_path(db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._owns_connection = True
        try:
            self._init_db()
        except Exception:
            self.conn.close()
            raise

    @classmethod
    def from_connection(
        cls,
        conn: sqlite3.Connection,
        *,
        owns_connection: bool = False,
    ) -> A2UICandidateStore:
        """Open the store on an existing connection.

        A borrowed connection (``owns_connection=False``) keeps the caller's
        ``row_factory`` and stays open when the store is closed; the caller
        remains responsible for it.
        """
        store = cls.__new__(cls)
        store._attach_connection(conn, owns_connection=owns_connection)
        return store

    def _attach_connection(self, conn: sqlite3.Connection, *, owns_connection: bool) -> None:
        self.db_path = None
        self.conn = conn
        self._owns_connection = owns_connection
        try:
            self._init_db()
        except Exception:
            if owns_connection:
                conn.close()
            raise

    def _execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        # Row access by column name without changing the factory of a
        # connection the store may only be borrowing.
        cursor = self.conn.cursor()
        cursor.row_factory = sqlite3.Row
        return cursor.execute(sql, parameters)

    def _init_db(self) -> None:
        self._execute("PRAGMA temp_store = MEMORY")
        with self.conn:
            self._execute(
                """
                CREATE TABLE IF NOT EXISTS a2ui_candidates (
                    candidate_id TEXT PRIMARY KEY,
                    a2ui_version INTEGER NOT NULL,
                    app_version TEXT NOT NULL,
                    capability_set TEXT NOT NULL,
                    schema_ids TEXT NOT NULL DEFAULT '{}',
                    card_schema_ids TEXT NOT NULL,
                    action_refs TEXT NOT NULL,
                    validation_status TEXT NOT NULL,
                    validation_errors TEXT NOT NULL DEFAULT '[]',
                    provenance TEXT NOT NULL,
                    usage_outcome TEXT,
                    feedback TEXT,
                    promotion_status TEXT NOT NULL,
                    promotion_history TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            columns = {
                row["name"]
                for row in self._execute("PRAGMA table_info(a2ui_candidates)").fetchall()
            }
            for column, definition in _CANDIDATE_STORE_LEGACY_COLUMNS:
                if column not in columns:
                    self._execute(f"ALTER TABLE a2ui_candidates ADD COLUMN {column} {definition}")

    def save_candidate(self, record: A2UICandidateRecord) -> None:
        if not isinstance(record, A2UICandidateRecord):
            raise TypeError("record must be an instance of A2UICandidateRecord")
        adapter = get_candidate_adapter(record.a2ui_version)
        data = adapter.serialize(record)
        with self.conn:
            self._execute(
                """
                INSERT OR REPLACE INTO a2ui_candidates (
                    candidate_id, a2ui_version, app_version, capability_set,
                    schema_ids, card_schema_ids, action_refs, validation_status, validation_errors,
                    provenance, usage_outcome, feedback, promotion_status, promotion_history
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["candidate_id"],
                    data["a2ui_version"],
                    data["app_version"],
                    _json_dumps(data["capability_set"]),
                    _json_dumps(data["schema_ids"]),
                    _json_dumps(data["card_schema_ids"]),
                    _json_dumps(data["action_refs"]),
                    data["validation_status"],
                    _json_dumps(data["validation_errors"]),
                    _json_dumps(data["provenance"]),
                    data.get("usage_outcome"),
                    data.get("feedback"),
                    data["promotion_status"],
                    _json_dumps(data["promotion_history"]),
                ),
            )

    def _validate_candidate_id(self, candidate_id: Any) -> None:
        if not isinstance(candidate_id, str):
            raise TypeError("candidate_id must be a string")
        if not candidate_id.strip():
            raise ValueError("candidate_id must be a non-empty string")
        if candidate_id != candidate_id.strip():
            raise ValueError("candidate_id must be normalized")
        if not re.match(r"^[\w-]+$", candidate_id):
            raise ValueError("candidate_id must contain only alphanumeric characters, hyphens, and underscores")
        if len(candidate_id) > 255:
            raise ValueError("candidate_id must not exceed 255 characters")

    def get_candidate(self, candidate_id: str) -> A2UICandidateRecord | None:
        self._validate_candidate_id(candidate_id)
        cursor = self._execute(
            "SELECT * FROM a2ui_candidates WHERE candidate_id = ?",
            (candidate_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        return self._row_to_record(row)

    def has_candidate(self, candidate_id: str) -> bool:
        """Check if a candidate with the given ID exists in the store."""
        self._validate_candidate_id(candidate_id)
        cursor = self._execute(
            "SELECT 1 FROM a2ui_candidates WHERE candidate_id = ?",
            (candidate_id,),
        )
        return cursor.fetchone() is not None

    def delete_candidate(self, candidate_id: str) -> bool:
        """Delete a candidate created by a failed lifecycle transaction."""
        self._validate_candidate_id(candidate_id)
        with self.conn:
            cursor = self._execute(
                "DELETE FROM a2ui_candidates WHERE candidate_id = ?",
                (candidate_id,),
            )
            return cursor.rowcount > 0

    def list_candidates(self) -> list[A2UICandidateRecord]:
        cursor = self._execute("SELECT * FROM a2ui_candidates ORDER BY candidate_id")
        return [self._row_to_record(row) for row in cursor.fetchall()]

    def list_candidates_by_promotion_status(self, status: str) -> list[A2UICandidateRecord]:
        """List all candidates with the given promotion status, sorted by ID."""
        if not isinstance(status, str):
            raise TypeError("status must be a string")
        if status not in _PROMOTION_STATUSES:
            raise ValueError(f"Invalid promotion status: {status}")
        cursor = self._execute(
            "SELECT * FROM a2ui_candidates WHERE promotion_status = ? ORDER BY candidate_id",
            (status,),
        )
        return [self._row_to_record(row) for row in cursor.fetchall()]

    def list_candidates_by_validation_status(self, status: str) -> list[A2UICandidateRecord]:
        """List all candidates with the given validation status, sorted by ID."""
        if not isinstance(status, str):
            raise TypeError("status must be a string")
        if status not in _VALIDATION_STATUSES:
            raise ValueError(f"Invalid validation status: {status}")
        cursor = self._execute(
            "SELECT * FROM a2ui_candidates WHERE validation_status = ? ORDER BY candidate_id",
            (status,),
        )
        return [self._row_to_record(row) for row in cursor.fetchall()]

    def list_completed_valid_candidates(self, card_schema_ids: list[str]) -> list[A2UICandidateRecord]:
        """List valid candidates with a completed usage outcome and these card schema IDs, sorted by ID.

        A completed outcome is ``dismissed`` or ``acted_on:<action>``. The
        filter runs in SQL so rows that cannot match are never decoded. It
        only narrows: an unreadable card list is kept, so a corrupt row that
        could match still fails when it is decoded.
        Callers recheck every condition they rely on against the records.
        """
        if not isinstance(card_schema_ids, list) or not all(type(item) is str for item in card_schema_ids):
            raise TypeError("card_schema_ids must be a list of strings")
        cursor = self._execute(
            "SELECT * FROM a2ui_candidates"
            " WHERE validation_status = 'valid'"
            " AND (usage_outcome = 'dismissed' OR substr(usage_outcome, 1, 9) = 'acted_on:')"
            " AND CASE"
            " WHEN NOT json_valid(card_schema_ids) THEN 1"
            " WHEN json_type(card_schema_ids) != 'array' THEN 1"
            " WHEN EXISTS (SELECT 1 FROM json_each(card_schema_ids) WHERE type != 'text') THEN 1"
            " ELSE json(card_schema_ids) = json(?) END"
            " ORDER BY candidate_id",
            (json.dumps(card_schema_ids),),
        )
        return [self._row_to_record(row) for row in cursor.fetchall()]

    def export_candidate_review_bundle(self, candidate_id: str) -> dict[str, Any]:
        """Export one candidate without content-bearing action payload values."""
        record = self.get_candidate(candidate_id)
        if record is None:
            raise KeyError(f"A2UI candidate not found: {candidate_id}")
        return candidate_review_bundle(record)

    def list_candidate_review_bundles(self) -> list[dict[str, Any]]:
        """Export all candidates in review-safe form, sorted by candidate ID."""
        return [candidate_review_bundle(record) for record in self.list_candidates()]

    def record_promotion_status(
        self,
        candidate_id: str,
        *,
        status: str,
        changed_at: str,
        actor: str | None = None,
        reviewer_label: str | None = None,
    ) -> A2UICandidateRecord:
        self._validate_candidate_id(candidate_id)
        if not isinstance(status, str):
            raise TypeError("status must be a string")
        if not isinstance(changed_at, str):
            raise TypeError("changed_at must be a string")
        if actor is not None and not isinstance(actor, str):
            raise TypeError("actor must be a string or None")
        record = self.get_candidate(candidate_id)
        if record is None:
            raise KeyError(f"A2UI candidate not found: {candidate_id}")
        decision = {"status": status, "changed_at": changed_at, "actor": actor}
        if reviewer_label is not None:
            decision["reviewer_label"] = reviewer_label
        updated = A2UICandidateRecord(
            candidate_id=record.candidate_id,
            a2ui_version=record.a2ui_version,
            app_version=record.app_version,
            capability_set=record.capability_set,
            schema_ids=record.schema_ids,
            card_schema_ids=record.card_schema_ids,
            action_refs=record.action_refs,
            validation_status=record.validation_status,
            validation_errors=record.validation_errors,
            provenance=record.provenance,
            usage_outcome=record.usage_outcome,
            feedback=record.feedback,
            promotion_status=status,
            promotion_history=[*(record.promotion_history or []), decision],
        )
        self.save_candidate(updated)
        return updated

    def record_usage_feedback(
        self,
        candidate_id: str,
        *,
        usage_outcome: str | None = None,
        feedback: str | None = None,
    ) -> A2UICandidateRecord:
        self._validate_candidate_id(candidate_id)
        if usage_outcome is not None and not isinstance(usage_outcome, str):
            raise ValueError("usage_outcome must be a string or None")
        if feedback is not None and not isinstance(feedback, str):
            raise ValueError("feedback must be a string or None")
        record = self.get_candidate(candidate_id)
        if record is None:
            raise KeyError(f"A2UI candidate not found: {candidate_id}")
        updated = A2UICandidateRecord(
            candidate_id=record.candidate_id,
            a2ui_version=record.a2ui_version,
            app_version=record.app_version,
            capability_set=record.capability_set,
            schema_ids=record.schema_ids,
            card_schema_ids=record.card_schema_ids,
            action_refs=record.action_refs,
            validation_status=record.validation_status,
            validation_errors=record.validation_errors,
            provenance=record.provenance,
            usage_outcome=record.usage_outcome if usage_outcome is None else usage_outcome,
            feedback=record.feedback if feedback is None else feedback,
            promotion_status=record.promotion_status,
            promotion_history=record.promotion_history,
        )
        self.save_candidate(updated)
        return updated

    def reject_candidate(
        self,
        candidate_id: str,
        *,
        changed_at: str,
        actor: str | None = None,
    ) -> A2UICandidateRecord:
        """Mark a candidate rejected while retaining it for local provenance."""
        self._validate_candidate_id(candidate_id)
        if not isinstance(changed_at, str):
            raise TypeError("changed_at must be a string")
        if actor is not None and not isinstance(actor, str):
            raise TypeError("actor must be a string or None")
        return self.record_promotion_status(
            candidate_id,
            status="rejected",
            changed_at=changed_at,
            actor=actor,
        )

    def close(self) -> None:
        if getattr(self, "_owns_connection", True):
            self.conn.close()

    def __enter__(self) -> A2UICandidateStore:
        return self

    def __exit__(self, _exc_type: Any, _exc_val: Any, _exc_tb: Any) -> None:
        self.close()

    def _row_to_record(self, row: sqlite3.Row) -> A2UICandidateRecord:
        adapter = get_candidate_adapter(row["a2ui_version"])
        payload = {
            "candidate_id": row["candidate_id"],
            "a2ui_version": row["a2ui_version"],
            "app_version": row["app_version"],
            "capability_set": json.loads(row["capability_set"]),
            "schema_ids": json.loads(row["schema_ids"]),
            "card_schema_ids": json.loads(row["card_schema_ids"]),
            "action_refs": json.loads(row["action_refs"]),
            "validation_status": row["validation_status"],
            "validation_errors": json.loads(row["validation_errors"]),
            "provenance": json.loads(row["provenance"]),
            "usage_outcome": row["usage_outcome"],
            "feedback": row["feedback"],
            "promotion_status": row["promotion_status"],
            "promotion_history": json.loads(row["promotion_history"]),
        }
        return adapter.deserialize(payload)


__all__ = ["A2UICandidateStore"]
