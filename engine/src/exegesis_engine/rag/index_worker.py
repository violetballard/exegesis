from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import types
import weakref
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Callable, TYPE_CHECKING

try:
    import fcntl
except ImportError:  # not POSIX; the vector fence refuses to run without it
    fcntl = None  # type: ignore[assignment]

# Besides what the worker uses, these imports re-export the names callers
# and tests still take from this module: the queue adapter and its protocols
# (index_queue), the status types (index_status), the model guard and the
# model-file checks (local_model, model_verification) and the query preparer
# (query_embedding).  Patch a name where it is looked up: the model-file check
# is ``local_model._verify_model_path``.
from .downloader import ModelDownloadError, ModelState
from .index_queue import (
    CanonicalIndexQueue,
    IndexJobStore,
    ProjectStoreIndexJobStore,
    _validate_claim_limit,
    _validate_indexing_timeout,
    read_legacy_index_jobs,
)
from .index_status import (
    IndexJob,
    IndexJobStatus,
    IndexStatusReport,
    IndexStatusSummary,
    IndexWorkerResult,
    summarize_index_status,
)
from .local_model import (
    LocalEmbeddingProvider,
    LocalQueryEmbeddingProvider,
    ModelDownloaderProtocol,
    _coerce_provider_embedding,
    _has_methods,
    _LocalModelHost,
    _validate_downloader,
    prefix_document_text,
    prefix_query_text,
)
from .manifest import NOMIC_DOCUMENT_PREFIX, NOMIC_Q8_MODEL_NAME
from .model_verification import _is_private_cache_entry
from .query_embedding import QueryEmbeddingResult, RagQueryEmbeddingPreparer
from .verified_file import UnverifiedFileError, open_private_entry

if TYPE_CHECKING:
    from exegesis_engine.retrieval.rag.vector_records import RagVectorRecord, RagVectorIndex

logger = logging.getLogger(__name__)

_VECTOR_FENCE_CONTEXT = threading.local()
_VECTOR_FENCE_POLL_SECONDS = 0.05


def read_indexing_status_snapshot(
    database_path: Path, *, legacy_db_path: Path | None,
) -> tuple[IndexStatusReport, datetime | None]:
    """Return the indexing rollup and most recent update from one database image."""
    from exegesis_engine.storage.diagnostic_metrics import open_indexing_diagnostic_queue

    if legacy_db_path is not None and legacy_db_path.exists() and not database_path.exists():
        jobs = read_legacy_index_jobs(legacy_db_path)
    else:
        with open_indexing_diagnostic_queue(database_path) as queue:
            jobs = ProjectStoreIndexJobStore(queue).list_jobs()
    report = summarize_index_status(jobs).to_report()
    last_update = max((job.updated_at for job in jobs if job.updated_at is not None), default=None)
    return report, last_update


def _validate_named_retry_flags(retry_fts_only: object, retry_failed: object) -> None:
    if not isinstance(retry_fts_only, bool):
        raise TypeError("retry_fts_only must be a boolean")
    if not isinstance(retry_failed, bool):
        raise TypeError("retry_failed must be a boolean")


# Errors that leave a source searchable through FTS alone.  Anything else is
# an unexpected indexing failure.
_FTS_ONLY_ERRORS = (ModelDownloadError, OSError, RuntimeError, ValueError)


class IndexWorkerClosedError(RuntimeError):
    """The index worker is closed or closing and accepts no more work."""


class _VectorFenceClaimUnavailable(TimeoutError):
    """The worker could not take the vector fence within its claim."""


class _VectorFenceDeadline:
    def __init__(self, expires_at: datetime) -> None:
        self._expires_at = expires_at
        self._monotonic_deadline = monotonic() + (expires_at - datetime.now(UTC)).total_seconds()

    def remaining(self) -> float:
        # An adjusted wall clock must neither extend the wait nor let it
        # continue after the durable lease has expired.
        remaining = min(
            self._monotonic_deadline - monotonic(),
            (self._expires_at - datetime.now(UTC)).total_seconds(),
        )
        if remaining <= 0:
            raise _VectorFenceClaimUnavailable
        return remaining


class AsyncIndexingThread(threading.Thread):
    """Thread wrapper that retains async indexing results for status checks."""

    def __init__(
        self,
        *,
        target: Callable[[], list[IndexWorkerResult]],
        name: str = "rag-index-worker",
        daemon: bool = True,
    ) -> None:
        super().__init__(name=name, daemon=daemon)
        self._target_callable = target
        self.results: list[IndexWorkerResult] | None = None
        self.exception: BaseException | None = None

    def run(self) -> None:
        try:
            self.results = self._target_callable()
        except BaseException as exc:
            self.exception = exc
            logger.exception("Async RAG indexing failed.")

    def wait_result(self, timeout: float | None = None) -> list[IndexWorkerResult]:
        # ``Thread.join`` accepts values that later fail inside the threading
        # machinery (for example ``nan``).  The async indexing caller needs a
        # stable, actionable contract so a bad status-poll timeout cannot be
        # mistaken for an interrupted indexing job that should be retried.
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise TypeError("timeout must be a non-negative number or None")
            if not math.isfinite(timeout):
                raise ValueError("timeout must be finite")
            if timeout < 0:
                raise ValueError("timeout must be non-negative")
        self.join(timeout)
        if self.is_alive():
            raise TimeoutError("async RAG indexing did not finish before timeout")
        if self.exception is not None:
            raise self.exception
        return self.results or []


class _ClaimHeartbeat:
    """Periodically renews an active IndexJob claim during long-running worker operations."""

    def __init__(
        self,
        worker: RagIndexWorker,
        job: IndexJob,
        *,
        interval: float = 30.0,
    ) -> None:
        self._worker = worker
        self._job = job
        self._interval = max(0.01, interval)
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._claim_lost = False

    def __enter__(self) -> _ClaimHeartbeat:
        if self._job.claim_revision is not None:
            self._thread = threading.Thread(
                target=self._run,
                name=f"rag-claim-heartbeat-{self._job.job_id}",
                daemon=True,
            )
            self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        self.stop()

    def _run(self) -> None:
        while not self._stop_event.wait(self._interval):
            with self._lock:
                if self._claim_lost or self._stop_event.is_set():
                    break
                try:
                    renewed = self._worker._renew_job_claim(self._job)
                except Exception as exc:
                    logger.warning("Claim heartbeat renewal failed for job %s: %s", self._job.job_id, exc)
                    renewed = None
                if renewed is None:
                    self._claim_lost = True
                    break
                self._job = renewed

    def get_current_job(self) -> IndexJob:
        with self._lock:
            return self._job

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    @property
    def claim_lost(self) -> bool:
        with self._lock:
            return self._claim_lost

    def renew_now(self) -> IndexJob | None:
        with self._lock:
            if self._claim_lost:
                return None
            try:
                renewed = self._worker._renew_job_claim(self._job)
            except Exception as exc:
                logger.warning("Immediate claim renewal failed for job %s: %s", self._job.job_id, exc)
                renewed = None
            if renewed is None:
                self._claim_lost = True
                return None
            self._job = renewed
            return self._job


def _open_vector_fence_lock(lock_path: Path) -> int:
    """Open the vector fence's lock file without trusting what sits at its name.

    The lock lives beside the vector database, which for the canonical index
    is the project directory.  A link planted at the lock name must not turn
    another file into the fence: aimed at the project store's own lock it
    leaves this worker waiting for a lock it already holds.  Open the entry
    the way the store opens its lock, never through a symlink and private to
    the user, and require a regular file that has no other name
    (``verified_file.open_private_entry``, shared with the staged download).
    """
    try:
        descriptor, _metadata = open_private_entry(lock_path)
    except UnverifiedFileError as err:
        raise OSError(f"vector index lock {lock_path.name!r} is not a regular file of its own") from err
    return descriptor


# A waiter can wake holding a lock file that its holder has just removed; it
# then starts again with the file now at the name.  Each retry means another
# holder released the fence, so this bounds churn, not waiting.
_VECTOR_FENCE_LOCK_ATTEMPTS = 64


def _names_open_file(lock_path: Path, descriptor: int) -> bool:
    """Return whether ``lock_path`` still names the file open at ``descriptor``."""
    try:
        named = os.lstat(lock_path)
    except FileNotFoundError:
        return False
    opened = os.fstat(descriptor)
    return (named.st_dev, named.st_ino) == (opened.st_dev, opened.st_ino)


def _acquire_vector_fence_lock(lock_path: Path, deadline: _VectorFenceDeadline | None = None) -> int:
    """Open and lock the vector fence's lock file; return the locked descriptor.

    The holder removes the lock file when it releases the fence, so it leaves
    nothing beside the vector database between fences.  A lock taken on a
    file that no longer has the name protects nothing, so the lock counts only
    once ``lock_path`` is seen to name the locked file.
    """
    for _attempt in range(_VECTOR_FENCE_LOCK_ATTEMPTS):
        if deadline is not None:
            deadline.remaining()
        descriptor = _open_vector_fence_lock(lock_path)
        try:
            if deadline is None:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            else:
                while True:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        sleep(min(deadline.remaining(), _VECTOR_FENCE_POLL_SECONDS))
                        deadline.remaining()
                    else:
                        break
            if _names_open_file(lock_path, descriptor):
                return descriptor
        except BaseException:
            os.close(descriptor)
            raise
        os.close(descriptor)
    raise OSError(f"vector index lock {lock_path.name!r} kept changing while it was being taken")


def _release_vector_fence_lock(lock_path: Path, descriptor: int) -> None:
    """Remove the lock file while it is still held and still ours, then release it."""
    try:
        if _names_open_file(lock_path, descriptor):
            os.unlink(lock_path)
    except OSError:
        # A lock file left behind is harmless: the next fence reuses it.
        logger.debug("Could not remove the vector index lock file.", exc_info=True)
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


class RagIndexWorker(_LocalModelHost):

    # Workers may be constructed independently for the same vector index.  A
    # source's terminal generation check and its vector mutation must therefore
    # share a fence instead of relying on an individual worker's state lock.
    # Weak values: an entry lives while a fence holds its lock, so the table
    # does not keep one lock per vector index ever fenced in this process.
    _vector_fences: weakref.WeakValueDictionary[tuple[str, str | int], Any] = weakref.WeakValueDictionary()
    _vector_fences_lock = threading.Lock()

    def __init__(
        self,
        store: IndexJobStore,
        embedding_provider: LocalEmbeddingProvider,
        *,
        downloader: ModelDownloaderProtocol | None = None,
        vector_index: RagVectorIndex | None = None,
        indexing_timeout_seconds: float | None = None,
        claim_renewal_interval_seconds: float | None = None,
    ) -> None:
        """Build a worker over ``store``.

        ``indexing_timeout_seconds`` is passed to the store's
        ``claim_restartable_jobs`` and also caps the claim heartbeat at a
        quarter of it.  It is a recovery timeout only for a store that
        recovers running rows by age; the canonical ProjectStore adapter
        recovers them by lease and ignores it, so there it only shortens the
        heartbeat.  ``claim_renewal_interval_seconds`` (default 30) is the
        heartbeat interval otherwise.
        """
        if store is None:
            raise TypeError("store must not be None")
        store_methods = (
            "enqueue_job",
            "claim_restartable_jobs",
            "mark_indexing",
            "mark_index_current",
            "mark_stale",
            "mark_fts_only",
            "mark_failed",
            "get_job",
            "status_summary",
            "status_report",
        )
        if not _has_methods(store, *store_methods):
            raise TypeError("store must be an IndexJobStore instance or support enqueue_job")
        if embedding_provider is None:
            raise TypeError("embedding_provider must not be None")
        if not _has_methods(embedding_provider, "embed_document"):
            raise TypeError("embedding_provider must be a LocalEmbeddingProvider instance or support embedding generation")
        _validate_downloader(downloader)
        fence_path = None
        if vector_index is not None:
            vector_methods = (
                "upsert_document",
                "delete_source",
                "search_documents",
                "get_legacy_job_ids",
                "has_stored_vectors",
            )
            if not _has_methods(vector_index, *vector_methods):
                raise TypeError("vector_index must implement RagVectorIndex")
            try:
                fence_path = vector_index.fence_path
            except AttributeError as exc:
                raise TypeError("vector_index.fence_path must be an explicit Path or None") from exc
            if fence_path is not None and not isinstance(fence_path, Path):
                raise TypeError("vector_index.fence_path must be an explicit Path or None")
        _validate_indexing_timeout(indexing_timeout_seconds)
        if claim_renewal_interval_seconds is not None:
            if isinstance(claim_renewal_interval_seconds, bool) or not isinstance(claim_renewal_interval_seconds, (int, float)):
                raise TypeError("claim_renewal_interval_seconds must be a float, integer, or None")
            if claim_renewal_interval_seconds <= 0 or not math.isfinite(claim_renewal_interval_seconds):
                raise ValueError("claim_renewal_interval_seconds must be a positive finite number or None")
        self._store = store
        self._vector_index = vector_index
        self._vector_fence_path = fence_path
        self._indexing_timeout_seconds = indexing_timeout_seconds
        self._claim_renewal_interval_seconds = (
            claim_renewal_interval_seconds if claim_renewal_interval_seconds is not None else 30.0
        )
        self._lock = threading.RLock()
        self._init_local_model(
            embedding_provider,
            downloader=downloader,
        )
        # The worker's own record of its download, read by get_model_state.
        self._is_downloading = False
        self._download_failed = False
        # Keep one queue drainer active without holding the state lock during
        # model download or embedding generation.  Saves must be able to
        # persist and schedule newly stale work while an earlier job runs.
        self._processing_lock = threading.Lock()
        # ``enqueue_job_async`` and the background drainer use this sequence
        # under ``_lock`` to close the last-empty-claim race: a save that lands
        # just as the thread is about to exit must either be seen by that
        # thread or start a replacement drainer.
        self._enqueue_generation = 0
        self._active_thread = None
        # Retry requests made while a drainer is already active must widen
        # that drainer's next pass. Returning the existing thread without
        # retaining these flags silently leaves FTS-only/failed jobs pending.
        self._retry_fts_only_requested = False
        self._retry_failed_requested = False
        # Closing an sqlite-lembed provider is terminal: accepting a new
        # asynchronous enqueue after shutdown begins could start a replacement
        # drainer after ``close`` has joined the previous one, leaving that
        # drainer to use released native resources.
        self._closing = False
        self._closed = False
        self._reconcile_legacy_jobs()

    def _reconcile_legacy_jobs(self) -> None:
        if self._vector_index is None:
            return
        try:
            legacy_job_ids = self._vector_index.get_legacy_job_ids(NOMIC_Q8_MODEL_NAME, NOMIC_DOCUMENT_PREFIX)
        except Exception as exc:
            logger.warning("Failed to retrieve legacy job IDs from vector index: %s", exc)
            legacy_job_ids = []

        for job_id in legacy_job_ids:
            try:
                job = self._store.get_job(job_id)
                if job is not None:
                    if job.status == IndexJobStatus.INDEX_CURRENT:
                        self._store.mark_stale(job_id)
            except Exception as exc:
                logger.warning("Failed to mark legacy job %s stale: %s", job_id, exc)

    def close(self) -> None:
        """Stop active indexing at the next embedding window, then close the provider.

        A job whose embedding the provider stops returns to a resumable state
        with no vector or passage written, and the next worker resumes it; a
        job whose embedding already returned settles as before.  The wait
        below is for that job to settle; with a provider that supports
        ``interrupt`` its embedding part lasts at most one native call,
        otherwise the whole embedding call.
        """
        with self._lock:
            if self._closed:
                return
            if self._closing:
                active_thread = self._active_thread
            else:
                self._closing = True
                active_thread = self._active_thread
        # Set ``_closing`` first: the drainer settles an interrupted job as
        # shutdown, never as an FTS-only or failed result.
        self._interrupt_embedding_provider()

        # sqlite-lembed providers own native resources.  Closing one while its
        # background embedding call is still active can turn a recoverable
        # shutdown into an FTS-only downgrade, so let the current drain reach a
        # durable job state first.  Do not join ourselves when close() is
        # called from an embedding callback.
        if active_thread is threading.current_thread():
            # An embedding provider can request shutdown from one of its own
            # callbacks.  It is not safe to release native sqlite-lembed state
            # until that callback returns and the queue drainer reaches a
            # durable terminal state.
            return
        if active_thread is not None:
            active_thread.join()

        with self._embedding_idle:
            if self._active_thread is active_thread and (
                active_thread is None or not active_thread.is_alive()
            ):
                self._active_thread = None
            # A provider callback may request shutdown itself.  Waiting for
            # that callback here would deadlock; its finally block releases
            # the provider after it returns.
            if threading.get_ident() in self._embedding_call_threads:
                return
            while self._embedding_calls:
                self._embedding_idle.wait()
        with self._lock:
            self._closed = True
            self._closing = False
        self._close_embedding_provider()

    def _closed_error(self) -> RuntimeError:
        return IndexWorkerClosedError("RAG index worker is closed; create a new worker before indexing")

    def _provider_close_due_locked(self) -> bool:
        # The last embedding call to return after close began finishes the
        # shutdown that close deferred to it.
        if self._closing or self._closed:
            self._closed = True
            self._closing = False
            return True
        return False

    def resume_pending(
        self,
        *,
        retry_fts_only: bool = False,
        retry_failed: bool = False,
        limit: int | None = None,
    ) -> list[IndexWorkerResult]:
        _validate_named_retry_flags(retry_fts_only, retry_failed)
        _validate_claim_limit(limit)
        with self._lock:
            if self._closed or (self._closing and threading.current_thread() is not self._active_thread):
                raise IndexWorkerClosedError("RAG index worker is closed; create a new worker before resuming indexing")
        with self._processing_lock:
            if retry_fts_only or retry_failed:
                reset_emb = getattr(self._embedding_provider, "reset_extension_cache", None)
                if callable(reset_emb):
                    reset_emb()
                if self._vector_index is not None:
                    reset_vec = getattr(self._vector_index, "reset_extension_cache", None)
                    if callable(reset_vec):
                        reset_vec()
            results: list[IndexWorkerResult] = []
            jobs = self._claim_restartable_jobs(
                retry_fts_only=retry_fts_only,
                retry_failed=retry_failed,
                limit=limit,
            )
            if jobs:
                logger.info(
                    "Resuming %d %s RAG indexing jobs.",
                    len(jobs),
                    self._resume_scope_label(retry_fts_only=retry_fts_only, retry_failed=retry_failed),
                )
                for job in jobs:
                    results.append(self.index_job(job))
                if logger.isEnabledFor(logging.DEBUG):
                    try:
                        report = self.status_report()
                        logger.debug(
                            "RAG index worker status after resuming jobs: %r",
                            report.to_dict(),
                        )
                    except Exception as exc:
                        logger.warning("Error building RAG index status report: %s", exc)
            # A synchronous resume processes one durable claim.  The async
            # drainer owns the repeated generation check needed to catch work
            # that arrives while it is active; looping here can repeatedly
            # reclaim a stable test/store batch and never return to callers.
            return results

    def resume_pending_async(self, *, retry_fts_only: bool = False, retry_failed: bool = False) -> AsyncIndexingThread:
        _validate_named_retry_flags(retry_fts_only, retry_failed)
        with self._lock:
            if self._closed or self._closing:
                raise IndexWorkerClosedError("RAG index worker is closed; create a new worker before scheduling indexing")
            if self._active_thread is not None and self._active_thread.is_alive():
                expanded_scope = (
                    (retry_fts_only and not self._retry_fts_only_requested)
                    or (retry_failed and not self._retry_failed_requested)
                )
                self._retry_fts_only_requested = self._retry_fts_only_requested or retry_fts_only
                self._retry_failed_requested = self._retry_failed_requested or retry_failed
                if expanded_scope:
                    # Wake the generation loop for a retry request even when
                    # no new document save was enqueued.
                    self._enqueue_generation += 1
                logger.info("RAG indexing is already running in background thread %s.", self._active_thread.name)
                return self._active_thread
            self._retry_fts_only_requested = retry_fts_only
            self._retry_failed_requested = retry_failed
            thread = AsyncIndexingThread(
                target=self._drain_pending_async,
            )
            self._active_thread = thread
            thread.start()
            return thread

    def enqueue_job_async(self, job: IndexJob) -> AsyncIndexingThread:
        if not isinstance(job, IndexJob):
            raise TypeError(f"job must be an IndexJob, got {type(job).__name__}")
        # Serialize persistence with a background thread's final generation
        # check.  Without this, a just-enqueued job can observe a still-alive
        # drainer after its final empty claim and be left pending until a later
        # explicit resume.
        with self._lock:
            if self._closed or self._closing:
                raise IndexWorkerClosedError("RAG index worker is closed; create a new worker before scheduling indexing")
            self._store.enqueue_job(job)
            self._enqueue_generation += 1
            return self.resume_pending_async()

    def _drain_pending_async(self) -> list[IndexWorkerResult]:
        """Drain work enqueued while this background thread is active."""
        results: list[IndexWorkerResult] = []
        observed_generation: int | None = None
        drain_failed = False
        try:
            while True:
                with self._lock:
                    if self._closed or self._closing:
                        if self._active_thread is threading.current_thread():
                            self._active_thread = None
                            self._retry_fts_only_requested = False
                            self._retry_failed_requested = False
                        break
                    observed_generation = self._enqueue_generation
                    retry_fts_only = self._retry_fts_only_requested
                    retry_failed = self._retry_failed_requested
                    # Retry scope is a request for one drain pass, not a
                    # permanent mode.  Leaving either flag set would reclaim
                    # a job that remains FTS-only/failed forever when its
                    # embedding runtime is still unavailable.  A request that
                    # arrives after this snapshot sets the flag again and
                    # advances the generation, so it is preserved for the
                    # following pass.
                    self._retry_fts_only_requested = False
                    self._retry_failed_requested = False
                resume_fn = self.resume_pending
                requeue = getattr(self._store, "requeue_deferred", None)
                if (retry_fts_only or retry_failed) and callable(requeue):
                    # Make every eligible job normally resumable once. Subsequent
                    # one-job claims exclude fresh failures rather than spinning.
                    requeue(retry_fts_only=retry_fts_only, retry_failed=retry_failed)
                batch_results = resume_fn(
                    retry_fts_only=retry_fts_only,
                    retry_failed=retry_failed,
                    limit=1,
                )
                results.extend(batch_results)
                with self._lock:
                    if self._closed or self._closing or (not batch_results and observed_generation == self._enqueue_generation):
                        # Retire this handle while still holding the same lock
                        # that guards enqueue scheduling.  Otherwise an enqueue
                        # can observe this live thread after the final empty
                        # comparison, return it, and leave its job pending when
                        # this thread exits.
                        if self._active_thread is threading.current_thread():
                            self._active_thread = None
                            self._retry_fts_only_requested = False
                            self._retry_failed_requested = False
                        break
            return results
        except BaseException:
            # ``enqueue_job_async`` can persist a job while this drainer is
            # unwinding from an unexpected failure.  The enqueuer necessarily
            # sees this still-live handle, so arrange a successor below rather
            # than leaving its durable job pending until a manual resume.
            drain_failed = True
            raise
        finally:
            # The thread wrapper records exceptions for callers, but worker
            # state must also be terminal after an unexpected drain failure.
            # Otherwise a dead handle remains visible until the next enqueue
            # or shutdown even though no native embedding work is active.
            with self._lock:
                if self._active_thread is threading.current_thread():
                    restart_after_failure = (
                        drain_failed
                        and not self._closed
                        and not self._closing
                        and observed_generation is not None
                        and observed_generation != self._enqueue_generation
                    )
                    if restart_after_failure:
                        successor = AsyncIndexingThread(target=self._drain_pending_async)
                        self._active_thread = successor
                        # Start while holding the scheduling lock so a
                        # concurrent enqueue cannot replace this successor
                        # with a second drainer during the handoff.
                        successor.start()
                    else:
                        self._active_thread = None
                        self._retry_fts_only_requested = False
                        self._retry_failed_requested = False
                should_close_provider = self._closed or self._closing
                if should_close_provider:
                    self._closed = True
                    self._closing = False
            if should_close_provider:
                self._close_embedding_provider()

    def status_summary(self) -> IndexStatusSummary:
        return self._store.status_summary()

    def get_model_state(self) -> ModelState:
        """Return explicit model download/cache state for status reporting."""
        with self._lock:
            if self._is_downloading:
                return ModelState.DOWNLOADING
            if self._download_failed:
                return ModelState.UNAVAILABLE

        get_state = getattr(self._downloader, "get_model_state", None)
        if callable(get_state):
            try:
                downloader_state = get_state(self._manifest)
                if downloader_state != ModelState.MISSING:
                    return downloader_state
            except Exception:
                pass

        if self.is_model_cached():
            return ModelState.READY

        return ModelState.MISSING

    def status_report(self) -> IndexStatusReport:
        report = self._store.status_report()
        if report.has_indexing_work:
            model_state = self.get_model_state()
            if model_state != ModelState.READY:
                if model_state == ModelState.DOWNLOADING:
                    model_condition = "downloading"
                elif model_state == ModelState.UNAVAILABLE:
                    model_condition = "unavailable"
                else:
                    model_condition = "missing"
                sources = report.indexing_work_sources
                download_warning = (
                    f"Embedding model {model_condition}; using FTS-only retrieval for "
                    f"{sources} source{'s' if sources != 1 else ''}."
                )
                warning = f"{report.warning} {download_warning}".strip() if report.warning else download_warning
                return replace(report, warning=warning)
        return report

    def _claim_restartable_jobs(
        self,
        *,
        retry_fts_only: bool,
        retry_failed: bool = False,
        limit: int | None = None,
    ) -> list[IndexJob]:
        return self._store.claim_restartable_jobs(
            include_fts_only=retry_fts_only,
            include_failed=retry_failed,
            indexing_timeout_seconds=self._indexing_timeout_seconds,
            limit=limit,
        )

    @staticmethod
    def _resume_scope_label(*, retry_fts_only: bool, retry_failed: bool) -> str:
        scopes = ["pending/stale/abandoned"]
        if retry_fts_only:
            scopes.append("FTS-only")
        if retry_failed:
            scopes.append("failed")
        return "/".join(scopes)

    @staticmethod
    def _is_current_claim(latest_job: IndexJob | None, claimed_job: IndexJob) -> bool:
        """Return whether a durable job still belongs to this worker attempt."""
        if latest_job is None or latest_job.status != IndexJobStatus.INDEXING:
            return False
        if claimed_job.claim_revision is not None or latest_job.claim_revision is not None:
            return latest_job.claim_revision == claimed_job.claim_revision
        if latest_job.enqueue_generation is not None or claimed_job.enqueue_generation is not None:
            return latest_job.enqueue_generation == claimed_job.enqueue_generation
        # The legacy test store has no durable generation marker. Its complete
        # payload still identifies an input generation for this guard.
        return (
            latest_job.source_id == claimed_job.source_id
            and latest_job.text == claimed_job.text
            and latest_job.document_id == claimed_job.document_id
            and latest_job.document_version_id == claimed_job.document_version_id
            and latest_job.block_ids == claimed_job.block_ids
        )

    def _preserve_reenqueued_job(self, claimed_job: IndexJob) -> IndexWorkerResult | None:
        latest_job = self._store.get_job(claimed_job.job_id)
        if self._is_current_claim(latest_job, claimed_job):
            return None
        if latest_job is None:
            logger.warning("RAG index job %s disappeared before its result was recorded.", claimed_job.job_id)
            return IndexWorkerResult(claimed_job.job_id, IndexJobStatus.STALE)
        logger.info(
            "RAG index job %s was re-enqueued while embedding; preserving newer %s state.",
            claimed_job.job_id,
            latest_job.status.value,
        )
        return IndexWorkerResult(claimed_job.job_id, latest_job.status)

    def _preserve_or_reclaim_job(
        self, claimed_job: IndexJob, fallback_status: IndexJobStatus = IndexJobStatus.STALE
    ) -> IndexWorkerResult:
        """Preserve a newer generation if re-enqueued, or safely return an expired same-generation claim to a resumable state."""
        latest_job = self._store.get_job(claimed_job.job_id)
        if latest_job is None:
            logger.warning(
                "RAG index job %s disappeared before its result was recorded.",
                claimed_job.job_id,
            )
            return IndexWorkerResult(claimed_job.job_id, IndexJobStatus.STALE)
        if latest_job.status != IndexJobStatus.INDEXING:
            logger.info(
                "RAG index job %s was re-enqueued while embedding; preserving newer %s state.",
                claimed_job.job_id,
                latest_job.status.value,
            )
            return IndexWorkerResult(claimed_job.job_id, latest_job.status)
        if (
            claimed_job.enqueue_generation is not None
            and latest_job.enqueue_generation is not None
            and latest_job.enqueue_generation != claimed_job.enqueue_generation
        ) or (
            claimed_job.document_version_id is not None
            and latest_job.document_version_id is not None
            and latest_job.document_version_id != claimed_job.document_version_id
        ) or (
            claimed_job.source_id != latest_job.source_id
            or claimed_job.text != latest_job.text
            or claimed_job.block_ids != latest_job.block_ids
        ):
            logger.info(
                "RAG index job %s was re-enqueued with new content while embedding; preserving newer %s state.",
                claimed_job.job_id,
                latest_job.status.value,
            )
            return IndexWorkerResult(claimed_job.job_id, latest_job.status)
        logger.info(
            "RAG index job %s claim expired or was lost for current generation; returning to resumable state.",
            claimed_job.job_id,
        )
        reclaim_claim = getattr(self._store, "reclaim_expired_claim", None)
        if callable(reclaim_claim) and claimed_job.claim_revision is not None:
            try:
                if not reclaim_claim(claimed_job):
                    fresh_job = self._store.get_job(claimed_job.job_id)
                    if fresh_job is not None:
                        logger.info(
                            "RAG index job %s claim changed during stale transition; preserving newer %s state.",
                            claimed_job.job_id,
                            fresh_job.status.value,
                        )
                        return IndexWorkerResult(claimed_job.job_id, fresh_job.status)
            except Exception as exc:
                logger.warning(
                    "Failed to transition expired same-generation job %s back to stale: %s",
                    claimed_job.job_id,
                    exc,
                )
        else:
            try:
                self._store.mark_stale(claimed_job.job_id)
            except Exception as exc:
                logger.warning(
                    "Failed to transition expired same-generation job %s back to stale: %s",
                    claimed_job.job_id,
                    exc,
                )
        return IndexWorkerResult(claimed_job.job_id, fallback_status)

    def _publish_terminal_result(
        self, job: IndexJob, status: IndexJobStatus, error: str | None = None
    ) -> bool:
        """Publish a terminal state, respecting a canonical queue claim when present."""
        complete_claim = getattr(self._store, "complete_claim", None)
        # Canonical queue claims fence every worker outcome. Although RAG's
        # FTS-only and failed outcomes remain canonically resumable as
        # ``stale``/``interrupted``, an older worker must not attach deferred
        # metadata to a document generation refreshed after its final check.
        if callable(complete_claim) and (
            status == IndexJobStatus.INDEX_CURRENT or job.claim_revision is not None
        ):
            return bool(complete_claim(job, status, error))
        if status == IndexJobStatus.INDEX_CURRENT:
            self._store.mark_index_current(job.job_id)
        elif status == IndexJobStatus.FTS_ONLY:
            assert error is not None
            self._store.mark_fts_only(job.job_id, error)
        elif status == IndexJobStatus.FAILED:
            assert error is not None
            self._store.mark_failed(job.job_id, error)
        else:
            raise ValueError("status must be terminal")
        return True

    @contextlib.contextmanager
    def _vector_generation_fence(self, job: IndexJob | None = None) -> Iterator[None]:
        """Return the shared terminal-mutation fence for this vector index across processes and threads."""
        assert self._vector_index is not None
        deadline = None
        if job is not None and job.claim_revision is not None:
            get_deadline = getattr(self._store, "get_claim_deadline", None)
            expires_at = get_deadline(job) if callable(get_deadline) else None
            if expires_at is None:
                raise _VectorFenceClaimUnavailable
            deadline = _VectorFenceDeadline(expires_at)
        # A SQLite adapter's identity is not its Python object: independently
        # constructed adapters may point at the same persistent index. Fence
        # them by the canonical database path with both cross-process file locks
        # and in-process thread locks so a stale worker cannot overwrite or delete
        # a newer generation through a different worker process or adapter instance.
        fence_path = self._vector_fence_path
        lock_path = None
        if fence_path is None:
            vector_index_key: tuple[str, str | int] = ("object", id(self._vector_index))
        else:
            resolved_path = fence_path.resolve()
            lock_path = resolved_path.parent / f".{resolved_path.name}.lock"
            vector_index_key = ("db-path", str(resolved_path))

        with self._vector_fences_lock:
            thread_lock = self._vector_fences.setdefault(vector_index_key, threading.RLock())

        if deadline is None:
            thread_lock.acquire()
        else:
            while not thread_lock.acquire(timeout=min(deadline.remaining(), _VECTOR_FENCE_POLL_SECONDS)):
                pass
        try:
            if deadline is not None:
                deadline.remaining()
            if lock_path is None:
                yield
            else:
                if fcntl is None:
                    # POSIX only, like the release; the caller reports the
                    # job failed instead of mutating vectors unfenced.
                    raise OSError("the vector index fence needs POSIX file locks")

                held_locks = getattr(_VECTOR_FENCE_CONTEXT, "held_locks", set())
                lock_key = str(lock_path)
                if lock_key in held_locks:
                    yield
                    return

                lock_path.parent.mkdir(parents=True, exist_ok=True)
                lock_descriptor = _acquire_vector_fence_lock(lock_path, deadline)
                try:
                    held_locks.add(lock_key)
                    _VECTOR_FENCE_CONTEXT.held_locks = held_locks
                    if deadline is not None:
                        deadline.remaining()
                    yield
                finally:
                    held_locks.discard(lock_key)
                    _release_vector_fence_lock(lock_path, lock_descriptor)
        finally:
            thread_lock.release()

    def _defer_vector_fence_claim(self, job: IndexJob) -> IndexWorkerResult:
        """Defer a still-owned claim or leave recovery of a lost claim to the queue."""
        defer_claim = getattr(self._store, "defer_claim", None)
        if callable(defer_claim) and defer_claim(job):
            logger.info("RAG index job %s deferred after waiting for the vector fence.", job.job_id)
            return IndexWorkerResult(job.job_id, IndexJobStatus.STALE)
        latest_job = self._store.get_job(job.job_id)
        return IndexWorkerResult(job.job_id, latest_job.status if latest_job else IndexJobStatus.STALE)

    def _renew_job_claim(self, job: IndexJob) -> IndexJob | None:
        """Renew the durable claim for a long-running indexing job if supported by the store."""
        if job.claim_revision is None:
            return job
        # Claim revisions come only from the canonical adapter, which renews
        # them through renew_claim.
        renew_claim = getattr(self._store, "renew_claim", None)
        if callable(renew_claim):
            return renew_claim(job)
        return job

    def _complete_non_indexable_job(self, job: IndexJob) -> IndexWorkerResult:
        """Retire any prior vector and make a blank source durably current if vector index is available, else degrade to FTS_ONLY."""
        if self._vector_index is None:
            preserved = self._preserve_reenqueued_job(job)
            if preserved is not None:
                return preserved
            warning = (
                "Vector index persistence is unavailable; prior vector removal "
                "unconfirmed for blank source."
            )
            if not self._publish_terminal_result(job, IndexJobStatus.FTS_ONLY, warning):
                return self._preserve_or_reclaim_job(job)
            logger.warning(
                "RAG index job %s has no indexable content, but vector index persistence "
                "is unavailable to confirm vector removal; degraded to FTS_ONLY.",
                job.job_id,
            )
            return IndexWorkerResult(job.job_id, IndexJobStatus.FTS_ONLY, warning)
        else:
            with self._vector_generation_fence(job):
                preserved = self._preserve_reenqueued_job(job)
                if preserved is not None:
                    return preserved
                self._vector_index.delete_source(job.source_id)
                preserved = self._preserve_reenqueued_job(job)
                if preserved is not None:
                    return preserved
                if not self._publish_terminal_result(job, IndexJobStatus.INDEX_CURRENT):
                    return self._preserve_or_reclaim_job(job)
        logger.info(
            "RAG index job %s has no indexable content; stale vectors were retired.",
            job.job_id,
        )
        return IndexWorkerResult(job.job_id, IndexJobStatus.INDEX_CURRENT)

    def _publish_failure(self, job: IndexJob, status: IndexJobStatus, message: str) -> IndexWorkerResult:
        """Retire the source's vectors and publish a deferred outcome for a failed job.

        The vector fence orders the generation check, the vector removal and
        the status write against other workers.  When the fence itself cannot
        be entered (its lock cannot be opened or taken), entering it again
        here used to raise out of ``index_job`` and end the drainer, leaving
        the job claimed until its lease expired and the indicator at
        Indexing.  Vectors are then left untouched, and the job is published
        as failed through the claim fence alone: failed is never retried
        automatically, it keeps the project from reading as Index Current,
        and its message says why.
        """
        context = "FTS-only downgrade" if status == IndexJobStatus.FTS_ONLY else "error fallback"
        if self._vector_index is not None:
            fence_entered = False
            try:
                with self._vector_generation_fence(job):
                    fence_entered = True
                    preserved = self._preserve_reenqueued_job(job)
                    if preserved is not None:
                        return preserved
                    try:
                        self._vector_index.delete_source(job.source_id)
                    except Exception as delete_exc:
                        logger.error(
                            "Failed to remove stale RAG vectors for RAG index job %s during %s (%s).",
                            job.job_id,
                            context,
                            type(delete_exc).__name__,
                        )
                    return self._publish_failure_status(job, status, message)
            except _VectorFenceClaimUnavailable:
                return self._defer_vector_fence_claim(job)
            except Exception as fence_exc:
                if fence_entered:
                    raise
                logger.error(
                    "The vector index fence could not be entered for RAG index job %s during %s (%s).",
                    job.job_id,
                    context,
                    type(fence_exc).__name__,
                )
                status = IndexJobStatus.FAILED
                message = (
                    f"The vector index could not be locked for {job.source_id}, so its earlier "
                    f"vectors were not retired ({fence_exc}). {message}"
                )
        return self._publish_failure_status(job, status, message)

    def _publish_failure_status(self, job: IndexJob, status: IndexJobStatus, message: str) -> IndexWorkerResult:
        preserved = self._preserve_reenqueued_job(job)
        if preserved is not None:
            return preserved
        try:
            if not self._publish_terminal_result(job, status, message):
                return self._preserve_or_reclaim_job(job)
        except Exception as publish_exc:
            logger.error(
                "Secondary failure during %s for RAG index job %s (%s).",
                "FTS-only fallback" if status == IndexJobStatus.FTS_ONLY else "error fallback",
                job.job_id,
                type(publish_exc).__name__,
            )
            return self._preserve_or_reclaim_job(job, IndexJobStatus.INDEXING)
        return IndexWorkerResult(job.job_id, status, message)

    def index_job(self, job: IndexJob) -> IndexWorkerResult:
        if not isinstance(job, IndexJob):
            raise TypeError(f"job must be an IndexJob, got {type(job).__name__}")
        with self._lock:
            if self._closed or (self._closing and threading.current_thread() is not self._active_thread):
                raise IndexWorkerClosedError("RAG index worker is closed; create a new worker before indexing")
        # A canonical project-store claim is already durable ``running`` work.
        # Re-marking it as indexing would clear the claim lease and replace the
        # revision token that fences terminal publication.  Legacy stores have
        # no claim token, so retain their explicit pending -> indexing
        # transition before loading their latest durable payload.
        if job.claim_revision is None:
            self._store.mark_indexing(job.job_id)
            current_job = self._store.get_job(job.job_id)
            if current_job is not None:
                if isinstance(current_job, IndexJob):
                    job = replace(current_job, claim_revision=None)
                else:
                    job = current_job
        else:
            renewed = self._renew_job_claim(job)
            if renewed is None:
                return self._preserve_or_reclaim_job(job)
            job = renewed

        heartbeat_interval = self._claim_renewal_interval_seconds
        if self._indexing_timeout_seconds is not None:
            heartbeat_interval = min(heartbeat_interval, max(0.01, self._indexing_timeout_seconds / 4))

        with _ClaimHeartbeat(self, job, interval=heartbeat_interval) as heartbeat:
            try:
                if not job.text or not job.text.strip():
                    heartbeat.stop()
                    job = heartbeat.get_current_job()
                    if heartbeat.claim_lost:
                        return self._preserve_or_reclaim_job(job)
                    return self._complete_non_indexable_job(job)
                if self._vector_index is None:
                    raise RuntimeError("vector index persistence is unavailable")
                manifest = self._manifest
                renewed = heartbeat.renew_now()
                if renewed is None:
                    return self._preserve_or_reclaim_job(heartbeat.get_current_job())
                job = renewed
                with self._lock:
                    self._is_downloading = True
                    self._download_failed = False
                try:
                    model_path = self._downloader.download_model(manifest)
                    if not self._model_path_verified(model_path):
                        raise ModelDownloadError("Downloaded model SHA-256 verification failed.")
                except Exception:
                    with self._lock:
                        self._is_downloading = False
                        self._download_failed = True
                    raise
                else:
                    with self._lock:
                        self._is_downloading = False
                        self._download_failed = False
                renewed = heartbeat.renew_now()
                if renewed is None:
                    return self._preserve_or_reclaim_job(heartbeat.get_current_job())
                job = renewed
                self._begin_embedding_call()
                try:
                    embedding = _coerce_provider_embedding(
                        self._embedding_provider.embed_document(
                            prefix_document_text(job.text),
                            model_path=str(model_path),
                        ),
                        kind="document",
                    )
                finally:
                    self._finish_embedding_call()
                renewed = heartbeat.renew_now()
                if renewed is None:
                    return self._preserve_or_reclaim_job(heartbeat.get_current_job())
                job = renewed

                # Stop heartbeat before terminal vector write and publication to prevent race on revision
                heartbeat.stop()
                job = heartbeat.get_current_job()
                if heartbeat.claim_lost:
                    return self._preserve_or_reclaim_job(job)

                # Serialize the durable generation check, vector write, and
                # terminal status update across workers sharing this index.
                with self._vector_generation_fence(job):
                    preserved = self._preserve_reenqueued_job(job)
                    if preserved is not None:
                        return preserved
                    from exegesis_engine.retrieval.rag.vector_records import RagVectorRecord
                    persisted = self._vector_index.upsert_document(
                        RagVectorRecord(
                            job_id=job.job_id,
                            source_id=job.source_id,
                            embedding=embedding,
                            model_name=manifest.model_name,
                        )
                    )
                    if not persisted:
                        raise RuntimeError("vector index did not confirm persistent upsert")
                    preserved = self._preserve_reenqueued_job(job)
                    if preserved is not None:
                        self._vector_index.delete_source(job.source_id)
                        return preserved
                    if not self._publish_terminal_result(job, IndexJobStatus.INDEX_CURRENT):
                        self._vector_index.delete_source(job.source_id)
                        return self._preserve_or_reclaim_job(job)
                    logger.info(
                        "Successfully generated embedding and indexed RAG document for job %s using model %s.",
                        job.job_id,
                        manifest.model_name,
                    )
                    return IndexWorkerResult(job.job_id, IndexJobStatus.INDEX_CURRENT)
            except _VectorFenceClaimUnavailable:
                return self._defer_vector_fence_claim(job)
            except Exception as exc:
                return self._finish_failed_job(heartbeat, exc)

    def _finish_failed_job(self, heartbeat: _ClaimHeartbeat, exc: Exception) -> IndexWorkerResult:
        """Settle a job whose indexing raised: requeue on shutdown, else publish FTS-only or failed."""
        heartbeat.stop()
        job = heartbeat.get_current_job()
        if heartbeat.claim_lost:
            return self._preserve_or_reclaim_job(job)

        with self._lock:
            is_shutdown = self._closed or self._closing
        # Shutdown is known from the worker's state and the exception
        # type, never from message text: an OS or path message that
        # happened to say "shutdown" would otherwise requeue the job
        # on every drain pass.
        is_shutdown = is_shutdown or isinstance(exc, (IndexWorkerClosedError, InterruptedError))

        if is_shutdown:
            logger.info(
                "RAG indexing for job %s was interrupted by worker shutdown (%s); returning to resumable state.",
                job.job_id,
                type(exc).__name__,
            )
            return self._preserve_or_reclaim_job(job)

        if isinstance(exc, _FTS_ONLY_ERRORS):
            warning = f"Embeddings unavailable; using FTS-only retrieval for {job.source_id}: {exc}"
            # The warning names the source and the error; it is the job's
            # stored error, which the store redacts.  The log line names
            # neither: a host may write logs where source names and local
            # paths must not go.
            logger.warning(
                "Embeddings unavailable for RAG index job %s (%s); using FTS-only retrieval.",
                job.job_id,
                type(exc).__name__,
            )
            return self._publish_failure(job, IndexJobStatus.FTS_ONLY, warning)

        error_msg = f"Unexpected error during indexing for {job.source_id}: {exc}"
        # As above: the message is the job's stored error, which the store
        # redacts.  The log line carries no traceback either, since the
        # traceback ends with the same exception text.
        logger.error(
            "Unexpected error during RAG index job %s (%s); it is reported as failed.",
            job.job_id,
            type(exc).__name__,
        )
        return self._publish_failure(job, IndexJobStatus.FAILED, error_msg)
