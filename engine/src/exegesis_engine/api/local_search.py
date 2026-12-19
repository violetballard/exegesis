"""Local search runtime for clients: the verified Nomic model download and project indexing.

Clients build local search on this module rather than importing the RAG,
passage-cache and vector-index internals under ``exegesis_engine.rag`` and
``exegesis_engine.retrieval`` directly.
"""
from __future__ import annotations

from pathlib import Path

from exegesis_engine.rag.downloader import ModelDownloader, ModelDownloadError
from exegesis_engine.rag.manifest import NOMIC_Q8_MODEL_BYTES, default_model_manifest
from exegesis_engine.rag.partial_download import DownloadCancelled

__all__ = [
    "NOMIC_Q8_MODEL_BYTES",
    "CachedModelOnlyDownloader",
    "DownloadCancelled",
    "LocalSearchIndexRuntime",
    "ModelDownloadError",
    "ModelDownloader",
    "default_model_manifest",
]


class CachedModelOnlyDownloader(ModelDownloader):
    """Use only an already verified cached model; never start a download."""

    def download_model(self, manifest, **kwargs):
        if self.is_model_cached(manifest):
            return self.get_model_path(manifest)
        raise ModelDownloadError("Download the fixed Nomic model from Local Search settings.")


class LocalSearchIndexRuntime:
    """Async semantic indexing for one open project store.

    Construction reconciles the index job queue with the project's documents,
    prunes passage-cache rows for texts that are no longer sources, and marks
    current jobs stale when an active document's cached passages no longer
    validate, so the worker re-indexes them.
    """

    def __init__(self, project_store, cache_dir: Path):
        from exegesis_engine.rag.embeddings import SqliteLembedEmbeddingProvider
        from exegesis_engine.rag.index_worker import IndexJobStatus, ProjectStoreIndexJobStore, RagIndexWorker
        from exegesis_engine.retrieval.rag.trust_vector_index import TrustStoreVectorIndex
        from exegesis_engine.retrieval.semantic_passages import (
            passage_cache_key,
            prune_passages,
            validated_passages,
        )
        self.store = project_store
        self.jobs = ProjectStoreIndexJobStore(project_store.db)
        self.jobs.reconcile_missing_document_jobs()
        jobs = self.jobs.list_jobs()
        prune_passages(project_store.db, (job.text for job in jobs))
        current = [(passage_cache_key(job.text), job) for job in jobs
                   if job.status == IndexJobStatus.INDEX_CURRENT and job.text.strip()]
        text_by_key = {key: job.text for key, job in current}
        # Verify each decoded row against one store snapshot, retaining only keys.
        verified = {
            key for key, value in project_store.db.iter_project_metadata_many(text_by_key)
            if validated_passages(text_by_key[key], value)
        }
        for key, job in current:
            if key not in verified and project_store.db.get_document_deletion_state(job.source_id) == "active":
                self.jobs.mark_stale(job.job_id)
        self.vectors = TrustStoreVectorIndex(project_store.db)
        self.downloader = CachedModelOnlyDownloader(cache_dir)
        self.worker = RagIndexWorker(self.jobs, SqliteLembedEmbeddingProvider(
            document_passage_sink=self._store_passages),
            downloader=self.downloader, vector_index=self.vectors)
        self.thread = None

    def _store_passages(self, text, windows) -> None:
        from exegesis_engine.retrieval.semantic_passages import prune_passages, store_passages
        store_passages(self.store.db, text, windows)
        # A re-indexed document's earlier text is no longer a source: drop its windows.
        prune_passages(self.store.db, [text, *(job.text for job in self.jobs.list_jobs())])

    def attach_retrieval(self, retrieval, *, developer_model_override: Path | None = None) -> None:
        from exegesis_engine.rag.embeddings import SqliteLembedEmbeddingProvider
        from exegesis_engine.rag.index_worker import RagQueryEmbeddingPreparer
        strategy = retrieval.vector_strategy
        strategy.index_runtime = self
        strategy.query_preparer = RagQueryEmbeddingPreparer(
            SqliteLembedEmbeddingProvider(), downloader=self.downloader,
            developer_model_override=developer_model_override)

    def resume(self, *, retry: bool = False) -> None:
        if self.thread is not None and self.thread.is_alive() and not retry:
            return
        self.thread = self.worker.resume_pending_async(retry_fts_only=retry, retry_failed=retry)

    def status(self):
        return self.worker.status_report()

    def close(self) -> None:
        self.worker.close()
