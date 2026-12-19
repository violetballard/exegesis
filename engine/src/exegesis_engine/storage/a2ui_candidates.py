"""Internal candidate persistence for the engine's encrypted project store."""

from __future__ import annotations

import hmac
import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from exegesis_engine.services.a2ui_surface_identity import _is_verified_lifecycle_capture
from exegesis_shared.models.a2ui_candidate import A2UICandidateRecord, get_candidate_adapter
from exegesis_shared.models.a2ui_candidate_store import A2UICandidateStore


class _ProjectConnectionA2UICandidateStore(A2UICandidateStore):
    """Join the caller's project trust-store transaction.

    The store is attached to the borrowed connection, so it reads rows by
    column name through its own ``sqlite3.Row`` cursors, does not change the
    connection's ``row_factory`` and leaves the connection open on ``close``.
    Construction is still not free of side effects on that connection: the
    inherited ``_init_db`` creates the candidate tables inside
    ``with self.conn``, which commits any transaction already open on it.
    Build the store before the caller's own writes. The two writers below do
    not commit, so a candidate row commits or rolls back together with the
    surrounding project transaction.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._attach_connection(conn, owns_connection=False)

    @classmethod
    def read_existing(cls, conn: sqlite3.Connection) -> _ProjectConnectionA2UICandidateStore | None:
        """Borrow a snapshot connection without initializing candidate tables."""
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'a2ui_candidates'"
        ).fetchone() is None:
            return None
        store = cls.__new__(cls)
        store.db_path = None
        store.conn = conn
        store._owns_connection = False
        return store

    def save_candidate(self, record: A2UICandidateRecord) -> None:
        if not isinstance(record, A2UICandidateRecord):
            raise TypeError("record must be an instance of A2UICandidateRecord")
        adapter = get_candidate_adapter(record.a2ui_version)
        data = adapter.serialize(record)
        self.conn.execute(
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
                json.dumps(data["capability_set"], sort_keys=True),
                json.dumps(data["schema_ids"], sort_keys=True),
                json.dumps(data["card_schema_ids"], sort_keys=True),
                json.dumps(data["action_refs"], sort_keys=True),
                data["validation_status"],
                json.dumps(data["validation_errors"], sort_keys=True),
                json.dumps(data["provenance"], sort_keys=True),
                data.get("usage_outcome"),
                data.get("feedback"),
                data["promotion_status"],
                json.dumps(data["promotion_history"], sort_keys=True),
            ),
        )

    def delete_candidate(self, candidate_id: str) -> bool:
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            return False
        cursor = self.conn.execute(
            "DELETE FROM a2ui_candidates WHERE candidate_id = ?",
            (candidate_id,),
        )
        return cursor.rowcount > 0


def _snapshot_checkpoint_a2ui_candidate_ids(conn: sqlite3.Connection) -> set[str]:
    """Read candidate IDs on the checkpoint's existing project snapshot."""
    return {row[0] for row in conn.execute("SELECT candidate_id FROM a2ui_candidates").fetchall()}


def _delete_checkpoint_a2ui_candidate(conn: sqlite3.Connection, candidate_id: str) -> None:
    """Delete a checkpoint-owned creation on the current rollback savepoint."""
    conn.execute("DELETE FROM a2ui_candidates WHERE candidate_id = ?", (candidate_id,))


def _restore_checkpoint_a2ui_candidate_updates(
    conn: sqlite3.Connection,
    usage_updates: Mapping[str, tuple[tuple[str | None, str | None], tuple[str | None, str | None]]],
    promotion_reviews: Mapping[str, tuple[tuple[str, str], tuple[str, str]]],
) -> None:
    """Restore only values still matching the checkpoint's writes on the borrowed connection."""
    for candidate_id, (prior, updated) in usage_updates.items():
        conn.execute(
            """
            UPDATE a2ui_candidates SET usage_outcome = ?, feedback = ?
            WHERE candidate_id = ? AND usage_outcome IS ? AND feedback IS ?
            """,
            (*prior, candidate_id, *updated),
        )

    for candidate_id, (prior, updated) in promotion_reviews.items():
        conn.execute(
            """
            UPDATE a2ui_candidates SET promotion_status = ?, promotion_history = ?
            WHERE candidate_id = ? AND promotion_status IS ? AND promotion_history IS ?
            """,
            (*prior, candidate_id, *updated),
        )


_A2UI_REVIEW_HANDLE_PREFIX = "review-"


def _candidate_review_handle(record: object, review_digest: Callable[[str], str]) -> str:
    """Return a stable opaque handle suitable for local CLI review commands."""
    return _A2UI_REVIEW_HANDLE_PREFIX + review_digest(str(getattr(record, "candidate_id")))


def _is_candidate_review_handle(identifier: str) -> bool:
    digest = identifier.removeprefix(_A2UI_REVIEW_HANDLE_PREFIX)
    return (
        identifier.startswith(_A2UI_REVIEW_HANDLE_PREFIX)
        and len(digest) == 64
        and all(character in "0123456789abcdef" for character in digest)
    )


def _find_candidate_for_review_handle(
    store: A2UICandidateStore,
    identifier: str,
    review_digest: Callable[[str], str],
) -> A2UICandidateRecord | None:
    """Resolve an opaque review handle without exposing the stored candidate ID."""
    if not _is_candidate_review_handle(identifier):
        return None
    for candidate in store.list_candidates():
        try:
            candidate_handle = _candidate_review_handle(candidate, review_digest)
        except Exception:
            # A corrupt local row must not prevent a valid candidate from being
            # reviewed or exported.  Do not expose its identifier or adapter
            # error through this lookup boundary.
            continue
        if hmac.compare_digest(candidate_handle, identifier):
            return candidate
    return None


@dataclass(frozen=True)
class A2UICandidateReviewReader:
    """Candidate reads and review checks over a single authenticated snapshot."""

    _store: A2UICandidateStore
    _review_digest: Callable[[str], str]
    _verify_capture: Callable[[A2UICandidateRecord], bool]

    def list_candidates(self, status: str | None = None) -> list[A2UICandidateRecord]:
        if status is not None:
            return self._store.list_candidates_by_promotion_status(status)
        return self._store.list_candidates()

    def review_handle(self, record: A2UICandidateRecord) -> str:
        return _candidate_review_handle(record, self._review_digest)

    def find_by_handle(self, handle: str) -> A2UICandidateRecord | None:
        return _find_candidate_for_review_handle(self._store, handle, self._review_digest)

    def has_verified_capture(self, record: A2UICandidateRecord) -> bool:
        return self._verify_capture(record)

    @classmethod
    @contextmanager
    def open_existing(cls, project_root: Path) -> Iterator[A2UICandidateReviewReader | None]:
        from exegesis_engine.storage.sqlite_store import TrustStoreDB

        with TrustStoreDB.open_existing_project_snapshot(project_root) as (reader, conn):
            store = _ProjectConnectionA2UICandidateStore.read_existing(conn)
            if store is None:
                yield None
                return

            def verify_capture(record: A2UICandidateRecord) -> bool:
                if type(record.provenance) is not dict:
                    return False
                return _is_verified_lifecycle_capture(
                    record.candidate_id,
                    record.provenance,
                    reader.a2ui_surface_lifecycle_hmac_key(),
                )

            yield cls(store, reader.a2ui_candidate_review_digest, verify_capture)
