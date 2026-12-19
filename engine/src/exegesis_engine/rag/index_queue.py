"""The canonical indexing queue adapter and the store protocol the worker uses.

``ProjectStoreIndexJobStore`` translates the encrypted project queue to the
worker's ``IndexJob`` values; ``IndexJobStore`` is the protocol the worker
requires of any queue.  ``index_worker`` re-exports these names, so callers
that import them from there are unchanged.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import sqlite3
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from exegesis_engine.storage.indexing_errors import (
    IndexingClaimLostError,
    InvalidIndexingRuntimeStateError,
)

from .index_status import (
    IndexJob,
    IndexJobStatus,
    IndexStatusReport,
    IndexStatusSummary,
    _validate_identifier,
    summarize_index_status,
)

logger = logging.getLogger(__name__)

_DOCUMENT_INDEX_JOB_NAMESPACE = uuid.UUID("682f3d43-211d-4e45-b26d-0f517633009c")


def _validate_retry_flags(retry_fts_only: object, retry_failed: object) -> None:
    if not isinstance(retry_fts_only, bool) or not isinstance(retry_failed, bool):
        raise TypeError("retry flags must be booleans")


def _validate_claim_limit(limit: object) -> None:
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise TypeError("limit must be an integer or None")
        if limit < 1:
            raise ValueError("limit must be a positive integer")


def _validate_indexing_timeout(indexing_timeout_seconds: object) -> None:
    if indexing_timeout_seconds is not None:
        if isinstance(indexing_timeout_seconds, bool) or not isinstance(indexing_timeout_seconds, (int, float)):
            raise TypeError("indexing_timeout_seconds must be a float, integer, or None")
        if indexing_timeout_seconds < 0 or not math.isfinite(indexing_timeout_seconds):
            raise ValueError("indexing_timeout_seconds must be a non-negative finite number or None")


def _claim_owner_is_alive(pid: int) -> bool:
    """Return whether the local process that owns a claim may still be running.

    ``os.kill(pid, 0)`` only looks the process up on POSIX.  On Windows any
    signal other than the two console events terminates the target, which
    would end the claim owner, usually the app itself, whenever jobs are
    listed.  This release supports POSIX hosts only; elsewhere the owner is
    presumed alive and the claim's lease expiry decides, as it does when the
    probe is refused.
    """
    if os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except OSError:
        return True
    return True


def _parse_queue_timestamp(value: object) -> datetime | None:
    """Read a stored ISO timestamp as UTC; None when it is missing or unreadable."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def read_legacy_index_jobs(db_path: Path) -> list[IndexJob]:
    """Read the job states of a legacy plaintext RAG queue without changing the file.

    The file is opened read-only: no schema is created and its journal mode
    is left alone.  A file without the legacy table has no jobs.  Document
    text is not read, since a status report needs only the states.
    """
    uri = Path(db_path).absolute().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30.0)
    try:
        has_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rag_index_jobs'"
        ).fetchone()
        if has_table is None:
            return []
        rows = connection.execute(
            "SELECT job_id, source_id, status, error, updated_at FROM rag_index_jobs "
            "ORDER BY updated_at ASC, job_id ASC"
        ).fetchall()
    finally:
        connection.close()
    return [
        IndexJob(
            job_id=str(job_id),
            source_id=str(source_id),
            text="",
            status=IndexJobStatus(str(status)),
            error=error,
            updated_at=_parse_queue_timestamp(updated_at),
        )
        for job_id, source_id, status, error, updated_at in rows
    ]


class IndexJobStore(Protocol):
    def enqueue_job(self, job: IndexJob) -> None: ...

    def claim_restartable_jobs(
        self,
        *,
        include_fts_only: bool = False,
        include_failed: bool = False,
        indexing_timeout_seconds: float | None = None,
        limit: int | None = None,
    ) -> list[IndexJob]:
        """Claim restartable jobs and return them as pending IndexJob values.

        Restartable means pending, stale, and interrupted or timed-out indexing
        work, plus FTS-only or failed work when the flags ask for it. The
        canonical ProjectStore adapter claims each job through the encrypted
        queue with a one-use claim_revision that fences later transitions; the
        plaintext test store has no fence and resets the rows to pending.

        ``indexing_timeout_seconds`` is a recovery timeout only for a store
        that recovers running rows by age, as the plaintext test store does.
        The canonical adapter validates it and otherwise ignores it: the
        encrypted queue recovers a running claim by its lease.
        """

    def mark_indexing(self, job_id: str) -> None: ...

    def mark_index_current(self, job_id: str) -> None: ...

    def mark_stale(self, job_id: str, text: str | None = None) -> None: ...

    def mark_fts_only(self, job_id: str, warning: str) -> None: ...

    def mark_failed(self, job_id: str, error: str) -> None: ...

    def get_job(self, job_id: str) -> IndexJob | None: ...

    def status_summary(self) -> IndexStatusSummary: ...

    def status_report(self) -> IndexStatusReport: ...


class _InvalidQueueRow(ValueError):
    """A canonical queue row that cannot become an ``IndexJob``."""


# Shown in place of the stored error for a queue record the adapter cannot
# read.  It names no field value, since the record may hold document text.
_INVALID_QUEUE_ROW_ERROR = "The indexing record for this source is invalid; save the document again to re-index it."


class CanonicalIndexQueue(Protocol):
    """The public queue methods ``ProjectStoreIndexJobStore`` requires of a project store.

    Queue reads include the worker's consumer and claim filters. Deferred
    outcomes come from the runtime metadata for the current job identity.
    Queues can offer ``indexing_queue_lock`` for reconciliation and retries,
    and ``indexing_queue_read_scope`` for one shared connection per listing.
    """

    def push_indexing_job(self, job_id: str, payload: dict[str, object], *, consumer: str) -> None: ...

    def claim_resumable_indexing_jobs(
        self,
        metadata: dict[str, Any] | None = None,
        limit: int | None = None,
        *,
        consumer: str | None = None,
        exclude_rag_statuses: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]: ...

    def get_indexing_jobs(
        self, *, consumer: str, job_id: str | None = None, include_claim: bool = False,
        include_source_text: bool = True,
    ) -> list[dict[str, Any]]: ...

    def get_indexing_job_runtime_metadata(
        self, job_id: str, *, generation: str | None = None, document_version_id: str | None = None
    ) -> dict[str, str | None]: ...

    def update_indexing_status(
        self,
        job_id: str,
        status: str,
        metadata: dict[str, Any] | None = None,
        *,
        expected_revision: int | None = None,
    ) -> None: ...


class ProjectStoreIndexJobStore:
    """Adapt the encrypted canonical project queue to RAG worker jobs.

    RAG must not own a second SQLite database.  The project trust store owns
    queue durability, encryption, lifecycle filtering, audit history, and
    restart recovery; this adapter only translates its queue records to the
    worker's in-memory ``IndexJob`` contract.
    """

    _TO_PROJECT_STATUS = {
        IndexJobStatus.PENDING: "pending",
        IndexJobStatus.INDEXING: "running",
        IndexJobStatus.INDEX_CURRENT: "current",
        IndexJobStatus.STALE: "stale",
        # The encrypted project queue owns a deliberately small lifecycle
        # vocabulary.  RAG-specific terminal/degraded outcomes are retained
        # in indexing metadata while using a resumable canonical status.
        IndexJobStatus.FTS_ONLY: "stale",
        IndexJobStatus.FAILED: "interrupted",
    }
    _CONSUMER = "rag-index"
    _FROM_PROJECT_STATUS = {
        "pending": IndexJobStatus.PENDING,
        "running": IndexJobStatus.INDEXING,
        "stale": IndexJobStatus.STALE,
        "interrupted": IndexJobStatus.STALE,
        "current": IndexJobStatus.INDEX_CURRENT,
        "complete": IndexJobStatus.INDEX_CURRENT,
        "quarantined": IndexJobStatus.FAILED,
    }
    # The resumable canonical statuses that the FTS-only and failed outcomes
    # are stored under; only these read the RAG transition metadata for status.
    _DEFERRED_OUTCOME_STATUSES = frozenset({"stale", "interrupted"})

    def __init__(self, project_store: CanonicalIndexQueue) -> None:
        required = (
            "push_indexing_job",
            "claim_resumable_indexing_jobs",
            "get_indexing_jobs",
            "get_indexing_job_runtime_metadata",
            "update_indexing_status",
        )
        if any(not callable(getattr(project_store, name, None)) for name in required):
            raise TypeError("project_store must provide the canonical indexing queue interface")
        self._project_store = project_store

    def enqueue_job(self, job: IndexJob) -> None:
        if not isinstance(job, IndexJob):
            raise TypeError(f"job must be an IndexJob, got {type(job).__name__}")
        payload: dict[str, object] = {
            "source_id": job.source_id,
            "text": job.text,
            # The queue retains its audit history when an edit refreshes the
            # same job id. This marker identifies the durable input generation
            # without changing the shared storage contract.
            "rag_enqueue_generation": str(uuid.uuid4()),
        }
        document_id = job.document_id
        # Legacy callers can still enqueue standalone sources. When the source
        # is an existing canonical document, persist its identity explicitly.
        if document_id is None and self._document_exists(job.source_id):
            document_id = job.source_id
        if document_id is not None:
            resolve_doc_id = getattr(self._project_store, "resolve_active_document_id", None)
            canonical_doc_id = resolve_doc_id(document_id) if callable(resolve_doc_id) else None
            if canonical_doc_id is not None:
                document_id = canonical_doc_id
                if job.source_id == job.document_id or (callable(resolve_doc_id) and resolve_doc_id(job.source_id) == canonical_doc_id):
                    payload["source_id"] = canonical_doc_id
            payload["document_id"] = document_id
            version_id = job.document_version_id or self._current_document_version_id(document_id)
            if version_id is None:
                raise ValueError(f"canonical document has no current version: {document_id}")
            payload["document_version_id"] = version_id
            payload["block_ids"] = list(job.block_ids or self._current_document_block_ids(document_id))
        self._project_store.push_indexing_job(
            job.job_id,
            payload,
            consumer=self._CONSUMER,
        )

    def enqueue_document(self, document_id: str) -> str:
        """Publish one canonical document's current durable version as pending work."""
        _validate_identifier("document_id", document_id)

        resolve_document_id = getattr(self._project_store, "resolve_active_document_id", None)
        if not callable(resolve_document_id):
            raise TypeError("project_store must resolve active document ids")
        canonical_document_id = resolve_document_id(document_id)
        if not isinstance(canonical_document_id, str) or not canonical_document_id:
            raise ValueError(f"canonical document is not active: {document_id}")

        read_document = getattr(self._project_store, "read_document", None)
        text = read_document(canonical_document_id) if callable(read_document) else None
        if not isinstance(text, str):
            raise ValueError(f"canonical document has no durable text: {document_id}")

        job_id = "rag-document-" + uuid.uuid5(
            _DOCUMENT_INDEX_JOB_NAMESPACE,
            canonical_document_id,
        ).hex
        self.enqueue_job(
            IndexJob(
                job_id=job_id,
                source_id=canonical_document_id,
                text=text,
                document_id=canonical_document_id,
            )
        )
        return job_id

    def reconcile_missing_document_jobs(self) -> list[str]:
        """Recreate durable work omitted by an interrupted post-save publication."""
        get_missing = getattr(
            self._project_store,
            "get_active_documents_missing_indexing_jobs",
            None,
        )
        if not callable(get_missing):
            return []

        def _run_reconcile() -> list[str]:
            try:
                document_ids = get_missing()
            except Exception:
                logger.warning(
                    "Failed to query active documents missing indexing jobs.",
                    exc_info=True,
                )
                return []
            if not isinstance(document_ids, list) or not all(
                isinstance(document_id, str) for document_id in document_ids
            ):
                raise TypeError("project_store returned invalid missing indexing documents")

            repaired_job_ids: list[str] = []
            for document_id in document_ids:
                try:
                    repaired_job_ids.append(self.enqueue_document(document_id))
                except Exception as reconcile_exc:
                    logger.warning(
                        "Failed to reconcile a missing indexing job for one document (%s); skipping.",
                        type(reconcile_exc).__name__,
                    )
            if repaired_job_ids:
                logger.info(
                    "Recreated %d missing durable RAG indexing jobs before restart claim.",
                    len(repaired_job_ids),
                )
            return repaired_job_ids

        with self._store_lock_scope():
            return _run_reconcile()

    def claim_restartable_jobs(
        self,
        *,
        include_fts_only: bool = False,
        include_failed: bool = False,
        indexing_timeout_seconds: float | None = None,
        limit: int | None = None,
    ) -> list[IndexJob]:
        _validate_retry_flags(include_fts_only, include_failed)
        _validate_indexing_timeout(indexing_timeout_seconds)
        _validate_claim_limit(limit)
        # A process can stop after canonical text commits but before the
        # post-save queue publication returns. Repair that durable gap before
        # claiming restartable rows so the saved document cannot be stranded.
        try:
            self.reconcile_missing_document_jobs()
        except Exception:
            logger.warning(
                "Failed to reconcile missing document jobs before restart claim.",
                exc_info=True,
            )
        # Claiming is performed atomically by the canonical encrypted queue.
        # It also converts interrupted work left by a previous process into
        # restartable work, so an async worker never needs its own side file.
        # The queue excludes deferred rows the caller did not ask to retry
        # before claiming them, and it only returns rows that were pending,
        # stale or interrupted: a running claim is recovered by its lease, so
        # indexing_timeout_seconds has nothing to skip here.
        excluded_statuses: tuple[str, ...] = tuple(
            status.value
            for status, enabled in (
                (IndexJobStatus.FTS_ONLY, include_fts_only),
                (IndexJobStatus.FAILED, include_failed),
            )
            if not enabled
        )
        claimed: list[IndexJob] = []
        invalid_job_ids: set[str] = set()

        while True:
            batch_limit = (limit - len(claimed)) if limit is not None else None
            rows = self._project_store.claim_resumable_indexing_jobs(
                limit=batch_limit,
                consumer=self._CONSUMER,
                exclude_rag_statuses=excluded_statuses,
            )
            if not rows:
                break

            wrapped_around = False
            for row in rows:
                try:
                    job = self._row_to_job(row, claimed=True)
                except _InvalidQueueRow:
                    # One unreadable record costs its own source: publish it
                    # as failed so it leaves the claim, and keep claiming.
                    self._fail_invalid_claimed_row(row)
                    row_job_id = str(row.get("job_id", "")) if isinstance(row, dict) else ""
                    if row_job_id:
                        if row_job_id in invalid_job_ids:
                            wrapped_around = True
                        invalid_job_ids.add(row_job_id)
                    continue
                claimed.append(job)

            # Without a limit one claim takes every resumable row. With one,
            # keep claiming only while the queue filled the batch and invalid
            # rows left room, and stop if an invalid row comes round again.
            if limit is None or wrapped_around or len(claimed) >= limit or len(rows) < batch_limit:
                break

        return claimed

    def mark_indexing(self, job_id: str) -> None:
        self._mark(job_id, IndexJobStatus.INDEXING)

    def mark_index_current(self, job_id: str) -> None:
        self._mark(job_id, IndexJobStatus.INDEX_CURRENT)

    def mark_stale(self, job_id: str, text: str | None = None) -> None:
        if text is not None and not isinstance(text, str):
            raise TypeError("text must be a string or None")
        if text is not None and "\x00" in text:
            raise ValueError("text cannot contain null bytes")
        # Document edits update canonical queue payloads before the worker is
        # notified.  This adapter intentionally never writes replacement text.
        self._mark(job_id, IndexJobStatus.STALE)

    def mark_fts_only(self, job_id: str, warning: str) -> None:
        self._mark(job_id, IndexJobStatus.FTS_ONLY, warning)

    def mark_failed(self, job_id: str, error: str) -> None:
        self._mark(job_id, IndexJobStatus.FAILED, error)

    def reclaim_expired_claim(self, job: IndexJob, error: str | None = None) -> bool:
        """Atomically transition an expired claim back to stale if revision and running status match."""
        if job.claim_revision is None:
            self._mark(job.job_id, IndexJobStatus.STALE, error)
            return True
        reclaim = self._queue_method("reclaim_indexing_claim")
        if reclaim is None:
            return False
        try:
            return bool(
                reclaim(
                    job.job_id,
                    job.claim_revision,
                    {"rag_status": IndexJobStatus.STALE.value, "rag_error": error},
                )
            )
        except Exception as exc:
            logger.warning("Failed to reclaim expired claim for %s: %s", job.job_id, exc)
            return False

    def get_claim_deadline(self, job: IndexJob) -> datetime | None:
        """Read the lease deadline for this exact claim from the canonical queue."""
        if job.claim_revision is None:
            return None
        with self._read_scope():
            for row in self._get_rag_queue_rows(job.job_id):
                if (
                    row.get("job_id") == job.job_id
                    and row.get("status") == "running"
                    and row.get("revision") == job.claim_revision
                    and row.get("claim_owner_pid") == os.getpid()
                ):
                    return _parse_queue_timestamp(row.get("claim_expires_at"))
        return None

    def defer_claim(self, job: IndexJob) -> bool:
        """Release an owned claim after a vector fence wait for a fresh attempt."""
        if job.claim_revision is None:
            return False
        try:
            self._project_store.update_indexing_status(
                job.job_id,
                "stale",
                {"rag_status": IndexJobStatus.STALE.value, "reason": "vector_fence_timeout"},
                expected_revision=job.claim_revision,
            )
        except IndexingClaimLostError:
            return False
        return True

    def complete_claim(self, job: IndexJob, status: IndexJobStatus, error: str | None = None) -> bool:
        """Publish a worker outcome only while this worker owns its claim."""
        if not isinstance(job, IndexJob):
            raise TypeError("job must be an IndexJob")
        if status not in {
            IndexJobStatus.INDEX_CURRENT,
            IndexJobStatus.FTS_ONLY,
            IndexJobStatus.FAILED,
        }:
            raise ValueError("status must be index_current, fts_only, or failed")
        if job.claim_revision is None:
            self._mark(job.job_id, status, error)
            return True
        metadata = {"rag_status": status.value, "rag_error": error}
        try:
            self._project_store.update_indexing_status(
                job.job_id,
                self._TO_PROJECT_STATUS[status],
                metadata,
                expected_revision=job.claim_revision,
            )
        except IndexingClaimLostError:
            logger.info("RAG index job %s lost its claim before terminal publish.", job.job_id)
            return False
        return True

    def renew_claim(self, job: IndexJob) -> IndexJob | None:
        """Extend an active worker claim and return an updated IndexJob with replacement revision."""
        if not isinstance(job, IndexJob):
            raise TypeError("job must be an IndexJob")
        if job.claim_revision is None:
            return job
        renew_fn = self._queue_method("renew_indexing_claim")
        if renew_fn is None:
            return job
        try:
            new_rev = renew_fn(job.job_id, job.claim_revision)
            if isinstance(new_rev, int):
                return replace(job, claim_revision=new_rev)
            return job
        except IndexingClaimLostError as exc:
            logger.info("RAG index job %s lost its claim during renewal: %s", job.job_id, exc)
            return None

    def _queue_method(self, name: str) -> Callable[..., Any] | None:
        """Return an optional public queue method of the store, or of the store's ``db``."""
        for owner in (self._project_store, getattr(self._project_store, "db", None)):
            method = getattr(owner, name, None) if owner is not None else None
            if callable(method):
                return method
        return None

    @staticmethod
    def _is_active_claim_row(row: dict[str, Any]) -> bool:
        """Return whether a queue row currently represents an active leased claim."""
        if not isinstance(row, dict) or row.get("status") != "running":
            return False
        claim_expires_at = row.get("claim_expires_at")
        claim_owner_pid = row.get("claim_owner_pid")
        if not isinstance(claim_expires_at, str) or not claim_expires_at.strip():
            return False
        if (
            claim_owner_pid is None
            or isinstance(claim_owner_pid, bool)
            or not isinstance(claim_owner_pid, int)
            or claim_owner_pid < 1
        ):
            return False
        now_str = datetime.now(timezone.utc).isoformat()
        try:
            expires_at = datetime.fromisoformat(claim_expires_at.replace("Z", "+00:00"))
            now = datetime.fromisoformat(now_str.replace("Z", "+00:00"))
            if expires_at.tzinfo is None or now.tzinfo is None or expires_at <= now:
                return False
        except (TypeError, ValueError):
            return False
        return _claim_owner_is_alive(claim_owner_pid)

    def _get_rag_queue_rows(self, job_id: str | None = None) -> list[dict[str, Any]]:
        """Read this consumer's rows with their claim revisions from the same snapshot."""
        return self._project_store.get_indexing_jobs(
            consumer=self._CONSUMER, job_id=job_id, include_claim=True,
        )

    def _queue_scope(self, name: str, legacy_name: str) -> contextlib.AbstractContextManager[Any]:
        """Use the canonical scope or the one an older queue adapter supplies."""
        scope = self._queue_method(name) or self._queue_method(legacy_name)
        return scope() if scope is not None else contextlib.nullcontext()

    def _store_lock_scope(self) -> contextlib.AbstractContextManager[Any]:
        """Hold the project lock so a read-then-write pass sees no concurrent writer."""
        return self._queue_scope("indexing_queue_lock", "_project_store_lock")

    def _read_scope(self) -> contextlib.AbstractContextManager[Any]:
        """Share one read-only store connection across the reads of one listing."""
        return self._queue_scope("indexing_queue_read_scope", "_connect_readonly")

    def get_job(self, job_id: str) -> IndexJob | None:
        self._validate_job_id(job_id)
        with self._read_scope():
            for row in self._get_rag_queue_rows(job_id):
                if row.get("job_id") == job_id:
                    return self._row_to_job_or_invalid(row)
        return None

    def list_jobs(self) -> list[IndexJob]:
        with self._read_scope():
            jobs = (self._row_to_job_or_invalid(row) for row in self._get_rag_queue_rows())
            return [job for job in jobs if job is not None]

    def list_retrieval_jobs(self, *, status_only: bool = False) -> list[IndexJob]:
        """Validate retrieval currency and versions without returning any job text."""
        with self._read_scope():
            rows = self._project_store.get_indexing_jobs(
                consumer=self._CONSUMER, include_claim=True, include_source_text=False,
            )
            jobs = []
            for row in rows:
                job = self._row_to_job_or_invalid(row, hydrate_text=False, status_only=status_only)
                if job is None:
                    raise _InvalidQueueRow("The retrieval queue has a job without a usable identity")
                jobs.append(job)
            return jobs

    def status_summary(self) -> IndexStatusSummary:
        with self._read_scope():
            jobs = (
                self._row_to_job_or_invalid(row, hydrate_text=False, status_only=True)
                for row in self._get_rag_queue_rows()
            )
            return summarize_index_status([job for job in jobs if job is not None])

    def status_report(self) -> IndexStatusReport:
        return self.status_summary().to_report()

    def requeue_deferred(self, *, retry_fts_only: bool, retry_failed: bool) -> int:
        """Promote a finite retry snapshot without changing document payloads."""
        _validate_retry_flags(retry_fts_only, retry_failed)
        eligible = ({IndexJobStatus.FTS_ONLY} if retry_fts_only else set()) | ({IndexJobStatus.FAILED} if retry_failed else set())
        count = 0
        with self._store_lock_scope():
            for row in self._get_rag_queue_rows():
                if row.get("status") == "quarantined":
                    continue
                try:
                    job = self._row_to_job(row, hydrate_text=False, status_only=True)
                except _InvalidQueueRow:
                    # A retry cannot repair an unreadable record; a new save
                    # of its document replaces the payload instead.
                    continue
                if job.status in eligible:
                    self.mark_stale(job.job_id)
                    count += 1
        return count

    def _mark(self, job_id: str, status: IndexJobStatus, error: str | None = None) -> None:
        self._validate_job_id(job_id)
        if error is not None and not isinstance(error, str):
            raise TypeError("error must be a string or None")
        metadata = {"rag_status": status.value, "rag_error": error}
        # The canonical status transition is atomic. Re-enqueuing would reset
        # a concurrent document save's stale state before its guard can see it.
        self._project_store.update_indexing_status(
            job_id,
            self._TO_PROJECT_STATUS[status],
            metadata,
        )

    def _row_to_job(
        self,
        row: object,
        *,
        claimed: bool = False,
        hydrate_text: bool = True,
        status_only: bool = False,
    ) -> IndexJob:
        """Translate one canonical queue row into an ``IndexJob``.

        ``status_only`` is for callers that read only each job's status and
        identity (status summaries, the retry snapshot).  The RAG transition
        metadata is then looked up only for a row whose canonical status can
        carry a deferred outcome; for any other row it could only supply the
        error text, which those callers never read, and looking it up costs
        one metadata query per row.
        """
        if not isinstance(row, dict):
            raise TypeError("canonical indexing queue returned an invalid row")
        payload = row.get("payload")
        if not isinstance(payload, dict):
            if row.get("status") == "quarantined":
                payload = {}
            else:
                raise _InvalidQueueRow("canonical indexing queue row is missing a payload")
        raw_status = row.get("status")
        if not isinstance(raw_status, str) or raw_status not in self._FROM_PROJECT_STATUS:
            raise _InvalidQueueRow("Unsupported canonical indexing queue status")
        job_id = row.get("job_id")
        source_id = payload.get("source_id")
        text = payload.get("text")
        generation = payload.get("rag_enqueue_generation")
        document_version_id = payload.get("document_version_id")
        try:
            _validate_identifier("job_id", job_id)
            if generation is not None:
                _validate_identifier("enqueue_generation", generation)
            if document_version_id is not None:
                _validate_identifier("document_version_id", document_version_id)
        except (TypeError, ValueError) as exc:
            raise _InvalidQueueRow("Invalid canonical indexing queue identity") from exc
        if raw_status == "quarantined":
            if not isinstance(source_id, str) or not source_id.strip():
                source_id = payload.get("document_id") or str(row.get("job_id", "quarantined-source"))
                if not isinstance(source_id, str) or not source_id.strip():
                    source_id = "quarantined-source"
            if not isinstance(text, str):
                text = ""
        else:
            if not isinstance(source_id, str) or not isinstance(text, str):
                raise _InvalidQueueRow("canonical indexing queue row is missing RAG source text")
        metadata: dict[str, str | None] = {}
        if raw_status != "quarantined" and (
            not status_only or claimed or raw_status in self._DEFERRED_OUTCOME_STATUSES
        ):
            try:
                metadata = self._project_store.get_indexing_job_runtime_metadata(
                    job_id, generation=generation, document_version_id=document_version_id,
                )
            except InvalidIndexingRuntimeStateError as exc:
                raise _InvalidQueueRow("Invalid canonical indexing job runtime state") from exc
        status = IndexJobStatus.PENDING if claimed else self._FROM_PROJECT_STATUS[raw_status]
        deferred_status = self._deferred_rag_status(metadata)
        if not claimed and raw_status in self._DEFERRED_OUTCOME_STATUSES and deferred_status is not None:
            status = deferred_status
        updated_at = _parse_queue_timestamp(row.get("updated_at"))
        error = metadata.get("rag_error")
        if status == IndexJobStatus.FAILED and not error:
            error = "Quarantined indexing job" if raw_status == "quarantined" else None
        document_id = payload.get("document_id")
        if hydrate_text and isinstance(document_id, str) and raw_status != "quarantined":
            read_document = getattr(self._project_store, "read_document", None)
            document_text = read_document(document_id) if callable(read_document) else None
            if isinstance(document_text, str):
                text = document_text
        if isinstance(text, str) and "\x00" in text:
            # The store refuses this character in new text, but a project may
            # already hold it. One such document made every job listing, status
            # report and claim raise, which switched semantic indexing off for
            # the whole project. Index a copy with the character replaced.
            logger.warning("A document holds a null character; it is indexed with the character replaced")
            text = text.replace("\x00", "\ufffd")
        raw_block_ids = payload.get("block_ids")
        block_ids = tuple(raw_block_ids) if isinstance(raw_block_ids, list) and all(isinstance(value, str) for value in raw_block_ids) else None
        if claimed:
            claim_revision = row.get("claim_revision")
            if claim_revision is None:
                claim_revision = row.get("revision")
        elif self._is_active_claim_row(row):
            claim_revision = row.get("claim_revision")
            if claim_revision is None:
                claim_revision = row.get("revision")
        else:
            claim_revision = None
        try:
            return IndexJob(
                job_id, source_id, text, status, error, updated_at,
                document_id if isinstance(document_id, str) else None,
                document_version_id if isinstance(document_version_id, str) else None,
                block_ids,
                generation if isinstance(generation, str) else None,
                claim_revision if isinstance(claim_revision, int) and not isinstance(claim_revision, bool) else None,
            )
        except (TypeError, ValueError) as exc:
            # IndexJob's messages name fields, never their values.
            raise _InvalidQueueRow(f"canonical indexing queue row has an invalid field: {exc}") from exc

    def _row_to_job_or_invalid(
        self, row: object, *, hydrate_text: bool = True, status_only: bool = False
    ) -> IndexJob | None:
        """Convert one listed row, reporting an unreadable record as one failed source.

        A single bad record used to raise for the whole listing, which took
        status and indexing away from every other source in the project.
        """
        try:
            return self._row_to_job(row, hydrate_text=hydrate_text, status_only=status_only)
        except _InvalidQueueRow:
            return self._invalid_row_job(row)

    def _invalid_row_job(self, row: object, *, claimed: bool = False) -> IndexJob | None:
        """Return a text-free failed job standing for an unreadable queue record."""
        job_id = row.get("job_id") if isinstance(row, dict) else None
        if not isinstance(job_id, str) or not job_id.strip() or "\x00" in job_id:
            logger.warning("Skipped an indexing queue record that has no usable job id.")
            return None
        payload = row.get("payload")
        if not isinstance(payload, dict):
            payload = {}

        def _usable(value: object) -> str | None:
            if isinstance(value, str) and value.strip() and "\x00" not in value:
                return value
            return None

        document_id = _usable(payload.get("document_id"))
        source_id = _usable(payload.get("source_id")) or document_id or job_id
        claim_revision = None
        if claimed or self._is_active_claim_row(row):
            claim_revision = row.get("claim_revision")
            if claim_revision is None:
                claim_revision = row.get("revision")
            if isinstance(claim_revision, bool) or not isinstance(claim_revision, int) or claim_revision < 1:
                claim_revision = None
        logger.warning(
            "RAG index job %s holds an invalid queue record; it is reported as failed and not indexed.",
            job_id,
        )
        return IndexJob(
            job_id,
            source_id,
            "",
            IndexJobStatus.FAILED,
            _INVALID_QUEUE_ROW_ERROR,
            _parse_queue_timestamp(row.get("updated_at")),
            document_id=document_id,
            claim_revision=claim_revision,
        )

    def _fail_invalid_claimed_row(self, row: object) -> None:
        """Publish a claimed but unreadable record as failed so it leaves the claim."""
        job = self._invalid_row_job(row, claimed=True)
        if job is None:
            return
        try:
            if not self.complete_claim(job, IndexJobStatus.FAILED, _INVALID_QUEUE_ROW_ERROR):
                logger.info("RAG index job %s lost its claim before its invalid record was reported.", job.job_id)
        except Exception:
            logger.warning(
                "Failed to report the invalid queue record of RAG index job %s.",
                job.job_id,
                exc_info=True,
            )

    def _document_exists(self, document_id: str) -> bool:
        read_document = getattr(self._project_store, "read_document", None)
        return callable(read_document) and read_document(document_id) is not None

    def _current_document_version_id(self, document_id: str) -> str | None:
        get_history = getattr(self._project_store, "get_document_history", None)
        if not callable(get_history):
            return None
        history = get_history(document_id, limit=1)
        if not history or not isinstance(history[0], dict):
            return None
        version_id = history[0].get("version_id")
        return version_id if isinstance(version_id, str) and version_id else None

    def _current_document_block_ids(self, document_id: str) -> tuple[str, ...]:
        get_blocks = getattr(self._project_store, "get_document_blocks", None)
        if not callable(get_blocks):
            return ()
        return tuple(
            block["block_id"] for block in get_blocks(document_id)
            if isinstance(block, dict) and isinstance(block.get("block_id"), str)
        )

    @staticmethod
    def _deferred_rag_status(metadata: dict[str, str | None]) -> IndexJobStatus | None:
        raw_status = metadata.get("rag_status")
        if raw_status == IndexJobStatus.FTS_ONLY.value:
            return IndexJobStatus.FTS_ONLY
        if raw_status == IndexJobStatus.FAILED.value:
            return IndexJobStatus.FAILED
        return None

    @staticmethod
    def _validate_job_id(job_id: str) -> None:
        _validate_identifier("job_id", job_id)
