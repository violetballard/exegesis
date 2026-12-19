import asyncio
from copy import deepcopy
import json
import os
import shutil
import sqlite3
import tempfile
from threading import Event
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch, Mock
from uuid import uuid4

from textual.widgets import Button, Input, OptionList
from exegesis_engine.api.notebook_metadata import load_shared_notebook
from exegesis_engine.audit.payload_sanitizer import payload_fingerprint
from exegesis_engine.storage.project_store import ProjectStore
from exegesis_engine.storage.sqlite_store import TrustStoreDB
from exegesis_textual.actions.registry import get_app_action_spec
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.layout.modals import OpenProjectModal, NewProjectModal, DeleteProjectConfirmModal, ModelSettingsModal
from exegesis_textual.layout.trust_modals import ProjectUnlockModal, RecoveryKeyModal, SettingsPickerModal, ChangeProjectPasswordModal
from exegesis_textual.panes.document_pane import DocumentPane, DOCUMENT_FIXTURES, new_document_registry
from exegesis_textual.workflow.workflow_pane import WorkflowPane
from exegesis_textual.services import setup
from exegesis_textual.services.credentials import InMemoryCredentialStore, CredentialStoreError
from exegesis_textual.services.project_security import ProjectCredentials, ProjectCredentialStore
from exegesis_textual.workflow.mistral_chat import MistralChatBackend


class ProjectLockTests(unittest.IsolatedAsyncioTestCase):
    def test_lock_shortcut_decodes_from_standard_terminal_control_byte(self):
        from textual._xterm_parser import XTermParser
        keys = [event.key for event in XTermParser().feed("\x0c")]
        self.assertEqual(keys, [get_app_action_spec("lock_project").shortcut])

    def setUp(self):
        # Reopened memo numbering must not inherit another test's dynamic UI slugs.
        fixtures = {
            slug: deepcopy(fixture) for slug, fixture in DOCUMENT_FIXTURES.items()
            if not (slug.startswith("memo-") and slug[5:].isdigit())
        }
        self.enterContext(patch.dict(DOCUMENT_FIXTURES, fixtures, clear=True))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(self.root / "settings.json"),
            "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        self.project = self.root / "projects" / "lock-test"
        store = ProjectStore(self.project, password="synthetic-password")
        store.create_document("drafts/current_draft.md", "Original test content")
        self.credentials = ProjectCredentialStore(InMemoryCredentialStore())
        self.credentials.remember_verified(self.project, ProjectCredentials(password="synthetic-password", remember=True), store.db)
        credentials_patch = patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=self.credentials)
        credentials_patch.start()
        self.addCleanup(credentials_patch.stop)
        store_patch = patch("exegesis_textual.services.project_security.ProjectCredentialStore", return_value=self.credentials)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        for step in setup.STEPS:
            setup.complete_setup_step(step)
        setup.save_sharing_preference(False)

    def make_app(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent)
        app._set_status = Mock()
        return app

    async def wait_for(self, pilot, predicate):
        for _ in range(120):
            await pilot.pause(0.05)
            if predicate():
                await pilot.pause()
                return
        app = pilot.app
        self.fail(f"UI transition did not complete: ready={app._project_ready}, locking={app._locking_project}, screen={type(app.screen).__name__}, status={app._set_status.call_args}")

    async def test_new_memo_checks_stored_names_after_reopen_and_reports_failure_safely(self):
        retained = "memos/memo_02.md"
        content = "Retained synthetic memo"
        ProjectStore(self.project, password="synthetic-password").create_document(retained, content)
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            self.assertEqual(app._document_id_by_slug.get("memo-01"), retained)
            store = app._engine_adapter.service._project_store
            history = store.db.get_document_history(retained)
            self.assertTrue(await pilot.click("#top-new-memo"))
            await self.wait_for(pilot, lambda: "memos/memo_03.md" in app._document_id_by_slug.values())
            self.assertEqual(app.query_one(DocumentPane).active_document.location, "memos/memo_03.md")
            self.assertEqual(app._engine_adapter.read_document(retained), content)
            self.assertEqual(store.db.get_document_history(retained), history)

            with patch.object(app._engine_adapter, "create_document", side_effect=OSError("synthetic private storage details")), \
                    patch.object(app, "notify") as notify:
                self.assertTrue(await pilot.click("#top-new-memo"))
                await self.wait_for(pilot, lambda: notify.called)
                notify.assert_called_once_with("Could not create a new memo.", severity="error")
            self.assertEqual(app._engine_adapter.read_document(retained), content)

    async def test_project_browser_highlights_current_and_mouse_selection_does_not_open(self):
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            other = self.project.parent / "aaa-other"
            await asyncio.to_thread(ProjectStore, other, password="synthetic-other-password")
            await pilot.click("#project-open-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            browser = app.screen
            options = browser.query_one(OptionList)
            change = browser.query_one("#project-picker-password", Button)
            active_index = options.get_option_index(self.project.name)
            other_index = options.get_option_index(other.name)
            self.assertNotEqual(active_index, 0)
            self.assertEqual(options.highlighted, active_index)
            self.assertFalse(change.disabled)

            def offset(index):
                return (options.content_region.x - options.region.x + 2,
                        options.content_region.y - options.region.y + index)

            with patch.object(app, "shell_open_project_from_browser", wraps=app.shell_open_project_from_browser) as open_project:
                self.assertTrue(await pilot.click(options, offset=offset(other_index)))
                await pilot.pause()
                self.assertIs(app.screen, browser)
                self.assertEqual(options.highlighted, other_index)
                self.assertTrue(change.disabled)
                self.assertTrue(await pilot.click(options, offset=offset(active_index)))
                await pilot.pause()
                self.assertIs(app.screen, browser)
                self.assertEqual(options.highlighted, active_index)
                self.assertFalse(change.disabled)
                open_project.assert_not_called()
                self.assertTrue(await pilot.click(change))
                await self.wait_for(pilot, lambda: isinstance(app.screen, ChangeProjectPasswordModal))
                await pilot.click("#trust-cancel")
                await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening)
                open_project.assert_not_called()

                self.assertTrue(await pilot.click(options, offset=offset(other_index), times=2))
                await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
                self.assertEqual(open_project.call_count, 1)
                self.assertEqual(open_project.call_args.args[1].slug, other.name)
                self.assertEqual(app._project_root, self.project)
                await pilot.click("#trust-cancel")
                await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening)
                for activation in ("enter", "button"):
                    open_project.reset_mock()
                    if activation == "enter":
                        await pilot.press("enter")
                    else:
                        await pilot.click("#project-picker-open")
                    await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
                    self.assertEqual(open_project.call_count, 1)
                    self.assertEqual(open_project.call_args.args[1].slug, other.name)
                    await pilot.click("#trust-cancel")
                    await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening)
                self.assertEqual(app._project_root, self.project)

    async def test_browser_unlock_uses_the_selected_encrypted_project_name(self):
        selected_root = self.project.parent / "reviewed-folder"
        password = "synthetic-reviewed-password"
        selected_name = "Reviewed Research"
        label = "drafts/current_draft.md"
        selected = ProjectStore(selected_root, password=password)
        selected.db.set_project_metadata("project_name", selected_name)
        selected.create_document(label, "Selected synthetic draft")
        manifest = selected_root / ".exegesis" / "project.json"
        manifest.parent.mkdir(exist_ok=True)

        def write_manifest(name):
            manifest.write_text(json.dumps({
                "name": name, "slug": selected_root.name, "confidentiality": "non_confidential",
            }), encoding="utf-8")

        write_manifest("Another Project")
        selected_id = selected.project_id
        selected_image = selected.db._db_path.read_bytes()
        name_key = {"value_fingerprint": payload_fingerprint("project_name"), "char_count": len("project_name")}

        def name_updates(store):
            return [row for row in store.db.get_audit_events("project.metadata_updated")
                    if row["payload"].get("key") == name_key]

        metadata_events = name_updates(selected)
        self.assertEqual(len(metadata_events), 1)
        version = selected.db.get_document_history(label)[0]
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            independent_id = app._engine_adapter.project_id()
            self.assertNotEqual(independent_id, selected_id)

            async def select_project():
                await app.dispatch_app_action("open_project_browser", source="button")
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
                browser = app.screen
                browser.query_one(OptionList).highlighted = next(
                    index for index, row in enumerate(browser._projects) if row.slug == selected_root.name
                )
                await pilot.pause()
                self.assertTrue(await pilot.click("#project-picker-open"))
                return browser

            browser = await select_project()
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            await pilot.click("#trust-cancel")
            await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening)
            self.assertEqual(app._engine_adapter.project_id(), independent_id)
            self.assertEqual(selected.db._db_path.read_bytes(), selected_image)

            self.assertTrue(await pilot.click("#project-picker-open"))
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            app.screen.query_one("#project-password", Input).value = password
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: app._project_root == selected_root and app.screen is app.default_screen)
            self.assertEqual(app._engine_adapter.project_id(), selected_id)
            self.assertEqual(app._engine_adapter.read_document(label), "Selected synthetic draft")
            self.assertEqual(selected.get_project_name(), selected_name)
            self.assertEqual(app._current_project_name, selected_name)
            self.assertEqual(name_updates(selected), metadata_events)
            authorship = app._engine_adapter.service.get_mutation_authorship_evidence(version["version_id"])
            self.assertTrue(authorship["signature_valid"])
            self.assertTrue(authorship["envelope_valid"])
            with self.assertRaisesRegex(RuntimeError, "reviewed project is no longer open"):
                app._engine_adapter.read_open_project_name(selected_root, expected_project_id=independent_id)
            with self.assertRaisesRegex(RuntimeError, "reviewed project is no longer open"):
                app._engine_adapter.read_open_project_name(self.project, expected_project_id=selected_id)

            write_manifest("A Different Project")
            unlocked_adapter = app._engine_adapter
            await select_project()
            await self.wait_for(pilot, lambda: app.screen is app.default_screen)
            self.assertIs(app._engine_adapter, unlocked_adapter)
            self.assertEqual(app._current_project_name, selected_name)
            self.assertEqual(app._engine_adapter.project_id(), selected_id)

        reopened = ProjectStore(selected_root, password=password, project_id=selected_id, existing_only=True)
        self.assertEqual(reopened.get_project_name(), selected_name)
        self.assertEqual(reopened.db.read_document(label), "Selected synthetic draft")
        self.assertEqual(reopened.db.get_document_history(label), [version])
        self.assertEqual(name_updates(reopened), metadata_events)
        independent = ProjectStore(self.project, password="synthetic-password", project_id=independent_id, existing_only=True)
        self.assertEqual(independent.db.read_document(label), "Original test content")

    async def test_browser_preserves_the_configured_developer_fixture_display_name(self):
        prepared = self.project.parent / "sqlite-stock-test"
        password = "synthetic-fixture-password"
        store = ProjectStore(prepared, password=password)
        store.db.set_project_metadata("project_name", "building")
        store.create_document("drafts/current_draft.md", "Synthetic prepared draft")
        manifest = prepared / ".exegesis" / "project.json"
        manifest.parent.mkdir(exist_ok=True)
        manifest.write_text(json.dumps({"name": "Other Manifest Title", "slug": prepared.name}), encoding="utf-8")
        marker = self.root / "test-repo/.codex/shell/stock-fixture/state.json"
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps({"target": str(prepared)}), encoding="utf-8")
        repo = self.root / "test-repo"
        app = self.make_app()
        with patch.object(app, "_repo_root", return_value=repo), patch(
                "exegesis_textual.services.projects.is_local_developer_mode", return_value=True):
            async with app.run_test(size=(180, 52)) as pilot:
                await self.wait_for(pilot, lambda: app._project_ready)
                self.assertEqual(app._project_root, self.project)
                await app.dispatch_app_action("open_project_browser", source="button")
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
                browser = app.screen
                browser.query_one(OptionList).highlighted = next(
                    index for index, row in enumerate(browser._projects) if row.slug == prepared.name
                )
                await pilot.pause()
                self.assertTrue(await pilot.click("#project-picker-open"))
                await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
                app.screen.query_one("#project-password", Input).value = password
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: app._project_root == prepared and app.screen is app.default_screen)
                self.assertEqual(app._engine_adapter.project_id(), store.project_id)
                self.assertEqual(app._current_project_name, "SQLite Stock Test")
                self.assertEqual(store.get_project_name(), "building")

    async def test_locked_unlock_retries_authentication_but_not_storage_errors(self):
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            await pilot.click("#shell-footer-lock")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            browser = app.screen
            await pilot.click("#project-picker-open")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            await pilot.press(*"wrong-test-password", "enter")
            await self.wait_for(pilot, lambda: app.screen.has_class("unlock-failed"))
            await pilot.click("#trust-ok")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            password = app.screen.query_one("#project-password", Input)
            self.assertEqual(password.value, "")
            self.assertTrue(password.password)
            self.assertTrue(browser._opening)
            self.assertFalse(app._project_ready)
            self.assertIsNone(app._unlocked_project_access)
            self.assertFalse(app.query_one("#document-column").display)
            self.assertTrue(setup.manual_unlock_required())
            with patch("exegesis_textual.layout.trust_controller.ShellEngineAdapter.open_existing_project_for_unlock",
                       side_effect=OSError("synthetic storage failure")):
                await pilot.press(*"synthetic-password", "enter")
                await self.wait_for(pilot, lambda: app.screen.has_class("unlock-failed"))
                await pilot.click("#trust-ok")
                await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening)
            self.assertFalse(app._project_ready)
            self.assertIsNone(app._unlocked_project_access)
            self.assertTrue(setup.manual_unlock_required())

    async def test_lock_saves_stops_requests_and_requires_password_even_after_restart(self):
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            button = app.query_one("#shell-footer-lock", Button)
            self.assertEqual(button.parent.id, "shell-footer-actions")
            self.assertFalse(list(app.query("#shell-footer-restart")))
            self.assertEqual(get_app_action_spec("lock_project", include_local_developer=False).shortcut, "ctrl+l")
            self.assertIn("Ctrl+L", button.label.plain)
            result = await app.dispatch_app_action("lock_project", source="model")
            self.assertEqual(result.status, "refused")
            document = app.query_one(DocumentPane).active_document
            DOCUMENT_FIXTURES[document.slug].content = "Saved by lock"
            app._dirty_document_slugs.add(document.slug)
            pane = app.query_one(WorkflowPane)
            chat = pane.active_chat
            chat.generating = True
            worker = pane.run_worker(asyncio.Event().wait(), group="test-generation")
            pane._workers[chat.slug] = worker
            with patch.object(pane._backend, "cancel") as cancel:
                await pilot.click("#shell-footer-lock")
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
                cancel.assert_called_with(chat.slug)
            self.assertFalse(worker.is_running)
            self.assertFalse(app._project_ready)
            self.assertIsNone(app._unlocked_project_access)
            self.assertIsNone(app._engine_adapter.service._project_store)
            self.assertFalse(app._document_id_by_slug)
            self.assertFalse(app.query_one("#document-column").display)
            self.assertTrue(setup.manual_unlock_required())
            self.assertIsNotNone(self.credentials.remembered(self.project))
            self.assertEqual(ProjectStore(self.project, password="synthetic-password").db.read_document("drafts/current_draft.md"), "Saved by lock")
            await pilot.click("#project-picker-open")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            await pilot.press("escape")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            self.assertTrue(setup.manual_unlock_required())

        # A fresh app must show the browser, not use the remembered password.
        app = self.make_app()
        with patch.object(self.credentials, "remembered", wraps=self.credentials.remembered) as lookup:
            async with app.run_test(size=(180, 52)) as pilot:
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
                self.assertFalse(app._project_ready)
                await pilot.click("#project-picker-open")
                await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
                app.screen.query_one("#project-password", Input).value = "wrong-password"
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: app.screen.has_class("unlock-failed"))
                self.assertTrue(setup.manual_unlock_required())
                await pilot.click("#trust-ok")
                await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
                self.assertEqual(app.screen.query_one("#project-password", Input).value, "")
                app.screen.query_one("#project-password", Input).value = "synthetic-password"
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: app._project_ready and app.screen is app.default_screen)
                lookup.assert_not_called()
                self.assertFalse(setup.manual_unlock_required())
                results = []
                original_dispatch = app.dispatch_app_action
                async def capture_dispatch(*args, **kwargs):
                    result = await original_dispatch(*args, **kwargs)
                    results.append(result)
                    return result
                with patch.object(app, "dispatch_app_action", side_effect=capture_dispatch) as dispatch:
                    await pilot.press("ctrl+l")
                    self.assertTrue(any(call.args == ("lock_project",) for call in dispatch.call_args_list), dispatch.call_args_list)
                    self.assertEqual(results[0].status, "completed", results[0].message)
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
                self.assertTrue(setup.manual_unlock_required())

    async def test_shell_given_its_own_document_registry_uses_and_blanks_only_that_registry(self):
        shared_before = {slug: (fixture.title, fixture.content) for slug, fixture in DOCUMENT_FIXTURES.items()}
        registry = new_document_registry()
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent,
                           document_registry=registry)
        app._set_status = Mock()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            self.assertIs(app.document_registry, registry)
            self.assertIs(app.query_one(DocumentPane)._document_registry, registry)
            self.assertIs(app.query_one(WorkflowPane)._document_registry, registry)
            document = app.query_one(DocumentPane).active_document
            self.assertIs(document, registry[document.slug])
            self.assertEqual(document.content, "Original test content")
            await pilot.click("#shell-footer-lock")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            self.assertTrue(registry)
            self.assertTrue(all(not fixture.content for fixture in registry.values()))
        self.assertEqual({slug: (fixture.title, fixture.content) for slug, fixture in DOCUMENT_FIXTURES.items()}, shared_before)

    async def test_save_failure_preserves_unsaved_edits_and_does_not_claim_locked(self):
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            document = app.query_one(DocumentPane).active_document
            DOCUMENT_FIXTURES[document.slug].content = "Unsaved test content"
            app._dirty_document_slugs.add(document.slug)
            with patch.object(app, "_save_dirty_documents", return_value=False):
                await pilot.click("#shell-footer-lock")
                await pilot.pause()
                await self.wait_for(pilot, lambda: not app._locking_project)
            self.assertTrue(app._project_ready)
            self.assertFalse(setup.manual_unlock_required())
            self.assertEqual(DOCUMENT_FIXTURES[document.slug].content, "Unsaved test content")

    async def test_forget_saved_password_stays_forgotten_until_explicitly_remembered(self):
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            db = app._engine_adapter.service._project_store.db
            envelope = db._envelope_path.read_bytes()
            await app.dispatch_app_action("project_security", source="button")
            await self.wait_for(pilot, lambda: bool(app.screen.query("#trust-forget")))
            self.assertEqual(app.screen.query_one("#trust-forget", Button).label.plain, "Forget saved password")
            await pilot.click("#trust-forget")
            await self.wait_for(pilot, lambda: not app._unlocked_project_access[1].remember)
            self.assertIsNone(self.credentials.remembered(self.project))
            self.assertTrue(app._project_ready)
            self.assertTrue(db.verify_password("synthetic-password"))
            self.assertEqual(db._envelope_path.read_bytes(), envelope)
            self.assertEqual(app.screen.title_text, "Project Security")
            await pilot.click("#trust-close")
            await app.action_open_project_browser()
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            await pilot.click("#project-picker-open")
            await self.wait_for(pilot, lambda: app._project_ready and app.screen is app.default_screen)
            self.assertIsNone(self.credentials.remembered(self.project))
            self.assertFalse(app._unlocked_project_access[1].remember)

        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            self.assertFalse(app._project_ready)
            app.screen.query_one("#project-password", Input).value = "synthetic-password"
            app.screen.query_one("#project-remember").value = True
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: app._project_ready)
            self.assertTrue(self.credentials.remembered(self.project).remember)

    async def test_browser_cached_retry_does_not_remember_against_a_changed_envelope(self):
        from exegesis_textual.layout.project_unlock import ProjectUnlockCoordinator

        other = self.project.parent / "other"
        password, stale = "synthetic-current-password", "synthetic-outdated-password"
        selected = ProjectStore(other, password=password)
        document = "drafts/current_draft.md"
        selected.create_document(document, "Selected project draft")
        selected_id = selected.project_id
        keyring = self.credentials.store
        keyring.set_secret(selected_id, stale)
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)

            async def unlock_selected():
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
                picker = app.screen
                picker.query_one(OptionList).highlighted = next(
                    i for i, record in enumerate(picker._projects) if record.slug == other.name
                )
                await pilot.pause()
                self.assertTrue(await pilot.click("#project-picker-open"))
                await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
                app.screen.query_one("#project-password", Input).value = password
                app.screen.query_one("#project-remember").value = True
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: app._project_root == other and app.screen is app.default_screen)

            original_remember = ProjectUnlockCoordinator.remember
            rotated = []

            async def change_envelope_before_remember(coordinator, *args, **kwargs):
                rotated.append(await asyncio.to_thread(selected.db.reset_recovery_key_with_password, password))
                return await original_remember(coordinator, *args, **kwargs)

            await app.dispatch_app_action("open_project_browser", source="button")
            with patch.object(ProjectUnlockCoordinator, "remember", change_envelope_before_remember):
                await unlock_selected()
            self.assertEqual(len(rotated), 1)
            self.assertEqual(keyring.get_secret(selected_id), stale)
            self.assertFalse(app._unlocked_project_access[1].remember)
            self.assertEqual(app._engine_adapter.read_document(document), "Selected project draft")
            self.assertTrue(selected.db.verify_recovery_key(rotated[0]))

            await app.dispatch_app_action("lock_project", source="button")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            await unlock_selected()
            self.assertEqual(keyring.get_secret(selected_id), password)
            self.assertTrue(app._unlocked_project_access[1].remember)
        self.assertEqual(keyring.get_secret(ProjectStore(self.project, password="synthetic-password").project_id),
            "synthetic-password")

    async def test_password_change_does_not_forget_against_a_changed_envelope(self):
        app = self.make_app()
        keyring = self.credentials.store
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            project_id = app._engine_adapter.project_id()
            original_remember = app._remember_changed_password
            rotated = []

            async def change_envelope_before_remember(root, credentials, verification):
                def rotate():
                    independent = ProjectStore(root, password=credentials.password, existing_only=True)
                    return independent.db.reset_recovery_key_with_password(credentials.password)

                rotated.append(await asyncio.to_thread(rotate))
                return await original_remember(root, credentials, verification)

            await app.dispatch_app_action("project_security", source="button")
            await self.wait_for(pilot, lambda: isinstance(app.screen, SettingsPickerModal))
            picker = app.screen

            async def change_password(new_password):
                self.assertTrue(await pilot.click("#trust-password"))
                await self.wait_for(pilot, lambda: isinstance(app.screen, ChangeProjectPasswordModal))
                self.assertFalse(app.screen.query_one("#project-remember").value)
                app.screen.query_one("#project-password", Input).value = new_password
                await pilot.press("enter")
                app.screen.query_one("#project-password-confirm", Input).value = new_password
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: app.screen is picker and not picker._busy)

            first_password = "synthetic-first-new-password"
            with patch.object(app, "_remember_changed_password", change_envelope_before_remember):
                await change_password(first_password)
            self.assertEqual(len(rotated), 1)
            self.assertEqual(keyring.get_secret(project_id), "synthetic-password")
            self.assertTrue(ProjectStore(self.project, password=first_password,
                existing_only=True).db.verify_recovery_key(rotated[0]))

            final_password = "synthetic-final-new-password"
            await change_password(final_password)
            self.assertFalse(keyring.get_secret(project_id))
            self.assertFalse(app._unlocked_project_access[1].remember)

        reopened = ProjectStore(self.project, password=final_password, existing_only=True)
        self.assertEqual(reopened.read_document("drafts/current_draft.md")[1], "Original test content")
        self.assertTrue(reopened.db.verify_recovery_key(rotated[0]))

    async def test_forget_saved_password_uses_the_project_reviewed_in_the_picker(self):
        other = self.project.parent / "z-independent-project"
        independent = ProjectStore(other, password="synthetic-independent-password")
        independent.create_document("drafts/current_draft.md", "Independent persisted draft.")
        keyring = self.credentials.store
        keyring.set_secret(independent.project_id, "synthetic-independent-password")
        independent_image = independent.db._envelope_path.read_bytes()
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            adapter = app._engine_adapter
            self.assertEqual(app._project_root, self.project)
            active_id = adapter.project_id()
            self.assertNotEqual(active_id, independent.project_id)
            active_envelope = adapter.project_database._envelope_path
            original_image = active_envelope.read_bytes()

            await app.dispatch_app_action("project_security", source="button")
            await self.wait_for(pilot, lambda: bool(app.screen.query("#trust-forget")))
            self.assertTrue(await pilot.click("#trust-close"))
            await self.wait_for(pilot, lambda: app.screen is app.default_screen)
            self.assertEqual(keyring.get_secret(active_id), "synthetic-password")
            self.assertEqual(keyring.get_secret(independent.project_id), "synthetic-independent-password")

            await app.dispatch_app_action("project_security", source="button")
            await self.wait_for(pilot, lambda: bool(app.screen.query("#trust-forget")))
            picker = app.screen
            active_envelope.write_bytes(independent_image)
            try:
                with patch.object(app, "notify") as notify:
                    self.assertTrue(await pilot.click("#trust-forget"))
                    await self.wait_for(pilot, lambda: notify.called and not picker._busy)
                    self.assertEqual(keyring.get_secret(independent.project_id), "synthetic-independent-password")
                    self.assertEqual(notify.call_args.kwargs.get("severity"), "error")
                self.assertEqual(keyring.get_secret(active_id), "synthetic-password")
                self.assertTrue(app._unlocked_project_access[1].remember)
                self.assertIs(app._engine_adapter, adapter)
            finally:
                active_envelope.write_bytes(original_image)
            self.assertTrue(await pilot.click("#trust-close"))
            await self.wait_for(pilot, lambda: app.screen is app.default_screen)
            await app.dispatch_app_action("project_security", source="button")
            await self.wait_for(pilot, lambda: bool(app.screen.query("#trust-forget")))
            self.assertTrue(await pilot.click("#trust-forget"))
            await self.wait_for(pilot, lambda: not app._unlocked_project_access[1].remember)
            self.assertEqual(keyring.get_secret(active_id), "")
            self.assertEqual(keyring.get_secret(independent.project_id), "synthetic-independent-password")
            self.assertIs(app._engine_adapter, adapter)
            self.assertTrue(app._project_ready)
            self.assertEqual(active_envelope.read_bytes(), original_image)

        reopened = ProjectStore(self.project, password="synthetic-password", existing_only=True)
        self.assertEqual(reopened.read_document("drafts/current_draft.md")[1], "Original test content")
        independent = ProjectStore(other, password="synthetic-independent-password", existing_only=True)
        self.assertEqual(independent.read_document("drafts/current_draft.md")[1], "Independent persisted draft.")
        self.assertEqual(independent.db._envelope_path.read_bytes(), independent_image)

    async def test_forget_keyring_failure_preserves_remember_state_and_reports_error(self):
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            cached = app._unlocked_project_access
            with patch.object(self.credentials, "forget_target", side_effect=CredentialStoreError("synthetic failure")), patch.object(app, "notify") as notify:
                await app.dispatch_app_action("project_security", source="button")
                await self.wait_for(pilot, lambda: bool(app.screen.query("#trust-forget")))
                await pilot.click("#trust-forget")
                await self.wait_for(pilot, lambda: notify.called)
                self.assertEqual(notify.call_args.kwargs.get("severity"), "error")
                self.assertIn("Could not remove", notify.call_args.args[0])
            self.assertIs(app._unlocked_project_access, cached)
            self.assertTrue(self.credentials.remembered(self.project).remember)
            self.assertTrue(app._project_ready)

    async def test_browser_new_project_cancel_creation_and_locked_project_isolation(self):
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            original_id = app._engine_adapter.service._project_store.db.get_project_id()
            await app.action_open_project_browser()
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            browser = app.screen
            await pilot.click("#project-picker-new")
            await self.wait_for(pilot, lambda: isinstance(app.screen, NewProjectModal))
            await pilot.click("#project-name-cancel")
            await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening)
            self.assertEqual(app._project_root, self.project)
            await pilot.click("#project-picker-new")
            await self.wait_for(pilot, lambda: isinstance(app.screen, NewProjectModal))
            app.screen.query_one("#project-name-input", Input).value = "Cancelled Project"
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            await pilot.press("escape")
            await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening)
            self.assertFalse((self.project.parent / "cancelled-project").exists())
            await pilot.click("#project-picker-cancel")
            await pilot.press("ctrl+l")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            await pilot.click("#project-picker-new")
            await self.wait_for(pilot, lambda: isinstance(app.screen, NewProjectModal))
            app.screen.query_one("#project-name-input", Input).value = "Lock Test"
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            app.screen.query_one("#project-password", Input).value = "new-project-password"
            await pilot.press("enter")
            app.screen.query_one("#project-password-confirm", Input).value = "new-project-password"
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, RecoveryKeyModal))
            await pilot.click("#trust-ack")
            await self.wait_for(pilot, lambda: app._project_ready and app.screen is app.default_screen)
            self.assertNotEqual(app._project_root, self.project)
            self.assertTrue(app._project_root.name.startswith("lock-test"))
            self.assertTrue(setup.manual_unlock_required())
            self.assertEqual(setup.manual_unlock_project_id(), original_id)
            await pilot.press("ctrl+l")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            self.assertEqual(setup.manual_unlock_project_id(), original_id)
            options = app.screen.query_one(OptionList)
            options.highlighted = next(i for i, record in enumerate(app.screen._projects) if record.slug == "lock-test")
            await pilot.click("#project-picker-open")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            self.assertFalse(app._project_ready)
            self.assertEqual(ProjectStore(self.project, password="synthetic-password").db.read_document("drafts/current_draft.md"), "Original test content")

    async def test_browser_creation_presents_only_its_own_recovery_key(self):
        from exegesis_engine.api.project_credentials import ProjectCredentialTarget
        from exegesis_engine.api.project_manifest import PROJECT_MANIFEST_PATH
        from exegesis_textual.layout.trust_modals import ChoiceModal

        password = "synthetic-new-store-password"
        independent_key = "synthetic-independent-recovery"
        original_target = ProjectCredentialTarget.capture(self.project)
        name_key = {"value_fingerprint": payload_fingerprint("project_name"), "char_count": len("project_name")}
        chosen_name = "New Recovery Project"

        def name_updates(store):
            return [row for row in store.db.get_audit_events("project.metadata_updated")
                    if row["payload"].get("key") == name_key]

        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            initial_adapter = app._engine_adapter
            await app.dispatch_app_action("open_project_browser", source="button")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            browser = app.screen

            async def open_creation_prompt(name):
                self.assertTrue(await pilot.click("#project-picker-new"))
                await self.wait_for(pilot, lambda: isinstance(app.screen, NewProjectModal))
                app.screen.query_one("#project-name-input", Input).value = name
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
                self.assertTrue(app.screen.creating)
                return app.screen

            async def confirm_creation_password():
                app.screen.query_one("#project-password", Input).value = password
                await pilot.press("enter")
                app.screen.query_one("#project-password-confirm", Input).value = password
                await pilot.press("enter")

            with patch("exegesis_textual.layout.trust_controller.RecoveryKeyModal", wraps=RecoveryKeyModal) as present:
                prompt = await open_creation_prompt("Concurrent Project")
                collided = self.project.parent / "concurrent-project"
                independent = await asyncio.to_thread(ProjectStore, collided, password=password, recovery_key=independent_key)
                manuscript = "drafts/current_draft.md"
                await asyncio.to_thread(independent.db.set_project_metadata, "project_name", "Independent Project")
                await asyncio.to_thread(independent.create_document, manuscript, "Independent synthetic draft")
                occupied = ProjectCredentialTarget.capture(collided)
                await confirm_creation_password()
                await self.wait_for(pilot, lambda: app.screen is not prompt and (
                    (app.screen is browser and not browser._opening)
                    or (isinstance(app.screen, ChoiceModal) and not isinstance(app.screen, ProjectUnlockModal))
                    or app._project_root == collided))
                self.assertIs(app._engine_adapter, initial_adapter)
                self.assertEqual(app._project_root, self.project)
                present.assert_not_called()
                occupied.require_current()
                self.assertTrue(independent.db.verify_recovery_key(independent_key))
                self.assertEqual(independent.get_project_name(), "Independent Project")
                self.assertEqual(independent.read_document(manuscript)[1], "Independent synthetic draft")
                if app.screen is not browser:
                    self.assertEqual(app.screen.title_text, "Project Unlock Failed")
                    self.assertTrue(await pilot.click("#trust-ok"))
                    await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening)

                await open_creation_prompt(chosen_name)
                await confirm_creation_password()
                await self.wait_for(pilot, lambda: isinstance(app.screen, RecoveryKeyModal))
                await pilot.press("escape")
                self.assertIsInstance(app.screen, RecoveryKeyModal)
                self.assertIs(app._engine_adapter, initial_adapter)
                self.assertEqual(app._project_root, self.project)
                displayed = app.screen.query_one("#project-recovery-copy", Input).value
                self.assertTrue(displayed)
                self.assertNotEqual(displayed, independent_key)
                new_root = self.project.parent / "new-recovery-project"
                created = ProjectCredentialTarget.capture(new_root)
                confirmed_store = await asyncio.to_thread(ProjectStore, new_root, recovery_key=displayed,
                    project_id=created.project_id, existing_only=True)
                try:
                    self.assertEqual(confirmed_store.get_project_name(), chosen_name)
                    initial_name_updates = name_updates(confirmed_store)
                    self.assertEqual(len(initial_name_updates), 1)
                    self.assertEqual(initial_name_updates[0]["payload"]["value"], {
                        "value_fingerprint": payload_fingerprint(chosen_name), "char_count": len(chosen_name),
                    })
                finally:
                    confirmed_store.db.clear_decrypted_cache()
                self.assertFalse((new_root / PROJECT_MANIFEST_PATH).exists())
                self.assertTrue(await pilot.click("#trust-ack"))
                await self.wait_for(pilot, lambda: app._project_ready and app._project_root == new_root and app.screen is app.default_screen)
                self.assertEqual(app._engine_adapter.project_id(), created.project_id)
                present.assert_called_once_with(displayed)

                await app.dispatch_app_action("lock_project", source="button")
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
                picker = app.screen
                picker.query_one(OptionList).highlighted = next(
                    i for i, record in enumerate(picker._projects) if record.slug == new_root.name
                )
                await pilot.pause()
                self.assertTrue(await pilot.click("#project-picker-open"))
                await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
                self.assertFalse(app.screen.creating)
                app.screen.query_one("#project-password", Input).value = password
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: app._project_ready and app.screen is app.default_screen)
                self.assertEqual(app._project_root, new_root)
                self.assertEqual(app._current_project_name, chosen_name)
                present.assert_called_once_with(displayed)
        original_target.require_current()
        occupied.require_current()
        reopened = ProjectStore(new_root, recovery_key=displayed, project_id=created.project_id, existing_only=True)
        self.assertTrue(reopened.read_document(manuscript)[1])
        self.assertEqual(reopened.get_project_name(), chosen_name)
        self.assertEqual(name_updates(reopened), initial_name_updates)

    async def test_main_delete_project_confirms_cancels_and_opens_create_when_last(self):
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            project_id = app._engine_adapter.service._project_store.db.get_project_id()
            button = app.query_one("#project-delete-project", Button)
            self.assertEqual(button.variant, "error")
            self.assertEqual([child.id for child in button.parent.children][:2], ["project-new-project", "project-delete-project"])
            result = await app.dispatch_app_action("delete_project", source="model")
            self.assertEqual(result.status, "refused")
            await pilot.click("#project-delete-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            self.assertEqual(app.screen.focused.id, "project-delete-cancel")
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: app.screen is app.default_screen)
            self.assertTrue(self.project.exists())
            self.assertTrue(app._project_ready)
            document = app.query_one(DocumentPane).active_document
            DOCUMENT_FIXTURES[document.slug].content = "Retained unsaved test content"
            app._dirty_document_slugs.add(document.slug)
            pane = app.query_one(WorkflowPane)
            pane.active_chat.generating = True
            worker = pane.run_worker(asyncio.Event().wait(), group="test-generation")
            pane._workers[pane.active_chat.slug] = worker
            await pilot.click("#project-delete-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            await pilot.click("#project-delete-confirm")
            await self.wait_for(pilot, lambda: isinstance(app.screen, NewProjectModal) and not app._locking_project)
            self.assertFalse(self.project.exists())
            self.assertEqual(self.credentials.store.get_secret(project_id), "synthetic-password")
            retained = list((self.project.parent / ".removed-projects").iterdir())
            self.assertEqual(len(retained), 1)
            db = ProjectStore(retained[0], password="synthetic-password").db
            self.assertEqual(db.get_project_id(), project_id)
            self.assertEqual(db.read_document("drafts/current_draft.md"), "Retained unsaved test content")
            self.assertFalse(list(retained[0].rglob("*.md")))
            self.assertEqual(app._dedupe_project_folder_slug("Lock Test"), "lock-test")
            self.assertFalse(worker.is_running)
            self.assertFalse(app._project_ready)
            self.assertIsNone(app._engine_adapter.service._project_store)
            await pilot.pause(0.2)
            self.assertFalse(self.project.exists())
            await pilot.click("#project-name-cancel")
            await self.wait_for(pilot, lambda: app.screen is app.default_screen)
            self.assertTrue(button.disabled)

    async def test_main_delete_with_remaining_project_opens_browser_without_auto_unlock(self):
        other = self.project.parent / "z-other"
        ProjectStore(other, password="other-password").create_document("drafts/current_draft.md", "Other content")
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            await pilot.click("#project-delete-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            await pilot.click("#project-delete-confirm")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            self.assertFalse(self.project.exists())
            self.assertTrue(other.exists())
            self.assertFalse(app._project_ready)
            self.assertEqual([p.slug for p in app.screen._projects], ["z-other"])
            retained = list((self.project.parent / ".removed-projects").iterdir())
            self.assertEqual(len(retained), 1)
            self.assertEqual(ProjectStore(retained[0], password="synthetic-password").db.read_document("drafts/current_draft.md"), "Original test content")

    async def test_project_browser_removal_refuses_inactive_project_and_retains_approved_current_project(self):
        peer = self.project.parent / "z-other"
        peer_store = ProjectStore(peer, password="other-password")
        peer_store.create_document("drafts/current_draft.md", "Other project content")
        retained = self.project.parent / ".removed-projects"
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            project_id = app._engine_adapter.project_id()
            self.assertTrue(await pilot.click("#project-open-project"))
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            browser = app.screen
            browser.query_one(OptionList).highlighted = next(i for i, record in enumerate(browser._projects) if record.slug == peer.name)
            await pilot.pause()
            self.assertTrue(await pilot.click("#project-picker-delete"))
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and app.screen is not browser)
            app._set_status.assert_any_call("Open the project before removing it.")
            self.assertTrue(app._project_ready and self.project.exists() and peer.exists())
            self.assertEqual(app._engine_adapter.project_id(), project_id)
            self.assertFalse(retained.exists())

            self.assertTrue(await pilot.click("#project-picker-delete"))
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            self.assertEqual(app.screen.focused.id, "project-delete-cancel")
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            self.assertTrue(app._project_ready and self.project.exists())
            self.assertFalse(retained.exists())

            self.assertTrue(await pilot.click("#project-picker-delete"))
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            self.assertTrue(await pilot.click("#project-delete-confirm"))
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            self.assertFalse(app._project_ready or self.project.exists())
            self.assertEqual([record.slug for record in app.screen._projects], [peer.name])
            self.assertEqual(peer_store.db.read_document("drafts/current_draft.md"), "Other project content")

        [removed] = retained.iterdir()
        store = ProjectStore(removed, password="synthetic-password", existing_only=True)
        self.assertEqual(store.db.get_project_id(), project_id)
        self.assertEqual(store.db.read_document("drafts/current_draft.md"), "Original test content")

    async def test_project_browser_removal_of_last_project_opens_create_without_unlocking_another_project(self):
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            project_id = app._engine_adapter.project_id()
            self.assertTrue(await pilot.click("#project-open-project"))
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            self.assertTrue(await pilot.click("#project-picker-delete"))
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            self.assertTrue(await pilot.click("#project-delete-confirm"))
            await self.wait_for(pilot, lambda: isinstance(app.screen, NewProjectModal) and not app._locking_project)
            self.assertFalse(app._project_ready or self.project.exists())
            self.assertEqual(app._project_records, [])

        [removed] = (self.project.parent / ".removed-projects").iterdir()
        self.assertEqual(ProjectStore(removed, password="synthetic-password", existing_only=True).db.get_project_id(), project_id)

    async def test_browser_removal_dispatches_only_the_project_confirmed_in_the_modal(self):
        from exegesis_textual.services.project_security import ENVELOPE_FILE

        other = self.project.parent / "z-other"
        other_store = ProjectStore(other, password="other-password")
        other_store.create_document("drafts/current_draft.md", "Other content")
        envelope = other / ENVELOPE_FILE
        original_envelope = envelope.read_bytes()
        app = self.make_app()
        remove = AsyncMock(return_value=True)
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            active_project_id = app._engine_adapter.project_id()
            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch, \
                    patch.object(app, "_delete_project", remove):
                await pilot.click("#project-open-project")
                for choice in ("cancel", "stale", "confirm"):
                    with self.subTest(choice=choice):
                        await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
                        app.screen.query_one("#project-picker-options", OptionList).highlighted = 0
                        dispatch.reset_mock()
                        await pilot.click("#project-picker-delete")
                        await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
                        dispatch.assert_awaited_once_with("delete_project", {"project_slug": self.project.name}, source="button")

                        if choice == "cancel":
                            await pilot.click("#project-delete-cancel")
                            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
                            self.assertEqual(dispatch.await_count, 1)
                            remove.assert_not_awaited()
                            continue
                        if choice == "stale":
                            active_envelope = self.project / ENVELOPE_FILE
                            active_original = active_envelope.read_bytes()
                            active_envelope.write_bytes(original_envelope)
                            try:
                                await pilot.click("#project-delete-confirm")
                                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
                                self.assertEqual(dispatch.await_count, 2)
                                remove.assert_not_awaited()
                            finally:
                                active_envelope.write_bytes(active_original)
                            continue
                        await pilot.click("#project-delete-confirm")
                        await self.wait_for(pilot, lambda: remove.await_count == 1)
                        self.assertEqual(dispatch.await_count, 2)
                        confirmed = dispatch.await_args
                        self.assertEqual(confirmed.args[0], "delete_project")
                        self.assertEqual(confirmed.kwargs, {"source": "button", "confirmed": True})
                        reviewed = confirmed.args[1]["_reviewed_removal"]
                        self.assertEqual(reviewed.root, self.project)
                        self.assertEqual(reviewed.project_id, active_project_id)
                        remove.assert_awaited_once_with(reviewed, source="button")
                        for source, payload in (
                            ("button", {"project_slug": "z-other"}),
                            ("button", {"_reviewed_removal": reviewed}),
                            ("model", {"_reviewed_removal": reviewed}),
                        ):
                            result = await app.dispatch_app_action("delete_project", payload, source=source, confirmed=True)
                            self.assertEqual(result.status, "refused")
                        self.assertEqual(remove.await_count, 1)
            self.assertEqual(app._engine_adapter.project_id(), active_project_id)
            self.assertEqual(app._engine_adapter.read_document("drafts/current_draft.md"), "Original test content")
            self.assertEqual(other_store.db.read_document("drafts/current_draft.md"), "Other content")

    def test_project_envelope_identity_closes_nonregular_descriptor(self):
        from exegesis_textual.services.project_security import ENVELOPE_FILE, project_envelope_identity

        other = self.project.parent / "z-other"
        envelope = other / ENVELOPE_FILE
        envelope.mkdir(parents=True)
        descriptor = os.open(envelope, os.O_RDONLY)
        try:
            with patch("exegesis_textual.services.project_security.os.open", return_value=descriptor):
                with self.assertRaisesRegex(ValueError, "Project security metadata could not be read"):
                    project_envelope_identity(other)
            with self.assertRaises(OSError):
                os.fstat(descriptor)
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass

    async def test_browser_removal_requires_fresh_review_after_target_envelope_rewrap(self):
        from exegesis_textual.services.project_security import ENVELOPE_FILE, project_envelope_id

        project_store = ProjectStore(self.project, password="synthetic-password", existing_only=True)
        document = "drafts/current_draft.md"
        envelope = self.project / ENVELOPE_FILE
        original_envelope = envelope.read_bytes()
        original_project_id = project_store.db.get_project_id()
        original_folder = self.project.stat()

        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            active_adapter = app._engine_adapter
            await pilot.click("#project-open-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            await pilot.click("#project-picker-delete")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            project_store.db.rewrap_password("synthetic-password", "changed-test-password")
            self.assertNotEqual(envelope.read_bytes(), original_envelope)
            self.assertEqual(project_envelope_id(self.project), original_project_id)
            current_folder = self.project.stat()
            self.assertEqual((current_folder.st_dev, current_folder.st_ino), (original_folder.st_dev, original_folder.st_ino))

            with patch.object(Path, "rename", autospec=True, side_effect=OSError("stop before native relocation")) as rename, \
                    patch.object(ProjectCredentialStore, "remembered", autospec=True) as remembered, \
                    patch.object(active_adapter.service, "record_client_project_removal", wraps=active_adapter.service.record_client_project_removal) as record:
                try:
                    await pilot.click("#project-delete-confirm")
                    await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
                finally:
                    envelope.write_bytes(original_envelope)
                rename.assert_not_called()
                record.assert_not_called()
                self.assertFalse((self.project.parent / ".removed-projects").exists())

                await pilot.click("#project-picker-delete")
                await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
                await pilot.click("#project-delete-confirm")
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
                rename.assert_called_once()
                reviewed_root, retained_root = rename.call_args.args
                self.assertEqual(reviewed_root, self.project)
                self.assertEqual(retained_root.parent, self.project.parent / ".removed-projects")
                remembered.assert_not_called()
                self.assertEqual(record.call_count, 2)
            self.assertIs(app._engine_adapter, active_adapter)
            self.assertEqual(active_adapter.read_document(document), "Original test content")
        reopened = ProjectStore(self.project, password="synthetic-password", existing_only=True)
        self.assertEqual(reopened.db.get_project_id(), original_project_id)
        self.assertEqual(reopened.db.read_document(document), "Original test content")
        request, = reopened.db.get_audit_events("action.request.delete_project")
        failed, = reopened.db.get_audit_events("action.failed.delete_project")
        for event in (request, failed):
            self.assertTrue(reopened.db.verify_project_removal_action_signature(event["event_id"], event["event_type"]))

    async def test_browser_removal_retains_noncurrent_database_and_active_project(self):
        other = self.project.parent / "z-other"
        other_store = ProjectStore(other, password="other-password")
        document = "drafts/current_draft.md"
        other_store.create_document(document, "Other content")
        other_project_id = other_store.project_id
        before = {p.relative_to(other).as_posix(): p.read_bytes() for p in other.rglob("*") if p.is_file()}
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            active_adapter = app._engine_adapter
            await pilot.click("#project-open-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            picker = app.screen
            picker.query_one("#project-picker-options", OptionList).highlighted = 1
            with (
                patch.object(ProjectCredentialStore, "remembered", autospec=True) as remembered,
                patch.object(app, "notify") as notify,
            ):
                await pilot.click("#project-picker-delete")
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and app.screen is not picker)
                remembered.assert_not_called()
                notify.assert_any_call("Open the project before removing it.", severity="warning")
            self.assertIs(app._engine_adapter, active_adapter)
            self.assertTrue(app._project_ready)
            self.assertEqual(active_adapter.read_document(document), "Original test content")
            self.assertEqual(before, {p.relative_to(other).as_posix(): p.read_bytes() for p in other.rglob("*") if p.is_file()})
            self.assertFalse((self.project.parent / ".removed-projects").exists())

            app.screen.query_one("#project-picker-options", OptionList).highlighted = 1
            await pilot.click("#project-picker-open")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal))
            app.screen.query_one("#project-password", Input).value = "other-password"
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: app._project_ready and app._project_root == other and app.screen is app.default_screen)
            await pilot.click("#project-open-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            await pilot.click("#project-picker-delete")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            await pilot.click("#project-delete-cancel")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            self.assertTrue(other.is_dir())
            self.assertFalse(other_store.db.get_audit_events("action.request.delete_project"))
            await pilot.click("#project-picker-delete")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            await pilot.click("#project-delete-confirm")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            self.assertFalse(app._project_ready)
            self.assertTrue(self.project.exists())
            self.assertFalse(other.exists())
            retained = list((self.project.parent / ".removed-projects").iterdir())[0]
            reopened = ProjectStore(retained, password="other-password", existing_only=True)
            self.assertEqual(reopened.project_id, other_project_id)
            self.assertEqual(reopened.db.read_document(document), "Other content")
            self.assertTrue(reopened.db.verify_document_causal_dag(document))
            request, = reopened.db.get_audit_events("action.request.delete_project")
            completed, = reopened.db.get_audit_events("project.removed")
            self.assertEqual(completed["payload"]["request_event_id"], request["event_id"])
            for event in (request, completed):
                self.assertTrue(reopened.db.verify_project_removal_action_signature(event["event_id"], event["event_type"]))
            unchanged = ProjectStore(self.project, password="synthetic-password", existing_only=True)
            self.assertEqual(unchanged.db.read_document(document), "Original test content")
            self.assertFalse(unchanged.db.get_audit_events("action.request.delete_project"))
            self.assertEqual([p.slug for p in app.screen._projects], ["lock-test"])
        restarted = self.make_app()
        restarted._refresh_project_names(include_fallback=False)
        self.assertEqual([p.slug for p in restarted._project_records], ["lock-test"])

    async def test_browser_removal_relocation_fault_keeps_active_workspace(self):
        app = self.make_app()
        document = "drafts/current_draft.md"
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            adapter = app._engine_adapter
            store = adapter.project_store
            previous_events = store.db.get_document_causal_events(document)
            active_document = app.query_one(DocumentPane).active_document.slug
            notebook = app.query_one(WorkflowPane)
            chat = notebook.active_chat
            chat.title = "Synthetic Notebook retained on failed Remove"
            await pilot.click("#project-open-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            picker = app.screen.query_one("#project-picker-options", OptionList)
            picker.highlighted = picker.get_option_index(self.project.name)
            await pilot.click("#project-picker-delete")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            attempts = []
            rename = Path.rename

            def fail_retention(source, destination):
                if source == self.project:
                    attempts.append(Path(destination))
                    raise OSError("synthetic project retention failure")
                return rename(source, destination)

            with (patch.object(Path, "rename", fail_retention),
                  patch.object(app, "_start_project_indexing", wraps=app._start_project_indexing) as start_index,
                  patch.object(app, "notify") as notify):
                await pilot.click("#project-delete-confirm")
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
                notify.assert_any_call("Project could not be removed. Data was preserved; check storage and retry.", severity="error")
                self.assertEqual(len(attempts), 1)
                self.assertEqual(attempts[0].parent, self.project.parent / ".removed-projects")
                self.assertFalse(attempts[0].exists())
                reopened = ProjectStore(self.project, password="synthetic-password", existing_only=True)
                self.assertEqual(reopened.project_id, store.project_id)
                self.assertEqual(reopened.db.get_document_causal_events(document), previous_events)
                self.assertTrue(reopened.db.verify_document_causal_dag(document))
                request, = reopened.db.get_audit_events("action.request.delete_project")
                failure, = reopened.db.get_audit_events("action.failed.delete_project")
                self.assertTrue(reopened.db.verify_project_removal_action_signature(request["event_id"], request["event_type"]))
                self.assertTrue(reopened.db.verify_project_removal_action_signature(failure["event_id"], failure["event_type"]))
                self.assertFalse(reopened.db.verify_project_removal_action_signature(failure["event_id"], request["event_type"]))
                self.assertEqual(request["payload"]["request_event_id"], request["event_id"])
                self.assertEqual(failure["payload"]["request_event_id"], request["event_id"])
                for event in (request, failure):
                    self.assertEqual(event["payload"]["source"], "button")
                    self.assertEqual(event["payload"]["project_id"], store.project_id)
                    self.assertIs(event["payload"]["confirmed"], True)
                    self.assertEqual(event["payload"]["actor_kind"], "human")
                    self.assertNotIn(str(self.project), repr(event["payload"]))
                    self.assertNotIn("synthetic project retention failure", repr(event["payload"]))
                self.assertEqual(failure["payload"]["status"], "failed")
                snapshot = load_shared_notebook(reopened.db, prefer_confidential=False)
                self.assertIn(chat.title, [item["title"] for item in snapshot["chats"]])
                self.assertTrue(app._project_ready)
                self.assertIs(app._engine_adapter, adapter)
                self.assertIs(app._engine_adapter.project_store, store)
                start_index.assert_called_once_with()

            await pilot.click("#project-picker-cancel")
            await self.wait_for(pilot, lambda: app.screen is app.default_screen)
            self.assertEqual(app.query_one(DocumentPane).active_document.slug, active_document)
            self.assertIs(notebook.active_chat, chat)
            self.assertEqual(adapter.read_document(document), "Original test content")
            self.assertFalse(app.query_one("#shell-body").disabled)
            self.assertTrue(app.query_one("#shell-body").display)

    async def test_browser_removal_cancellation_waits_for_retention_before_clearing_workspace(self):
        app = self.make_app()
        document = "drafts/current_draft.md"
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            adapter = app._engine_adapter
            store = adapter.project_store
            project_id = store.project_id
            previous_events = store.db.get_document_causal_events(document)
            active_document = app.query_one(DocumentPane).active_document
            DOCUMENT_FIXTURES[active_document.slug].content = "Authored edit preserved by retention"
            app._dirty_document_slugs.add(active_document.slug)
            notebook = app.query_one(WorkflowPane)
            notebook.active_chat.title = "Synthetic Notebook retained after Remove"
            await pilot.click("#project-open-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            picker = app.screen.query_one("#project-picker-options", OptionList)
            picker.highlighted = picker.get_option_index(self.project.name)
            await pilot.click("#project-picker-delete")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))

            loop = asyncio.get_running_loop()
            inside_retention = asyncio.Event()
            finish_retention = Event()
            destinations = []
            rename = Path.rename

            def simulate_retention(source, destination):
                if source != self.project:
                    return rename(source, destination)
                # The frozen sandbox disallows native directory moves. Preserve the
                # exact payload and suspend the successful response at that boundary.
                destinations.append(shutil.copytree(source, destination))
                loop.call_soon_threadsafe(inside_retention.set)
                if not finish_retention.wait(timeout=10):
                    raise OSError("synthetic retention did not settle")
                return destination

            with (patch.object(Path, "rename", simulate_retention),
                  patch.object(app, "_start_project_indexing", wraps=app._start_project_indexing) as start_index):
                await pilot.click("#project-delete-confirm")
                try:
                    await asyncio.wait_for(inside_retention.wait(), timeout=10)
                    worker, = [worker for worker in app.workers if worker.group == "project-removal"]
                    worker.cancel()
                    await asyncio.sleep(0)
                    self.assertTrue(app._locking_project)
                    self.assertIs(adapter.project_store, store)
                finally:
                    finish_retention.set()
                await self.wait_for(pilot, lambda: not app._locking_project)
                start_index.assert_not_called()

            self.assertFalse(app._project_ready)
            self.assertIsNone(adapter.project_store)
            self.assertIsNone(app._engine_adapter.project_store)
            self.assertIsNone(app._unlocked_project_access)
            self.assertFalse(app.query_one("#document-column").display)
            self.assertTrue(app.query_one("#project-delete-project").disabled)
            retained, = destinations
            self.assertEqual(retained.parent, self.project.parent / ".removed-projects")
            reopened = ProjectStore(retained, password="synthetic-password", existing_only=True)
            self.assertEqual(reopened.project_id, project_id)
            self.assertEqual(reopened.db.read_document(document), "Authored edit preserved by retention")
            retained_events = reopened.db.get_document_causal_events(document)
            self.assertEqual(retained_events[:-1], previous_events)
            self.assertTrue(reopened.db.verify_document_causal_dag(document))
            request, = reopened.db.get_audit_events("action.request.delete_project")
            self.assertTrue(reopened.db.verify_project_removal_action_signature(request["event_id"], request["event_type"]))
            self.assertFalse(reopened.db.get_audit_events("action.failed.delete_project"))
            snapshot = load_shared_notebook(reopened.db, prefer_confidential=False)
            self.assertIn("Synthetic Notebook retained after Remove", [item["title"] for item in snapshot["chats"]])

    async def test_browser_removal_request_fault_checks_durable_request_before_failure(self):
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            adapter = app._engine_adapter
            database = adapter.project_store.db
            write = database.log_signed_project_removal_action
            await pilot.click("#project-open-project")
            for persisted in (False, True):
                with self.subTest(persisted=persisted):
                    await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
                    await pilot.click("#project-picker-delete")
                    await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))

                    def fail_request(request_id, *, failed=False, **facts):
                        if persisted or failed:
                            write(request_id, failed=failed, **facts)
                        if not failed:
                            raise sqlite3.OperationalError("synthetic request publication acknowledgement fault")

                    with patch.object(database, "log_signed_project_removal_action", side_effect=fail_request):
                        await pilot.click("#project-delete-confirm")
                        await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
                    self.assertIs(app._engine_adapter, adapter)
                    self.assertTrue(app._project_ready)
                    self.assertFalse((self.project.parent / ".removed-projects").exists())
                    reopened = ProjectStore(self.project, password="synthetic-password", existing_only=True).db
                    self.assertEqual(reopened.read_document("drafts/current_draft.md"), "Original test content")
                    requests = reopened.get_audit_events("action.request.delete_project")
                    failures = reopened.get_audit_events("action.failed.delete_project")
                    self.assertEqual((len(requests), len(failures)), (int(persisted), int(persisted)))
                    if persisted:
                        for event in requests + failures:
                            self.assertTrue(reopened.verify_project_removal_action_signature(event["event_id"], event["event_type"]))
                        self.assertEqual(failures[0]["payload"]["request_event_id"], requests[0]["event_id"])

    async def test_browser_removal_does_not_sign_a_failure_into_a_changed_target(self):
        from exegesis_textual.services.project_security import ENVELOPE_FILE

        other = self.project.parent / "other-project"
        other_store = ProjectStore(other, password="other-password")
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            await pilot.click("#project-open-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            await pilot.click("#project-picker-delete")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            envelope = self.project / ENVELOPE_FILE
            original = envelope.read_bytes()
            settle = app._settle_project_workers

            async def settle_then_change_target():
                await settle()
                envelope.write_bytes((other / ENVELOPE_FILE).read_bytes())

            try:
                with (patch.object(app, "_settle_project_workers", side_effect=settle_then_change_target),
                      patch.object(app, "_start_project_indexing", wraps=app._start_project_indexing) as start_index):
                    await pilot.click("#project-delete-confirm")
                    await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
                    start_index.assert_not_called()
            finally:
                envelope.write_bytes(original)

            self.assertFalse((self.project.parent / ".removed-projects").exists())
            reopened = ProjectStore(self.project, password="synthetic-password", existing_only=True).db
            request, = reopened.get_audit_events("action.request.delete_project")
            self.assertTrue(reopened.verify_project_removal_action_signature(request["event_id"], request["event_type"]))
            self.assertFalse(reopened.get_audit_events("action.failed.delete_project"))
            self.assertFalse(other_store.db.get_audit_events("action.request.delete_project"))
            self.assertFalse(other_store.db.get_audit_events("action.failed.delete_project"))

    def test_project_removal_signed_names_require_dedicated_exact_project_writer(self):
        database = ProjectStore(self.project, password="synthetic-password", existing_only=True).db
        project_id = database.get_project_id()
        request_id = str(uuid4())
        for name in ("action.request.delete_project", "action.failed.delete_project", "project.removed"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "reserved"):
                    database.log_audit_event(str(uuid4()), name, {})
                with self.assertRaisesRegex(ValueError, "reserved"):
                    database.log_audit_events([(str(uuid4()), name, {})])
                with database._connect() as conn, self.assertRaisesRegex(ValueError, "reserved"):
                    database.insert_audit_event(conn, name, {}, "2000-01-01T00:00:00+00:00")
                self.assertFalse(database.get_audit_events(name))
        with database._connect() as conn, self.assertRaisesRegex(ValueError, "reserved"):
            database.insert_audit_event(conn, "project.renamed", {"project_removal_action_schema": 1},
                "2000-01-01T00:00:00+00:00")
        with self.assertRaisesRegex(ValueError, "project"):
            database.log_signed_project_removal_action(request_id, project_id=str(uuid4()), source="button")
        with self.assertRaisesRegex(ValueError, "source"):
            database.log_signed_project_removal_action(request_id, project_id=project_id, source="model")
        with self.assertRaisesRegex(ValueError, "signed request"):
            database.log_signed_project_removal_action(request_id, project_id=project_id, source="button", failed=True)
        self.assertFalse(database.get_audit_events("action.request.delete_project"))
        self.assertFalse(database.get_audit_events("action.failed.delete_project"))

    async def _remove_and_verify_retained_audit(self, *, fault=None):
        app = self.make_app()
        sibling = self.project.parent / "unrelated"
        other = ProjectStore(sibling, password="other-password")
        other.create_document("drafts/current_draft.md", "Unrelated content")
        destinations = []
        original_stat = self.project.lstat()
        rename = Path.rename
        lstat = Path.lstat
        exists = Path.exists
        publish = TrustStoreDB._publish_store_image
        publication_faults = []
        retained_identity_changed = False
        confirmation_results = []
        dispatch = app.dispatch_app_action

        async def record_confirmation(action_id, payload, **kwargs):
            result = await dispatch(action_id, payload, **kwargs)
            if action_id == "delete_project" and kwargs.get("confirmed") is True:
                confirmation_results.append(result.status)
            return result

        def simulate_rename(path, target):
            if path != self.project:
                return rename(path, target)
            destinations.append(shutil.copytree(path, target))
            return target

        def observe_retained_identity(path, *args, **kwargs):
            # The frozen harness uses a copy at the native directory-move seam.
            if fault != "identity" and not retained_identity_changed and path in destinations:
                return original_stat
            return lstat(path, *args, **kwargs)

        def observe_original_path(path, *args, **kwargs):
            if path == self.project and destinations:
                return False
            return exists(path, *args, **kwargs)

        def publish_image(database, basis, plaintext):
            nonlocal retained_identity_changed
            inject = database.project_root in destinations and fault in {"before", "after", "publication-identity"}
            if inject:
                publication_faults.append(fault)
                if fault == "before":
                    raise sqlite3.OperationalError("synthetic pre-publication fault")
                if fault == "publication-identity":
                    retained_identity_changed = True
            result = publish(database, basis, plaintext)
            if inject and fault == "after":
                raise sqlite3.OperationalError("synthetic post-publication acknowledgement fault")
            return result

        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            adapter = app._engine_adapter
            database = adapter.project_store.db
            project_id = database.get_project_id()
            project_name = app._project_record_for_slug(self.project.name).name
            document = "drafts/current_draft.md"
            history = database.get_document_causal_events(document)
            await pilot.click("#project-open-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal))
            picker = app.screen.query_one("#project-picker-options", OptionList)
            picker.highlighted = picker.get_option_index(self.project.name)
            await pilot.click("#project-picker-delete")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            with (patch.object(Path, "rename", simulate_rename), patch.object(Path, "lstat", observe_retained_identity),
                  patch.object(Path, "exists", observe_original_path),
                  patch.object(TrustStoreDB, "_publish_store_image", publish_image), patch.object(app, "notify") as notify,
                  patch.object(app, "dispatch_app_action", record_confirmation)):
                self.assertTrue(await pilot.click("#project-delete-confirm"))
                await self.wait_for(pilot, lambda: confirmation_results and not app._locking_project)
            self.assertEqual(confirmation_results, ["completed"], (destinations, notify.call_args_list))
            self.assertFalse(app._project_ready, (destinations, notify.call_args_list))
            self.assertIsNone(adapter.project_store)

        retained, = destinations
        reopened = ProjectStore(retained, password="synthetic-password", existing_only=True)
        self.assertEqual(reopened.project_id, project_id)
        self.assertEqual(reopened.db.read_document(document), "Original test content")
        self.assertEqual(reopened.db.get_document_causal_events(document), history)
        self.assertTrue(reopened.db.verify_document_causal_dag(document))
        request, = reopened.db.get_audit_events("action.request.delete_project")
        self.assertTrue(reopened.db.verify_project_removal_action_signature(request["event_id"], request["event_type"]))
        self.assertFalse(reopened.db.get_audit_events("action.failed.delete_project"))
        completed = reopened.db.get_audit_events("project.removed")
        if fault in {"identity", "before", "publication-identity"}:
            self.assertFalse(completed)
            notify.assert_any_call("Project removed and encrypted data retained. The removal audit is incomplete.",
                severity="warning")
        else:
            success, = completed
            self.assertTrue(reopened.db.verify_project_removal_action_signature(success["event_id"], success["event_type"]))
            self.assertEqual(success["payload"]["request_event_id"], request["event_id"])
            for field in ("project_id", "author_principal_id", "device_instance_id", "authorization_id", "source"):
                self.assertEqual(success["payload"][field], request["payload"][field])
            self.assertNotIn(str(retained), repr(success["payload"]))
            notify.assert_any_call(f"Removed project: {project_name}. Encrypted data retained.")
        self.assertEqual(publication_faults, [fault] if fault in {"before", "after", "publication-identity"} else [])
        self.assertEqual(other.db.read_document(document), "Unrelated content")
        self.assertFalse(other.db.get_audit_events("project.removed"))
        self.assertFalse(database.get_audit_events("project.removed"))

    async def test_active_browser_removal_signs_success_in_retained_image(self):
        await self._remove_and_verify_retained_audit()

    async def test_active_browser_removal_checks_uncertain_success_publication(self):
        await self._remove_and_verify_retained_audit(fault="after")

    async def test_active_browser_removal_preserves_retention_when_success_write_fails(self):
        await self._remove_and_verify_retained_audit(fault="before")

    async def test_active_browser_removal_refuses_to_sign_into_replaced_destination(self):
        await self._remove_and_verify_retained_audit(fault="identity")

    async def test_active_browser_removal_rechecks_retained_identity_at_publication(self):
        await self._remove_and_verify_retained_audit(fault="publication-identity")

    async def test_removal_refuses_symlink_storage_and_retained_destination_collision(self):
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            outside = self.root / "outside"
            outside.mkdir()
            archive = self.project.parent / ".removed-projects"
            archive.symlink_to(outside, target_is_directory=True)
            await pilot.click("#project-delete-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            await pilot.click("#project-delete-confirm")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and bool(list(app.screen.query("#project-picker-options"))))
            self.assertTrue(self.project.exists())
            self.assertFalse(list(outside.iterdir()))
            self.assertEqual(ProjectStore(self.project, password="synthetic-password").db.read_document("drafts/current_draft.md"), "Original test content")
            await pilot.click("#project-picker-cancel")
            await self.wait_for(pilot, lambda: app.screen is app.default_screen)
            archive.unlink()
            archive.mkdir()
            destination = archive / ("a" * 32)
            destination.mkdir()
            sentinel = destination / "retained.txt"
            sentinel.write_text("Retained fixture")
            await pilot.click("#project-delete-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            uuid_path = "exegesis_textual.layout.project_controller.uuid4"
            with patch(uuid_path, side_effect=[uuid4(), Mock(hex="a" * 32)]):
                await pilot.click("#project-delete-confirm")
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and bool(list(app.screen.query("#project-picker-options"))))
            self.assertTrue(self.project.exists())
            self.assertEqual(sentinel.read_text(), "Retained fixture")
            self.assertEqual(ProjectStore(self.project, password="synthetic-password").db.read_document("drafts/current_draft.md"), "Original test content")

    async def test_removal_save_failure_preserves_unsaved_edits_and_active_database(self):
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            document = app.query_one(DocumentPane).active_document
            DOCUMENT_FIXTURES[document.slug].content = "Unsaved retained content"
            app._dirty_document_slugs.add(document.slug)
            await pilot.click("#project-delete-project")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DeleteProjectConfirmModal))
            with patch.object(app._engine_adapter, "save_document", side_effect=OSError("synthetic-save-failure")):
                await pilot.click("#project-delete-confirm")
                await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            self.assertTrue(app._project_ready)
            self.assertTrue(self.project.exists())
            self.assertFalse((self.project.parent / ".removed-projects").exists())
            self.assertIn(document.slug, app._dirty_document_slugs)
            self.assertEqual(DOCUMENT_FIXTURES[document.slug].content, "Unsaved retained content")

    async def test_settings_children_return_to_origin_and_palette_remains_direct(self):
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            await app.dispatch_app_action("settings", source="palette")
            await self.wait_for(pilot, lambda: isinstance(app.screen, SettingsPickerModal))
            settings = app.screen
            await pilot.click("#trust-models")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ModelSettingsModal))
            app.screen.query_one("#model-settings-cancel").scroll_visible(animate=False)
            await pilot.pause()
            await pilot.click("#model-settings-cancel")
            await self.wait_for(pilot, lambda: app.screen is settings and not settings._busy)
            self.assertEqual(app.focused.id, "trust-models")
            await pilot.click("#trust-security")
            await self.wait_for(pilot, lambda: isinstance(app.screen, SettingsPickerModal) and app.screen is not settings)
            security = app.screen
            await pilot.click("#trust-password")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ChangeProjectPasswordModal))
            app.screen.query_one("#project-password", Input).value = "new-settings-password"
            await pilot.press("enter")
            app.screen.query_one("#project-password-confirm", Input).value = "new-settings-password"
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: app.screen is security and not security._busy)
            self.assertTrue(app._engine_adapter.service._project_store.db.verify_password("new-settings-password"))
            self.assertEqual(app.focused.id, "trust-password")
            await pilot.click("#trust-close")
            await self.wait_for(pilot, lambda: app.screen is settings and not settings._busy)
            await pilot.click("#trust-close")
            await self.wait_for(pilot, lambda: app.screen is app.default_screen)
            await app.dispatch_app_action("model_settings", source="palette")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ModelSettingsModal))
            app.screen.query_one("#model-settings-cancel").scroll_visible(animate=False)
            await pilot.pause()
            await pilot.click("#model-settings-cancel")
            await self.wait_for(pilot, lambda: app.screen is app.default_screen)
            self.assertFalse(any(isinstance(screen, SettingsPickerModal) for screen in app.screen_stack))

    async def test_lock_from_nested_settings_does_not_reopen_a_parent_picker(self):
        app = self.make_app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.wait_for(pilot, lambda: app._project_ready)
            await app.dispatch_app_action("settings", source="palette")
            await self.wait_for(pilot, lambda: isinstance(app.screen, SettingsPickerModal))
            await pilot.click("#trust-security")
            await self.wait_for(pilot, lambda: isinstance(app.screen, SettingsPickerModal) and app.screen.title_text == "Project Security")
            await pilot.click("#trust-lock")
            await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project)
            self.assertFalse(app._project_ready)
            self.assertFalse(any(isinstance(screen, SettingsPickerModal) for screen in app.screen_stack))
