import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

from textual.app import App, ComposeResult
from textual.widgets import Button
from textual.color import Color
from textual.css.query import NoMatches

from exegesis_engine.storage.sqlite_store import TrustStoreDB
from exegesis_engine.retrieval.rag.trust_vector_index import TrustStoreVectorIndex
from exegesis_engine.retrieval.rag.vector_records import RagVectorRecord
from exegesis_textual.services.local_search import ProjectIndexRuntime, index_indicator, DownloadProgress, local_search_status_text
from exegesis_textual.layout.trust_controller import TrustControllerMixin
from exegesis_textual.layout.styles import SHELL_CSS


class IndexIndicatorTests(unittest.TestCase):
    def test_status_text_distinguishes_queued_work_from_actual_failure(self):
        progress = DownloadProgress(state="ready", received=146146432, total=146146432)
        pending = local_search_status_text(("Indexing", "index-pending"), progress=progress)
        self.assertIn("Nomic Q8 downloaded and verified.", pending)
        self.assertIn("You can keep working.", pending)
        self.assertNotIn("needs attention", pending)
        self.assertNotIn(" bytes", pending)
        self.assertNotIn("pending,", pending)
        failed = local_search_status_text(("Index Error", "index-error"), progress=progress)
        self.assertIn("needs attention", failed)
        self.assertIn("Keyword search remains available", failed)
        current = local_search_status_text(("Index Current", "index-current"), model_ready=True)
        self.assertIn("Your search index is current", current)
        missing = local_search_status_text(("No Model", "index-no-model"))
        self.assertIn("local model is missing", missing)
        self.assertNotIn("verified", missing)
        old_ready = DownloadProgress(state="ready", message="Nomic Q8 verified. Semantic indexing is available.")
        for indicator in (("No Model", "index-no-model"), ("No Index", "index-no-index")):
            missing = local_search_status_text(indicator, progress=old_ready, model_ready=True)
            self.assertNotIn("verified", missing)

    def test_missing_model_takes_precedence_over_pending_or_previously_current_jobs(self):
        for current in (True, False):
            report = SimpleNamespace(has_indexing_work=not current, is_index_current=current)
            self.assertEqual(index_indicator(report, model_ready=False, has_index=False), ("No Index", "index-no-index"))
            self.assertEqual(index_indicator(report, model_ready=False, has_index=True), ("No Model", "index-no-model"))
            self.assertEqual(index_indicator(report, model_ready=True, has_index=True),
                             ("Index Current", "index-current") if current else ("Indexing", "index-pending"))
        report = SimpleNamespace(has_indexing_work=False, is_index_current=False)
        self.assertEqual(index_indicator(report, model_ready=True, has_index=False), ("Index Error", "index-error"))

    def test_indicator_uses_real_persisted_vectors_without_writes_or_extensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = TrustStoreDB(Path(tmp), password="synthetic-index-password")
            db.create_or_open_project("Index-test")
            vectors = TrustStoreVectorIndex(db, load_extensions=False)
            report = SimpleNamespace(has_indexing_work=False, is_index_current=True)
            model_ready = False
            runtime = ProjectIndexRuntime.__new__(ProjectIndexRuntime)
            runtime.vectors = vectors
            runtime.worker = SimpleNamespace(status_report=lambda: report, is_model_cached=lambda: model_ready)
            before = db._db_path.read_bytes()
            self.assertEqual(runtime.ui_status()[1], ("No Index", "index-no-index"))
            self.assertEqual(db._db_path.read_bytes(), before)
            with db._connect_readonly() as conn:
                self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='rag_document_vectors'").fetchone())
            vectors.upsert_document(RagVectorRecord("job", "source", (1.0, *([0.0] * 767))))
            before = db._db_path.read_bytes()
            self.assertEqual(runtime.ui_status()[1], ("No Model", "index-no-model"))
            self.assertEqual(db._db_path.read_bytes(), before)
            model_ready = True
            report.has_indexing_work, report.is_index_current = True, False
            self.assertEqual(runtime.ui_status()[1], ("Indexing", "index-pending"))
            report.has_indexing_work, report.is_index_current = False, True
            self.assertEqual(runtime.ui_status()[1], ("Index Current", "index-current"))
            model_ready = False
            self.assertEqual(runtime.ui_status()[1], ("No Model", "index-no-model"))
            vectors.delete_source("source")
            before = db._db_path.read_bytes()
            self.assertEqual(runtime.ui_status()[1], ("No Index", "index-no-index"))
            self.assertEqual(db._db_path.read_bytes(), before)


class BadgeApp(App):
    CSS = SHELL_CSS

    def compose(self) -> ComposeResult:
        yield Button("No Index", id="shell-footer-indexing")


class IndexBadgeUITests(unittest.IsolatedAsyncioTestCase):
    async def test_verified_cache_information_remains_available_when_index_status_fails(self):
        from unittest.mock import patch
        app = SimpleNamespace(_download_runtime=SimpleNamespace(snapshot=lambda: DownloadProgress(state="ready")),
            _index_runtime=SimpleNamespace(ui_status=Mock()), _repo_root=lambda: Path("/unused"),
            _trust_io=AsyncMock(side_effect=[True, RuntimeError("private diagnostic must not be displayed")]),
            push_screen_wait=AsyncMock(return_value="close"))
        with patch("exegesis_engine.rag.downloader.ModelDownloader"):
            await TrustControllerMixin.action_local_search_settings(app)
        modal = app.push_screen_wait.call_args.args[0]
        self.assertEqual(modal.choices, (("close", "Close"),))
        self.assertIn("Nomic Q8 downloaded and verified.", modal.message_text)
        self.assertIn("needs attention", modal.message_text)
        self.assertNotIn("private diagnostic", modal.message_text)

    async def test_poll_reads_latest_download_state_after_async_work(self):
        download = SimpleNamespace(progress=DownloadProgress(state="verifying", message="Verifying model integrity."))
        download.snapshot = lambda: download.progress
        runtime = SimpleNamespace(ui_status=Mock(return_value=(SimpleNamespace(has_indexing_work=False), ("No Index", "index-no-index"))), resume=Mock())
        async def read_status(function):
            return function()
        async def persist():
            download.progress = DownloadProgress(state="ready", received=146146432, total=146146432)
        app = SimpleNamespace(is_running=True, _index_polling=False, _shutting_down=False, _locking_project=False,
            _index_runtime=runtime, _download_runtime=download, _download_retry_done=False,
            _trust_io=read_status, _set_index_indicator=Mock(), _persist_notebook=persist, screen=object())
        await TrustControllerMixin._poll_indexing(app)
        self.assertNotIn("Verifying", app._local_search_status)
        self.assertNotIn("verified", app._local_search_status)
        runtime.ui_status.return_value = (SimpleNamespace(has_indexing_work=True), ("Indexing", "index-pending"))
        await TrustControllerMixin._poll_indexing(app)
        self.assertIn("Nomic Q8 downloaded and verified.", app._local_search_status)
        runtime.resume.assert_called_once_with(retry=True)
        self.assertFalse(app._index_polling)

    async def test_closed_app_does_not_query_destroyed_footer(self):
        for running, shutting in ((False, False), (True, True)):
            app = SimpleNamespace(is_running=running, _shutting_down=shutting, query_one=Mock(side_effect=AssertionError))
            TrustControllerMixin._set_index_indicator(app, "Index Error", "index-error")
            app.query_one.assert_not_called()

    async def test_missing_footer_in_live_app_is_not_silenced(self):
        app = App()
        async with app.run_test():
            with self.assertRaises(NoMatches):
                TrustControllerMixin._set_index_indicator(app, "Index Error", "index-error")

    async def test_poll_stops_after_status_read_if_shutdown_started(self):
        async def read_status(*args):
            app.is_running = False
            return SimpleNamespace(has_indexing_work=True), ("Indexing", "index-pending")
        runtime = SimpleNamespace(ui_status=Mock(), resume=Mock())
        app = SimpleNamespace(is_running=True, _index_polling=False, _shutting_down=False, _locking_project=False,
                              _index_runtime=runtime, _download_runtime=None, _trust_io=read_status, _set_index_indicator=Mock())
        await TrustControllerMixin._poll_indexing(app)
        runtime.resume.assert_not_called()
        app._set_index_indicator.assert_not_called()
        self.assertFalse(app._index_polling)

    async def test_badge_transitions_replace_color_and_label_without_stale_classes(self):
        app = BadgeApp()
        async with app.run_test() as pilot:
            badge = app.query_one(Button)
            colors = {}
            for label, state in (("No Index", "index-no-index"), ("No Model", "index-no-model"),
                                 ("Indexing", "index-pending"), ("Index Current", "index-current")):
                TrustControllerMixin._set_index_indicator(app, label, state)
                await pilot.pause()
                self.assertEqual(badge.label.plain, label)
                self.assertEqual(badge.render_line(0).text.strip(), label)
                self.assertEqual(badge.region.width, 18)
                self.assertEqual(badge.region.height, 1)
                self.assertEqual({name for name in badge.classes if name.startswith("index-")}, {state})
                colors[state] = badge.styles.background
            self.assertEqual(colors["index-no-model"], Color.parse("#ff9900"))
            self.assertEqual(colors["index-pending"], Color.parse("#ffd75f"))
            self.assertEqual(len(set(colors.values())), 4)
            self.assertGreater(colors["index-no-index"].r, colors["index-no-index"].g)
            self.assertGreater(colors["index-current"].g, colors["index-current"].r)
