from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from exegesis_textual.layout.basket_controller import BasketControllerMixin
from exegesis_textual.layout.notebook_controller import NotebookControllerMixin
from exegesis_textual.layout.project_controller import ProjectControllerMixin
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.panes.basket_pane import BasketEntry


class LoaderHost(ProjectControllerMixin):
    is_mounted = True

    def __init__(self, unreadable: set[str]) -> None:
        items = [SimpleNamespace(id=f"memos/{name}.md", item_type="document", label=name.title())
                 for name in ("readable", "broken", "damaged")]
        state = SimpleNamespace(project=SimpleNamespace(current_project_id_or_path="qa-project", project_items=items))

        def read_document(document_id: str) -> str:
            if document_id in unreadable:
                raise OSError("synthetic unreadable record")
            return "Synthetic content"

        self._engine_adapter = SimpleNamespace(service=SimpleNamespace(state=state), state=state,
                                               read_document=read_document, list_trash_items=lambda: [])
        self._document_id_by_slug, self._trash_id_by_slug = {}, {}
        self.document_registry: dict[str, object] = {}
        # Use the real shell's status hook (a no-op) so the test proves the
        # warning reaches a channel the user can see.
        self._set_status = QualShellApp._set_status.__get__(self)
        self.notify, self.pane = Mock(), Mock()
        self._next_dynamic_slug = Mock(side_effect=lambda prefix: f"{prefix}-{len(self._document_id_by_slug)}")

    def query_one(self, _widget):
        return self.pane

    def _load_project_folders(self, _pane) -> None:
        return None


class ProjectEntryLoadingTests(unittest.TestCase):
    def test_unreadable_documents_are_reported_instead_of_silently_skipped(self) -> None:
        for unreadable, expected in (
            (set(), None),
            ({"memos/broken.md"}, "1 project document could not be read and is not shown."),
            ({"memos/broken.md", "memos/damaged.md"}, "2 project documents could not be read and are not shown."),
        ):
            with self.subTest(unreadable=sorted(unreadable)):
                host = LoaderHost(unreadable)
                with patch("exegesis_textual.layout.project_controller.register_document_fixture"):
                    host._load_engine_project_entries()
                self.assertEqual(sorted(host._document_id_by_slug.values()),
                                 sorted({"memos/readable.md", "memos/broken.md", "memos/damaged.md"} - unreadable))
                if expected is None:
                    host.notify.assert_not_called()
                else:
                    host.notify.assert_called_once_with(expected, severity="warning")
                    self.assertNotIn("broken", host.notify.call_args.args[0])

    def test_empty_folder_cleanup_treats_a_missing_folder_as_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = SimpleNamespace(_set_status=Mock(), query_one=Mock(), _category_folder=lambda category: "memos",
                                   _safe_folder_path=Path, _project_child_path=lambda path: Path(tmp) / path)
            ProjectControllerMixin._delete_empty_project_folder(host, "Round 1", "Memos", "round_1")
        host._set_status.assert_called_once_with("Deleted empty folder Round 1.")


class BasketTranscriptSnapshotTests(unittest.TestCase):
    def host(self, read_snapshot):
        class Host(BasketControllerMixin, NotebookControllerMixin):
            _engine_adapter = SimpleNamespace(read_snapshot=read_snapshot,
                                              is_transcript_basket_item=lambda item: item.id == "legacy")
            document_registry: dict = {}
        return Host()

    def entries(self):
        return [BasketEntry("legacy", "excerpt", "Excerpt", "Legacy", None, "unknown", "", (), "Synthetic excerpt."),
                BasketEntry("memo", "document", "Memo", "Memo", None, "memo", "", (), "Synthetic memo.")]

    def test_storage_failure_opening_the_snapshot_keeps_per_entry_classification(self) -> None:
        for error in (sqlite3.OperationalError("synthetic locked"), PermissionError("synthetic denied"),
                      RuntimeError("synthetic closed store"), ValueError("synthetic envelope")):
            with self.subTest(error=type(error).__name__):
                def failing():
                    raise error
                self.assertEqual(self.host(failing)._basket_transcript_flags(self.entries()), [True, False])

    def test_programming_errors_opening_the_snapshot_are_not_hidden(self) -> None:
        @contextmanager
        def broken():
            raise TypeError("synthetic programming error")
            yield
        with self.assertRaises(TypeError):
            self.host(broken)._basket_transcript_flags(self.entries())


if __name__ == "__main__":
    unittest.main()
