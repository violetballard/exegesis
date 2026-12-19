"""Project-scoped async indexing and a device-scoped verified model download."""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING

from exegesis_engine.api.local_search import (
    NOMIC_Q8_MODEL_BYTES,
    CachedModelOnlyDownloader,
    DownloadCancelled,
    LocalSearchIndexRuntime,
    ModelDownloadError,
    ModelDownloader,
    default_model_manifest,
)
from exegesis_textual.services.projects import is_local_developer_mode

if TYPE_CHECKING:
    from exegesis_engine.api import ExegesisAppService


@dataclass(frozen=True)
class DownloadProgress:
    state: str = "missing"
    received: int = 0
    total: int = NOMIC_Q8_MODEL_BYTES
    message: str = "Keyword search is available; semantic search needs the local Nomic model."


SEARCH_MODEL_BYTES = NOMIC_Q8_MODEL_BYTES


def search_model_cached(cache_dir: Path) -> bool:
    """Whether the fixed local search model is already verified in the device cache."""
    return ModelDownloader(cache_dir).is_model_cached(default_model_manifest())


def index_indicator(report, *, model_ready: bool, has_index: bool) -> tuple[str, str]:
    if not model_ready:
        return ("No Model", "index-no-model") if has_index else ("No Index", "index-no-index")
    if report.has_indexing_work:
        return "Indexing", "index-pending"
    if report.is_index_current:
        return "Index Current", "index-current"
    return "Index Error", "index-error"


# Index states that imply the verified model is installed.
_VERIFIED_INDEX_STATES = frozenset({"index-current", "index-pending", "index-error"})
_INDEX_STATE_MESSAGES = {
    "index-pending": (
        "Indexing your project in the background. You can keep working.",
        "Keyword search remains available.",
    ),
    "index-current": ("Your search index is current. Keyword search and search by meaning are available.",),
    "index-error": (
        "Semantic indexing needs attention. Keyword search remains available. Check the local indexing installation or restart the app.",
    ),
    "index-no-model": ("Your search index is saved, but its local model is missing. Keyword search remains available.",),
}
_VERIFIED_WITHOUT_INDEX_MESSAGE = "Search indexing will run in the background as needed. Keyword search remains available."
_KEYWORD_ONLY_MESSAGE = "Keyword search is available. Download the local model to enable search by meaning."


def _download_progress_lines(progress, *, verified: bool) -> list[str]:
    if verified:
        return ["Nomic Q8 downloaded and verified."]
    if not progress or progress.state == "ready":
        return []
    lines = [progress.message]
    if progress.state in {"downloading", "verifying"}:
        lines.append(f"{progress.received / 1_000_000:.1f} / {progress.total / 1_000_000:.1f} MB")
    return lines


def local_search_status_text(indicator, *, progress=None, model_ready: bool = False) -> str:
    state = indicator[1] if indicator else None
    verified = state in _VERIFIED_INDEX_STATES or (
        state is None and (model_ready or bool(progress and progress.state == "ready")))
    parts = _download_progress_lines(progress, verified=verified)
    if state in _INDEX_STATE_MESSAGES:
        parts.extend(_INDEX_STATE_MESSAGES[state])
    else:
        # Verified with no index state only arises when indicator is None.
        parts.append(_VERIFIED_WITHOUT_INDEX_MESSAGE if verified else _KEYWORD_ONLY_MESSAGE)
    return "\n\n".join(parts)


class SearchModelDownload:
    def __init__(self, cache_dir: Path, *, fetcher=None, range_fetcher=None, transport=None):
        self._lock = Lock()
        self._cancel = Event()
        self._discard = Event()
        self._thread: Thread | None = None
        self._progress = DownloadProgress()
        self._fetcher = fetcher or ModelDownloader._fetch_url_chunks
        if transport is not None and fetcher is None:
            self._fetcher = partial(self._fetcher, transport=transport)
        self._range_fetcher = range_fetcher
        self._resumable = fetcher is None or range_fetcher is not None
        self.downloader = ModelDownloader(cache_dir, chunk_fetcher=self._chunks,
                                         range_fetcher=self._chunks if self._resumable else None)

    def snapshot(self) -> DownloadProgress:
        with self._lock:
            return self._progress

    def _set(self, **values) -> None:
        with self._lock:
            if self._cancel.is_set() and values.get("state") in {"downloading", "verifying", "ready"}:
                return
            self._progress = replace(self._progress, **values)

    def _check_stop(self):
        if self._cancel.is_set():
            raise DownloadCancelled("Download cancelled.") if self._discard.is_set() else ModelDownloadError("Download paused.")

    def _chunks(self, url, offset=0):
        self._check_stop()
        total = offset
        self._set(state="downloading", received=total, message="Downloading Nomic Q8.")
        chunks = (self._range_fetcher(url, offset) if self._range_fetcher else
                  self._fetcher(url, offset) if self._resumable else self._fetcher(url))
        for chunk in chunks:
            if self._cancel.is_set():
                self._check_stop()
            total += len(chunk)
            self._set(state="downloading", received=total, message="Downloading Nomic Q8.")
            yield chunk
        self._check_stop()
        self._set(state="verifying", message="Verifying model integrity.")

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            if not self._cancel.is_set():
                return
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                return
        self._cancel.clear()
        self._discard.clear()
        self._set(state="verifying", received=0, message="Checking verified model cache.")
        self._thread = Thread(target=self._run, name="exegesis-model-download", daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._discard.set()
        self._cancel.set()
        self._set(
            state="cancelled",
            received=0,
            message="Download cancelled; keyword search remains available.",
        )
        if self._thread is None or not self._thread.is_alive():
            self.downloader.discard_partial(default_model_manifest())

    def pause(self) -> None:
        self._cancel.set()
        if self._thread is not None:
            self._thread.join(timeout=35)
            if self._thread.is_alive():
                raise ModelDownloadError("Model download has not stopped yet.")

    def _run(self) -> None:
        try:
            self._check_stop()
            self.downloader.download_model(default_model_manifest(), retries=1)
            self._check_stop()
            self._set(state="ready", received=NOMIC_Q8_MODEL_BYTES, message="Nomic Q8 verified. Semantic indexing is available.")
        except Exception as error:
            try:
                # A staged entry the downloader refuses can never be resumed;
                # removing it lets the next retry start a fresh download.
                unsafe_partial = isinstance(error, ValueError) and str(error) == "Unsafe partial model cache entry"
                if self._discard.is_set() or unsafe_partial:
                    self.downloader.discard_partial(default_model_manifest())
            except (OSError, ValueError):
                # Best effort: the filesystem refused, or the cache directory or
                # staged entry failed the downloader's safety checks. The next
                # cancel or retry discards it again.
                pass
            finally:
                # Always leave a stopped state, even if cleanup failed unexpectedly.
                self._record_stopped()

    def _record_stopped(self) -> None:
        state = ("cancelled" if self._discard.is_set() else "paused") if self._cancel.is_set() else "failed"
        values: dict[str, object] = {
            "state": state,
            "message": (
                "Download cancelled; keyword search remains available."
                if self._cancel.is_set()
                else "Model unavailable or verification failed. Check the connection and free disk space, then retry. Keyword search remains available."
            ),
        }
        if state == "cancelled":
            values["received"] = 0
        self._set(**values)


class ProjectIndexRuntime(LocalSearchIndexRuntime):
    """The engine's project indexing runtime plus the footer index indicator."""

    def bind_project_retrieval(self, service: ExegesisAppService) -> bool:
        override = os.environ.get("EXEGESIS_NOMIC_Q8_GGUF") if is_local_developer_mode() else None
        return service.attach_project_index_runtime(self, developer_model_override=Path(override) if override else None)

    def ui_status(self):
        report = self.status()
        model_ready = self.worker.is_model_cached()
        has_index = not model_ready and self.vectors.has_stored_vectors()
        return report, index_indicator(report, model_ready=model_ready, has_index=has_index)
