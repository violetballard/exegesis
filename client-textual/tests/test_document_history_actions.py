import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from exegesis_engine.storage.project_store import ProjectStore
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.layout.trust_modals import ReadOnlyTextModal
from exegesis_textual.panes.document_pane import DocumentPane
from exegesis_textual.services import setup
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.model_settings import ModelSettings, save_model_settings
from exegesis_textual.services.project_security import ProjectCredentialStore, ProjectCredentials
from exegesis_textual.workflow.mistral_chat import MistralChatBackend


class TrashInspectorHistoryTargetTests(unittest.TestCase):
    def test_trash_inspector_binds_retained_identity_instead_of_other_open_document(self):
        from copy import deepcopy
        from types import SimpleNamespace
        from unittest.mock import Mock
        from exegesis_textual.layout.inspector_controller import InspectorControllerMixin
        cases = (({"internal_id": "retained-opaque-id", "original_id": "memos/reused.md"}, "retained-opaque-id"),
                 ({"original_id": "memos/reused.md"}, None), ({}, None))
        for metadata, expected in cases:
            with self.subTest(metadata=metadata):
                original = deepcopy(metadata)
                host = SimpleNamespace(_trash_metadata_by_slug={"trash-row": metadata}, _inspector_history_document_id="drafts/current_draft.md",
                    _read_trash_document_content=Mock(return_value="Retained text"), _document_type_for_document_id=Mock(return_value="memo"),
                    _document_excerpt=Mock(return_value="Retained excerpt"), _count_words=Mock(return_value=2), _estimate_tokens=Mock(return_value=3),
                    document_registry={})
                host._show_subject = Mock(side_effect=lambda *a, **k: setattr(host, "_inspector_history_document_id", None))
                info = SimpleNamespace(slug="trash-row", note="memos/fallback.md", title="Retained memo", summary="In trash", bullets=())
                InspectorControllerMixin._show_trash_subject(host, info)
                self.assertEqual(host._inspector_history_document_id, expected)
                self.assertTrue(host._inspector_history_retained)
                self.assertFalse(host._inspector_summary_source.available)
                self.assertFalse(host._show_subject.call_args.kwargs["allow_summary_actions"])
                self.assertEqual(metadata, original)

    def test_registered_trash_open_is_readonly_manual_only_and_current_project_scoped(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from exegesis_textual.actions.registry import get_app_action_spec
        async def exercise():
            spec = get_app_action_spec("open_document")
            for source in ("button", "shortcut", "palette", "user_ui", "model", "provider:mistral", "system", "unknown"):
                pane = SimpleNamespace(open_readonly_snapshot=AsyncMock(), open_document=AsyncMock())
                host = SimpleNamespace(_trash_id_by_slug={"trash-live": ".trash/documents/current"},
                    _trash_metadata_by_slug={"trash-live": {"internal_id": "retained-opaque-id", "original_id": "memos/reused.md"}},
                    _find_document_slug=Mock(return_value=None), query_one=Mock(return_value=pane),
                    _sync_save_controls=Mock(), _show_document_subject=Mock())
                fixture = SimpleNamespace(slug="trash-live", title="Retained memo", content="Retained text", document_type="memo")
                host.document_registry = {"trash-live": fixture}
                with self.subTest(source=source):
                    result = await QualShellApp._execute_app_action(host, spec, {"document": "trash-live"}, source=source, confirmed=False)
                    if source in {"button", "shortcut", "palette", "user_ui"}:
                        self.assertEqual(result.status, "completed")
                        pane.open_readonly_snapshot.assert_awaited_once_with(slug="trash-live", title="Retained memo", content="Retained text",
                            document_type="memo", status="trashed", focus=False, source_document_id="retained-opaque-id")
                        pane.open_document.assert_not_awaited()
                        host._find_document_slug.assert_not_called()
                        host._sync_save_controls.assert_called_once()
                        host._show_document_subject.assert_called_once_with(fixture)
                    else:
                        self.assertEqual(result.status, "refused")
                        host.query_one.assert_not_called()
                        pane.open_readonly_snapshot.assert_not_awaited()
                host._trash_id_by_slug.clear()
                result = await QualShellApp._execute_app_action(host, spec, {"document": "trash-live"}, source="button", confirmed=False)
                self.assertEqual(result.status, "failed")
        asyncio.run(exercise())


class DocumentHistoryActionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"EXEGESIS_TEXTUAL_SETTINGS_PATH": str(self.root / "settings.json"),
            "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1",
            "EXEGESIS_DEVICE_IDENTITY_PATH": str(self.root / "device_identity.json")})
        env.start()
        self.addCleanup(env.stop)
        self.project = self.root / "projects" / "history-fixture"
        store = ProjectStore(self.project, password="synthetic-history-password")
        store.create_document("drafts/current_draft.md", "HISTORY_OLD_DRAFT")
        store.write_document("drafts/current_draft.md", "HISTORY_CURRENT_DRAFT")
        store.create_document("transcripts/interview.md", "HISTORY_PRIVATE_TRANSCRIPT")
        access = ProjectCredentialStore(InMemoryCredentialStore())
        access.remember_verified(self.project, ProjectCredentials(password="synthetic-history-password", remember=True), store.db)
        credentials = patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=access)
        credentials.start()
        self.addCleanup(credentials.stop)
        for step in setup.STEPS:
            setup.complete_setup_step(step)
        setup.save_sharing_preference(False)

    def app(self):
        return QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent)

    async def ready(self, app, pilot):
        for _ in range(120):
            await pilot.pause(0.05)
            if app._project_ready:
                return
        self.fail("History fixture did not open")

    def test_remote_tool_replay_without_projection_uses_only_native_identity_and_generic_content(self):
        from exegesis_textual.workflow.mistral_chat import ChatMessage, ShellChatContext

        private = "HiddenReplayTitle.md"
        backend = MistralChatBackend(InMemoryCredentialStore())
        message = ChatMessage("tool", private, provider_content={
            "role": "tool", "name": "document_history", "tool_call_id": "restored-tool",
            "content": private, "unexpected_metadata": private,
        })
        context = ShellChatContext("Project", "Document", "memo", "Public prose", "non-confidential", "")
        remote = backend._build_messages("Instructions", [message], context, "chat", settings=ModelSettings(provider="mistral"))
        self.assertEqual(remote[-1], {"role": "tool", "name": "document_history", "tool_call_id": "restored-tool",
                                      "content": "The action result is available in Exegesis."})
        loopback = ModelSettings(provider="local_openai", endpoint_url="http://127.0.0.1:1234", model="fixture-local")
        local = backend._build_messages("Instructions", [message], context, "chat", settings=loopback)
        self.assertEqual(local[-1], message.provider_content)

    async def test_remote_search_and_history_tool_results_omit_private_labels_on_followup_and_reopen(self):
        import json
        import re

        from exegesis_engine.api.app_service import ExegesisAppService
        from exegesis_textual.actions.registry import ToolCallRequest
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        from exegesis_textual.widgets import SystemClipboardInput
        from exegesis_textual.workflow.mistral_chat import ChatEvent, ChatMessage
        from exegesis_textual.workflow.workflow_pane import HistoryActionResultEntry, HistorySearchEntry, WorkflowPane
        from test_byok_sdk_contract import sdk_case

        original_title, moved_title = "OchreOriginalTitle.md", "LilacMovedTitle.md"
        original_path = f"memos/SaffronOriginalFolder/{original_title}"
        moved_path = f"memos/IndigoMovedFolder/{moved_title}"
        prose = "WireHistoryProof supplies an allowed passage."
        creator = ShellEngineAdapter(ExegesisAppService(confidentiality_profile="standard"), trusted_ui_boundary=True)
        try:
            creator.open_project(self.project, password="synthetic-history-password")
            item = creator.create_document(category="Memos", title=original_title, content=prose, document_type="memo",
                                           relative_path=original_path)
            moved = creator.move_document(item.id, moved_path)
        finally:
            creator.service.close()

        save_model_settings(ModelSettings(provider="mistral"))
        calls = (
            ("search_documents", {"query": "WireHistoryProof", "exact_only": True}, "search-wire-1", "Search for WireHistoryProof."),
            ("show_context_status", {}, "status-wire-2", "Show current context status."),
            ("document_history", {}, "history-wire-3", "Read the saved document history."),
            ("search_documents", {"query": "WireHistoryProof", "exact_only": True}, "search-wire-4", "Repeat that search."),
        )
        reference_pattern = r"Result 1 \((result-[a-f0-9]{32}-1)\)"

        async def request(backend):
            stream_reply = backend.stream_reply
            app = QualShellApp(backend, projects_base_dir=self.project.parent)
            async with app.run_test(size=(180, 70)) as pilot:
                await self.ready(app, pilot)
                pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
                slug = next(key for key, value in app._document_id_by_slug.items() if value == moved.id)
                await pane.open_document(slug, focus=False)
                for name, arguments, call_id, prompt in calls:
                    follow_up_finished = False
                    tool = ToolCallRequest("mistral", name, arguments, raw_call_id=call_id)

                    async def scripted_turn(chat_slug, messages, context, request_mode="chat", tools=None):
                        nonlocal follow_up_finished
                        if tools:
                            yield ChatEvent(kind="tool_call", tool_call=tool)
                        else:
                            async for event in stream_reply(chat_slug, messages, context, request_mode, tools):
                                follow_up_finished = event.kind == "assistant_done"
                                yield event

                    with patch.object(backend, "stream_reply", scripted_turn):
                        workflow.query_one("#workflow-composer-input", SystemClipboardInput).value = prompt
                        workflow.send_active_message()
                        for _ in range(100):
                            await pilot.pause(0.05)
                            if follow_up_finished and not workflow.active_chat.generating:
                                break
                        self.assertTrue(follow_up_finished, (name, workflow.active_chat.history_entries[-4:]))
                        self.assertFalse(workflow.active_chat.generating)
                    [result] = [message for message in workflow.active_chat.messages if message.role == "tool"
                                and message.provider_content["tool_call_id"] == call_id]
                    self.assertEqual(result.provider_content["tool_call_id"], call_id)
                    self.assertIn(moved_title, result.content)
                searches = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistorySearchEntry)]
                self.assertEqual(len(searches), 2)
                for search in searches:
                    self.assertIn(moved_title, [item.title for item in search.results])
                [history] = [entry for entry in workflow.active_chat.history_entries
                             if isinstance(entry, HistoryActionResultEntry) and entry.action_id == "document_history"]
                self.assertIn(moved_title, history.message)
                [history_result] = [message for message in workflow.active_chat.messages if message.role == "tool"
                                    and message.provider_content["tool_call_id"] == "history-wire-3"]
                self.assertIn(original_title, history_result.content)
                self.assertIn("SaffronOriginalFolder", history_result.content)
                opened = await app.dispatch_app_action("open_search_result", {"document_slug": moved_title}, source="model_tool")
                self.assertEqual(opened.status, "completed")
                self.assertEqual(pane.selected_text.casefold(), "wirehistoryproof")
                self.assertIn(moved_title, opened.message)
                await pilot.pause()
                await app._persist_notebook()

            reopened = QualShellApp(backend, projects_base_dir=self.project.parent)
            async with reopened.run_test(size=(180, 70)) as pilot:
                await self.ready(reopened, pilot)
                workflow, pane = reopened.query_one(WorkflowPane), reopened.query_one(DocumentPane)
                chat = workflow.active_chat
                self.assertEqual([message.provider_content["tool_call_id"] for message in chat.messages if message.role == "tool"],
                                 [call_id for _, _, call_id, _ in calls])
                references = {}
                for message in chat.messages:
                    if message.role == "tool" and message.provider_content["name"] == "search_documents":
                        match = re.search(reference_pattern, message.remote_content or "")
                        self.assertIsNotNone(match, "Search result lacks a provider-safe reference")
                        references[message.provider_content["tool_call_id"]] = match.group(1)
                old, current = references["search-wire-1"], references["search-wire-4"]
                self.assertNotEqual(old, current)
                before = pane.active_document.slug, pane.selected_text
                stale = await reopened.dispatch_app_action("open_search_result", {"document_slug": old}, source="model_tool")
                self.assertEqual(stale.status, "failed")
                self.assertEqual((pane.active_document.slug, pane.selected_text), before)
                resolved = await reopened.dispatch_app_action("open_search_result", {"document_slug": current}, source="model_tool")
                self.assertEqual(resolved.status, "completed", resolved.message)
                self.assertEqual(reopened._document_id_by_slug[pane.active_document.slug], moved.id)
                self.assertEqual(pane.selected_text.casefold(), "wirehistoryproof")
                await pilot.pause()
                replay_events = [event async for event in stream_reply(
                    chat.slug, [*chat.messages, ChatMessage("user", "Review those results.")], workflow._shell_context(),
                )]
                compacted = await reopened.dispatch_app_action("compact_chat", source="button")
                self.assertEqual(compacted.status, "completed", compacted.message)
                self.assertIn(moved_title, chat.messages[0].content)
                await pilot.pause()
                await reopened._persist_notebook()

            compacted_app = QualShellApp(backend, projects_base_dir=self.project.parent)
            async with compacted_app.run_test(size=(180, 70)) as pilot:
                await self.ready(compacted_app, pilot)
                workflow = compacted_app.query_one(WorkflowPane)
                chat = workflow.active_chat
                self.assertIn(moved_title, chat.messages[0].content)
                compacted_events = [event async for event in stream_reply(
                    chat.slug, [*chat.messages, ChatMessage("user", "Continue after compacting.")], workflow._shell_context(),
                )]
                return replay_events, compacted_events, opened, references

        (replay_events, compacted_events, opened, references), payloads = await sdk_case("mistral", run_request=request)
        for events in (replay_events, compacted_events):
            self.assertEqual(events[-1].kind, "assistant_done", events[-1].error)
        self.assertEqual(len(payloads), 6)
        for index, payload in enumerate(payloads):
            with self.subTest(request=index):
                wire = json.dumps(payload)
                for private in (original_title, moved_title, original_path, moved_path, "SaffronOriginalFolder", "IndigoMovedFolder"):
                    self.assertNotIn(private, wire)
                messages = payload["messages"]
                if index == 5:
                    [compacted_context] = [row["content"] for row in messages if row["role"] == "system"
                                           and row["content"].startswith("Earlier notebook conversation")]
                    self.assertIn(prose, compacted_context)
                    self.assertIn("Search results: 1 term, 0 related.", compacted_context)
                    continue
                for name, _, call_id, _ in calls[:index + 1]:
                    [response] = [row for row in messages if row.get("role") == "tool" and row["tool_call_id"] == call_id]
                    [call] = [call for row in messages if row.get("role") == "assistant"
                              for call in row.get("tool_calls", []) if call["id"] == call_id]
                    self.assertEqual(call["function"]["name"], name)
                    self.assertEqual(response["name"], name)
                    if name == "search_documents":
                        self.assertIn(references[call_id], response["content"])
                self.assertIn("Search results: 1 term, 0 related.", wire)
                if index > 0:
                    self.assertIn("Context status", wire)
                if index >= 2:
                    history_wire = next(row["content"] for row in messages if row.get("tool_call_id") == "history-wire-3")
                    self.assertIn(prose, history_wire)
                    self.assertIn("Renamed and moved document", history_wire)
        self.assertEqual(getattr(opened, "remote_provider_text", opened.provider_safe_text),
                         "Completed: Opened the verified result from the latest search.")

    async def test_applied_rewrite_is_clean_only_when_its_exact_text_is_durable(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        from textual.widgets import Button
        for persisted in (True, False):
            with self.subTest(persisted=persisted):
                app = self.app()
                async with app.run_test(size=(200, 80)) as pilot:
                    await self.ready(app, pilot)
                    app._index_timer.stop()
                    await app._settle_project_workers()
                    pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
                    document = pane.active_document
                    identity = app._document_id_by_slug[document.slug]
                    text = document.content + " Accepted revision."
                    patch_id = "patch-clean-state"
                    preview = pane.show_pending_generated_text(slug=document.slug, patch_id=patch_id,
                        generated_text=text, instruction_text="Revise", source_chat_slug=workflow.active_chat.slug,
                        target_range=(0, len(document.content)), block_insert=False)
                    self.assertIsNotNone(preview)
                    workflow.active_chat.pending_patch_id = patch_id
                    def apply(_):
                        if persisted:
                            app._engine_adapter.service._project_store.write_document(identity, text)
                    app._rewrite_adapter = SimpleNamespace(apply_patch=Mock(side_effect=apply))
                    app.on_workflow_pane_patch_decision_requested(WorkflowPane.PatchDecisionRequested(workflow, patch_id, "apply"))
                    await pilot.pause()
                    self.assertEqual(document.content, text)
                    self.assertEqual(document.slug in app._dirty_document_slugs, not persisted)
                    self.assertEqual(pane.query_one("#document-save", Button).disabled, persisted)
                    if persisted:
                        db = app._engine_adapter.service._project_store.db
                        before = db.get_document_history(identity)
                        with patch.object(app._engine_adapter, "save_document", side_effect=AssertionError("Already committed text must not be saved again")) as save:
                            result = await app.dispatch_app_action(
                                "save_current_document", source="button", confirmed=True,
                            )
                            self.assertEqual(result.status, "completed")
                            self.assertEqual(save.call_count, 0)
                            self.assertEqual(db.get_document_history(identity), before)

    async def test_provider_round_trip_keeps_one_chat_unsent_text_and_open_documents(self):
        from exegesis_textual.workflow.mistral_chat import ChatMessage
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        from exegesis_textual.widgets import SystemClipboardInput
        from exegesis_textual.layout.modals import TranscriptWarningModal
        from textual.widgets import Button
        app = self.app()
        async with app.run_test(size=(200, 80)) as pilot:
            await self.ready(app, pilot)
            pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
            draft = pane.active_document.slug
            transcript = next(s for s, identity in app._document_id_by_slug.items() if identity == "transcripts/interview.md")
            await pane.open_document(transcript)
            await pilot.pause()
            await pane.open_document(draft)
            await pilot.pause()
            workflow.active_chat.messages.append(ChatMessage("user", "Private earlier context", local_only=True))
            await app._persist_notebook()
            self.assertEqual(pane.active_document.slug, draft)
            pane._editor_for_slug(draft).move_cursor((0, 5))
            selection = pane._editor_for_slug(draft).selection
            tabs = tuple(app._document_id_by_slug[s] for s in pane._open_tabs)
            from exegesis_textual.panes.project_pane import ProjectBrowserTree
            tree_sources = {app._document_id_by_slug[s] for s in app.query_one(ProjectBrowserTree)._entry_nodes if s in app._document_id_by_slug}
            composer = workflow.query_one("#workflow-composer-input", SystemClipboardInput)
            composer.value = "Unsent follow-up"
            expected = workflow.project_snapshot()
            for settings, profile in ((ModelSettings(provider="local_openai", model="qa-local"), "confidential"), (ModelSettings(), "standard")):
                await app._handle_model_settings_result(("save", settings, ""))
                await pilot.pause()
                workflow, pane = app.query_one(WorkflowPane), app.query_one(DocumentPane)
                self.assertEqual(app._engine_adapter.service.active_confidentiality_profile, profile)
                self.assertEqual(workflow.project_snapshot(), expected)
                self.assertEqual(workflow.query_one("#workflow-composer-input", SystemClipboardInput).value, "Unsent follow-up")
                self.assertEqual(tuple(app._document_id_by_slug[s] for s in pane._open_tabs), tabs)
                self.assertEqual(pane.active_document.slug, draft)
                self.assertEqual(pane._editor_for_slug(draft).selection, selection)
                self.assertEqual({app._document_id_by_slug[s] for s in app.query_one(ProjectBrowserTree)._entry_nodes if s in app._document_id_by_slug}, tree_sources)
            with (
                patch.object(app._workflow_backend, "stream_reply", side_effect=AssertionError("Private replay must stay local")) as model,
                patch.object(app._workflow_backend.request_observer, "begin") as observer,
            ):
                await pilot.click(workflow.query_one("#workflow-send", Button))
                await pilot.pause()
                self.assertIsInstance(app.screen, TranscriptWarningModal)
                model.assert_not_called()
                observer.assert_not_called()
            await pilot.click("#transcript-warning-dismiss")
            await pilot.pause()
            self.assertEqual(workflow.project_snapshot(), expected)
            local = ModelSettings(provider="local_openai", model="qa-local")
            await app._handle_model_settings_result(("save", local, ""))
            await pilot.pause()
            self.assertEqual(workflow.project_snapshot(), expected)
            await app._persist_notebook()
            stored = {**expected, "composer_draft": ""}
            self.assertEqual(app._engine_adapter.service.load_project_notebook(), stored)
            app.action_quit()
            await app.workers.wait_for_complete()

        reopened = self.app()
        async with reopened.run_test(size=(200, 80)) as pilot:
            await self.ready(reopened, pilot)
            workflow = reopened.query_one(WorkflowPane)
            self.assertEqual(workflow.project_snapshot(), stored)
            self.assertTrue(workflow.active_chat.messages[0].local_only)

    async def test_workspace_hydrates_live_documents_through_authenticated_engine_read(self):
        from exegesis_engine.api import ExegesisAppService

        trashed = "memos/withdrawn.md"
        store = ProjectStore(self.project, password="synthetic-history-password")
        store.create_document(trashed, "Synthetic withdrawn content")
        store.trash_document(trashed)
        engine_read = getattr(ExegesisAppService, "load_project_document_contents", None)
        reads = []

        def load_contents(service):
            result = engine_read(service)
            reads.append((service, result))
            return result

        app = self.app()
        with patch.object(ExegesisAppService, "load_project_document_contents", new=load_contents, create=True):
            async with app.run_test(size=(180, 70)) as pilot:
                await self.ready(app, pilot)
                expected = {
                    "drafts/current_draft.md": "HISTORY_CURRENT_DRAFT",
                    "transcripts/interview.md": "HISTORY_PRIVATE_TRANSCRIPT",
                }
                self.assertEqual(app._hydrated_documents, expected)
                self.assertEqual(reads, [(app._engine_adapter.service, expected)])
                self.assertNotIn(trashed, app._document_id_by_slug.values())

        with self.assertRaisesRegex(RuntimeError, "open encrypted project store"):
            engine_read(ExegesisAppService())

    async def test_workspace_reopens_saved_notebook_through_authenticated_engine_read(self):
        from exegesis_engine.api import ExegesisAppService
        from exegesis_textual.workflow.workflow_pane import WorkflowPane

        db = ProjectStore(self.project, password="synthetic-history-password").db
        snapshot = {"version": 1, "active_slug": "chat-main", "composer_draft": "Synthetic unsent draft",
                    "chats": [{"slug": "chat-main", "title": "Saved synthetic notebook",
                               "messages": [], "history": [], "command_history": []}]}
        db.set_project_metadata("textual_notebook_shared_v2", snapshot)
        engine_read = getattr(ExegesisAppService, "load_project_notebook", None)
        reads = []

        def load_notebook(service):
            result = engine_read(service)
            reads.append((service, result))
            return result

        app = self.app()
        with patch.object(ExegesisAppService, "load_project_notebook", new=load_notebook, create=True):
            async with app.run_test(size=(180, 70)) as pilot:
                await self.ready(app, pilot)
                pane = app.query_one(WorkflowPane)
                self.assertEqual(pane.active_chat.title, "Saved synthetic notebook")
                self.assertEqual(pane.project_snapshot()["composer_draft"], "Synthetic unsent draft")
                self.assertEqual(reads, [(app._engine_adapter.service, snapshot)])

        with self.assertRaisesRegex(RuntimeError, "Open a project first"):
            engine_read(ExegesisAppService())

    async def test_workspace_autosaves_notebook_through_authenticated_engine_write(self):
        from exegesis_engine.api import ExegesisAppService
        from exegesis_textual.workflow.workflow_pane import WorkflowPane

        app = self.app()
        async with app.run_test(size=(180, 70)) as pilot:
            await self.ready(app, pilot)
            pane = app.query_one(WorkflowPane)
            pane.query_one("#workflow-composer-input").value = "Synthetic draft pending autosave"
            service = app._engine_adapter.service
            engine_write = getattr(service, "save_project_notebook", None)
            with patch.object(service, "save_project_notebook", wraps=engine_write, create=True) as save:
                await app._persist_notebook()
            expected = pane.project_snapshot()
            save.assert_called_once_with(expected)
            self.assertEqual(service.load_project_notebook(), expected)
            with self.assertRaises(ValueError):
                service.save_project_notebook({**expected, "composer_draft": 7})
            self.assertEqual(service.load_project_notebook(), expected)

        with self.assertRaisesRegex(RuntimeError, "Open a project first"):
            ExegesisAppService().save_project_notebook(expected)

    async def test_legacy_notebooks_are_retained_without_colliding_or_losing_private_flags(self):
        from exegesis_engine.api.notebook_metadata import load_shared_notebook
        from exegesis_textual.services.notebook_state import encode
        from exegesis_textual.workflow.mistral_chat import ChatMessage
        db = ProjectStore(self.project, password="synthetic-history-password").db
        def saved(text):
            return {"version": 1, "active_slug": "chat-main", "chats": [{"slug": "chat-main", "title": "Main Chat", "messages": encode([ChatMessage("user", text)]), "history": [], "command_history": [text]}]}
        cloud, local = saved("Earlier cloud conversation"), saved("Earlier private conversation")
        db.set_project_metadata("textual_notebook_v1", cloud)
        db.set_project_metadata("textual_notebook_confidential_v1", local)
        merged = load_shared_notebook(db, prefer_confidential=False)
        self.assertEqual(len(merged["chats"]), 2)
        self.assertEqual(len({row["slug"] for row in merged["chats"]}), 2)
        self.assertEqual(merged["chats"][0]["messages"][0]["fields"]["content"], "Earlier cloud conversation")
        self.assertTrue(merged["chats"][0]["messages"][0]["fields"]["local_only"])
        self.assertTrue(merged["chats"][1]["messages"][0]["fields"]["local_only"])
        self.assertEqual(db.get_project_metadata("textual_notebook_v1"), cloud)
        self.assertEqual(db.get_project_metadata("textual_notebook_confidential_v1"), local)
        with patch.object(db, "set_project_metadata", wraps=db.set_project_metadata) as write:
            self.assertEqual(load_shared_notebook(db, prefer_confidential=True), merged)
            write.assert_not_called()

    def test_invalid_legacy_notebook_is_not_silently_discarded(self):
        from exegesis_engine.api.notebook_metadata import load_shared_notebook
        db = ProjectStore(self.project, password="synthetic-history-password").db
        invalid = {"version": 999, "private": "Retain this unknown payload"}
        db.set_project_metadata("textual_notebook_confidential_v1", invalid)
        with self.assertRaises(ValueError):
            load_shared_notebook(db, prefer_confidential=False)
        self.assertIsNone(db.get_project_metadata("textual_notebook_shared_v2"))
        self.assertEqual(db.get_project_metadata("textual_notebook_confidential_v1"), invalid)

    async def test_failed_document_save_prevents_provider_policy_change(self):
        from unittest.mock import AsyncMock
        app = self.app()
        async with app.run_test(size=(200, 80)) as pilot:
            await self.ready(app, pilot)
            app._dirty_document_slugs.add(app.query_one(DocumentPane).active_document.slug)
            with patch.object(app, "_save_dirty_documents"), patch.object(app, "_show_document_save_failure", new_callable=AsyncMock) as alert, patch.object(app._workflow_backend, "save_model_settings") as settings, patch.object(app, "_open_project_interactively", new_callable=AsyncMock) as reopen:
                await app._handle_model_settings_result(("save", ModelSettings(provider="local_openai", model="qa-local"), ""))
                alert.assert_awaited_once()
                settings.assert_not_called()
                reopen.assert_not_awaited()
            self.assertTrue(app._project_ready)

    async def _assert_basket_context_privacy(self, *, excerpt=False, transcript=True):
        from exegesis_textual.panes.basket_pane import BasketPane
        from exegesis_textual.widgets import SystemClipboardInput
        from exegesis_textual.workflow.mistral_chat import ChatEvent
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        store = ProjectStore(self.project, password="synthetic-history-password")
        store.create_document("memos/note.md", "source_type=transcript\nSafe memo control.")
        save_model_settings(ModelSettings(provider="local_openai", model="qa-basket"))
        app = self.app()
        async with app.run_test(size=(200, 80)) as pilot:
            await self.ready(app, pilot)
            pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
            identity = "transcripts/interview.md" if transcript else "memos/note.md"
            source = next(s for s, value in app._document_id_by_slug.items() if value == identity)
            memo = next(s for s, value in app._document_id_by_slug.items() if value == "memos/note.md")
            await pane.open_document(source)
            await pilot.pause()
            if excerpt:
                await pilot.click(pane._editor_for_slug(source))
                await pilot.press("ctrl+home", *("shift+right",) * 7)
            result = await app.dispatch_app_action("add_excerpt_to_basket" if excerpt else "add_document_to_basket", source="button")
            self.assertEqual(result.status, "completed")
            entry = next(iter(app.query_one(BasketPane).entries.values()))
            self.assertEqual(entry.source_document_type, "transcript" if transcript else "memo")
            await pane.open_document(memo)
            await pilot.pause()
            context, chat = workflow._shell_context(), workflow.active_chat
            self.assertEqual(context.document_type, "memo")
            self.assertIn(entry.content.strip(), context.basket_context)
            self.assertEqual(chat.messages, [])
            observed = []
            async def local_reply(slug, messages, context, mode, tools, settings):
                observed.append(context)
                yield ChatEvent(kind="assistant_delta", text="Local basket response.")
                yield ChatEvent(kind="assistant_done", replay_content={"model": "qa-basket-served"})
            with patch.object(app._workflow_backend, "_stream_reply_with_settings", side_effect=local_reply):
                workflow.query_one("#workflow-composer-input", SystemClipboardInput).value = "Use the basket."
                workflow.send_active_message()
                for _ in range(120):
                    await pilot.pause(0.05)
                    if not chat.generating and not workflow._workers:
                        break
            self.assertEqual(len(observed), 1)
            flags = [m.local_only for m in chat.messages]
            await app._persist_notebook()
            await app._handle_model_settings_result(("save", ModelSettings(), ""))
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            context = workflow._shell_context()
            async def cloud_probe(*args, **kwargs):
                yield ChatEvent(kind="error", error="Offline diagnostic probe only.")
            with patch.object(app._workflow_backend, "_stream_reply_with_settings", side_effect=cloud_probe) as producer:
                events = [e async for e in app._workflow_backend.stream_reply(workflow.active_chat.slug, workflow.active_chat.messages, context)]
                if transcript:
                    producer.assert_not_called()
                else:
                    producer.assert_called_once()
            self.assertEqual(flags, [transcript, transcript])
            self.assertEqual(getattr(observed[0], "basket_contains_transcript", False), transcript)
            self.assertFalse(getattr(context, "basket_contains_transcript", False))
            if transcript:
                self.assertNotIn(entry.content.strip(), context.basket_context)
                self.assertIn("Transcript", events[0].error)
                from dataclasses import replace
                forged = replace(context, basket_contains_transcript=True)
                with patch.object(app._workflow_backend, "_stream_reply_with_settings", side_effect=cloud_probe) as producer:
                    events = [e async for e in app._workflow_backend.stream_reply(workflow.active_chat.slug, [], forged)]
                    producer.assert_not_called()
                with patch.object(app._workflow_backend, "_api_key", side_effect=AssertionError("Private basket must not fetch a cloud key")) as key:
                    events = [e async for e in app._workflow_backend._stream_reply_with_settings(workflow.active_chat.slug, [], forged, "chat", None, ModelSettings())]
                    key.assert_not_called()
                self.assertEqual([e.kind for e in events], ["error"])

    async def test_whole_transcript_basket_marks_fresh_memo_chat_private(self):
        await self._assert_basket_context_privacy()

    def test_normal_chat_payload_includes_the_admitted_basket_context(self):
        from exegesis_textual.workflow.mistral_chat import ShellChatContext

        backend = MistralChatBackend(InMemoryCredentialStore())
        for kind in ("memo", "transcript"):
            with self.subTest(kind=kind):
                basket = f"source_type={kind}\ncontent:\nCAPTURED_BASKET_{kind}"
                context = ShellChatContext(
                    "QA", "note.md", "memo", "ACTIVE_MEMO", "local-confidential", basket,
                    basket_contains_transcript=kind == "transcript",
                )
                request = backend._build_messages("System", [], context, "chat")
                text = "\n".join(str(row["content"]) for row in request)
                self.assertIn("ACTIVE_MEMO", text)
                self.assertIn(basket, text)
                self.assertIn("<basket>", text)

    async def test_transcript_excerpt_basket_marks_fresh_memo_chat_private(self):
        await self._assert_basket_context_privacy(excerpt=True)

    async def test_memo_text_cannot_spoof_transcript_basket_metadata(self):
        await self._assert_basket_context_privacy(transcript=False)

    async def test_model_reads_history_without_modal_or_version_mutation(self):
        from exegesis_textual.workflow.status import notebook_status_label
        app = self.app()
        async with app.run_test(size=(200, 80)) as pilot:
            await self.ready(app, pilot)
            document = app.query_one(DocumentPane).active_document
            doc_id = app._document_id_by_slug[document.slug]
            before = app._engine_adapter.document_history(doc_id)
            service = app._engine_adapter.service
            view = getattr(service, "read_document_history_view", None)
            versions = getattr(service, "read_document_history", None)
            decisions = getattr(service, "read_document_history_decisions", None)
            with (
                patch.object(service, "read_document_history_view", wraps=view, create=True) as read_view,
                patch.object(service, "read_document_history", wraps=versions, create=True) as read_versions,
                patch.object(service, "read_document_history_decisions", wraps=decisions, create=True) as read_decisions,
            ):
                result = await app.dispatch_app_action("document_history", source="model_tool")
            read_view.assert_called_once_with(doc_id)
            read_versions.assert_called_once_with(doc_id, exact=False)
            read_decisions.assert_called_once_with(doc_id)
            self.assertEqual(result.status, "completed")
            self.assertTrue(result.data["read_only"])
            self.assertIn("HISTORY_OLD_DRAFT", result.provider_safe_text)
            self.assertIn("HISTORY_CURRENT_DRAFT", result.provider_safe_text)
            self.assertNotIn("HISTORY_OLD_DRAFT", result.message)
            self.assertEqual(len(app.screen_stack), 1)
            self.assertEqual(app._engine_adapter.document_history(doc_id), before)
            with patch.object(app, "_read_document_history_for_model", side_effect=AssertionError("Invalid history payload must not read history")) as read, patch.object(app, "push_screen") as screen:
                for payload in ({"revision": "overwrite old version"}, {"delete": True}, {"content": "replace history"},
                                {"document_id": "transcripts/interview.md"}, {"version_id": before[0]["version_id"]}, {"document": "other.md"}):
                    with self.subTest(payload_keys=tuple(payload)):
                        refused = await app.dispatch_app_action("document_history", payload, source="model_tool", confirmed=True)
                        self.assertEqual(refused.status, "refused")
                        self.assertEqual(refused.message, "Saved versions cannot be changed. You can only read history for the open document.")
                        self.assertEqual(notebook_status_label(refused.message), "History is read-only")
                        self.assertIsNone(refused.provider_context)
                read.assert_not_called()
                screen.assert_not_called()
            self.assertEqual(app._engine_adapter.document_history(doc_id), before)

    async def test_notebook_history_answer_is_visible_after_read_only_tool(self):
        from exegesis_textual.actions.registry import ToolCallRequest
        from exegesis_textual.widgets import SystemClipboardInput
        from exegesis_textual.workflow.mistral_chat import ChatEvent
        from exegesis_textual.workflow.workflow_pane import HistoryTextEntry, WorkflowPane
        from textual.widgets import Static
        save_model_settings(ModelSettings(provider="mistral"))
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore({"mistral": "synthetic-history-test-key"})), projects_base_dir=self.project.parent)
        calls = []
        answer = "The draft changed from the original saved text to the current version."
        async def reply(slug, messages, context, mode, tools, settings):
            calls.append(tools)
            if len(calls) == 1:
                yield ChatEvent(kind="tool_call", tool_call=ToolCallRequest("mistral", "document_history", {}, raw_call_id="history-answer"))
            elif len(calls) == 2:
                yield ChatEvent(kind="assistant_delta", text=answer)
                yield ChatEvent(kind="assistant_done")
            else:
                raise AssertionError("History allows one follow-up")
        async with app.run_test(size=(200, 80)) as pilot:
            await self.ready(app, pilot)
            self.assertEqual(len(app.screen_stack), 1)
            self.assertTrue(app._workflow_backend.is_configured())
            workflow = app.query_one(WorkflowPane)
            original = app._engine_adapter.document_history(app._document_id_by_slug[app.query_one(DocumentPane).active_document.slug])
            with patch.object(app._workflow_backend, "_stream_reply_with_settings", side_effect=reply):
                workflow.query_one("#workflow-composer-input", SystemClipboardInput).value = "Please read the saved history."
                workflow.send_active_message()
                for _ in range(120):
                    await pilot.pause(0.05)
                    rendered = "\n".join(str(w.content) for w in workflow._history_for_slug(workflow.active_chat.slug).query(Static))
                    if len(calls) == 2 and not workflow.active_chat.generating and answer in rendered:
                        break
                self.assertEqual(len(calls), 2)
                self.assertIsNone(calls[1])
                self.assertFalse(workflow.active_chat.generating)
            self.assertTrue(any(isinstance(e, HistoryTextEntry) and e.role == "assistant" and e.content == answer and e.visible for e in workflow.active_chat.history_entries))
            self.assertIn(answer, "\n".join(str(w.content) for w in workflow._history_for_slug(workflow.active_chat.slug).query(Static)))
            self.assertEqual(app._engine_adapter.document_history(app._document_id_by_slug[app.query_one(DocumentPane).active_document.slug]), original)
            self.assertEqual(len(app.screen_stack), 1)

    async def test_transcript_history_is_local_only_but_manual_view_remains_available(self):
        app = self.app()
        async with app.run_test(size=(200, 80)) as pilot:
            await self.ready(app, pilot)
            slug = next(slug for slug, doc_id in app._document_id_by_slug.items() if doc_id == "transcripts/interview.md")
            await app.query_one(DocumentPane).open_document(slug)
            await pilot.pause()
            self.assertTrue(app.query_one(DocumentPane).active_document.is_transcript)
            with patch.object(app._engine_adapter, "document_history_view",
                              side_effect=AssertionError("Withheld history must not be retrieved")) as read:
                for provider, endpoint, model in (("mistral", "", "mistral-small-latest"),
                                                  ("local_openai", "http://10.0.0.10:1234", "fixture-local"),
                                                  ("local_openai", "http://127.0.0.1:1234", "")):
                    save_model_settings(ModelSettings(provider=provider, endpoint_url=endpoint, model=model))
                    result = await app.dispatch_app_action("document_history", source="model_tool")
                    self.assertEqual(result.status, "refused")
                    self.assertEqual(result.message, "Transcript history is withheld. Use a confidential local model to read it.")
                    self.assertIsNone(result.provider_context)
                    self.assertNotIn("HISTORY_PRIVATE_TRANSCRIPT", result.provider_safe_text)
                read.assert_not_called()
            save_model_settings(ModelSettings(provider="local_openai", endpoint_url="http://127.0.0.1:1234", model="fixture-local"))
            result = await app.dispatch_app_action("document_history", source="model_tool")
            self.assertEqual(result.status, "completed")
            self.assertIn("HISTORY_PRIVATE_TRANSCRIPT", result.provider_safe_text)
            save_model_settings(ModelSettings(provider="mistral"))
            await app.dispatch_app_action("document_history", source="button")
            for _ in range(40):
                await pilot.pause(0.05)
                if isinstance(app.screen, ReadOnlyTextModal):
                    buttons = list(app.screen.query("#trust-close"))
                    if buttons and buttons[0].region.width > 0 and buttons[0].region.height > 0 and app.screen.region.contains_region(buttons[0].region):
                        break
            else:
                self.fail("History Close button did not become visible")
            self.assertIsInstance(app.screen, ReadOnlyTextModal)
            self.assertIn("HISTORY_PRIVATE_TRANSCRIPT", app.screen.content)
            self.assertTrue(await pilot.click("#trust-close"))

    async def test_nested_transcript_label_keeps_memo_category_and_local_only_history(self):
        label = "memos/Transcripts/nested.md"
        nested_text = "SYNTHETIC_NESTED_TRANSCRIPT"
        password = "synthetic-history-password"
        store = ProjectStore(self.project, password=password)
        store.create_document(label, nested_text)
        app = self.app()
        async with app.run_test(size=(200, 80)) as pilot:
            await self.ready(app, pilot)
            pane = app.query_one(DocumentPane)
            slug = next(slug for slug, doc_id in app._document_id_by_slug.items() if doc_id == label)
            await pane.open_document(slug)
            await pilot.pause()
            self.assertEqual(pane.active_document.document_type, "memo")
            save_model_settings(ModelSettings(provider="mistral"))
            with patch.object(app._engine_adapter, "document_history_view",
                              wraps=app._engine_adapter.document_history_view) as read:
                result = await app.dispatch_app_action("document_history", source="model_tool")
                self.assertEqual(result.status, "refused")
                self.assertIn("Transcript history is withheld", result.message)
                self.assertIsNone(result.provider_context)
                read.assert_not_called()
            self.assertTrue(pane.active_document_is_transcript)
            save_model_settings(ModelSettings(provider="local_openai", model="qa-local"))
            result = await app.dispatch_app_action("document_history", source="model_tool")
            self.assertEqual(result.status, "completed")
            self.assertTrue(result.local_only)
            self.assertIn(nested_text, result.provider_context)
            self.assertIsNone(result.remote_provider_context)

    async def local_transcript_history(self, app, pilot):
        await self.ready(app, pilot)
        slug = next(s for s, doc in app._document_id_by_slug.items() if doc == "transcripts/interview.md")
        await app.query_one(DocumentPane).open_document(slug)
        save_model_settings(ModelSettings(provider="local_openai", endpoint_url="http://127.0.0.1:1234", model="fixture-local"))
        return await app.dispatch_app_action("document_history", source="model_tool")

    async def test_local_transcript_history_result_carries_local_only_classification(self):
        app = self.app()
        async with app.run_test(size=(200, 80)) as pilot:
            result = await self.local_transcript_history(app, pilot)
            self.assertEqual(result.status, "completed")
            self.assertIn("HISTORY_PRIVATE_TRANSCRIPT", result.provider_context)
            self.assertTrue(getattr(result, "local_only", False))

    async def test_transcript_history_replay_cannot_reach_cloud_after_switching_document(self):
        from exegesis_textual.actions.registry import ToolCallRequest
        from exegesis_textual.services.notebook_state import decode, storage_snapshot
        from exegesis_textual.workflow.mistral_chat import ChatEvent
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        app = self.app()
        async with app.run_test(size=(200, 80)) as pilot:
            result = await self.local_transcript_history(app, pilot)
            workflow = app.query_one(WorkflowPane)
            workflow._append_tool_result_messages(workflow.active_chat, ToolCallRequest("local_openai", "document_history", {}, raw_call_id="local-history"), result)
            draft = next(s for s, doc in app._document_id_by_slug.items() if doc == "drafts/current_draft.md")
            await app.query_one(DocumentPane).open_document(draft)
            save_model_settings(ModelSettings(provider="mistral"))
            async def offline_probe(*args, **kwargs):
                yield ChatEvent(kind="assistant_done")
            with patch.object(app._workflow_backend, "_stream_reply_with_settings", side_effect=offline_probe) as producer:
                events = [event async for event in app._workflow_backend.stream_reply(workflow.active_chat.slug, workflow.active_chat.messages, workflow._shell_context())]
                self.assertEqual([e.kind for e in events], ["error"])
                producer.assert_not_called()
            self.assertTrue(all(m.local_only for m in workflow.active_chat.messages))
            restored = decode(storage_snapshot(workflow.project_snapshot()))
            self.assertTrue(all(m.local_only for m in restored["chats"][0]["messages"]))
            from exegesis_textual.layout.modals import TranscriptWarningModal
            from exegesis_textual.widgets import SystemClipboardInput
            from textual.widgets import Button, Static
            composer = workflow.query_one("#workflow-composer-input", SystemClipboardInput)
            composer.value = "Continue this discussion."
            snapshot = workflow.project_snapshot()
            counter = workflow._request_counter
            with patch.object(app._workflow_backend, "stream_reply", side_effect=AssertionError("Private chat must not send")) as model:
                workflow.send_active_message()
                for _ in range(40):
                    await pilot.pause(0.05)
                    if isinstance(app.screen, TranscriptWarningModal):
                        break
                model.assert_not_called()
            self.assertIsInstance(app.screen, TranscriptWarningModal)
            self.assertIn("Transcript-derived chat context", str(app.screen.query_one("#transcript-warning-text", Static).content))
            self.assertEqual(composer.value, "Continue this discussion.")
            self.assertEqual(workflow.project_snapshot(), snapshot)
            self.assertEqual(workflow._request_counter, counter)
            with patch.object(app._workflow_backend, "stream_reply", side_effect=AssertionError("Dismissing denial must not send")) as model, patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                self.assertTrue(await pilot.click(app.screen.query_one("#transcript-warning-dismiss", Button)))
                await pilot.pause()
                self.assertEqual(len(app.screen_stack), 1)
                self.assertNotIsInstance(app.screen, TranscriptWarningModal)
                model.assert_not_called()
                dispatch.assert_not_awaited()
            self.assertEqual(composer.value, "Continue this discussion.")
            self.assertEqual(workflow.project_snapshot(), snapshot)
            self.assertEqual(workflow._request_counter, counter)
            self.assertTrue(all(m.local_only for m in workflow.active_chat.messages))

    async def test_plain_local_transcript_answer_is_also_local_only(self):
        from exegesis_textual.widgets import SystemClipboardInput
        from exegesis_textual.workflow.mistral_chat import ChatEvent
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        app = self.app()
        async with app.run_test(size=(200, 80)) as pilot:
            await self.local_transcript_history(app, pilot)
            workflow = app.query_one(WorkflowPane)
            async def reply(*args, **kwargs):
                yield ChatEvent(kind="assistant_delta", text="A local transcript-derived answer.")
                yield ChatEvent(kind="assistant_done")
            with patch.object(app._workflow_backend, "_stream_reply_with_settings", side_effect=reply):
                workflow.query_one("#workflow-composer-input", SystemClipboardInput).value = "Discuss this transcript."
                workflow.send_active_message()
                for _ in range(120):
                    await pilot.pause(0.05)
                    if not workflow.active_chat.generating:
                        break
            self.assertEqual(workflow.active_chat.messages[-1].content, "A local transcript-derived answer.")
            self.assertTrue(all(m.local_only for m in workflow.active_chat.messages))
