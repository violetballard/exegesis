from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import secrets
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from exegesis_engine.storage.sqlite_store import TrustStoreDB
from exegesis_textual.engine_adapter import ShellEngineAdapter
from exegesis_textual.layout.project_controller import ProjectControllerMixin


class _ReplacingMoveHost(ProjectControllerMixin):
    def __init__(self, adapter: ShellEngineAdapter) -> None:
        self._engine_adapter = adapter
        self._document_id_by_slug = {"source": "memos/source.md", "target": "memos/target.md"}
        self._category_for_document_id = Mock(return_value="Memos")
        self._target_document_id = Mock(return_value="memos/target.md")
        self._project_document_exists = Mock(return_value=True)
        self._project_title_for_slug = Mock(return_value="target.md")
        self._set_status = Mock()
        self.query_one = Mock(return_value=Mock())
        self._remove_document_tab = Mock()
        self._mark_basket_sources = Mock()
        self._register_trash_entry = Mock()
        self._show_document_subject = Mock()
        self.document_registry: dict[str, object] = {}


class ReplacingMoveLockOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name) / "project"
        password = secrets.token_hex(24)
        db = TrustStoreDB(root, password=password, device_identity_path=Path(self.tmp.name) / "identity.json")
        db.system_write_document("memos/source.md", "Source text.", label="memos/source.md", item_type="document")
        db.system_write_document("memos/target.md", "Target text.", label="memos/target.md", item_type="document")
        self.adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        self.adapter.open_project(root, password=password)
        self.addCleanup(self.adapter.service.close)
        self.db = self.adapter.service._project_store.db

    def _lock_held_by_another_thread(self) -> bool:
        lock = self.adapter.service._mutation_lock
        acquired: list[bool] = []

        def probe() -> None:
            got = lock.acquire(blocking=False)
            if got:
                lock.release()
            acquired.append(got)

        worker = threading.Thread(target=probe)
        worker.start()
        worker.join()
        return not acquired[0]

    def test_replacing_move_takes_the_mutation_lock_before_the_store_transaction(self) -> None:
        host = _ReplacingMoveHost(self.adapter)
        host.document_registry.update({
            "source": SimpleNamespace(title="source.md", location="memos/source.md"),
            "target": SimpleNamespace(title="target.md", location="memos/target.md"),
        })
        store_transaction = self.db.document_write_transaction
        lock_held_at_store_entry: list[bool] = []

        def observed_store_transaction():
            lock_held_at_store_entry.append(self._lock_held_by_another_thread())
            return store_transaction()

        with patch.object(self.db, "document_write_transaction", side_effect=observed_store_transaction):
            updated = host._update_project_item("source", "target.md", "", duplicate_action="replace")

        self.assertTrue(updated, host._set_status.call_args)
        self.assertTrue(lock_held_at_store_entry)
        self.assertTrue(all(lock_held_at_store_entry), lock_held_at_store_entry)
        self.assertFalse(self._lock_held_by_another_thread())
        self.assertEqual(self.adapter.read_document("memos/target.md"), "Source text.")
        host._register_trash_entry.assert_called_once()

    def test_document_write_transaction_requires_an_open_project(self) -> None:
        adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        with self.assertRaises(RuntimeError):
            with adapter.document_write_transaction():
                pass


if __name__ == "__main__":
    unittest.main()
