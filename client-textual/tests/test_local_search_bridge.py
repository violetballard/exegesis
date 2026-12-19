from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from exegesis_engine.api.app_service import ExegesisAppService
from exegesis_engine.retrieval.rag.trust_vector_index import TrustStoreVectorIndex
from exegesis_engine.retrieval.rag.vector_records import RagVectorRecord
from exegesis_textual.engine_adapter import ShellEngineAdapter
from exegesis_textual.services.local_search import SearchModelDownload
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentials, ProjectCredentialStore


class LocalSearchBridgeTests(unittest.TestCase):
    def test_local_search_service_uses_only_the_engine_api(self):
        import ast
        import exegesis_textual.services.local_search as local_search
        tree = ast.parse(Path(local_search.__file__).read_text(encoding="utf-8"))
        engine_imports = {
            node.module for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("exegesis_engine")
        } | {
            alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
            for alias in node.names if alias.name.startswith("exegesis_engine")
        }
        self.assertTrue(engine_imports)
        self.assertEqual({name for name in engine_imports if not name.startswith("exegesis_engine.api")}, set())

    def test_rendered_proposal_apply_records_real_a2ui_outcome(self):
        from exegesis_textual.engine_adapter import ShellEngineRewriteAdapter
        with tempfile.TemporaryDirectory() as tmp:
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            adapter.open_project(Path(tmp), password="proposal-test-password")
            item = adapter.create_document(category="Drafts", title="Working", content="Original text", document_type="draft")
            rewrite = ShellEngineRewriteAdapter(adapter)
            rewrite.set_selection(document_id=item.id, start=0, end=8, selected_text="Original")
            proposal = rewrite.revise_selection(document_id=item.id, instruction_text="Revise", source_chat_slug="chat-main", proposed_text="Improved")
            with self.assertRaisesRegex(ValueError, "rendered"):
                rewrite.apply_patch(proposal.patch_id, confirm=True, from_generated_card=True)
            self.assertEqual(adapter.read_document(item.id), "Original text")
            db = adapter.service._project_store.db
            self.assertEqual(db.get_audit_events("a2ui_surface_acted_on"), [])
            adapter.service.acknowledge_generated_a2ui_surface_rendered(proposal.patch_id)
            preview = adapter.service.get_generated_a2ui_generic_preview(proposal.patch_id)
            self.assertIsNotNone(preview)
            self.assertNotIn("Original text", str(preview))
            rewrite.apply_patch(proposal.patch_id, confirm=True, from_generated_card=True)
            self.assertEqual(adapter.read_document(item.id), "Improved text")
            events = db.get_audit_events("a2ui_surface_acted_on")
            self.assertEqual(len(events), 1)
            adapter.service.close()

    def test_fts_uses_encrypted_project_and_canonical_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = ShellEngineAdapter(ExegesisAppService(confidentiality_profile="standard"), trusted_ui_boundary=True)
            adapter.open_project(root, password="local-test-password")
            item = adapter.create_document(category="Memos", title="Leadership", content="Shared leadership and trust.", document_type="memo")
            adapter.activate_trust_retrieval()
            hits = adapter.search_documents("leadership").hits
            self.assertTrue(hits)
            self.assertEqual(hits[0].doc_id, item.id)
            self.assertIn("leadership", hits[0].excerpt_text)
            self.assertFalse(list((root / ".exegesis-search").rglob("*.key")))
            self.assertFalse(list((root / ".exegesis-search").rglob("*.sqlite3")))
            self.assertNotIn(b"Shared leadership", adapter.service._project_store.db._db_path.read_bytes())
            adapter.service.close()

    def test_vectors_persist_inside_encrypted_store(self):
        from exegesis_engine.storage.sqlite_store import TrustStoreDB
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = TrustStoreDB(root, password="vector-test-password")
            db.create_or_open_project("Vectors")
            index = TrustStoreVectorIndex(db, load_extensions=False)
            vector = (1.0, *([0.0] * 767))
            self.assertTrue(index.upsert_document(RagVectorRecord("job", "source", vector)))
            reopened = TrustStoreDB(root, password="vector-test-password")
            results = TrustStoreVectorIndex(reopened, load_extensions=False).search_documents(vector)
            self.assertEqual(results[0].record.source_id, "source")
            self.assertNotIn(b"rag_document_vectors", db._db_path.read_bytes())

    def test_reused_document_name_is_searchable_with_new_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            adapter.open_project(Path(tmp), password="reused-name-password")
            item = adapter.create_document(category="Memos", title="Reusable", content="original term", document_type="memo")
            trash = adapter.delete_document(item.id)
            adapter.permanently_delete_trash_document(trash.id)
            replacement = adapter.create_document(category="Memos", title="Reusable", content="replacement governance", document_type="memo")
            results = adapter.search_documents("governance")
            self.assertTrue(results.hits)
            self.assertEqual(results.hits[0].doc_id, replacement.id)
            self.assertTrue(results.hits[0].provenance.get("doc_version"))
            adapter.service.close()

    def test_remembered_access_is_independent_of_recovery(self):
        from exegesis_engine.storage.sqlite_store import TrustStoreDB
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = TrustStoreDB(root, password="remember-test-password")
            db.create_or_open_project("Remember")
            credentials = ProjectCredentialStore(InMemoryCredentialStore())
            credentials.remember_verified(root, ProjectCredentials(password="remember-test-password", remember=True), db)
            self.assertEqual(credentials.remembered(root).password, "remember-test-password")
            credentials.forget(root)
            self.assertIsNone(credentials.remembered(root))
            self.assertTrue(db.verify_recovery_key(db.recovery_key))

    def test_download_cancellation_never_advertises_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            download = SearchModelDownload(Path(tmp), fetcher=lambda url: iter([b"synthetic"]))
            download.cancel()
            with self.assertRaises(Exception):
                list(download._chunks("https://models.exegesis.studio/test"))
            self.assertNotEqual(download.snapshot().state, "ready")

    def test_password_change_is_atomic_and_recovery_rotation_preserves_content(self):
        from exegesis_engine.storage.sqlite_store import TrustStoreDB
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = TrustStoreDB(root, password="old-password", recovery_key="old-recovery")
            db.create_or_open_project("Password-change")
            db.write_document("note", "private password change proof")
            database = db._db_path.read_bytes()
            original = db._envelope_path.read_bytes()
            with patch("exegesis_engine.storage.sqlite_store._atomic_write_bytes", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    db.rewrap_password("old-password", "new-password")
            self.assertEqual(db._envelope_path.read_bytes(), original)
            db.rewrap_password("old-password", "new-password")
            self.assertEqual(db._db_path.read_bytes(), database)
            self.assertFalse(db.verify_password("old-password"))
            self.assertTrue(db.verify_recovery_key("old-recovery"))
            self.assertEqual(TrustStoreDB(root, password="new-password").read_document("note"), "private password change proof")
            recovered_key = db.reset_recovery_key_with_password("new-password")
            self.assertFalse(db.verify_recovery_key("old-recovery"))
            self.assertTrue(db.verify_recovery_key(recovered_key))
            self.assertEqual(TrustStoreDB(root, recovery_key=recovered_key).read_document("note"), "private password change proof")
            self.assertEqual(db._db_path.read_bytes(), database)

    def test_recovery_password_reset_preserves_content_and_rejects_bad_credentials(self):
        from exegesis_engine.storage.sqlite_store import TrustStoreDB
        with tempfile.TemporaryDirectory() as tmp:
            db = TrustStoreDB(Path(tmp), password="old-password", recovery_key="recovery-key")
            db.create_or_open_project("Recovery")
            db.write_document("note", "recovery-proof")
            data, envelope = db._db_path.read_bytes(), db._envelope_path.read_bytes()
            with self.assertRaises(Exception):
                db.reset_password_with_recovery_key("wrong-key", "new-password")
            self.assertEqual(db._envelope_path.read_bytes(), envelope)
            with patch("exegesis_engine.storage.sqlite_store._atomic_write_bytes", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    db.reset_password_with_recovery_key("recovery-key", "new-password")
            self.assertEqual(db._envelope_path.read_bytes(), envelope)
            db.reset_password_with_recovery_key("recovery-key", "new-password")
            self.assertFalse(db.verify_password("old-password"))
            self.assertTrue(db.verify_recovery_key("recovery-key"))
            self.assertEqual(db._db_path.read_bytes(), data)
            self.assertEqual(TrustStoreDB(Path(tmp), password="new-password").read_document("note"), "recovery-proof")


if __name__ == "__main__":
    unittest.main()
