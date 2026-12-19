import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from textual.widgets import Button, Input, Static

from exegesis_engine.storage.project_store import ProjectStore
from exegesis_textual.layout.modals import (
    DUPLICATE_REPLACE_ID,
    PROJECT_DUPLICATE_CANCEL_ID,
    PROJECT_DUPLICATE_REPLACE_ID,
    PROJECT_FOLDER_CANCEL_ID,
    PROJECT_FOLDER_CREATE_ID,
    PROJECT_FOLDER_INPUT_ID,
    PROJECT_RENAME_ACTIVE_CONFIRM_ID,
    PROJECT_RENAME_ACTIVE_INPUT_ID,
    PROJECT_UPDATE_CONFIRM_ID,
    PROJECT_UPDATE_TITLE_INPUT_ID,
    DuplicateDocumentModal,
    DuplicateProjectModal,
    NewProjectFolderModal,
    RenameActiveProjectModal,
    PROJECT_UPDATE_CANCEL_ID,
)
from exegesis_textual.layout.shell import QualShellApp, TOP_NEW_FOLDER_ID
from exegesis_textual.panes.project_pane import ProjectBrowserTree
from exegesis_textual.services import setup
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentialStore, ProjectCredentials
from exegesis_textual.workflow.mistral_chat import MistralChatBackend
from exegesis_textual.workflow.workflow_pane import ActionRequestCard, WorkflowPane


class NotebookFileMutationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {'EXEGESIS_TEXTUAL_SETTINGS_PATH': str(self.root/'settings.json'),
            'EXEGESIS_TEXTUAL_LOCAL_DEVELOPER':'0','EXEGESIS_HERMETIC_TESTS':'1'})
        env.start(); self.addCleanup(env.stop)
        self.project = self.root/'projects'/'before'
        store = ProjectStore(self.project, password='test-password')
        for name, text in [('drafts/current_draft.md','Draft'), ('memos/fieldwork/source.md','Source content'), ('memos/dest.md','Destination content'), ('transcripts/nested/interview','Synthetic transcript')]:
            store.create_document(name, text)
        self.access = ProjectCredentialStore(InMemoryCredentialStore())
        self.access.remember_verified(self.project, ProjectCredentials(password='test-password', remember=True), store.db)
        mock = patch('exegesis_textual.layout.trust_controller.ProjectCredentialStore', return_value=self.access)
        mock.start(); self.addCleanup(mock.stop)
        for step in setup.STEPS: setup.complete_setup_step(step)
        setup.save_sharing_preference(False)

    def app(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent)
        app._set_status = Mock()
        return app

    async def ready(self, app, pilot):
        for _ in range(120):
            await pilot.pause(.05)
            if app._project_ready:
                await pilot.pause(); return
        self.fail('project did not open')

    async def call(self, app, action, payload, confirmed=False):
        return await app.dispatch_app_action(action, payload, source='model_tool', confirmed=confirmed)

    async def test_submitted_folder_requires_named_affirmative_confirmation(self):
        app = self.app()
        declined = {
            "omitted-source": {"confirmed": True},
            "unspecified-source": {"source": "unspecified", "confirmed": True},
            "omitted-confirmation": {"source": "button"},
            "explicit-decline": {"source": "button", "confirmed": False},
        }
        results = {}
        existing = self.project / "memos" / "independent"
        existing.mkdir(parents=True)
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._folder_nodes[("Memos", "fieldwork")], animate=False)
            for name, arguments in declined.items():
                results[name] = await app.dispatch_app_action("create_folder", {
                    "category": "Memos", "name": name, "parent_folder": "fieldwork",
                }, **arguments)

            tree.select_folder(category="Memos", folder_path="fieldwork")
            opened = await app.dispatch_app_action("create_folder")
            self.assertEqual(opened.status, "completed", opened.message)
            self.assertIsInstance(app.screen, NewProjectFolderModal)
            app.screen.query_one(f"#{PROJECT_FOLDER_INPUT_ID}", Input).value = "cancelled-dialog"
            self.assertTrue(await pilot.click(f"#{PROJECT_FOLDER_CANCEL_ID}"))
            await pilot.pause()

            tree.select_folder(category="Memos", folder_path="fieldwork")
            self.assertTrue(await pilot.click(f"#{TOP_NEW_FOLDER_ID}"))
            await pilot.pause()
            self.assertIsInstance(app.screen, NewProjectFolderModal)
            app.screen.query_one(f"#{PROJECT_FOLDER_INPUT_ID}", Input).value = "approved-dialog"
            self.assertTrue(await pilot.click(f"#{PROJECT_FOLDER_CREATE_ID}"))
            await pilot.pause()

        reopened = ProjectStore(self.project, password="test-password")
        parent = self.project / "memos" / "fieldwork"
        for name, result in results.items():
            with self.subTest(name=name):
                self.assertEqual((result.status, (parent / name).exists()), ("pending_confirmation", False))
                expected_source = "unspecified" if name.endswith("source") else "button"
                self.assertEqual(result.audit_metadata["source"], expected_source)
        self.assertFalse((parent / "cancelled-dialog").exists())
        self.assertTrue((parent / "approved-dialog").is_dir())
        self.assertTrue(existing.is_dir())
        self.assertEqual(reopened.db.read_document("memos/dest.md"), "Destination content")

        request, = reopened.db.get_audit_events("action.request.create_folder")
        created, = reopened.db.get_audit_events("folder.created")
        response, = reopened.db.get_audit_events("action.response.create_folder")
        for event in (request, created, response):
            self.assertTrue(reopened.db.verify_project_folder_action_signature(event["event_id"], event["event_type"]))
            self.assertEqual(event["payload"]["source"], "button")
            self.assertEqual(event["payload"]["request_event_id"], request["event_id"])
        self.assertEqual(response["payload"]["created_event_id"], created["event_id"])

    async def test_folder_confirmation_reuse_path_guard_and_security_refusal(self):
        app=self.app()
        async with app.run_test(size=(120,52)) as pilot:
            await self.ready(app,pilot)
            payload={'category':'Memos','name':'round2','parent_folder':'fieldwork'}
            pending=await self.call(app,'create_folder',payload)
            self.assertEqual(pending.status,'pending_confirmation')
            target=self.project/'memos/fieldwork/round2'
            self.assertFalse(target.exists())
            result=await self.call(app,'create_folder',pending.card['payload'],True)
            self.assertEqual(result.status,'completed',result.message)
            self.assertTrue(target.is_dir())
            # Selected folder is not repeated when the model names it again.
            result=await self.call(app,'create_folder',{'category':'Memos','name':'fieldwork/round2'},True)
            self.assertEqual(result.status,'completed',result.message)
            self.assertFalse((target/'fieldwork/round2').exists())
            outside=self.root/'outside'; outside.mkdir()
            (self.project/'memos/escape').symlink_to(outside, target_is_directory=True)
            result=await self.call(app,'create_folder',{'category':'Memos','name':'escape/forbidden','parent_folder':''},True)
            self.assertEqual(result.status,'failed')
            self.assertFalse((outside/'forbidden').exists())
            for action in ('model_settings','project_security','privacy_settings','local_search_settings',
                           'change_projects_directory','lock_project','new_project','open_project_browser','delete_project'):
                with self.subTest(action=action):
                    self.assertEqual((await self.call(app,action,{},True)).status,'refused')
            self.assertTrue(app._engine_adapter.service.get_audit_events(name_filter='folder.created'))

    async def test_update_conflict_cancel_rename_and_persistent_identity(self):
        app=self.app()
        async with app.run_test(size=(120,52)) as pilot:
            await self.ready(app,pilot)
            db=app._engine_adapter.service._project_store.db
            source_id=db.resolve_active_document_id('memos/fieldwork/source.md')
            payload={'document':'memos/fieldwork/source.md','title':'dest.md','folder':'memos','duplicate_action':'replace'}
            pending=await self.call(app,'update_selected_project_item',payload)
            self.assertEqual(pending.status,'pending_confirmation')
            self.assertNotIn('duplicate_action',pending.card['payload'])
            conflict=await self.call(app,'update_selected_project_item',pending.card['payload'],True)
            self.assertEqual(conflict.status,'pending_confirmation',conflict.message)
            cancel=await self.call(app,'update_selected_project_item',{**conflict.card['payload'],'duplicate_action':'cancel'},True)
            self.assertEqual(cancel.status,'refused')
            result=await self.call(app,'update_selected_project_item',{
                **conflict.card['payload'],'duplicate_action':'rename','duplicate_title':'renamed'},True)
            self.assertEqual(result.status,'completed',result.message)
            self.assertEqual(db.resolve_active_document_id('memos/renamed'),source_id)
            self.assertEqual(db.read_document('memos/renamed'),'Source content')
            self.assertEqual(db.read_document('memos/dest.md'),'Destination content')
            self.assertFalse((self.project/'memos/renamed').exists())
            self.assertEqual(ProjectStore(self.project,password='test-password').db.read_document('memos/renamed'),'Source content')

    async def test_update_item_without_named_requester_stays_pending(self):
        action = "update_selected_project_item"
        source, target, peer = "memos/fieldwork/source.md", "memos/fieldwork/renamed.md", "memos/dest.md"
        before = ProjectStore(self.project, password="test-password")
        ids = {label: before.db.resolve_active_document_id(label) for label in (source, peer)}
        histories = {document_id: before.get_exact_document_history(document_id) for document_id in ids.values()}
        events = {document_id: before.get_document_causal_events(document_id) for document_id in ids.values()}
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._entry_nodes[app._slug_for_document_id(source)], animate=False)
            opened = await app.dispatch_app_action(action)
            self.assertEqual(opened.status, "completed", opened.message)
            await pilot.pause()
            app.screen.query_one(f"#{PROJECT_UPDATE_CANCEL_ID}", Button).press()
            await pilot.pause()
            pending = await self.call(app, action, {"document": source, "title": "renamed.md"})
            self.assertEqual(pending.status, "pending_confirmation", pending.message)
            self.assertIn("_reviewed_update_source", pending.card["payload"])
            for requester in ({}, {"source": "unspecified"}, {"source": " "}, {"source": "UNKNOWN"}):
                with self.subTest(requester=requester):
                    result = await app.dispatch_app_action(action, pending.card["payload"], confirmed=True, **requester)
                    self.assertEqual(result.status, "pending_confirmation")
                    self.assertEqual(result.audit_metadata, {"action_id": action, "source": "unspecified"})
        reopened = ProjectStore(self.project, password="test-password")
        self.assertEqual(
            (result.status, reopened.db.resolve_active_document_id(target),
             [row["payload"]["source"] for row in reopened.db.get_audit_events("action.request.move_document")],
             [row["payload"]["source"] for row in reopened.db.get_audit_events("action.response.move_document")]),
            ("pending_confirmation", None, [], []),
        )
        self.assertEqual(result.audit_metadata, {"action_id": action, "source": "unspecified"})
        self.assertFalse(reopened.db.get_audit_events("document.moved"))
        self.assertFalse(reopened.list_trash_items())
        for label, document_id in ids.items():
            self.assertEqual(reopened.db.resolve_active_document_id(label), document_id)
            self.assertEqual(reopened.get_exact_document_history(document_id), histories[document_id])
            self.assertEqual(reopened.get_document_causal_events(document_id), events[document_id])

    def assert_signed_item_update(self, store, document_id, source, confirmation_source):
        [request] = store.db.get_audit_events("action.request.move_document")
        [response] = store.db.get_audit_events("action.response.move_document")
        request, response = request["payload"], response["payload"]
        self.assertEqual((request["source"], request["confirmation_source"]), (source, confirmation_source))
        self.assertIs(request["confirmed"], True)
        self.assertEqual(
            (response["source"], response["request_id"], response["status"]),
            (source, request["request_id"], "completed"),
        )
        signed = store.get_document_causal_events(document_id)[-1]
        self.assertEqual(signed["event_type"], "document.renamed")
        [observation] = store.db.get_audit_events("document.moved")
        self.assertEqual(observation["payload"]["canonical_mutation_event_id"], signed["event_id"])
        self.assertTrue(signed["payload"]["device_instance_id"])
        self.assertTrue(store.verify_document_mutation_signature(signed["event_id"]))
        self.assertTrue(store.verify_causal_envelope(signed["event_id"]))

    async def test_update_item_replace_button_requires_reviewed_destination_version(self):
        source, destination = "memos/fieldwork/source.md", "memos/fieldwork/dest.md"
        store = ProjectStore(self.project, password="test-password")
        store.create_document(destination, "Reviewed destination")
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            tree = app.query_one(ProjectBrowserTree)
            source_slug = app._slug_for_document_id(source)
            source_id = store.db.resolve_active_document_id(source)
            destination_id = store.db.resolve_active_document_id(destination)

            async def open_replace():
                tree.move_cursor(tree._entry_nodes[source_slug], animate=False)
                tree.focus()
                await pilot.press("enter")
                await pilot.pause()
                app.screen.query_one(f"#{PROJECT_UPDATE_TITLE_INPUT_ID}", Input).value = "dest.md"
                app.screen.query_one(f"#{PROJECT_UPDATE_CONFIRM_ID}", Button).press()
                await pilot.pause()
                self.assertIsInstance(app.screen, DuplicateDocumentModal)

            await open_replace()
            store.write_document(destination_id, "Destination edited after review")
            app.screen.query_one(f"#{DUPLICATE_REPLACE_ID}", Button).press()
            await pilot.pause()
            self.assertEqual(store.db.read_document(source), "Source content")
            self.assertEqual(store.db.read_document(destination), "Destination edited after review")
            self.assertEqual(store.db.resolve_active_document_id(destination), destination_id)
            self.assertFalse(store.list_trash_items())
            self.assertFalse(store.db.get_audit_events("action.request.move_document"))
            self.assertEqual(app.screen.title_text, "Item Not Updated")
            self.assertTrue(app.screen.has_class("operation-failed"))
            self.assertIn("keeps its current name and location", app.screen.message_text)
            app.screen.query_one("#trust-ok", Button).press()
            await pilot.pause()

            await open_replace()
            app.screen.query_one(f"#{DUPLICATE_REPLACE_ID}", Button).press()
            await pilot.pause()
        reopened = ProjectStore(self.project, password="test-password")
        self.assertEqual(reopened.db.resolve_active_document_id(destination), source_id)
        self.assertEqual(reopened.db.read_document(destination), "Source content")
        [trashed] = reopened.list_trash_items()
        self.assertEqual(reopened.read_trash_document(trashed.id)[1], "Destination edited after review")
        self.assertEqual(reopened.db.read_document("memos/dest.md"), "Destination content")
        self.assert_signed_item_update(reopened, source_id, "button", "button")

    async def test_update_item_notebook_approval_requires_reviewed_source_identity(self):
        source, moved = "memos/fieldwork/source.md", "memos/fieldwork/moved.md"
        renamed = "memos/fieldwork/renamed.md"
        store = ProjectStore(self.project, password="test-password")
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            pane = app.query_one(WorkflowPane)
            payload = {"document": source, "title": "renamed.md"}
            action = "update_selected_project_item"

            async def request():
                pending = await self.call(app, action, payload)
                self.assertEqual(pending.status, "pending_confirmation", pending.message)
                entry = pane._action_request_entry_from_result(pending, fallback_action_id=action,
                    fallback_label="Update item", fallback_payload=payload, conversation_turn_id="synthetic-turn")
                pane.active_chat.history_entries.append(entry)
                return ActionRequestCard.ConfirmRequested(ActionRequestCard(entry), entry)

            stale = await request()
            original = store.db.resolve_active_document_id(source)
            store.rename_document(source, moved)
            store.create_document(source, "Replacement source at same label")
            replacement = store.db.resolve_active_document_id(source)
            self.assertNotEqual(original, replacement)
            await pane.on_action_request_card_confirm_requested(stale)
            self.assertEqual(store.db.resolve_active_document_id(source), replacement)
            self.assertEqual(store.db.resolve_active_document_id(moved), original)
            self.assertIsNone(store.db.resolve_active_document_id(renamed))
            self.assertFalse(store.db.get_audit_events("action.request.move_document"))

            await pane.on_action_request_card_confirm_requested(await request())
        reopened = ProjectStore(self.project, password="test-password")
        self.assertEqual(reopened.db.resolve_active_document_id(renamed), replacement)
        self.assertEqual(reopened.db.read_document(renamed), "Replacement source at same label")
        self.assertEqual(reopened.db.read_document(moved), "Source content")
        self.assertFalse(reopened.list_trash_items())
        self.assert_signed_item_update(reopened, replacement, "model_tool", "user_ui")

    async def test_same_named_category_and_subfolder_keep_reviewed_paths(self):
        store = ProjectStore(self.project, password='test-password')
        store.create_document('drafts/drafts/nested.md', 'Existing nested draft')
        store.create_document('drafts/scratch.md', 'Scratch content')
        source_id = store.db.resolve_active_document_id('drafts/scratch.md')
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            for name, args in (
                ('explicit', {'name': 'explicit', 'parent_folder': 'drafts'}),
                ('relative', {'name': 'drafts/relative'}),
                ('qualified', {'name': 'drafts/drafts/qualified'}),
            ):
                pending = await self.call(app, 'create_folder', {'category': 'Drafts', **args})
                self.assertEqual(pending.status, 'pending_confirmation', pending.message)
                self.assertEqual(pending.message, f'Exegesis will create the folder drafts/drafts/{name}.')
                target = self.project / 'drafts' / 'drafts' / name
                self.assertFalse(target.exists())
                result = await self.call(app, 'create_folder', pending.card['payload'], True)
                self.assertEqual(result.status, 'completed', result.message)
                self.assertTrue(target.is_dir())
                self.assertFalse((self.project / 'drafts' / name).exists())

            pending = await self.call(app, 'update_selected_project_item', {
                'document': 'drafts/scratch.md', 'title': 'renamed.md', 'folder': 'drafts',
            })
            self.assertEqual(pending.status, 'pending_confirmation', pending.message)
            self.assertIn('move it to drafts/drafts', pending.message)
            result = await self.call(app, 'update_selected_project_item', pending.card['payload'], True)
            self.assertEqual(result.status, 'completed', result.message)

        db = ProjectStore(self.project, password='test-password').db
        self.assertEqual(db.resolve_active_document_id('drafts/drafts/renamed.md'), source_id)
        self.assertEqual(db.read_document('drafts/drafts/renamed.md'), 'Scratch content')
        self.assertIsNone(db.resolve_active_document_id('drafts/renamed.md'))

    async def test_starter_draft_does_not_show_a_phantom_category_named_folder(self):
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            tree = app.query_one(ProjectBrowserTree)
            self.assertNotIn(("Drafts", "drafts"), tree._folder_nodes)
            self.assertIs(tree._entry_nodes["current-draft"].parent, tree._section_nodes["Drafts"])
            self.assertEqual(app._document_id_by_slug["current-draft"], "drafts/current_draft.md")

            pending = await self.call(app, "create_folder", {"category": "Drafts", "name": "drafts"})
            self.assertEqual(pending.message, "Exegesis will create the folder drafts/drafts.")
            created = await self.call(app, "create_folder", pending.card["payload"], True)
            self.assertEqual(created.status, "completed", created.message)
            self.assertIn(("Drafts", "drafts"), tree._folder_nodes)

            nested = await self.call(app, "create_folder", {
                "category": "Drafts", "name": "Gemma Sweep Folder 1114", "parent_folder": "drafts",
            })
            self.assertEqual(nested.message, "Exegesis will create the folder drafts/drafts/Gemma Sweep Folder 1114.")

    async def test_update_resolves_existing_named_folder_without_creating_a_new_one(self):
        store = ProjectStore(self.project, password="test-password")
        store.create_document("drafts/drafts/Gemma Sweep Folder 1114/child.md", "Nested child")
        source = "drafts/scratch.md"
        target = "drafts/drafts/Gemma Sweep Folder 1114/renamed.md"
        store.create_document(source, "Scratch content")
        source_id = store.db.resolve_active_document_id(source)
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            for folder in ("Gemma Sweep Folder 1114", "drafts/Gemma Sweep Folder 1114"):
                payload = {"document": source, "title": "renamed.md", "folder": folder}
                pending = await self.call(app, "update_selected_project_item", payload)
                self.assertEqual(pending.status, "pending_confirmation", pending.message)
                self.assertIn("move it to drafts/drafts/Gemma Sweep Folder 1114.", pending.message)
            self.assertIsNone(store.db.resolve_active_document_id(target))
            moved = await self.call(app, "update_selected_project_item", pending.card["payload"], True)
            self.assertEqual(moved.status, "completed", moved.message)
            locations = {item.id for item in store.list_project_items() if item.item_type == "document"}
            self.assertNotIn(source, locations)
            self.assertIn(target, locations)
            self.assertEqual(store.db.resolve_active_document_id(target), source_id)
            self.assertEqual(store.db.read_document(target), "Scratch content")

    async def test_update_refuses_ambiguous_or_missing_destination_before_confirmation(self):
        store = ProjectStore(self.project, password="test-password")
        store.create_document("drafts/one/review/child.md", "One")
        store.create_document("drafts/two/review/child.md", "Two")
        store.create_document("drafts/scratch.md", "Scratch content")
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            for folder, detail in (("review", "More than one"), ("missing/review", "existing")):
                result = await self.call(app, "update_selected_project_item", {
                    "document": "drafts/scratch.md", "title": "renamed.md", "folder": folder,
                })
                self.assertEqual(result.status, "failed", result.message)
                self.assertIn(detail, result.message)
            self.assertTrue(store.db.resolve_active_document_id("drafts/scratch.md"))

    async def test_replace_failure_rolls_back_destination_then_retry_succeeds(self):
        app=self.app()
        async with app.run_test(size=(120,52)) as pilot:
            await self.ready(app,pilot)
            action = 'update_selected_project_item'
            payload={'document':'memos/fieldwork/source.md','title':'dest.md','folder':''}
            pending = await self.call(app, action, payload)
            conflict = await self.call(app, action, pending.card['payload'], True)
            self.assertEqual(conflict.status, 'pending_confirmation', conflict.message)
            replacement = {**conflict.card['payload'], 'duplicate_action': 'replace'}
            with patch.object(app._engine_adapter,'move_document',side_effect=OSError('synthetic move failure')):
                failed=await self.call(app,action,replacement,True)
            self.assertEqual(failed.status,'failed')
            db=app._engine_adapter.service._project_store.db
            self.assertEqual(db.read_document('memos/fieldwork/source.md'),'Source content')
            self.assertEqual(db.read_document('memos/dest.md'),'Destination content')
            result=await self.call(app,action,replacement,True)
            self.assertEqual(result.status,'completed',str(app._set_status.call_args))
            self.assertEqual(app._engine_adapter.service._project_store.read_document('memos/dest.md')[1],'Source content')
            self.assertTrue(app._engine_adapter.service._project_store.list_trash_items())

    async def test_invalid_update_name_through_model_dispatch_cannot_resolve_or_publish(self):
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            db = app._engine_adapter.service._project_store.db
            def snapshot():
                with db._connect_readonly() as conn:
                    return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
                        for table in ("documents", "document_versions", "document_version_blocks", "indexing_queue", "indexing_queue_events")}, db.get_audit_events()
            before, encrypted = snapshot(), db._db_path.read_bytes()
            with patch.object(app, "_target_document_id", side_effect=AssertionError("Invalid names must not become paths")) as target, \
                    patch.object(app, "_update_project_item", side_effect=AssertionError("Invalid names must not mutate")) as update:
                for title in ("../outside.md", r"folder\memo.md", "bad?.md", ".hidden.md", "NUL.md", "x" * 256):
                    with self.subTest(title=title):
                        result = await self.call(app, "update_selected_project_item", {
                            "document": "memos/fieldwork/source.md", "title": title, "folder": ""}, True)
                        self.assertEqual(result.status, "failed", result.message)
                        self.assertEqual(snapshot(), before)
                        self.assertEqual(db._db_path.read_bytes(), encrypted)
                target.assert_not_called()
                update.assert_not_called()

    async def test_project_rename_is_awaited_with_conflict_card_and_stable_access(self):
        other=self.project.parent/'occupied'
        ProjectStore(other,password='other-password').create_document('drafts/current_draft.md','Other project')
        app=self.app()
        async with app.run_test(size=(120,52)) as pilot:
            await self.ready(app,pilot)
            project_id=app._engine_adapter.service._project_store.project_id
            pending=await self.call(app,'rename_project',{'name':'Occupied','duplicate_action':'replace'})
            self.assertEqual(pending.status,'pending_confirmation')
            self.assertNotIn('duplicate_action',pending.card['payload'])
            conflict=await self.call(app,'rename_project',pending.card['payload'],True)
            self.assertEqual(conflict.status,'pending_confirmation')
            self.assertEqual([option['label'] for option in conflict.card['options']],['Rename','Cancel'])
            refused=await self.call(app,'rename_project',{**conflict.card['payload'],'duplicate_action':'replace'},True)
            self.assertEqual(refused.status,'refused')
            self.assertTrue(self.project.exists())
            self.assertTrue(other.exists())
            result=await self.call(app,'rename_project',{
                **conflict.card['payload'],'duplicate_action':'rename','duplicate_name':'After'},True)
            self.assertEqual(result.status,'completed',result.message)
            self.assertEqual(app._project_root.name,'after')
            self.assertFalse(self.project.exists())
            self.assertTrue(other.exists())
            self.assertEqual(app._engine_adapter.service._project_store.project_id,project_id)
            self.assertEqual(app._unlocked_project_access[0],app._project_root)
            self.assertEqual(ProjectStore(app._project_root,password='test-password').db.read_document('memos/fieldwork/source.md'),'Source content')
            self.assertTrue(app._engine_adapter.service.get_audit_events(name_filter='project.renamed'))

    async def test_project_rename_replace_requires_the_destination_reviewed_in_the_dialog(self):
        app = self.app()
        projects = self.project.parent
        occupied, retained, competing, control = (projects / name for name in (
            "occupied", "retained", "competing", "control",
        ))
        document = "drafts/current_draft.md"
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)

            async def open_conflict(name):
                app.query_one("#project-header", Static).focus()
                await pilot.press("enter")
                self.assertIsInstance(app.screen, RenameActiveProjectModal)
                app.screen.query_one(f"#{PROJECT_RENAME_ACTIVE_INPUT_ID}", Input).value = name
                self.assertTrue(await pilot.click(f"#{PROJECT_RENAME_ACTIVE_CONFIRM_ID}"))
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertIsInstance(app.screen, DuplicateProjectModal)

            def create(root, text):
                store = ProjectStore(root, password="other-password")
                store.create_document(document, text)
                return store.project_id

            occupied_id = create(occupied, "Reviewed destination")
            competing_id = create(competing, "Independent destination")
            create(control, "Replacement control")
            source_id = app._engine_adapter.project_id()
            await open_conflict("Occupied")
            self.assertTrue(await pilot.click(f"#{PROJECT_DUPLICATE_CANCEL_ID}"))
            await pilot.pause()
            self.assertEqual(app._project_root, self.project)

            await open_conflict("Occupied")
            os.replace(occupied, retained)
            os.replace(competing, occupied)
            self.assertTrue(await pilot.click(f"#{PROJECT_DUPLICATE_REPLACE_ID}"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app._project_root, self.project)
            app._set_status.assert_called_with("The reviewed replacement folder changed. Open Rename Project again.")
            source = ProjectStore(self.project, password="test-password", existing_only=True)
            self.assertFalse(source.db.get_audit_events("action.request.rename_project"))
            self.assertFalse(source.db.get_audit_events("project.renamed"))
            self.assertTrue(source.db.read_document(document) == "Draft")

            await open_conflict("Control")
            self.assertTrue(await pilot.click(f"#{PROJECT_DUPLICATE_REPLACE_ID}"))
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app._project_root, control)

        self.assertFalse(self.project.exists())
        for root, project_id, text in (
            (retained, occupied_id, "Reviewed destination"),
            (occupied, competing_id, "Independent destination"),
        ):
            reopened = ProjectStore(root, password="other-password", existing_only=True)
            self.assertTrue(reopened.project_id == project_id)
            self.assertTrue(reopened.db.read_document(document) == text)
        approved = ProjectStore(control, password="test-password", existing_only=True)
        self.assertTrue(approved.project_id == source_id)
        self.assertTrue(approved.db.read_document(document) == "Draft")
        for name in ("action.request.rename_project", "project.renamed", "action.response.rename_project"):
            event, = approved.db.get_audit_events(name)
            self.assertTrue(approved.db.verify_project_rename_action_signature(event["event_id"], name))
            self.assertEqual(event["payload"]["source"], "user_ui")

    async def test_transcript_metadata_update_does_not_trigger_cloud_content_guard(self):
        app=self.app()
        async with app.run_test(size=(120,52)) as pilot:
            await self.ready(app,pilot)
            self.assertFalse(app._current_project_is_confidential())
            payload={'document':'transcripts/nested/interview','title':'retitled','folder':'transcripts'}
            pending = await self.call(app, 'update_selected_project_item', payload)
            self.assertEqual(pending.status, 'pending_confirmation', pending.message)
            result=await self.call(app,'update_selected_project_item',pending.card['payload'],True)
            self.assertEqual(result.status,'completed',result.message)
            self.assertEqual(app._engine_adapter.service._project_store.read_document('transcripts/retitled')[1],'Synthetic transcript')
            self.assertFalse((self.project/'transcripts/retitled').exists())

    async def test_project_rename_failure_is_not_reported_as_completed(self):
        app=self.app()
        async with app.run_test(size=(120,52)) as pilot:
            await self.ready(app,pilot)
            real_replace=os.replace
            def fail_move(source,target):
                if Path(source)==self.project:
                    raise OSError('synthetic relocation failure')
                return real_replace(source,target)
            with patch('exegesis_textual.layout.project_controller.os.replace',side_effect=fail_move):
                result=await self.call(app,'rename_project',{'name':'After'},True)
            self.assertEqual(result.status,'failed')
            self.assertEqual(app._project_root,self.project)
            self.assertTrue(self.project.exists())
            self.assertFalse((self.project.parent/'after').exists())

    async def test_confirmed_project_rename_has_durable_app_action_receipts(self):
        ProjectStore(self.project, password="test-password").db.set_project_metadata("project_name", "Before")
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            before = app._engine_adapter.project_store
            project_id = before.project_id
            self.assertEqual(app._project_root_for_name("BEFORE"), app._project_root)
            pending = await self.call(app, "rename_project", {"name": "BEFORE"})
            self.assertEqual(pending.status, "pending_confirmation")
            self.assertEqual(before.db.get_project_name(), "Before")
            self.assertFalse(before.db.get_audit_events("action.request.rename_project"))

            result = await self.call(app, "rename_project", pending.card["payload"], True)
            self.assertEqual(result.status, "completed", result.message)
            fresh = ProjectStore(self.project, password="test-password", existing_only=True)
            self.assertEqual(fresh.project_id, project_id)
            self.assertEqual(fresh.db.get_project_name(), "BEFORE")
            self.assertEqual(app._project_name_from_root(self.project), "BEFORE")
            (renamed,) = fresh.db.get_audit_events("project.renamed")
            mirror = app._engine_adapter.service._audit_log.read_events()
            self.assertIn(renamed["event_id"], {event.event_id for event in mirror})
            (request,) = fresh.db.get_audit_events("action.request.rename_project")
            (response,) = fresh.db.get_audit_events("action.response.rename_project")
            request_id = request["payload"]["request_id"]
            self.assertEqual(request["payload"]["source"], "model_tool")
            self.assertTrue(request["payload"]["confirmed"])
            self.assertEqual(response["payload"]["status"], "completed")
            self.assertEqual(response["payload"]["request_id"], request_id)
            self.assertEqual(renamed["payload"]["request_id"], request_id)
            ids = {event.event_id for event in mirror}
            self.assertTrue({request["event_id"], response["event_id"]} <= ids)
            self.assertEqual(request["event_id"], request_id)
            self.assertEqual(response["payload"]["renamed_event_id"], renamed["event_id"])
            for row, name in (
                (request, "action.request.rename_project"), (renamed, "project.renamed"),
                (response, "action.response.rename_project"),
            ):
                facts = row["payload"]
                self.assertEqual(facts["project_id"], project_id)
                self.assertEqual(facts["actor_kind"], "human")
                self.assertEqual(facts["authorization_id"], request["payload"]["authorization_id"])
                self.assertEqual(facts["source"], "model_tool")
                self.assertEqual(facts["confirmation_source"], "user_ui")
                self.assertEqual(facts["name_fingerprint"], hashlib.sha256(b"BEFORE").hexdigest())
                self.assertNotIn("BEFORE", json.dumps(facts))
                self.assertNotIn(str(self.project), json.dumps(facts))
                self.assertTrue(fresh.db.verify_project_rename_action_signature(row["event_id"], name))
            self.assertFalse(fresh.db.verify_project_rename_action_signature(renamed["event_id"], "action.response.rename_project"))

    async def test_project_rename_audit_failure_moves_name_back_and_retains_failure(self):
        store = ProjectStore(self.project, password="test-password")
        store.db.set_project_metadata("project_name", "Before")
        source = "memos/fieldwork/source.md"
        document_history = store.db.get_document_causal_events(source)
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            self.assertEqual(app._project_root_for_name("BEFORE"), app._project_root)
            audit = app._engine_adapter.service._audit_log
            record = audit.record

            def fail_rename_observation(*args, **kwargs):
                if kwargs.get("name", args[0] if args else None) == "project.renamed":
                    raise OSError("synthetic rename observation fault")
                return record(*args, **kwargs)

            with patch.object(audit, "record", side_effect=fail_rename_observation):
                result = await app.dispatch_app_action(
                    "rename_project", {"name": "BEFORE", "_reviewed_project": str(app._project_root)},
                    source="button", confirmed=True,
                )
            self.assertEqual(result.status, "failed", result.message)
            self.assertIn("synthetic rename observation fault", result.message)
            fresh = ProjectStore(self.project, password="test-password", existing_only=True)
            self.assertEqual(fresh.project_id, store.project_id)
            self.assertEqual(fresh.db.get_document_causal_events(source), document_history)
            self.assertTrue(fresh.db.verify_document_causal_dag(source))
            self.assertEqual(
                (fresh.db.get_project_name(), app._project_name_from_root(self.project), app._current_project_name),
                ("Before", "Before", "Before"),
            )
            (request,) = fresh.db.get_audit_events("action.request.rename_project")
            (failure,) = fresh.db.get_audit_events("action.failed.rename_project")
            self.assertEqual(request["payload"]["source"], "button")
            self.assertEqual(failure["payload"]["request_id"], request["payload"]["request_id"])
            self.assertEqual(failure["payload"]["status"], "failed")
            self.assertFalse(fresh.db.get_audit_events("action.response.rename_project"))
            ids = {event.event_id for event in audit.read_events()}
            self.assertTrue({request["event_id"], failure["event_id"]} <= ids)
            self.assertEqual(request["event_id"], request["payload"]["request_id"])
            self.assertEqual(failure["payload"]["project_id"], store.project_id)
            self.assertTrue(fresh.db.verify_project_rename_action_signature(request["event_id"], "action.request.rename_project"))
            self.assertTrue(fresh.db.verify_project_rename_action_signature(failure["event_id"], "action.failed.rename_project"))
            self.assertNotIn("synthetic rename", json.dumps(failure["payload"]))

    async def test_project_rename_keeps_published_request_when_mirror_fails(self):
        store = ProjectStore(self.project, password="test-password")
        store.db.set_project_metadata("project_name", "Before")
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            audit = app._engine_adapter.service._audit_log
            record = audit.record

            def fail_request_mirror(*args, **kwargs):
                if kwargs["name"] == "action.request.rename_project":
                    raise OSError("synthetic request mirror fault")
                return record(*args, **kwargs)

            with patch.object(audit, "record", side_effect=fail_request_mirror):
                result = await app.dispatch_app_action(
                    "rename_project", {"name": "BEFORE", "_reviewed_project": str(app._project_root)},
                    source="button", confirmed=True,
                )
            self.assertEqual(result.status, "failed", result.message)
            self.assertIn("synthetic request mirror fault", result.message)
            fresh = ProjectStore(self.project, password="test-password", existing_only=True)
            self.assertEqual(fresh.db.get_project_name(), "Before")
            self.assertEqual(app._project_name_from_root(self.project), "Before")
            (request,) = fresh.db.get_audit_events("action.request.rename_project")
            (failure,) = fresh.db.get_audit_events("action.failed.rename_project")
            self.assertEqual(failure["payload"]["request_id"], request["event_id"])
            self.assertTrue(fresh.db.verify_project_rename_action_signature(request["event_id"], request["event_type"]))
            self.assertTrue(fresh.db.verify_project_rename_action_signature(failure["event_id"], failure["event_type"]))
            self.assertFalse(fresh.db.get_audit_events("project.renamed"))
            self.assertFalse(fresh.db.get_audit_events("action.response.rename_project"))

    async def test_project_rename_reconciles_failed_encrypted_publication(self):
        from exegesis_engine.audit.redaction import sanitize_audit_event_name
        from exegesis_engine.storage import sqlite_store

        store = ProjectStore(self.project, password="test-password")
        store.db.set_project_metadata("project_name", "Before")
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            app._write_project_manifest(self.project, "Before")
            manifest = app._project_manifest_path(self.project)
            original_manifest = manifest.read_bytes()
            service = app._engine_adapter.service
            record = service._record_audit_event
            write = sqlite_store._atomic_write_bytes
            terminal_ready = False

            def observe_terminal(name, *args, **kwargs):
                nonlocal terminal_ready
                record(name, *args, **kwargs)
                terminal_ready |= name == "action.response.rename_project"

            for retain in (False, True):
                with self.subTest(retained_image=retain):
                    terminal_ready = False
                    writes = 0

                    def fail_publication(path, data):
                        nonlocal writes
                        if not terminal_ready or path != store.db._db_path or writes == (2 if retain else 1):
                            return write(path, data)
                        writes += 1
                        self.assertEqual(app._project_name_from_root(self.project), "BEFORE")
                        if retain and writes == 1:
                            write(path, data)
                        raise OSError("synthetic image publication fault")

                    with patch.object(service, "_record_audit_event", side_effect=observe_terminal), patch.object(
                        sqlite_store, "_atomic_write_bytes", side_effect=fail_publication,
                    ):
                        result = await app.dispatch_app_action(
                            "rename_project", {"name": "BEFORE", "_reviewed_project": str(app._project_root)},
                            source="button", confirmed=True,
                        )
                    self.assertEqual(writes, 2 if retain else 1)
                    reopened = ProjectStore(self.project, password="test-password", existing_only=True)
                    expected = "BEFORE" if retain else "Before"
                    self.assertEqual(reopened.project_id, store.project_id)
                    self.assertEqual(reopened.db.get_project_name(), expected)
                    self.assertEqual(result.status, "completed" if retain else "failed", result.message)
                    self.assertEqual(app._project_name_from_root(self.project), expected)
                    self.assertEqual(app._current_project_name, expected)
                    if not retain:
                        self.assertEqual(manifest.read_bytes(), original_manifest)
                    terminal = "action.response.rename_project" if retain else "action.failed.rename_project"
                    (receipt,) = reopened.db.get_audit_events(terminal)
                    requests = reopened.db.get_audit_events("action.request.rename_project")
                    self.assertEqual(len(requests), 2 if retain else 1)
                    self.assertEqual(receipt["payload"]["request_id"], requests[-1]["event_id"])
                    self.assertTrue(reopened.db.verify_project_rename_action_signature(receipt["event_id"], terminal))
                    self.assertTrue(reopened.db.verify_project_rename_action_signature(
                        requests[-1]["event_id"], "action.request.rename_project",
                    ))
                    self.assertEqual(len(reopened.db.get_audit_events("action.failed.rename_project")), 1)
                    for name in ("project.renamed", "action.response.rename_project"):
                        rows = reopened.db.get_audit_events(name)
                        mirror = [event for event in service._audit_log.read_events()
                                  if event.name == sanitize_audit_event_name(name)]
                        self.assertEqual(len(rows), int(retain))
                        self.assertEqual({row["event_id"] for row in rows}, {event.event_id for event in mirror})

    async def test_folder_confirmation_card_is_consumed_once(self):
        from exegesis_textual.workflow.workflow_pane import WorkflowPane, ActionRequestCard
        app=self.app()
        async with app.run_test(size=(120,52)) as pilot:
            await self.ready(app,pilot)
            payload={'category':'Memos','name':'confirmed-folder','parent_folder':''}
            pending=await self.call(app,'create_folder',payload)
            pane=app.query_one(WorkflowPane)
            entry=pane._action_request_entry_from_result(pending, fallback_action_id='create_folder',
                fallback_label='New folder',fallback_payload=payload,conversation_turn_id='synthetic-turn')
            pane.active_chat.history_entries.append(entry)
            with patch.object(app,'dispatch_app_action',wraps=app.dispatch_app_action) as dispatch:
                event=ActionRequestCard.ConfirmRequested(ActionRequestCard(entry),entry)
                await pane.on_action_request_card_confirm_requested(event)
                await pane.on_action_request_card_confirm_requested(event)
                self.assertEqual(dispatch.await_count,1)
            self.assertTrue((self.project/'memos/confirmed-folder').is_dir())

    async def test_folder_audit_failure_removes_only_new_empty_directories(self):
        app=self.app()
        async with app.run_test(size=(120,52)) as pilot:
            await self.ready(app,pilot)
            # SQLite documents do not imply a pre-existing filesystem directory.
            (self.project / 'memos').mkdir(exist_ok=True)
            with patch.object(app._engine_adapter.service,'_record_audit_event',side_effect=OSError('synthetic audit failure')):
                result=await self.call(app,'create_folder',{'category':'Memos','name':'new-parent/child','parent_folder':''},True)
            self.assertEqual(result.status,'failed')
            self.assertFalse((self.project/'memos/new-parent').exists())
            self.assertTrue((self.project/'memos').exists())

    async def test_folder_request_and_completion_signatures_survive_reopen(self):
        app = self.app()
        folder_name = "synthetic-private-folder-name"
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            outcome = await self.call(app, "create_folder", {
                "category": "Memos", "name": folder_name, "parent_folder": "",
            }, True)
            self.assertEqual(outcome.status, "completed")
            self.assertTrue((self.project / "memos" / folder_name).is_dir())

        db = ProjectStore(self.project, password="test-password").db
        request, = db.get_audit_events("action.request.create_folder")
        created, = db.get_audit_events("folder.created")
        response, = db.get_audit_events("action.response.create_folder")
        verify = getattr(db, "verify_project_folder_action_signature", lambda *_: False)
        for event in (request, created, response):
            with self.subTest(phase=event["event_type"]):
                self.assertTrue(verify(event["event_id"], event["event_type"]))
                payload = event["payload"]
                self.assertEqual(payload["request_event_id"], request["event_id"])
                self.assertEqual(payload["source"], "model_tool")
                self.assertNotIn(folder_name, json.dumps(payload))
        with self.assertRaises(ValueError):
            db.log_audit_event(created["event_id"], "folder.created", created["payload"])
        self.assertEqual(response["payload"]["created_event_id"], created["event_id"])
        with db._connect() as conn:
            # A valid signed receipt cannot be reused for a different folder fingerprint.
            payload = {**created["payload"], "folder_fingerprint": "0" * 64}
            conn.execute(
                "UPDATE audit_provenance SET payload = ? WHERE event_id = ?",
                (json.dumps(payload), created["event_id"]),
            )
        self.assertFalse(verify(created["event_id"], created["event_type"]))
        self.assertFalse(verify(response["event_id"], response["event_type"]))
        self.assertTrue(verify(request["event_id"], request["event_type"]))

    async def test_folder_completion_failure_preserves_request_and_compensates_its_event(self):
        app = self.app()
        target = self.project / "memos" / "synthetic-failed-folder-response"
        unrelated = target.parent / "unrelated"
        unrelated.mkdir(parents=True)
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            service = app._engine_adapter.service
            audit_log = service._audit_log
            record = audit_log.record
            removed = []
            remove_directory = Path.rmdir

            def fail_response(*, name, **kwargs):
                if name == "action.request.create_folder":
                    self.assertFalse(target.exists())
                if name == "action.response.create_folder":
                    self.assertTrue(target.is_dir())
                    raise OSError("synthetic response failure")
                return record(name=name, **kwargs)

            def remove_owned_directory(path):
                # The review sandbox denies directory removal, so observe the exact rollback call.
                if path == target.resolve():
                    removed.append(path)
                else:
                    remove_directory(path)

            with (
                patch.object(audit_log, "record", side_effect=fail_response),
                patch.object(Path, "rmdir", autospec=True, side_effect=remove_owned_directory),
            ):
                result = await self.call(app, "create_folder", {
                    "category": "Memos", "name": target.name, "parent_folder": "",
                }, True)
            self.assertEqual(result.status, "failed")
            self.assertEqual(removed, [target.resolve()])
            self.assertTrue(unrelated.is_dir())
            self.assertFalse(service.get_audit_events(name_filter="action.response.create_folder"))

        db = ProjectStore(self.project, password="test-password").db
        request, = db.get_audit_events("action.request.create_folder")
        created, = db.get_audit_events("folder.created")
        response, = db.get_audit_events("action.response.create_folder")
        failed, = db.get_audit_events("action.failed.create_folder")
        self.assertEqual(created["payload"]["request_id"], request["payload"]["request_id"])
        self.assertEqual(failed["payload"]["request_id"], request["payload"]["request_id"])
        self.assertEqual(failed["payload"]["compensated_event_id"], created["event_id"])
        verify = getattr(db, "verify_project_folder_action_signature", lambda *_: False)
        self.assertTrue(all(verify(event["event_id"], event["event_type"]) for event in (request, created, response, failed)))

    async def test_folder_rollback_preserves_a_directory_that_replaced_its_target(self):
        app = self.app()
        target = self.project / "memos" / "synthetic-replaced-folder"
        replacement = self.root / "replacement-folder"
        replacement.mkdir()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            service = app._engine_adapter.service
            record = service._record_audit_event
            original_stat = Path.lstat
            replacement_identity = replacement.lstat()
            replaced = False

            def replace_target(name, metadata=None, **kwargs):
                nonlocal replaced
                if name == "folder.created":
                    self.assertTrue(target.is_dir())
                    replaced = True
                    raise OSError("synthetic creation event failure")
                return record(name, metadata, **kwargs)

            resolved_target = target.resolve()

            def observe_directory(path):
                if replaced and path == resolved_target:
                    return replacement_identity
                return original_stat(path)

            with (
                patch.object(service, "_record_audit_event", side_effect=replace_target),
                patch.object(Path, "lstat", autospec=True, side_effect=observe_directory),
                patch.object(Path, "rmdir", autospec=True) as remove_directory,
            ):
                result = await self.call(app, "create_folder", {
                    "category": "Memos", "name": target.name, "parent_folder": "",
                }, True)
            self.assertEqual(result.status, "failed")
            self.assertTrue(replaced)
            self.assertTrue(target.is_dir())
            self.assertNotIn((resolved_target,), [call.args for call in remove_directory.call_args_list])



    async def test_move_to_trash_without_named_requester_stays_pending(self):
        action, target = "move_document_to_trash", "memos/fieldwork/source.md"
        peer = "memos/dest.md"
        before = ProjectStore(self.project, password="test-password")
        ids = {label: before.db.resolve_active_document_id(label) for label in (target, peer)}
        histories = {document_id: before.get_exact_document_history(document_id) for document_id in ids.values()}
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            pending = await self.call(app, action, {"document": target})
            self.assertEqual(pending.status, "pending_confirmation")
            for requester in ({}, {"source": "unspecified"}, {"source": " "}, {"source": "UNKNOWN"}):
                with self.subTest(requester=requester):
                    result = await app.dispatch_app_action(action, pending.card["payload"], confirmed=True, **requester)
                    self.assertEqual(result.status, "pending_confirmation")
                    self.assertEqual(result.audit_metadata, {"action_id": action, "source": "unspecified"})
        reopened = ProjectStore(self.project, password="test-password")
        requests = reopened.db.get_audit_events("action.request.delete_document")
        completed = reopened.db.get_audit_events("action.response.delete_document")
        self.assertEqual(
            (result.status, reopened.db.get_document_deletion_state(ids[target]),
             [row["payload"]["source"] for row in requests],
             [row["payload"]["source"] for row in completed]),
            ("pending_confirmation", "active", [], []),
        )
        self.assertEqual(result.audit_metadata, {"action_id": action, "source": "unspecified"})
        self.assertFalse(reopened.list_trash_items())
        self.assertFalse(reopened.db.get_audit_events("document.trashed"))
        for label, document_id in ids.items():
            self.assertEqual(reopened.db.resolve_active_document_id(label), document_id)
            self.assertEqual(reopened.get_exact_document_history(document_id), histories[document_id])

    async def test_move_to_trash_keeps_named_button_and_notebook_approval(self):
        action = "move_document_to_trash"
        manual, delegated, peer = "memos/fieldwork/source.md", "memos/dest.md", "transcripts/nested/interview"
        before = ProjectStore(self.project, password="test-password")
        ids = {label: before.db.resolve_active_document_id(label) for label in (manual, delegated, peer)}
        peer_history = before.get_exact_document_history(ids[peer])
        app = self.app()
        async with app.run_test(size=(120, 52)) as pilot:
            await self.ready(app, pilot)
            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._entry_nodes[app._slug_for_document_id(manual)], animate=False)

            await app.dispatch_app_action(action, source="shortcut")
            await pilot.pause()
            app.screen.query_one("#trust-cancel", Button).press()
            await pilot.pause()
            self.assertEqual(before.db.get_document_deletion_state(ids[manual]), "active")
            self.assertFalse(before.db.get_audit_events("action.request.delete_document"))
            await app.dispatch_app_action(action, source="shortcut")
            await pilot.pause()
            app.screen.query_one("#trust-delete", Button).press()
            await pilot.pause()
            self.assertEqual(before.db.get_document_deletion_state(ids[manual]), "trashed")

            pending = await self.call(app, action, {"document": delegated})
            self.assertEqual(pending.status, "pending_confirmation")
            pane = app.query_one(WorkflowPane)
            entry = pane._action_request_entry_from_result(
                pending, fallback_action_id=action, fallback_label="Move to Trash",
                fallback_payload={"document": delegated}, conversation_turn_id="synthetic-turn",
            )
            pane.active_chat.history_entries.append(entry)
            await pane.on_action_request_card_confirm_requested(
                ActionRequestCard.ConfirmRequested(ActionRequestCard(entry), entry),
            )
        reopened = ProjectStore(self.project, password="test-password")
        self.assertEqual(reopened.db.get_document_deletion_state(ids[delegated]), "trashed")
        self.assertEqual(reopened.db.resolve_active_document_id(peer), ids[peer])
        self.assertEqual(reopened.get_exact_document_history(ids[peer]), peer_history)
        self.assertCountEqual(
            [item.metadata["internal_id"] for item in reopened.list_trash_items()], [ids[manual], ids[delegated]],
        )
        rows = reopened.db.get_audit_events("action.request.delete_document")
        sources = [(row["payload"]["source"], row["payload"]["confirmation_source"]) for row in rows]
        self.assertEqual(sources, [("button", "button"), ("model_tool", "user_ui")])
        self.assertTrue(all(row["payload"]["confirmed"] is True for row in rows))
        responses = reopened.db.get_audit_events("action.response.delete_document")
        self.assertEqual(
            [(row["payload"]["source"], row["payload"]["request_id"], row["payload"]["status"]) for row in responses],
            [(row["payload"]["source"], row["payload"]["request_id"], "completed") for row in rows],
        )
        signed = reopened.db.get_audit_events("document.trashed")
        self.assertEqual([row["payload"]["document_id"] for row in signed], [ids[manual], ids[delegated]])
        self.assertTrue(all(reopened.verify_document_mutation_signature(row["event_id"]) for row in signed))
        self.assertTrue(all(reopened.verify_causal_envelope(row["event_id"]) for row in signed))
        signer_ids = [row["payload"]["device_instance_id"] for row in signed]
        self.assertTrue(signer_ids[0])
        self.assertEqual(signer_ids[0], signer_ids[1])
