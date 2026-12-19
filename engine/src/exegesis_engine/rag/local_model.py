"""The local model and provider guard shared by the index worker and the query preparer.

``_LocalModelHost`` owns the pinned-model state (downloader, manifest and
cache verification) and the native provider's call counter and
one-time close.  The provider and downloader protocols, the Nomic prefixes and
the embedding checks both subclasses use live here too.  Every model-file
check of the worker and the preparer goes through ``_verify_model_path`` as
imported here.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Protocol, Self

from .downloader import ModelDownloader, ModelState
from .manifest import (
    NOMIC_DOCUMENT_PREFIX,
    NOMIC_EMBEDDING_DIMENSION,
    NOMIC_QUERY_PREFIX,
    ModelManifest,
    default_model_manifest,
)
from .model_verification import _verify_model_path

logger = logging.getLogger(__name__)


class _DefaultModelDownloader:
    """Hold an injected downloader, or build the default one on first use.

    Constructing ``ModelDownloader`` creates the per-user support and cache
    directories and sweeps the cache.  A worker or preparer built without a
    downloader therefore leaves the filesystem alone until indexing or a
    model-state check actually needs the cache.
    """

    _build_lock = threading.Lock()

    def __set_name__(self, owner: type, name: str) -> None:
        self._slot = f"{name}_instance"

    def __get__(self, instance: object, owner: type | None = None) -> Any:
        if instance is None:
            return self
        downloader = instance.__dict__.get(self._slot)
        if downloader is None:
            with self._build_lock:
                downloader = instance.__dict__.get(self._slot)
                if downloader is None:
                    downloader = ModelDownloader()
                    instance.__dict__[self._slot] = downloader
        return downloader

    def __set__(self, instance: object, value: object) -> None:
        instance.__dict__[self._slot] = value


def _has_methods(candidate: object, *names: str) -> bool:
    """Whether a collaborator offers every named method (a bool never does)."""
    return not isinstance(candidate, bool) and all(callable(getattr(candidate, name, None)) for name in names)


_DOWNLOADER_METHODS = ("download_model", "get_model_path", "verify_sha256")


def _validate_embedding_dimension(embedding: tuple[float, ...] | list[float], *, kind: str) -> None:
    if len(embedding) != NOMIC_EMBEDDING_DIMENSION:
        raise ValueError(
            f"RAG {kind} embeddings require {NOMIC_EMBEDDING_DIMENSION}-dimensional embeddings for the pinned Q8 Nomic model, got {len(embedding)}"
        )


class LocalEmbeddingProvider(Protocol):
    """A document embedder.

    Optional, looked up by name: ``close()`` releases native resources, and
    ``interrupt()`` makes a call in progress raise ``InterruptedError`` before
    its next window so the worker's shutdown need not wait for a whole long
    document.  ``interrupt`` must be safe from any thread and must not wait
    for the call to return.
    """

    def embed_document(self, prefixed_text: str, *, model_path: str) -> list[float]: ...


class LocalQueryEmbeddingProvider(Protocol):
    def embed_query(self, prefixed_text: str, *, model_path: str) -> list[float]: ...


class ModelDownloaderProtocol(Protocol):
    support_dir: Path
    model_dir: Path

    def download_model(
        self, manifest: ModelManifest, *, retries: int = 3, initial_backoff: float = 0.5
    ) -> Path: ...

    def get_model_path(self, manifest: ModelManifest) -> Path: ...

    def verify_sha256(self, file_path: Path | str, expected_sha256: str) -> bool: ...

    def is_model_cached(self, manifest: ModelManifest) -> bool: ...

    def get_model_state(self, manifest: ModelManifest) -> ModelState: ...


def prefix_document_text(text: str) -> str:
    """Return the embedding input for a document: the Nomic document prefix, then every character of ``text``."""
    return _prefixed_embedding_input(text, prefix=NOMIC_DOCUMENT_PREFIX, kind="document")


def prefix_query_text(text: str) -> str:
    """Return the embedding input for a query: the Nomic query prefix, then every character of ``text``."""
    return _prefixed_embedding_input(text, prefix=NOMIC_QUERY_PREFIX, kind="query")


def _prefixed_embedding_input(text: str, *, prefix: str, kind: str) -> str:
    """Return the provider input for text as stored or typed: the prefix, then every character.

    Leading characters that happen to spell a Nomic prefix are content, never
    read as the prefix.  Reading them so would embed a body that is shorter
    than the text, and the passage windows kept for that body would no longer
    match the text they are looked up by.
    """
    if not isinstance(text, str):
        raise TypeError(f"text must be a string, got {type(text).__name__}")
    if "\x00" in text:
        raise ValueError(f"RAG {kind} text cannot contain null bytes")
    if not text.strip():
        raise ValueError(f"RAG {kind} text cannot be empty or only whitespace")
    return f"{prefix} {text}"


def _coerce_provider_embedding(values: Iterable[float], *, kind: str) -> tuple[float, ...]:
    try:
        embedding = tuple(values)
    except TypeError as exc:
        raise ValueError(f"RAG {kind} embeddings require an iterable embedding") from exc
    if not embedding:
        raise ValueError(f"RAG {kind} embeddings require a non-empty embedding")
    if not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in embedding):
        raise ValueError(f"RAG {kind} embeddings require numeric embedding values")
    if not all(math.isfinite(value) for value in embedding):
        raise ValueError(f"RAG {kind} embeddings require finite embedding values")
    _validate_embedding_dimension(embedding, kind=kind)
    return tuple(float(value) for value in embedding)


def _validate_downloader(downloader: object) -> None:
    if downloader is not None and not _has_methods(downloader, *_DOWNLOADER_METHODS):
        raise TypeError("downloader must be a ModelDownloader instance or support download_model")


class _LocalModelHost:
    """The model and provider guard shared by the index worker and the query preparer.

    It owns the pinned-model state (downloader, manifest, cache check) and the
    native provider's call counter and one-time close.  A subclass creates
    ``self._lock`` before calling ``_init_local_model`` and names its own
    closed error and shutdown rule.
    """

    _downloader = _DefaultModelDownloader()

    def _init_local_model(
        self,
        embedding_provider: object,
        *,
        downloader: ModelDownloaderProtocol | None,
    ) -> None:
        self._embedding_provider = embedding_provider
        # Without an injected downloader, ModelDownloader is built on first
        # use: building it creates and sweeps the per-user model cache.
        self._downloader = downloader
        self._manifest = default_model_manifest()
        # Track native embedding calls so close never releases sqlite-lembed
        # while a call, or a callback made from one, still owns its connection.
        self._embedding_provider_closed = False
        self._embedding_calls = 0
        self._embedding_call_threads: set[int] = set()
        self._embedding_idle = threading.Condition(self._lock)

    def _closed_error(self) -> RuntimeError:
        raise NotImplementedError

    def _provider_close_due_locked(self) -> bool:
        """Return, holding ``_lock`` with no calls left, whether to close the provider now."""
        raise NotImplementedError

    def _close_embedding_provider(self) -> None:
        """Close native embedding resources once, after active work has stopped."""
        with self._lock:
            if self._embedding_provider_closed:
                return
            self._embedding_provider_closed = True
        if _has_methods(self._embedding_provider, "close"):
            self._embedding_provider.close()

    def _interrupt_embedding_provider(self) -> None:
        """Ask the provider to stop its call in progress at the next window.

        A provider that offers ``interrupt`` raises ``InterruptedError`` from
        that call instead of embedding every remaining window; one without it
        finishes the call as before.  Either way the caller still waits for
        the call to return before ``_close_embedding_provider``: this only
        shortens the wait, it never releases native state under a call.
        """
        with self._lock:
            if self._embedding_provider_closed:
                return
        if not _has_methods(self._embedding_provider, "interrupt"):
            return
        try:
            self._embedding_provider.interrupt()
        except Exception as exc:
            # The request only shortens shutdown; a provider that refuses it
            # is still waited for and closed as before.
            logger.warning("Embedding provider refused the interrupt request (%s).", type(exc).__name__)

    def _begin_embedding_call(self) -> None:
        with self._embedding_idle:
            if self._closed:
                raise self._closed_error()
            self._embedding_calls += 1
            self._embedding_call_threads.add(threading.get_ident())

    def _finish_embedding_call(self) -> None:
        close_provider = False
        with self._embedding_idle:
            self._embedding_calls -= 1
            self._embedding_call_threads.discard(threading.get_ident())
            if self._embedding_calls == 0:
                self._embedding_idle.notify_all()
                close_provider = self._provider_close_due_locked()
        if close_provider:
            self._close_embedding_provider()

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> None:
        self.close()

    def is_model_cached(self) -> bool:
        """Check whether the verified pinned model is available locally."""
        try:
            return self._model_path_verified(self._downloader.get_model_path(self._manifest))
        except Exception as exc:
            logger.warning("Error checking if model is cached: %s", exc)
            return False

    def _model_path_verified(self, model_path: Path) -> bool:
        """Check the private cache entry against the shipped model manifest."""
        return _verify_model_path(self._downloader, model_path, self._manifest)
