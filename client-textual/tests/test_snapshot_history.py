from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from exegesis_textual.layout.trust_controller import TrustControllerMixin
from exegesis_textual.panes.document_pane import DocumentPane
from exegesis_textual.panes.document_records import DocumentRecords


class SnapshotHistoryTests(unittest.IsolatedAsyncioTestCase):
    def host(self, *, inspector_id=None, source_id=None, kind="excerpt", status="permanently_deleted"):
        history = ([{"version_id": "retained-version", "content": "Retained history."}], [], status)
        host = SimpleNamespace(
            _inspector_history_document_id=inspector_id,
            _inspector_history_retained=False,
            _document_id_by_slug={"draft": "drafts/current_draft.md"},
            query_one=Mock(return_value=SimpleNamespace(
                active_document=SimpleNamespace(slug="snapshot", title="Source", document_type=kind, is_transcript=False),
                snapshot_source_document_id=Mock(return_value=source_id))),
            _set_status=Mock(),
            push_screen_wait=AsyncMock(), _current_project_is_confidential=Mock(return_value=False),
            _engine_adapter=SimpleNamespace(inspector_document_history=Mock(return_value=history)),
            _trust_io=AsyncMock(return_value=history),
        )
        return host

    async def test_manual_history_uses_snapshot_source_not_current_draft(self):
        host = self.host(source_id="memos/deleted.md")
        await TrustControllerMixin.action_document_history(host)
        host._trust_io.assert_awaited_once_with(
            host._engine_adapter.inspector_document_history, "memos/deleted.md", retained=True,
        )
        host.push_screen_wait.assert_awaited_once()
        self.assertEqual(host.push_screen_wait.call_args.args[0].source_status, "permanently_deleted")

    async def test_manual_history_uses_canonical_trash_state(self):
        host = self.host(source_id="memos/trashed.md", status="trashed")
        await TrustControllerMixin.action_document_history(host)
        self.assertEqual(host.push_screen_wait.call_args.args[0].source_status, "trashed")

    async def test_inspector_history_uses_selected_source(self):
        host = self.host(inspector_id="memos/selected.md", source_id="memos/deleted.md")
        await TrustControllerMixin.action_document_history(host)
        host._trust_io.assert_awaited_once_with(
            host._engine_adapter.inspector_document_history, "memos/selected.md", retained=False,
        )

    async def test_manual_unknown_snapshot_does_not_guess_history(self):
        host = self.host()
        await TrustControllerMixin.action_document_history(host)
        host._trust_io.assert_not_awaited()
        host.push_screen_wait.assert_not_awaited()

    async def test_manual_source_reference_does_not_grant_model_history_access(self):
        for kind in ("excerpt", "transcript"):
            host = self.host(inspector_id="transcripts/deleted.md", source_id="transcripts/deleted.md", kind=kind)
            result = await TrustControllerMixin._read_document_history_for_model(host)
            self.assertEqual(result.status, "refused")
            host._trust_io.assert_not_awaited()

    async def test_project_reset_clears_snapshot_source_references(self):
        pane = SimpleNamespace(
            query_one=Mock(return_value=SimpleNamespace(clear_panes=AsyncMock(), add_pane=AsyncMock(), active=None)),
            _records=DocumentRecords(snapshot_source_document_ids={"snapshot": "memos/deleted.md"}),
            _syncing_slugs=set(),
            _make_pane=Mock(), _sync_controls=Mock(), _apply_editor_state=Mock(), _sync_tab_label=Mock(),
        )
        await DocumentPane.reset_for_project(pane)
        self.assertEqual(pane._records.snapshot_source_document_ids, {})
