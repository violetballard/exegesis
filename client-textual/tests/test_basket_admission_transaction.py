from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import hashlib
import secrets
import tempfile
import unittest
from unittest.mock import patch

from exegesis_engine.storage.cipher import ProjectImageKey
from exegesis_engine.storage.sqlite_store import TrustStoreDB
from exegesis_textual.engine_adapter import ShellEngineAdapter


class BasketAdmissionTransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "project"
        self.password = secrets.token_hex(24)
        db = TrustStoreDB(self.root, password=self.password, device_identity_path=Path(self.tmp.name) / "identity.json")
        db.system_write_document("memos/source.md", "Alpha beta.", label="memos/source.md", item_type="document")
        self.adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        self.adapter.open_project(self.root, password=self.password)
        self.addCleanup(self.adapter.service.close)
        self.db = self.adapter.service._project_store.db

    def add(self, excerpt):
        if excerpt:
            return self.adapter.add_excerpt_to_basket(item_id="excerpt:qa", label="QA passage", source_document_id="memos/source.md",
                source_document_type="memo", selected_text="Alpha", start=0, end=5)
        return self.adapter.add_document_to_basket(document_id="memos/source.md", label="QA source", document_type="memo", content="Alpha beta.")

    def test_each_admission_publishes_one_complete_encrypted_transaction(self):
        for excerpt in (True, False):
            with self.subTest(excerpt=excerpt), patch.object(ProjectImageKey, "seal", autospec=True, side_effect=ProjectImageKey.seal) as publication:
                self.add(excerpt)
                self.assertEqual(publication.call_count, 1)
        self.assertEqual(len(self.db.get_manual_basket_snapshot()["items"]), 2)
        self.assertEqual(len(self.adapter.state.basket.items), 2)

    def test_failed_publication_restores_live_basket_workflow_and_durable_membership(self):
        self.add(True)
        basket = deepcopy(self.adapter.state.basket)
        workflow = deepcopy(self.adapter.state.workflow)
        before = self.db.get_manual_basket_snapshot()
        before_file_hash = hashlib.sha256(self.db._db_path.read_bytes()).hexdigest()
        with patch.object(ProjectImageKey, "seal", autospec=True, side_effect=OSError("Synthetic publication failure")):
            with self.assertRaises(OSError):
                self.add(False)
        self.assertEqual(self.adapter.state.basket, basket)
        self.assertEqual(self.adapter.state.workflow, workflow)
        # The metadata getter currently republishes on its own; check bytes
        # before using it to inspect the logical persisted membership.
        self.assertEqual(hashlib.sha256(self.db._db_path.read_bytes()).hexdigest(), before_file_hash)
        self.assertEqual(self.db.get_manual_basket_snapshot(), before)

    def test_affirmative_admission_without_a_named_requester_stays_pending(self):
        before = self.db._db_path.read_bytes()
        with patch.object(ProjectImageKey, "seal", autospec=True, side_effect=ProjectImageKey.seal) as publication:
            with self.assertRaisesRegex(RuntimeError, "Action pending user confirmation: add_basket_item"):
                self.adapter.add_document_to_basket(document_id="memos/source.md", label="QA source", document_type="memo",
                    content="Alpha beta.", confirm=True)
            publication.assert_not_called()
        self.assertFalse(self.adapter.state.basket.items)
        self.assertEqual(self.db._db_path.read_bytes(), before)

    def test_named_confirmed_admission_is_one_transaction(self):
        with patch.object(ProjectImageKey, "seal", autospec=True, side_effect=ProjectImageKey.seal) as publication:
            self.adapter.add_document_to_basket(document_id="memos/source.md", label="QA source", document_type="memo",
                content="Alpha beta.", source="button", confirm=True)
            self.assertEqual(publication.call_count, 1)
        self.assertEqual(len(self.adapter.state.basket.items), 1)
        self.assertEqual(len(self.db.get_manual_basket_snapshot()["items"]), 1)

    def test_admission_takes_the_service_mutation_lock_before_the_store_transaction(self):
        import threading

        lock = self.adapter.service._mutation_lock

        def held_by_another_thread() -> bool:
            acquired = []

            def probe():
                got = lock.acquire(blocking=False)
                if got:
                    lock.release()
                acquired.append(got)

            worker = threading.Thread(target=probe)
            worker.start()
            worker.join()
            return not acquired[0]

        store_transaction = self.db.document_write_transaction
        lock_held_at_store_entry = []

        def observed_store_transaction():
            lock_held_at_store_entry.append(held_by_another_thread())
            return store_transaction()

        with patch.object(self.db, "document_write_transaction", side_effect=observed_store_transaction):
            with self.adapter.basket_admission_transaction():
                self.assertTrue(held_by_another_thread())
                self.add(True)
        self.assertTrue(lock_held_at_store_entry)
        self.assertTrue(all(lock_held_at_store_entry))
        self.assertFalse(held_by_another_thread())

    def test_bulk_admission_has_one_publication_and_rolls_back_a_late_failure(self):
        with patch.object(ProjectImageKey, "seal", autospec=True, side_effect=ProjectImageKey.seal) as publication:
            with self.adapter.basket_admission_transaction():
                self.add(True)
                self.add(False)
            self.assertEqual(publication.call_count, 1)
        before = self.db.get_manual_basket_snapshot()
        basket, workflow = deepcopy(self.adapter.state.basket), deepcopy(self.adapter.state.workflow)
        with self.assertRaises(RuntimeError):
            with self.adapter.basket_admission_transaction():
                self.adapter.service.remove_basket_item("excerpt:qa")
                raise RuntimeError("Synthetic late batch failure")
        self.assertEqual(self.adapter.state.basket, basket)
        self.assertEqual(self.adapter.state.workflow, workflow)
        self.assertEqual(self.db.get_manual_basket_snapshot(), before)
