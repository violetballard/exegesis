"""Local-only RAG indexing primitives for the M5A trust substrate."""

from exegesis_engine.rag.downloader import ModelDownloadError, ModelDownloader, ModelState, default_app_support_dir
from exegesis_engine.rag.embeddings import SqliteLembedEmbeddingProvider
from exegesis_engine.rag.index_status import (
    IndexJob,
    IndexJobStatus,
    IndexStatusReport,
    IndexStatusSummary,
    IndexWorkerResult,
    summarize_index_status,
)
from exegesis_engine.rag.index_worker import (
    AsyncIndexingThread,
    QueryEmbeddingResult,
    ProjectStoreIndexJobStore,
    RagIndexWorker,
    RagQueryEmbeddingPreparer,
    prefix_document_text,
    prefix_query_text,
)
from exegesis_engine.rag.manifest import (
    EXEGESIS_R2_MODEL_BASE_URL,
    NOMIC_DOCUMENT_PREFIX,
    NOMIC_EMBEDDING_DIMENSION,
    NOMIC_Q8_MODEL_NAME,
    NOMIC_Q8_SHA256,
    NOMIC_QUERY_PREFIX,
    ModelManifest,
    default_model_manifest,
)

__all__ = [
    "EXEGESIS_R2_MODEL_BASE_URL",
    "AsyncIndexingThread",
    "IndexJob",
    "IndexJobStatus",
    "IndexStatusReport",
    "IndexStatusSummary",
    "IndexWorkerResult",
    "ModelDownloadError",
    "ModelDownloader",
    "ModelManifest",
    "ModelState",
    "NOMIC_DOCUMENT_PREFIX",
    "NOMIC_EMBEDDING_DIMENSION",
    "NOMIC_Q8_MODEL_NAME",
    "NOMIC_Q8_SHA256",
    "NOMIC_QUERY_PREFIX",
    "QueryEmbeddingResult",
    "ProjectStoreIndexJobStore",
    "RagIndexWorker",
    "RagQueryEmbeddingPreparer",
    "SqliteLembedEmbeddingProvider",
    "default_app_support_dir",
    "default_model_manifest",
    "prefix_document_text",
    "prefix_query_text",
    "summarize_index_status",
]
