from __future__ import annotations

import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

REPO_ROOT = Path(__file__).resolve().parents[2]
for package_root in (REPO_ROOT / "engine" / "src", REPO_ROOT / "shared" / "src", REPO_ROOT / "client-textual" / "src"):
    root_text = str(package_root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)

from exegesis_textual.engine_adapter import ShellEngineAdapter

CLIENT_SRC = REPO_ROOT / "client-textual" / "src" / "exegesis_textual"
BOUNDARY_MODULES = (
    CLIENT_SRC / "layout" / "trust_controller.py",
    CLIENT_SRC / "layout" / "onboarding_controller.py",
    CLIENT_SRC / "layout" / "local_search_controller.py",
    CLIENT_SRC / "layout" / "generated_ui_controller.py",
    CLIENT_SRC / "panes" / "document_pane.py",
    CLIENT_SRC / "panes" / "document_preview.py",
)


def _engine_imports(path: Path) -> list[str]:
    modules = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
    return [name for name in modules if name == "exegesis_engine" or name.startswith("exegesis_engine.")]


class TrustControllerEngineBoundaryTests(unittest.TestCase):
    def test_trust_controller_and_document_pane_reach_the_engine_only_through_its_api(self):
        for path in BOUNDARY_MODULES:
            with self.subTest(module=path.name):
                outside = [name for name in _engine_imports(path)
                           if name != "exegesis_engine.api" and not name.startswith("exegesis_engine.api.")]
                self.assertEqual(outside, [])

    def test_rejected_credentials_are_only_envelope_authentication_failures(self):
        from exegesis_engine.storage.sqlite_store import EnvelopeAuthenticationError, TrustStoreOpenError
        from exegesis_textual.services.project_security import credentials_were_rejected

        rejected = TrustStoreOpenError("open failed")
        rejected.__cause__ = EnvelopeAuthenticationError("bad key")
        unrelated = TrustStoreOpenError("open failed")
        unrelated.__cause__ = OSError("disk")
        self.assertTrue(credentials_were_rejected(rejected))
        self.assertFalse(credentials_were_rejected(unrelated))
        self.assertFalse(credentials_were_rejected(TrustStoreOpenError("no cause")))
        self.assertFalse(credentials_were_rejected(EnvelopeAuthenticationError("not wrapped")))

    def test_support_bundle_export_requires_an_open_project(self):
        adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        try:
            self.assertFalse(adapter.has_open_project)
            with self.assertRaises(RuntimeError):
                adapter.export_support_bundle()
        finally:
            adapter.service.close()

    def test_support_bundle_export_writes_redacted_sources_inside_the_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            adapter.open_project(root)
            try:
                self.assertTrue(adapter.has_open_project)
                adapter.create_document(category="Drafts", title="Private", content="SYNTHETIC-PRIVATE-RESEARCH-TEXT",
                                        document_type="draft")
                path = adapter.export_support_bundle()
            finally:
                adapter.service.close()
            self.assertEqual(path.parent, root / ".support")
            text = path.read_text(encoding="utf-8")
            payload = json.loads(text)
            self.assertEqual(set(payload), {"bundle", "sources"})
            self.assertTrue(payload["sources"])
            self.assertNotIn("SYNTHETIC-PRIVATE-RESEARCH-TEXT", text)

    def test_local_support_export_withholds_queue_identities(self):
        from exegesis_engine.rag.index_queue import ProjectStoreIndexJobStore
        from exegesis_engine.rag.index_status import IndexJob

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            device = Path(directory) / "device.json"
            password = "synthetic-password"
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            try:
                adapter.service.open_project(root, password=password, device_identity_path=device)
                item = adapter.create_document(category="Drafts", title="Queue fixture",
                                               content="Synthetic draft", document_type="draft")
                db = adapter.project_database
                jobs = {job["job_id"]: job for job in db.get_indexing_jobs()}
                self.assertEqual(len(jobs), 1)
                canonical_id, canonical_job = next(iter(jobs.items()))
                self.assertRegex(canonical_id, r"^rag-document-[0-9a-f]{32}$")
                self.assertEqual(canonical_job["payload"]["source_id"], item.id)

                queue = ProjectStoreIndexJobStore(db)
                injected = {
                    "SyntheticPrivateJobLabel": "SyntheticPrivateSourceLabel",
                    "rag-document-0123456789ab5def8123456789abcdef": "SyntheticOpaqueLookalikeSource",
                }
                for job_id, source_id in injected.items():
                    queue.enqueue_job(IndexJob(job_id=job_id, source_id=source_id, text="Synthetic queue input"))
                jobs = db.get_indexing_jobs()
                histories = {job_id: db.get_indexing_job_history(job_id) for job_id in (canonical_id, *injected)}
                diagnostics = {job_id: db.get_indexing_job_diagnostics_by_job_id(job_id) for job_id in injected}

                path = adapter.export_support_bundle()
                bundle = db.get_support_bundle(path.stem)
                stored_sources = db.get_support_bundle_sources(path.stem)
                self.assertEqual(db.get_latest_support_bundle(), bundle)
                self.assertEqual(db.get_all_support_bundles(), [bundle])
                self.assertEqual(db.get_all_support_bundle_sources(), stored_sources)
                indexed = {row["redacted_data"]["job_id"]: row for row in stored_sources
                           if row["source_kind"] == "indexing_queue"}
                self.assertEqual(set(indexed), {canonical_id, *injected})
                for job_id, source_id in injected.items():
                    data = indexed[job_id]["redacted_data"]
                    self.assertEqual(data["payload"]["source_id"], source_id)
                    self.assertEqual(data["latest_event_payload"]["source_id"], source_id)
                    self.assertEqual(data["history"][0]["payload"]["source_id"], source_id)
                self.assertEqual(db.get_indexing_jobs(), jobs)
            finally:
                adapter.service.close()

            reopened = ShellEngineAdapter(trusted_ui_boundary=True)
            try:
                reopened.service.open_project(root, password=password, device_identity_path=device)
                db = reopened.project_database
                self.assertEqual(db.get_support_bundle_sources(path.stem), stored_sources)
                self.assertEqual(db.get_indexing_jobs(), jobs)
                for job_id, history in histories.items():
                    self.assertEqual(db.get_indexing_job_history(job_id), history)
                for job_id, diagnostic in diagnostics.items():
                    self.assertEqual(db.get_indexing_job_diagnostics_by_job_id(job_id), diagnostic)
            finally:
                reopened.service.close()

            raw = path.read_text(encoding="utf-8")
            for private in (canonical_id, *injected.keys(), *injected.values()):
                with self.subTest(identifier=private):
                    self.assertFalse(private in raw, "Queue identity was written to the exported file")
            payload = json.loads(raw)
            self.assertEqual(payload["bundle"], bundle)
            self.assertEqual(len(payload["sources"]), len(stored_sources))
            for exported, stored in zip(payload["sources"], stored_sources, strict=True):
                if exported["source_kind"] == "indexing_queue":
                    data = stored["redacted_data"]
                    data["job_id"] = "[REDACTED]"
                    for row in (data["payload"], data["latest_event_payload"], data["history"][0]["payload"]):
                        row["source_id"] = "[REDACTED]"
                self.assertEqual(exported, stored)

    def test_layout_modules_do_not_reach_private_app_service_attributes(self):
        for path in BOUNDARY_MODULES:
            with self.subTest(module=path.name):
                reaches = []
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                    if not isinstance(node, ast.Attribute) or not node.attr.startswith("_"):
                        continue
                    owner = node.value
                    if (isinstance(owner, ast.Name) and owner.id == "service") or (
                            isinstance(owner, ast.Attribute) and owner.attr == "service"):
                        reaches.append(f"{node.lineno}:{node.attr}")
                self.assertEqual(reaches, [])

    def test_project_security_operations_require_an_open_project(self):
        adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        try:
            self.assertIsNone(adapter.project_database)
            operations = (
                lambda: adapter.project_id(),
                lambda: adapter.set_project_metadata("synthetic-key", {}),
                adapter.capture_recovery_key_rotation_target,
            )
            for operation in operations:
                with self.assertRaises(RuntimeError):
                    operation()
            with adapter.confirmation_context(True, "button", "button"):
                with self.assertRaises(RuntimeError):
                    adapter.change_unlocked_project_password("synthetic-project-id", "synthetic-new")
        finally:
            adapter.service.close()

    def test_project_identity_and_metadata_use_the_open_project_database(self):
        from exegesis_engine.api.project_credentials import ProjectCredentialTarget

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            adapter = ShellEngineAdapter()
            adapter.service.open_project(root, password="synthetic-password",
                                         device_identity_path=Path(directory) / "device.json")
            try:
                target = ProjectCredentialTarget.capture(root)
                self.assertEqual(adapter.project_id(), target.project_id)
                adapter.set_project_metadata("synthetic-key", {})
                self.assertEqual(adapter.project_database.get_project_metadata("synthetic-key"), {})
            finally:
                adapter.service.close()

    def test_project_password_changes_have_no_direct_database_adapter_methods(self):
        for name in ("rewrap_project_password", "reset_project_password_with_recovery_key"):
            with self.subTest(method=name):
                self.assertFalse(hasattr(ShellEngineAdapter, name))

    def test_created_recovery_key_is_only_returned_to_the_approving_creator(self):
        from exegesis_engine.api.project_credentials import CreatedProjectRecovery

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            self.addCleanup(adapter.service.close)

            with self.assertRaises(PermissionError):
                adapter.create_password_protected_project(root, password="synthetic-password")
            with adapter.confirmation_context(True, "model", "model"):
                with self.assertRaises(PermissionError):
                    adapter.create_password_protected_project(root, password="synthetic-password")
            with adapter.confirmation_context(False, "button", "button"):
                with self.assertRaises(PermissionError):
                    adapter.create_password_protected_project(root, password="synthetic-password")
            self.assertFalse(root.exists())

            with adapter.confirmation_context(True, "button", "button"):
                created = adapter.create_password_protected_project(root, password="synthetic-password")
            self.assertIsInstance(created, CreatedProjectRecovery)
            self.assertFalse(created.recovery_key in repr(created))
            self.assertEqual(created.target.root, root.resolve())
            created.target.require_current()
            adapter.service.close()

            state = adapter.open_project(root, recovery_key=created.recovery_key,
                expected_project_id=created.target.project_id)
            self.assertEqual(state.current_project_id_or_path, str(root))
            self.assertEqual(adapter.project_id(), created.target.project_id)
            self.assertFalse(hasattr(state, "recovery_key"))

    def test_recovery_rotation_requires_explicit_credentials_and_trusted_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            device = Path(directory) / "device.json"
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            self.addCleanup(adapter.service.close)
            password, old_key = "synthetic-password", "synthetic-old-key"
            adapter.service.open_project(root, password=password, recovery_key=old_key, device_identity_path=device)
            target = adapter.capture_recovery_key_rotation_target()
            with self.assertRaises(PermissionError):
                adapter.rotate_unlocked_project_recovery_key(target, password=password)
            with adapter.confirmation_context(True, "model", "model"):
                with self.assertRaises(PermissionError):
                    adapter.rotate_unlocked_project_recovery_key(target, recovery_key=old_key)
            with adapter.confirmation_context(False, "button", "button"):
                with self.assertRaises(PermissionError):
                    adapter.rotate_unlocked_project_recovery_key(target, recovery_key=old_key)
            with adapter.confirmation_context(True, "button", "button"):
                for credentials in ({}, {"password": ""}, {"password": password, "recovery_key": old_key}):
                    with self.subTest(fields=tuple(credentials)), self.assertRaises(ValueError):
                        adapter.rotate_unlocked_project_recovery_key(target, **credentials)
                target.require_current()
                new_key = adapter.rotate_unlocked_project_recovery_key(target, recovery_key=old_key)
            adapter.service.close()
            adapter.service.open_project(root, recovery_key=new_key, expected_project_id=target.project_id,
                device_identity_path=device, existing_only=True)
            self.assertTrue(adapter.project_database.verify_password(password))
            self.assertFalse(adapter.project_database.verify_recovery_key(old_key))

    def test_index_attachment_is_limited_to_the_current_project(self):
        from exegesis_textual.services.local_search import ProjectIndexRuntime

        adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        service = adapter.service
        runtime = ProjectIndexRuntime.__new__(ProjectIndexRuntime)
        runtime.attach_retrieval = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                adapter.open_project(root, password="synthetic-index-passphrase")
                runtime.store = object()
                self.assertFalse(runtime.bind_project_retrieval(service))
                runtime.attach_retrieval.assert_not_called()
                runtime.store = adapter.project_store
                self.assertTrue(runtime.bind_project_retrieval(service))
                runtime.attach_retrieval.assert_called_once()
                self.assertIs(runtime.attach_retrieval.call_args.args[0], service._retrieval_service)
            finally:
                service.close()
        self.assertFalse(runtime.bind_project_retrieval(service))
        runtime.attach_retrieval.assert_called_once()


class PasswordChangeBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_password_change_is_refused_once_the_service_released_the_project(self):
        from exegesis_engine.api.project_credentials import ProjectCredentialTarget
        from exegesis_textual.layout.trust_controller import TrustControllerMixin
        from exegesis_textual.services.project_security import ProjectCredentials

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        self.addCleanup(adapter.service.close)
        root = directory / "project"
        old_password, new_password = "synthetic-old-password", "synthetic-new-password"
        adapter.service.open_project(root, password=old_password, device_identity_path=directory / "device.json")
        target = ProjectCredentialTarget.capture(root, expected_project_id=adapter.project_id())
        modals = []

        async def push_screen_wait(modal):
            modals.append(modal)
            if len(modals) == 1:
                # Close the actual service while the password modal is open.
                adapter.service.close()
                return ProjectCredentials(password=new_password)
            return None

        async def trust_io(function, *args, **kwargs):
            return function(*args, **kwargs)

        host = SimpleNamespace(_project_ready=True, _project_root=root, _engine_adapter=adapter,
            _unlocked_project_access=(root, ProjectCredentials(password=old_password)),
            push_screen_wait=push_screen_wait, _trust_io=trust_io, _set_status=Mock(),
            _remember_changed_password=AsyncMock())
        await TrustControllerMixin._change_authenticated_project_password(host)
        self.assertFalse(adapter.has_open_project)
        target.require_current()
        target.verify_password(old_password)
        with self.assertRaises(ValueError):
            target.verify_password(new_password)
        host._remember_changed_password.assert_not_awaited()
        self.assertEqual(len(modals), 2)
        self.assertIn("could not be changed", modals[1].message_text)


class SupportBundleBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_confirmation_keeps_the_project_that_opened_it(self):
        from exegesis_textual.layout.trust_modals import ChoiceModal
        from test_terminal_mistral_chat import FakeBackend, ShellWorkflowTestApp

        with tempfile.TemporaryDirectory() as tmp:
            app = ShellWorkflowTestApp(FakeBackend(), Path(tmp))
            async with app.run_test(size=(120, 36)) as pilot:
                first = app._project_root
                second = Path(tmp) / "another"
                adapter = app._engine_adapter

                result = await app.dispatch_app_action("support_bundle", source="button")
                self.assertEqual(result.status, "completed")
                await pilot.pause()
                self.assertIsInstance(app.screen, ChoiceModal)
                self.assertEqual(app.screen.title_text, "Local Support Bundle")
                reviewed = adapter.state.project
                await app._trust_io(adapter.open_project, second)
                app._project_root = second
                self.assertTrue(await pilot.click("#trust-create"))
                await pilot.pause()
                self.assertEqual(app.screen.title_text, "Support Bundle Not Saved")
                self.assertFalse((first / ".support").exists())
                self.assertFalse((second / ".support").exists())
                self.assertEqual(adapter.project_database.get_all_support_bundles(), [])
                with self.assertRaisesRegex(RuntimeError, "Review the current project"):
                    await app._trust_io(adapter.export_support_bundle, project=reviewed)
                self.assertEqual(adapter.project_database.get_all_support_bundles(), [])
                self.assertTrue(await pilot.click("#trust-close"))
                await pilot.pause()

                await app.dispatch_app_action("support_bundle", source="button")
                await pilot.pause()
                self.assertTrue(await pilot.click("#trust-create"))
                await pilot.pause()
                self.assertEqual(app.screen.title_text, "Support Bundle Saved")
                self.assertEqual(len(list((second / ".support").glob("*.json"))), 1)
                self.assertEqual(len(adapter.project_database.get_all_support_bundles()), 1)
                self.assertTrue(await pilot.click("#trust-close"))


if __name__ == "__main__":
    unittest.main()
