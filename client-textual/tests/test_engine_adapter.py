from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import PropertyMock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
for package_root in (REPO_ROOT / "engine" / "src", REPO_ROOT / "shared" / "src", REPO_ROOT / "client-textual" / "src"):
    root_text = str(package_root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)

from exegesis_textual.engine_adapter import ShellEngineAdapter
from exegesis_engine.storage.project_store import ProjectStore
from exegesis_engine.storage.sqlite_store import ProjectIdMismatchError


class ShellEngineAdapterTests(unittest.TestCase):
    def test_reading_trash_preserves_active_unsaved_document_and_nothing_opens_trash(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            adapter.open_project(Path(tmp))
            try:
                current = adapter.create_document(category="Drafts", title="Current", content="Saved draft", document_type="draft")
                other = adapter.create_document(category="Memos", title="Other", content="Retained memo", document_type="memo")
                trashed = adapter.delete_document(other.id)
                adapter.open_document(current.id)
                active = adapter.state.document
                active.current_document_content = "Unsaved working draft"
                active.dirty = True
                open_id = adapter.state.project.open_document_id
                database = adapter.service._project_store.db._db_path
                encrypted_before = database.read_bytes()
                modified_before = database.stat().st_mtime_ns
                for _ in range(2):
                    snapshot = adapter.read_trash_document(trashed.id)
                    self.assertEqual(snapshot.content, "Retained memo")
                    self.assertIs(adapter.state.document, active)
                    self.assertEqual(active.current_document_id, current.id)
                    self.assertEqual(active.current_document_content, "Unsaved working draft")
                    self.assertTrue(active.dirty)
                    self.assertEqual(adapter.state.project.open_document_id, open_id)
                    self.assertEqual(database.read_bytes(), encrypted_before)
                    self.assertEqual(database.stat().st_mtime_ns, modified_before)
                with self.assertRaises(FileNotFoundError):
                    adapter.read_trash_document(".trash/documents/missing")
                self.assertIs(adapter.state.document, active)
                from types import SimpleNamespace
                from exegesis_textual.layout.inspector_controller import InspectorControllerMixin
                subject = SimpleNamespace(_engine_adapter=adapter)
                self.assertEqual(InspectorControllerMixin._read_trash_document_content_by_id(subject, trashed.id), "Retained memo")
                self.assertIs(adapter.state.document, active)
                self.assertTrue(active.dirty)
                self.assertEqual(InspectorControllerMixin._read_trash_document_content_by_id(subject, ".trash/documents/missing"), "")
                self.assertIs(adapter.state.document, active)
                # Trash is only ever read; nothing makes a trashed document the
                # open one, whose id every later step treats as a label.
                self.assertFalse(hasattr(adapter, "open_trash_document"))
                self.assertFalse(hasattr(adapter.service, "open_trash_document"))
            finally:
                adapter.service.close()

    def test_untrusted_adapter_still_requires_mutation_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = ShellEngineAdapter()
            adapter.open_project(Path(tmp))
            with self.assertRaisesRegex(RuntimeError, "confirmation"):
                adapter.create_document(category="Drafts", title="Blocked", content="No", document_type="draft")

    def test_project_facade_reads_writes_and_audits_through_the_open_store(self) -> None:
        from exegesis_engine.api import BasketItem

        adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        self.addCleanup(adapter.service.close)
        self.assertIsNone(adapter.project_store)
        self.assertFalse(hasattr(adapter, "project_reopen_credentials"))
        self.assertFalse(hasattr(adapter, "record_audit_event"))
        self.assertIsNone(adapter.active_document_label("drafts/missing.md"))
        with adapter.read_snapshot() as snapshot:
            self.assertIsNone(snapshot)
        with self.assertRaises(RuntimeError):
            adapter.set_project_metadata("project_name", "Facade QA")
        with self.assertRaises(RuntimeError):
            with adapter.document_write_transaction():
                pass
        with tempfile.TemporaryDirectory() as tmp:
            adapter.open_project(Path(tmp), password="synthetic-facade-password")
            store = adapter.project_store
            self.assertIsNotNone(store)
            document = adapter.create_document(category="Drafts", title="Facade", content="Body", document_type="draft")
            self.assertIsNotNone(adapter.active_document_label(document.id))
            self.assertIsNone(adapter.active_document_label("drafts/missing.md"))
            with adapter.document_write_transaction():
                adapter.set_project_metadata("project_name", "Facade QA")
            with adapter.read_snapshot() as snapshot:
                self.assertIsNone(snapshot)
                self.assertEqual(store.db.current_transaction_mode(), "read_only")
                self.assertEqual(store.db.get_project_metadata("project_name"), "Facade QA")
            self.assertIsNone(store.db.current_transaction_mode())
            label = adapter.active_document_label(document.id)
            head = adapter.active_document_version_at_label(label)
            self.assertIsNotNone(head)
            _, document_id, version_id = head
            authorship = adapter.service.get_mutation_authorship_evidence(version_id)
            self.assertIsNotNone(authorship)
            self.assertEqual(authorship["document_id"], document_id)
            self.assertTrue(authorship["signature_valid"])
            self.assertTrue(authorship["envelope_valid"])
            observations = adapter.service.get_audit_events(name_filter="document.created")
            self.assertEqual(len(observations), 1)
            self.assertEqual(observations[0].metadata["canonical_mutation_event_id"], authorship["event_id"])
            self.assertEqual(observations[0].metadata["canonical_mutation_event_type"], "document.written")
            self.assertTrue(adapter.is_transcript_basket_item(BasketItem(id="t", item_type="transcript", label="Interview")))
            self.assertFalse(adapter.is_transcript_basket_item(BasketItem(id="m", item_type="document", label="Memo",
                payload={"source_document_type": "memo"})))

    def test_project_open_check_uses_the_public_service_property(self) -> None:
        adapter = ShellEngineAdapter()
        with tempfile.TemporaryDirectory() as tmp, closing(adapter.service):
            with patch.object(ShellEngineAdapter, "project_store", new_callable=PropertyMock,
                              side_effect=AssertionError("The shell must use the public project open check")):
                self.assertFalse(adapter.has_open_project)
                adapter.open_project(Path(tmp) / "selected", password="synthetic-project-open-password")
                self.assertTrue(adapter.has_open_project)
                adapter.service.close()
                self.assertFalse(adapter.has_open_project)

    def test_project_id_reads_the_authenticated_open_project_through_the_engine(self) -> None:
        adapter = ShellEngineAdapter()
        peer = ShellEngineAdapter()
        with tempfile.TemporaryDirectory() as tmp, closing(adapter.service), closing(peer.service):
            with self.assertRaisesRegex(RuntimeError, "Open a project first"):
                adapter.project_id()
            root = Path(tmp)
            password = "synthetic-project-identity-password"
            adapter.open_project(root / "selected", password=password)
            peer.open_project(root / "independent", password=password)
            selected_db = adapter.project_store.db
            independent_db = peer.project_store.db
            selected_id = selected_db.get_project_id()
            independent_id = independent_db.get_project_id()
            self.assertNotEqual(selected_id, independent_id)
            envelope = selected_db._envelope_path
            selected_envelope = envelope.read_bytes()
            independent_envelope = independent_db._envelope_path.read_bytes()
            selected_image = selected_db._db_path.read_bytes()
            independent_image = independent_db._db_path.read_bytes()

            with patch.object(ShellEngineAdapter, "project_database", new_callable=PropertyMock,
                              side_effect=AssertionError("The shell must read the project id through the engine")):
                self.assertEqual(adapter.project_id(), selected_id)
                self.assertEqual(peer.project_id(), independent_id)
                try:
                    envelope.write_bytes(independent_envelope)
                    with self.assertRaisesRegex(RuntimeError, "authenticated open state"):
                        adapter.project_id()
                    self.assertEqual(peer.project_id(), independent_id)
                finally:
                    envelope.write_bytes(selected_envelope)
                self.assertEqual(adapter.project_id(), selected_id)
                self.assertEqual(selected_db._db_path.read_bytes(), selected_image)
                self.assertEqual(independent_db._db_path.read_bytes(), independent_image)
                adapter.service.close()
                with self.assertRaisesRegex(RuntimeError, "Open a project first"):
                    adapter.project_id()

    def test_confirmed_rename_reopen_is_bound_to_the_same_encrypted_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            before, after, peer = (root / name for name in ("before", "after", "peer"))
            password = "synthetic rename project password"
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            other = ShellEngineAdapter(trusted_ui_boundary=True)
            try:
                adapter.service.open_project(before, password=password, device_identity_path=root / "device.json")
                own_id = adapter.project_store.project_id
                document = adapter.create_document(category="Drafts", title="Untouched",
                    content="Original draft", document_type="draft")
                other.service.open_project(peer, password=password, device_identity_path=root / "device.json")
                peer_id = other.project_store.project_id
                self.assertNotEqual(own_id, peer_id)
                other.service.close()
                shutil.copytree(before, after)

                with self.assertRaisesRegex(PermissionError, "trusted confirmation"):
                    with adapter.rename_project_reopener(before, after):
                        self.fail("The trusted UI default cannot authorize a rename.")

                with adapter.confirmation_context(True, "model_tool", "button"):
                    with self.assertRaisesRegex(ValueError, "distinct sibling"):
                        with adapter.rename_project_reopener(before, root / "other" / "after"):
                            self.fail("The requested folder is outside the allowed parent.")
                    with adapter.rename_project_reopener(before, peer) as reopen:
                        with self.assertRaises(ProjectIdMismatchError):
                            reopen(False)
                        self.assertEqual(adapter.project_store.project_root, before)
                        reopen(True)
                    with adapter.rename_project_reopener(before, after) as reopen:
                        reopen(False)
                        self.assertEqual(adapter.project_store.project_root, after)
                        self.assertEqual(adapter.project_store.project_id, own_id)
                        self.assertEqual(adapter.read_document(document.id), "Original draft")
                        reopen(True)
                        self.assertEqual(adapter.project_store.project_root, before)
                        with self.assertRaisesRegex(PermissionError, "expired"):
                            reopen(False)
                    with adapter.rename_project_reopener(before, after) as cancelled:
                        pass
                    with self.assertRaisesRegex(PermissionError, "expired"):
                        cancelled(False)
                    with adapter.rename_project_reopener(before, after) as locked:
                        adapter.service.close()
                        with self.assertRaisesRegex(PermissionError, "expired"):
                            locked(False)
                other.service.open_project(peer, password=password, existing_only=True,
                    device_identity_path=root / "device.json")
                self.assertEqual(other.project_store.project_id, peer_id)
            finally:
                other.service.close()
                adapter.service.close()

    def test_project_lock_waits_for_an_in_progress_rename_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=1) as worker:
            root = Path(tmp).resolve()
            before, after = root / "before", root / "after"
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            started = Event()

            def lock_project() -> None:
                started.set()
                adapter.service.close()

            try:
                adapter.service.open_project(before, password="synthetic rename lock password",
                    device_identity_path=root / "device.json")
                shutil.copytree(before, after)
                with adapter.confirmation_context(True, "button", "button"):
                    with adapter.rename_project_reopener(before, after) as reopen:
                        closing = worker.submit(lock_project)
                        self.assertTrue(started.wait(timeout=5))
                        with self.assertRaises(TimeoutError):
                            closing.result(timeout=0.1)
                        reopen(False)
                        self.assertEqual(adapter.project_store.project_root, after)
                    closing.result(timeout=5)
                    with self.assertRaisesRegex(PermissionError, "expired"):
                        reopen(True)
                    self.assertIsNone(adapter.project_store)
            finally:
                adapter.service.close()

    def test_relocation_suspends_and_reopens_only_the_same_encrypted_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source, destination, foreign = (root / name for name in ("source", "destination", "foreign"))
            old_root, new_root, foreign_root = (base / "active" for base in (source, destination, foreign))
            device = root / "device.json"
            password = "synthetic relocation password"
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            peer = ShellEngineAdapter(trusted_ui_boundary=True)
            try:
                adapter.service.open_project(old_root, password=password, device_identity_path=device)
                project_id = adapter.project_store.project_id
                document = adapter.create_document(category="Drafts", title="Portable", content="Kept through relocation",
                    document_type="draft")
                peer.service.open_project(foreign_root, password=password, device_identity_path=device)
                self.assertNotEqual(peer.project_store.project_id, project_id)
                peer.service.close()
                shutil.copytree(source, destination)

                with self.assertRaisesRegex(PermissionError, "trusted confirmation"):
                    with adapter.relocate_project_reopener(source, destination):
                        self.fail("The adapter default cannot authorize relocation.")
                self.assertEqual(adapter.project_store.project_root, old_root)
                with adapter.confirmation_context(True, "button", "button"):
                    with adapter.relocate_project_reopener(source, foreign) as reopen:
                        self.assertIsNone(adapter.project_store)
                        with self.assertRaises(ProjectIdMismatchError):
                            reopen(False)
                        self.assertIsNone(adapter.project_store)
                        reopen(True)
                    self.assertEqual(adapter.project_store.project_root, old_root)
                    with adapter.relocate_project_reopener(source, destination) as reopen:
                        self.assertIsNone(adapter.project_store)
                        reopen(False)
                        self.assertEqual(adapter.project_store.project_root, new_root)
                        self.assertEqual(adapter.project_store.project_id, project_id)
                        self.assertEqual(adapter.read_document(document.id), "Kept through relocation")
                        with self.assertRaisesRegex(PermissionError, "already attempted"):
                            reopen(False)
                        reopen(True)
                        self.assertEqual(adapter.project_store.project_root, old_root)
                    with self.assertRaisesRegex(PermissionError, "expired"):
                        reopen(False)
                    with adapter.relocate_project_reopener(source, destination) as locked:
                        adapter.service.close()
                        with self.assertRaisesRegex(PermissionError, "expired"):
                            locked(True)
                    self.assertIsNone(adapter.project_store)
            finally:
                peer.service.close()
                adapter.service.close()

    def test_layout_controllers_reach_the_engine_only_through_its_api_and_the_adapter(self) -> None:
        import re

        layout = REPO_ROOT / "client-textual" / "src" / "exegesis_textual" / "layout"
        internal = re.compile(r"\.service\._|\.db\._|from exegesis_engine\.(?!api\b)")
        handler_modules = tuple(f"action_handlers/{path.name}" for path in sorted((layout / "action_handlers").glob("*.py")))
        self.assertGreater(len(handler_modules), 5)
        for name in ("action_dispatcher.py", "basket_controller.py", "model_settings_controller.py", "notebook_controller.py",
                     "project_controller.py", "proposal_controller.py", "search_controller.py", "shell.py", *handler_modules):
            with self.subTest(module=name):
                lines = (layout / name).read_text(encoding="utf-8").splitlines()
                self.assertEqual([line.strip() for line in lines if internal.search(line)], [])

    def test_opens_project_lists_documents_and_saves_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_root = Path(tmp)
            draft = project_root / "drafts" / "current.md"
            store = ProjectStore(project_root, password="synthetic-adapter-password")
            store.create_document("drafts/current.md", "# Draft\n\nOriginal body.")

            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            self.addCleanup(adapter.service.close)
            adapter.open_project(project_root, password="synthetic-adapter-password")
            items = adapter.list_project_items()

            self.assertEqual([item.id for item in items], ["drafts/current.md"])
            self.assertEqual(items[0].metadata["project_id_or_path"], str(project_root))

            opened = adapter.open_document("drafts/current.md")
            self.assertEqual(opened.title, "current.md")
            self.assertIn("Original body", opened.content)

            saved = adapter.save_document("# Draft\n\nUpdated body.")
            self.assertFalse(saved.dirty)
            self.assertFalse(draft.exists())
            self.assertEqual(adapter.read_document("drafts/current.md"), "# Draft\n\nUpdated body.")

    def test_save_naming_a_document_is_refused_once_another_is_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_root = Path(tmp)
            store = ProjectStore(project_root, password="synthetic-adapter-password")
            store.create_document("drafts/first.md", "First body.")
            store.create_document("drafts/second.md", "Second body.")

            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            self.addCleanup(adapter.service.close)
            adapter.open_project(project_root, password="synthetic-adapter-password")
            adapter.open_document("drafts/first.md")
            # Another caller opens a different document between this caller's
            # open and its save.
            adapter.open_document("drafts/second.md")

            with self.assertRaises(ValueError):
                adapter.save_document("Meant for first.", document_id="drafts/first.md")
            self.assertEqual(adapter.read_document("drafts/first.md"), "First body.")
            self.assertEqual(adapter.read_document("drafts/second.md"), "Second body.")

            saved = adapter.save_document("Second, edited.", document_id="drafts/second.md")
            self.assertFalse(saved.dirty)
            self.assertEqual(adapter.read_document("drafts/second.md"), "Second, edited.")

    def test_selection_and_basket_operations_delegate_to_engine_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_root = Path(tmp)
            draft = project_root / "current.md"
            store = ProjectStore(project_root, password="synthetic-adapter-password")
            store.create_document("current.md", "Hello world")

            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            self.addCleanup(adapter.service.close)
            adapter.open_project(project_root, password="synthetic-adapter-password")
            self.assertFalse(draft.exists())
            adapter.open_document("current.md")
            adapter.set_document_selection(0, 5)

            items = adapter.add_excerpt_to_basket(
                item_id="excerpt:current:0-5",
                label="Excerpt",
                source_document_id="current.md",
                source_document_type="draft",
                selected_text="Hello",
                start=0,
                end=5,
            )
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].payload["selected_text"], "Hello")

            adapter.add_document_to_basket(
                document_id="current.md",
                label="current.md",
                document_type="draft",
                content="Hello world",
            )
            self.assertEqual(len(adapter.state.basket.items), 2)

            adapter.remove_basket_item("excerpt:current:0-5")
            self.assertEqual([item.id for item in adapter.state.basket.items], ["document:current.md"])

            adapter.clear_basket()
            self.assertEqual(adapter.state.basket.items, [])

    def test_document_lifecycle_delegates_to_engine_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_root = Path(tmp)
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            adapter.open_project(project_root)

            created = adapter.create_document(
                category="Drafts",
                title="Working Draft.md",
                content="# Working Draft\n",
                document_type="draft",
            )
            self.assertEqual(created.id, "drafts/Working Draft.md")
            self.assertFalse((project_root / "drafts" / "Working Draft.md").exists())
            self.assertEqual(adapter.read_document(created.id), "# Working Draft\n")

            source = project_root / "source.md"
            source.write_text("# Source\n", encoding="utf-8")
            imported = adapter.import_markdown_document(source_path=source, category="Literature")
            self.assertEqual(imported.id, "literature/source.md")

            renamed = adapter.rename_document(imported.id, "Renamed Source.md")
            self.assertEqual(renamed.id, "literature/Renamed Source.md")

            trashed = adapter.delete_document(created.id, display_label="Working Draft")
            self.assertTrue(trashed.metadata["trashed"])
            self.assertTrue(trashed.metadata["trashed_at"])
            self.assertEqual(trashed.label, "Working Draft")
            self.assertFalse((project_root / "drafts" / "Working Draft.md").exists())
            self.assertFalse(Path(trashed.path).exists())
            listed_trash = adapter.list_trash_items()
            self.assertEqual([item.id for item in listed_trash], [trashed.id])
            self.assertEqual(listed_trash[0].label, "Working Draft")
            trash_snapshot = adapter.read_trash_document(trashed.id)
            self.assertEqual(trash_snapshot.document_id, trashed.id)
            self.assertIn("Working Draft", trash_snapshot.content)

            restored = adapter.restore_trash_document(trashed.id)
            self.assertEqual(restored.id, created.id)
            self.assertFalse((project_root / "drafts" / "Working Draft.md").exists())
            self.assertEqual(adapter.read_document(restored.id), "# Working Draft\n")

            trashed_again = adapter.delete_document(restored.id)
            permanently_deleted = adapter.permanently_delete_trash_document(trashed_again.id)
            self.assertEqual(permanently_deleted.metadata["original_id"], restored.id)
            self.assertFalse(Path(permanently_deleted.path).exists())

    def test_document_lifecycle_accepts_explicit_relative_paths_for_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_root = Path(tmp)
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            adapter.open_project(project_root)

            created = adapter.create_document(
                category="Memos",
                title="same.md",
                content="# A\n",
                document_type="memo",
                relative_path="memos/folder-a/same.md",
            )
            self.assertEqual(created.id, "memos/folder-a/same.md")

            source = project_root / "same.md"
            source.write_text("# B\n", encoding="utf-8")
            imported = adapter.import_markdown_document(
                source_path=source,
                category="Memos",
                relative_path="memos/folder-b/same.md",
            )
            self.assertEqual(imported.id, "memos/folder-b/same.md")

            moved = adapter.move_document(created.id, "memos/folder-c/same.md")
            self.assertEqual(moved.id, "memos/folder-c/same.md")
            self.assertFalse((project_root / "memos/folder-a/same.md").exists())
            self.assertFalse((project_root / "memos/folder-c/same.md").exists())
            self.assertEqual(adapter.read_document(moved.id), "# A\n")



if __name__ == "__main__":
    unittest.main()
