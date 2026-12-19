"""Query embedding preparation for hybrid retrieval.

``RagQueryEmbeddingPreparer`` embeds a search query with the pinned local
model, never downloading it, and keeps a small bounded cache of recent query
vectors.  ``index_worker`` re-exports both public names.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from .downloader import ModelDownloadError
from .local_model import (
    LocalQueryEmbeddingProvider,
    ModelDownloaderProtocol,
    _coerce_provider_embedding,
    _has_methods,
    _LocalModelHost,
    _validate_embedding_dimension,
    _validate_downloader,
    prefix_query_text,
)
from .model_verification import open_verified_private_model

logger = logging.getLogger(__name__)

_QUERY_CACHE_MAX_ENTRIES = 8
_QUERY_CACHE_MAX_KEY_CHARS = 4096


@dataclass(frozen=True)
class QueryEmbeddingResult:
    embedding: tuple[float, ...] | None
    warning: str | None = None

    def __post_init__(self) -> None:
        if self.embedding is not None:
            if not isinstance(self.embedding, (tuple, list)):
                raise TypeError(f"embedding must be a tuple or list, got {type(self.embedding).__name__}")
            if not all(isinstance(val, (int, float)) and not isinstance(val, bool) for val in self.embedding):
                raise TypeError("embedding must contain only numeric values")
            if not all(math.isfinite(value) for value in self.embedding):
                raise ValueError("embedding must contain finite values")
            _validate_embedding_dimension(self.embedding, kind="query")
        if self.warning is not None and not isinstance(self.warning, str):
            raise TypeError(f"warning must be a string, got {type(self.warning).__name__}")

    @property
    def is_available(self) -> bool:
        return self.embedding is not None


class RagQueryEmbeddingPreparer(_LocalModelHost):
    def __init__(
        self,
        embedding_provider: LocalQueryEmbeddingProvider,
        *,
        downloader: ModelDownloaderProtocol | None = None,
        developer_model_override: Path | None = None,
    ) -> None:
        if embedding_provider is None:
            raise TypeError("embedding_provider must not be None")
        if not _has_methods(embedding_provider, "embed_query"):
            raise TypeError(
                "embedding_provider must be a LocalQueryEmbeddingProvider instance "
                "or support query embedding generation"
            )
        # Query preparation shares the pinned local-model contract with
        # document indexing, so the two cannot diverge on what they accept.
        _validate_downloader(downloader)
        self._lock = threading.Lock()
        self._init_local_model(
            embedding_provider,
            downloader=downloader,
        )
        self._developer_model_override = developer_model_override
        # sqlite-lembed model calls are expensive.  Keep a separate lock from
        # the state lock so simultaneous requests for the same uncached query
        # can reuse the first result without holding lifecycle state hostage.
        self._query_generation_lock = threading.Lock()
        # Retain a bounded working set because retrieval commonly alternates
        # between a few recent queries.
        self._query_cache: OrderedDict[str, QueryEmbeddingResult] = OrderedDict()
        self._cache_generation = 0
        self._closed = False

    def clear_cache(self) -> None:
        """Clear the cached query embedding."""
        with self._lock:
            self._query_cache.clear()
            # A query can be generating outside the state lock.  Prevent that
            # older operation from restoring an explicitly invalidated result.
            self._cache_generation += 1

    def _remember_query_locked(
        self,
        query: str,
        result: QueryEmbeddingResult,
        *,
        cache_generation: int | None = None,
    ) -> bool:
        """Store a result while holding ``_lock``, respecting invalidation."""
        if cache_generation is not None and self._cache_generation != cache_generation:
            return False
        # Query text can contain confidential project material.  Keep the
        # bounded cache useful for normal interactive searches without making
        # it a durable in-process copy of an arbitrarily large query.
        if len(query) > _QUERY_CACHE_MAX_KEY_CHARS:
            return False
        self._query_cache[query] = result
        self._query_cache.move_to_end(query)
        while len(self._query_cache) > _QUERY_CACHE_MAX_ENTRIES:
            self._query_cache.popitem(last=False)
        return True

    def close(self) -> None:
        """Close the provider only after in-flight native calls have returned."""
        with self._embedding_idle:
            if self._closed:
                return
            self._closed = True
            self._query_cache.clear()
            # A provider callback may itself request shutdown.  It must return
            # before its native resource can be released, otherwise waiting
            # here would deadlock.
            if threading.get_ident() in self._embedding_call_threads:
                return
            while self._embedding_calls:
                self._embedding_idle.wait()
        self._close_embedding_provider()

    def _closed_error(self) -> RuntimeError:
        return RuntimeError("query embedding provider is closed")

    def _provider_close_due_locked(self) -> bool:
        return self._closed

    def _query_model_path(self) -> Path:
        model_path = self._downloader.get_model_path(self._manifest)
        if self._model_path_verified(model_path):
            return model_path

        override = self._developer_model_override
        if override is not None and override.name == self._manifest.model_name:
            try:
                descriptor = open_verified_private_model(override, self._manifest.sha256)
            except ValueError:
                pass
            else:
                os.close(descriptor)
                return override
        raise ModelDownloadError("Model is not available locally; query embedding generation cannot download the model.")

    def prepare_query(self, query: str) -> QueryEmbeddingResult:
        if not isinstance(query, str):
            raise TypeError(f"query must be a string, got {type(query).__name__}")
        # Match IndexJob's text boundary before touching cache, manifest, or
        # sqlite-lembed. SQLite parameters and the native embedding extension
        # both reject NUL-bearing text; failing here keeps malformed search
        # input from being mistaken for a transient embedding outage.
        if "\x00" in query:
            raise ValueError("query cannot contain null bytes")

        with self._lock:
            if self._closed:
                warning = "Embeddings unavailable; using FTS-only retrieval for query: query embedding provider is closed"
                logger.warning(warning)
                return QueryEmbeddingResult(None, warning)
            cached = self._query_cache.get(query)
            if cached is not None:
                self._query_cache.move_to_end(query)
                logger.info("Retrieved query embedding from cache.")
                return cached

        if not query or not query.strip():
            warning = "Embeddings unavailable; using FTS-only retrieval for query: query text is empty or only whitespace"
            logger.warning(warning)
            res = QueryEmbeddingResult(None, warning)
            with self._lock:
                self._remember_query_locked(query, res)
            return res

        # A cache miss is observed before native work begins.  Recheck inside
        # this gate because another caller may complete the same query while
        # this caller is waiting.  This keeps the query path non-downloading
        # while avoiding duplicate local sqlite-lembed/GPU invocations.
        with self._query_generation_lock:
            with self._lock:
                if self._closed:
                    warning = "Embeddings unavailable; using FTS-only retrieval for query: query embedding provider is closed"
                    logger.warning(warning)
                    return QueryEmbeddingResult(None, warning)
                cached = self._query_cache.get(query)
                if cached is not None:
                    self._query_cache.move_to_end(query)
                    logger.info("Retrieved query embedding from cache.")
                    return cached
                cache_generation = self._cache_generation
            try:
                model_path = self._query_model_path()
                self._begin_embedding_call()
                try:
                    embedding = _coerce_provider_embedding(
                        self._embedding_provider.embed_query(
                            prefix_query_text(query),
                            model_path=str(model_path),
                        ),
                        kind="query",
                    )
                finally:
                    self._finish_embedding_call()
            except (ModelDownloadError, OSError, RuntimeError, ValueError) as exc:
                warning = f"Embeddings unavailable; using FTS-only retrieval for query: {exc}"
                logger.warning(warning)
                return QueryEmbeddingResult(None, warning)
            except Exception as exc:
                warning = f"Embeddings unavailable; using FTS-only retrieval for query: unexpected error: {exc}"
                logger.error(warning, exc_info=True)
                return QueryEmbeddingResult(None, warning)

            res = QueryEmbeddingResult(embedding)
            with self._lock:
                # ``close`` may run while a native sqlite-lembed query is in
                # flight.  Do not publish or cache a vector after the provider
                # has been released: callers must receive the same explicit
                # FTS-only state as a query that starts after shutdown.
                if self._closed:
                    warning = "Embeddings unavailable; using FTS-only retrieval for query: query embedding provider is closed"
                    logger.warning(warning)
                    return QueryEmbeddingResult(None, warning)
                self._remember_query_locked(query, res, cache_generation=cache_generation)
            return res
