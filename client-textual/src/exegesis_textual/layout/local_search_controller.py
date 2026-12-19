from __future__ import annotations

from textual.widgets import Static

from exegesis_textual.layout.trust_modals import ChoiceModal, SearchDownloadModal
from exegesis_textual.services import setup
from exegesis_textual.services.local_search import SEARCH_MODEL_BYTES, SearchModelDownload, ProjectIndexRuntime, local_search_status_text, search_model_cached
from exegesis_textual.services.projects import textual_cache_dir


async def _resume_index_runtime(app, runtime, download):
    """Resume pending index work and show its indicator; None once the runtime is no longer current."""
    report, indicator = await app._trust_io(runtime.ui_status)
    if not app.is_running or app._shutting_down or app._locking_project or runtime is not app._index_runtime:
        return None
    retry = bool(download and download.snapshot().state == "ready" and not app._download_retry_done)
    if retry:
        app._download_retry_done = True
    if report.has_indexing_work or retry:
        runtime.resume(retry=retry)
    if retry and indicator[1] != "index-current":
        # A retry is now pending, not a new failure of the downloaded model.
        indicator = ("Indexing", "index-pending")
    app._set_index_indicator(*indicator)
    return indicator


async def _refresh_open_local_search_status(app, download) -> None:
    # Update an already-open status screen without remounting its widgets.
    if type(app.screen) is ChoiceModal and app.screen.title_text == "Local Search" and not app.screen.markdown:
        app.screen.query_one("#trust-message", Static).update(app._local_search_status)
        if download and download.snapshot().state == "ready":
            await app.screen.set_choices((("close", "Close"),))


class LocalSearchIndexControllerMixin:
    """Local search model download, background project indexing and its status surfaces."""

    def _start_local_search_download(self) -> None:
        if self._download_runtime is None:
            self._download_runtime = SearchModelDownload(textual_cache_dir(self._repo_root()))
        self._download_runtime.start()
        self._download_retry_done = False

    def _cancel_local_search_download(self) -> None:
        if self._download_runtime is not None:
            self._download_runtime.cancel()

    def _set_index_indicator(self, label: str, state: str) -> None:
        if not self.is_running or getattr(self, "_shutting_down", False):
            return
        badge = self.query_one("#shell-footer-indexing")
        with self.batch_update():
            badge.label = label
            for name in ("index-current", "index-pending", "index-no-model", "index-no-index", "index-error", "index-checking"):
                badge.set_class(name == state, name)

    def _start_project_indexing(self) -> None:
        store = self._engine_adapter.project_store
        if store is None:
            return
        self._set_index_indicator("Checking Index", "index-checking")
        async def initialize():
            try:
                runtime = await self._trust_io(ProjectIndexRuntime, store, textual_cache_dir(self._repo_root()))
                if self._shutting_down or self._locking_project or store is not self._engine_adapter.project_store:
                    await self._trust_io(runtime.close)
                    return
                self._index_runtime = runtime
                if not runtime.bind_project_retrieval(self._engine_adapter.service):
                    self._index_runtime = None
                    await self._trust_io(runtime.close)
                    return
                runtime.resume(retry=True)
                await self._poll_indexing()
            except Exception:
                self._local_search_status = "Semantic indexing is unavailable. Keyword search remains available. Open Local Search to retry."
                if not self._locking_project and store is self._engine_adapter.project_store:
                    self._set_index_indicator("Index Error", "index-error")
        self.run_worker(initialize(), group="index-initialization", exclusive=True)

    async def _poll_indexing(self) -> None:
        if not self.is_running or self._index_polling or self._shutting_down or self._locking_project:
            return
        self._index_polling = True
        try:
            runtime = self._index_runtime
            download = self._download_runtime
            indicator = None
            if runtime:
                indicator = await _resume_index_runtime(self, runtime, download)
                if indicator is None:
                    return
            await self._persist_notebook()
            if self._shutting_down or self._locking_project or runtime is not self._index_runtime:
                return
            progress = self._download_runtime.snapshot() if self._download_runtime else None
            self._local_search_status = local_search_status_text(indicator, progress=progress)
            await _refresh_open_local_search_status(self, download)
        except Exception:
            self._local_search_status = "Background state could not be refreshed. Check project storage and retry; keyword search may still be available."
            self._set_index_indicator("Index Error", "index-error")
        finally:
            self._index_polling = False

    async def action_local_search_settings(self, *, first_launch: bool = False) -> None:
        status = getattr(self, "_local_search_status", "Nomic Embed Text v1.5 Q8 is the fixed local search model. Keyword search works without it.")
        download_state = self._download_runtime.snapshot().state if self._download_runtime else "missing"
        if download_state in {"downloading", "verifying"}:
            choice = await self.push_screen_wait(SearchDownloadModal(self._download_runtime))
            if choice == "cancel_download":
                setup.set_model_download_allowed(False, self._repo_root())
                self._cancel_local_search_download()
            return
        ready = await self._trust_io(search_model_cached, textual_cache_dir(self._repo_root()))
        choices = (("close", "Close"),) if ready else (
            ("download", f"Download now ({SEARCH_MODEL_BYTES / 1_000_000:.1f} MB)"), ("later", "Continue with keyword search"))
        if ready:
            indicator = None
            runtime = getattr(self, "_index_runtime", None)
            if runtime:
                try:
                    _, indicator = await self._trust_io(runtime.ui_status)
                except Exception:
                    indicator = ("Index Error", "index-error")
            progress = self._download_runtime.snapshot() if self._download_runtime else None
            status = local_search_status_text(indicator, progress=progress, model_ready=True)
        if not ready:
            status = ("" if first_launch else "Search by meaning isn't set up yet\n\n") + setup.LOCAL_SEARCH_NOTICE
            if download_state == "failed":
                status += "\n\n" + self._download_runtime.snapshot().message
        if not ready and not first_launch:
            def start_download():
                setup.set_model_download_allowed(True, self._repo_root())
                self._start_local_search_download()
                return self._download_runtime
            modal = SearchDownloadModal(introduction=status, start_download=start_download,
                                        download_label=choices[0][1])
        else:
            modal = ChoiceModal("Local Search", status, choices, markdown=not ready)
        choice = await self.push_screen_wait(modal)
        if choice == "download":
            setup.set_model_download_allowed(True, self._repo_root())
            self._start_local_search_download()
        elif choice in {"later", "cancel_download"}:
            setup.set_model_download_allowed(False, self._repo_root())
            self._cancel_local_search_download()
