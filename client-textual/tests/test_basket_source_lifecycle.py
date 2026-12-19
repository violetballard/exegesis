from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

from exegesis_engine.api import BasketItem
from exegesis_textual.engine_adapter import ShellEngineAdapter
from exegesis_textual.layout.basket_controller import BasketControllerMixin
from exegesis_textual.layout.inspector_controller import InspectorControllerMixin
from exegesis_textual.layout.project_controller import ProjectControllerMixin
from exegesis_textual.panes.document_pane import DocumentFixture, fixture_is_transcript


class BasketHost(BasketControllerMixin):
    _coerce_optional_int = InspectorControllerMixin._coerce_optional_int

    def __init__(self, items: list[BasketItem]) -> None:
        self._engine_adapter = ShellEngineAdapter()
        self._engine_adapter.state.basket.items = items
        self._document_id_by_slug = {"memo-1": "memos/source.md"}
        self._refresh_basket_from_engine, self._refresh_notebook_context_meter = Mock(), Mock()


class BasketSourceLifecycleTests(unittest.TestCase):
    def test_fixture_transcript_check_accepts_the_flag_or_the_type(self) -> None:
        for is_transcript, document_type, expected in (
            (True, "memo", True), (False, "transcript", True), (True, "transcript", True), (False, "memo", False),
        ):
            with self.subTest(is_transcript=is_transcript, document_type=document_type):
                fixture = DocumentFixture("slug", "Title", "memos/a.md", "", "", document_type, is_transcript=is_transcript)
                self.assertIs(fixture_is_transcript(fixture), expected)

    def test_basket_mixin_owns_every_source_rebind(self) -> None:
        for name in ("_mark_basket_sources", "_rebind_basket_sources_after_restore", "_rebind_basket_sources_to_trash"):
            with self.subTest(method=name):
                self.assertIn(name, vars(BasketControllerMixin))
                self.assertNotIn(name, vars(ProjectControllerMixin))

    def test_source_projections_use_engine_owned_records(self) -> None:
        cases = (
            ("_mark_basket_sources", {"source_document_id": "memos/source.md", "status": "changed"}, "changed"),
            ("_rebind_basket_sources_to_trash", {
                "old_source_document_id": "memos/source.md", "old_source_document_slug": "memo-1",
                "trash_source_document_slug": "trash-1", "source_title": "Trashed",
            }, "trashed"),
            ("_rebind_basket_sources_after_restore", {
                "old_source_document_id": "memos/source.md", "old_source_document_slug": "memo-1",
                "new_source_document_id": "memos/restored.md", "new_source_document_slug": "memo-2",
                "source_title": "Restored",
            }, "restored"),
        )
        for method, kwargs, expected in cases:
            with self.subTest(method=method):
                source = BasketItem("source", "excerpt", "Source", {"source_document_id": "memos/source.md"})
                unrelated = BasketItem("other", "excerpt", "Other", {
                    "source_document_id": "memos/other.md", "source_document_slug": "memo-1",
                })
                host = BasketHost([source, unrelated])
                basket = host._engine_adapter.state.basket
                with patch.object(ShellEngineAdapter, "state", new_callable=PropertyMock) as live_state:
                    live_state.side_effect = AssertionError("the client must not read live Basket records")
                    getattr(host, method)(**kwargs)

                changed, retained = basket.items
                self.assertEqual(changed.payload["source_status"], expected)
                self.assertIsNot(changed, source)
                self.assertNotIn("source_status", source.payload)
                self.assertIs(retained, unrelated)
                host._refresh_basket_from_engine.assert_called_once_with()
                host._refresh_notebook_context_meter.assert_called_once_with()

    def test_trash_rebind_runs_on_the_basket_mixin_alone(self) -> None:
        excerpt = BasketItem(id="excerpt-1", item_type="excerpt", label="Source",
                             payload={"source_document_id": "memos/source.md", "source_status": "current"})
        deleted = BasketItem(id="excerpt-2", item_type="excerpt", label="Gone",
                             payload={"source_document_id": "memos/source.md", "source_status": "source_deleted"})
        other = BasketItem(id="excerpt-3", item_type="excerpt", label="Other",
                           payload={"source_document_id": "memos/other.md", "source_status": "current"})
        promotion = BasketItem(
            id="retrieval:fts:example", item_type="excerpt", label="Promotion",
            payload={"source_document_id": "memos/source.md", "promotion_item_fingerprint": "synthetic"},
        )
        host = BasketHost([excerpt, deleted, other, promotion])
        host._rebind_basket_sources_to_trash(old_source_document_id="memos/source.md", old_source_document_slug="memo-1",
                                             trash_source_document_slug="trash-1", source_title="Source (trashed)")
        item, retained_deleted, retained_other, retained_promotion = host._engine_adapter.state.basket.items
        self.assertEqual(item.payload["source_status"], "trashed")
        self.assertEqual(item.payload["source_document_slug"], "trash-1")
        self.assertEqual(item.payload["source_title"], "Source (trashed)")
        self.assertEqual(item.payload["source_document_id"], "memos/source.md")
        with self.subTest(check="original record"):
            self.assertEqual(excerpt.payload["source_status"], "current")
        with self.subTest(check="signed record"):
            self.assertNotIn("source_status", retained_promotion.payload)
        self.assertIs(retained_deleted, deleted)
        self.assertIs(retained_other, other)
        self.assertIs(retained_promotion, promotion)
        self.assertEqual(deleted.payload["source_status"], "source_deleted")
        self.assertEqual(other.payload["source_status"], "current")
        host._refresh_basket_from_engine.assert_called_once_with()

    def test_trash_display_rejects_a_stale_basket_record(self) -> None:
        item = BasketItem(id="excerpt", item_type="excerpt", label="Source", payload={})
        host = BasketHost([item])
        adapter = host._engine_adapter
        self.assertTrue(adapter.project_basket_trash_display((item,), source_slug="trash-1", source_title="Source"))
        self.assertFalse(adapter.project_basket_trash_display((item,), source_slug="trash-2", source_title="Other"))
        self.assertEqual(adapter.state.basket.items[0].payload["source_document_slug"], "trash-1")

    def test_restore_matches_a_tab_only_when_the_old_source_identity_cannot_disagree(self) -> None:
        fallback = BasketItem("excerpt:without-source-id", "excerpt", "Source", {
            "source_document_slug": "memo-1", "source_status": "trashed",
        })
        unrelated = BasketItem("excerpt:other", "excerpt", "Other", {
            "source_document_id": "memos/other.md", "source_document_slug": "memo-1",
        })
        host = BasketHost([fallback, unrelated])

        host._rebind_basket_sources_after_restore(
            old_source_document_id="memos/source.md", old_source_document_slug="memo-1",
            new_source_document_id="memos/renamed.md", new_source_document_slug="memo-2",
            source_title="Renamed",
        )

        restored, retained = host._engine_adapter.state.basket.items
        self.assertIsNot(restored, fallback)
        self.assertEqual(fallback.payload["source_status"], "trashed")
        self.assertEqual(restored.payload["source_document_id"], "memos/renamed.md")
        self.assertEqual(restored.payload["source_document_slug"], "memo-2")
        self.assertEqual(restored.payload["source_status"], "restored")
        self.assertIs(retained, unrelated)
        host._refresh_basket_from_engine.assert_called_once_with()
        host._refresh_notebook_context_meter.assert_called_once_with()

    def test_document_and_excerpt_entries_keep_their_shapes(self) -> None:
        host = BasketHost([])
        document = host._basket_entry_from_engine_item(BasketItem(id="doc-1", item_type="document", label="Memo", payload={
            "document_id": "memos/source.md", "document_type": "memo", "content": "Full text.", "captured_at": "2026-11-01"}))
        excerpt = host._basket_entry_from_engine_item(BasketItem(id="ex-1", item_type="excerpt", label="Memo", payload={
            "source_document_id": "memos/source.md", "source_document_type": "memo", "selected_text": "Part.",
            "start": 2, "end": "7"}))
        self.assertEqual((document.kind, document.title, document.content, document.source_document_slug, document.captured_at),
                         ("document", "Document", "Full text.", "memo-1", "2026-11-01"))
        self.assertEqual((excerpt.kind, excerpt.title, excerpt.content, excerpt.selection_start, excerpt.selection_end),
                         ("excerpt", "Excerpt", "Part.", 2, 7))


class MarkedDocumentsAndSummaryGateTests(unittest.TestCase):
    def _marked_host(self, slugs: list[str | None], *, confidential: bool, documents: dict | None = None):
        pane = Mock()
        pane.marked_entry_infos.return_value = [SimpleNamespace(slug=slug) for slug in slugs]
        host = SimpleNamespace(query_one=Mock(return_value=pane), push_screen=Mock(), _set_status=Mock(),
                               _current_project_is_confidential=Mock(return_value=confidential),
                               _add_document_slug_to_basket=Mock(return_value=True),
                               document_registry={} if documents is None else documents)
        return host, pane

    def test_marked_documents_add_eligible_and_block_transcripts(self) -> None:
        fixtures = {
            "memo": DocumentFixture("memo", "memo.md", "memos/memo.md", "", "", "memo"),
            "interview": DocumentFixture("interview", "interview.md", "transcripts/interview.md", "", "", "transcript"),
        }
        cases = [
            # (marked, confidential, added slugs, status, cleared)
            (["memo", "interview", None, "gone"], False, ["memo"],
             "Added 1 documents to the basket. Blocked 1 transcript documents.", {"memo", "interview"}),
            (["memo", "interview"], True, ["memo", "interview"], "Added 2 documents to the basket.", {"memo", "interview"}),
            (["interview"], False, [], "Transcript documents are blocked from basket in non-confidential model mode.", None),
        ]
        for marked, confidential, added, status, cleared in cases:
            with self.subTest(marked=marked, confidential=confidential):
                host, pane = self._marked_host(marked, confidential=confidential, documents=fixtures)
                self.assertTrue(BasketControllerMixin._add_marked_project_documents_to_basket(host))
                self.assertEqual([call.args[0] for call in host._add_document_slug_to_basket.call_args_list], added)
                host._set_status.assert_called_once_with(status)
                self.assertEqual(host.push_screen.called, not confidential)
                if cleared is None:
                    pane.clear_marked_entries.assert_not_called()
                else:
                    pane.clear_marked_entries.assert_called_once_with(cleared)

    def test_marked_documents_without_a_known_document_do_nothing(self) -> None:
        host, pane = self._marked_host([None, "gone"], confidential=False)
        self.assertFalse(BasketControllerMixin._add_marked_project_documents_to_basket(host))
        host._set_status.assert_not_called()
        pane.clear_marked_entries.assert_not_called()

    def test_summary_refusals_happen_before_any_model_request(self) -> None:
        from exegesis_textual.layout.inspector_controller import InspectorSummarySource

        cases = [
            (InspectorSummarySource("gone.md", "memo", "text", available=False), True,
             "Restore the source document before generating a summary."),
            (InspectorSummarySource("interview.md", "transcript", "text"), False,
             "Whole-transcript summaries require a configured local model. Anonymize excerpts in a memo or summary first."),
        ]
        for source, confidential, message in cases:
            with self.subTest(document_type=source.document_type, available=source.available):
                backend = Mock()

                class Host(InspectorControllerMixin):
                    pass

                host = Host()
                host.query_one = Mock()
                host._set_status = Mock()
                host.push_screen = Mock(side_effect=AssertionError("no progress modal for a refused summary"))
                host._workflow_backend = backend
                host._current_project_is_confidential = Mock(return_value=confidential)
                result = asyncio.run(host._save_summary_from_inspector("short", 100, source))
                self.assertEqual((result.status, result.message), ("refused", message))
                host._set_status.assert_called_once_with(message)
                backend.stream_reply.assert_not_called()


if __name__ == "__main__":
    unittest.main()
