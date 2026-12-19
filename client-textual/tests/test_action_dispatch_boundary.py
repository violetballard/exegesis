import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from exegesis_textual.actions.registry import AppActionResult, app_action_specs
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.layout.basket_controller import BasketControllerMixin
from exegesis_textual.layout.inspector_controller import InspectorControllerMixin
from exegesis_textual.workflow.cards import RewriteReviewHistoryCard
from exegesis_textual.workflow.models import HistoryRewriteEntry
from exegesis_textual.workflow.workflow_pane import WorkflowPane


class ActionDispatchBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_only_security_tools_are_hidden_and_refused_before_dispatch(self):
        from textual.widgets import Static
        from exegesis_textual.actions.registry import ToolCallRequest, get_app_action_spec, provider_tool_specs
        from exegesis_textual.workflow.status import manual_action_message
        from exegesis_textual.workflow.workflow_pane import ActionResultCard, HistoryActionResultEntry, HistoryTextEntry
        from test_terminal_mistral_chat import FakeBackend, WorkflowTestApp
        for action_id in ("project_security", "model_settings", "privacy_settings", "settings", "lock_project"):
            with self.subTest(action_id=action_id):
                spec = get_app_action_spec(action_id)
                self.assertEqual(spec.safety, "system_only")
                self.assertFalse(spec.tool_visible)
                self.assertNotIn(action_id, {tool.action_id for tool in provider_tool_specs()})
                app = WorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    workflow = app.query_one(WorkflowPane)
                    chat = workflow.active_chat
                    chat.generating, chat.active_request_id, chat.active_request_mode = True, 99, "chat"
                    chat.history_entries = [HistoryTextEntry("user", "Help with the next step.")]
                    with patch.object(app, "dispatch_app_action", new_callable=AsyncMock, create=True) as dispatch, patch.object(app, "push_screen") as screen, patch.object(workflow, "_start_follow_up_after_tool") as followup:
                        await workflow._handle_tool_call(chat.slug, 99, ToolCallRequest("local_openai", action_id, {}, raw_call_id="qa-security-call"))
                        await pilot.pause()
                        dispatch.assert_not_awaited()
                        screen.assert_not_called()
                        followup.assert_not_called()
                    entry = next(e for e in chat.history_entries if isinstance(e, HistoryActionResultEntry))
                    self.assertEqual((entry.action_id, entry.label, entry.status, entry.message, entry.data), (action_id, spec.label, "refused", manual_action_message(action_id), {}))
                    visible = "\n".join(str(w.content) for w in workflow.query_one(ActionResultCard).query(Static))
                    self.assertEqual(visible, "Operation Denied\n" + manual_action_message(action_id))
                    if "_" in action_id:
                        self.assertNotIn(action_id, visible)
                    self.assertNotIn("qa-security-call", visible)

    async def test_unknown_tool_refusal_hides_internal_names_without_dispatch(self):
        from textual.widgets import Static
        from exegesis_textual.actions.registry import ToolCallRequest
        from exegesis_textual.workflow.workflow_pane import ActionResultCard, HistoryActionResultEntry, HistoryTextEntry
        from test_terminal_mistral_chat import FakeBackend, WorkflowTestApp
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            workflow, chat = app.query_one(WorkflowPane), app.query_one(WorkflowPane).active_chat
            chat.generating, chat.active_request_id, chat.active_request_mode = True, 99, "chat"
            chat.history_entries = [HistoryTextEntry("user", "Help with the next step.")]
            unknown, marker = "qa_unavailable_action", "QA_UNKNOWN_TOOL_PAYLOAD"
            with patch.object(app, "dispatch_app_action", new_callable=AsyncMock, create=True) as dispatch, patch.object(workflow, "_start_follow_up_after_tool") as followup:
                await workflow._handle_tool_call(chat.slug, 99, ToolCallRequest("local_openai", unknown, {"_raw": marker}, raw_call_id="qa-unknown-call"))
                await pilot.pause()
                dispatch.assert_not_awaited()
                followup.assert_not_called()
            entry = next(entry for entry in chat.history_entries if isinstance(entry, HistoryActionResultEntry))
            self.assertEqual((entry.action_id, entry.label, entry.status), (unknown, "Unavailable Action", "refused"))
            self.assertEqual(entry.message, "Exegesis requested an unavailable action. Please try again.")
            self.assertEqual(entry.data, {})
            visible = "\n".join(str(widget.content) for widget in workflow.query_one(ActionResultCard).query(Static))
            self.assertNotIn(unknown, visible)
            self.assertNotIn(marker, visible)
            self.assertEqual(workflow._status_message, entry.message)

    def creation_adapter(self):
        from contextvars import ContextVar
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        adapter = object.__new__(ShellEngineAdapter)
        adapter._confirmation_context = ContextVar("creation-confirmation-test", default=None)
        adapter._trusted_ui_boundary = True
        return adapter

    async def test_manual_document_creation_preserves_source_without_promoting_unknown_callers(self):
        from exegesis_textual.actions.registry import get_app_action_spec
        for kind in ("draft", "memo", "summary", "transcript", "literature"):
            for source in ("button", "shortcut", "palette", "user_ui", "system", "read_only_auto", "unknown"):
                with self.subTest(kind=kind, source=source):
                    adapter, observed = self.creation_adapter(), []
                    async def create():
                        observed.append(adapter._ui_confirmation_defaults(None, None, None))
                    guarded = AsyncMock(return_value=AppActionResult("failed", "A guarded creation was requested."))
                    app = SimpleNamespace(_engine_adapter=adapter, _dispatch_create_document_from_payload=guarded, **{f"action_create_{kind}": create})
                    result = await QualShellApp._execute_app_action(app, get_app_action_spec(f"create_{kind}"), {}, source=source, confirmed=False)
                    if source in {"read_only_auto", "unknown"}:
                        self.assertEqual(result.status, "failed")
                        self.assertEqual(observed, [])
                        guarded.assert_awaited_once_with({"draft": "Drafts", "memo": "Memos", "summary": "Summaries", "transcript": "Transcripts", "literature": "Literature"}[kind],
                            {}, confirmed=False, source=source, confirmation_source=source)
                    else:
                        self.assertEqual(result.status, "completed")
                        self.assertEqual(observed, [(source in {"button", "shortcut", "palette", "user_ui"}, source, source)])
                        guarded.assert_not_called()
                    self.assertIsNone(adapter._confirmation_context.get())

    async def test_blank_title_creation_keeps_confirmed_model_source_and_channel(self):
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                adapter, observed = self.creation_adapter(), []
                async def create(category):
                    observed.append((category, adapter._ui_confirmation_defaults(None, None, None)))
                app = SimpleNamespace(_engine_adapter=adapter, _create_project_document=create, _category_document_type=lambda category: "memo")
                await QualShellApp._dispatch_create_document_from_payload(app, "Memos", {}, confirmed=confirmed,
                    source="model_tool", confirmation_source="user_ui")
                self.assertEqual(observed, [("Memos", (confirmed, "model_tool", "user_ui"))])
                self.assertIsNone(adapter._confirmation_context.get())

    async def test_explicit_human_basket_admissions_are_confirmed_without_promoting_other_sources(self):
        from exegesis_textual.actions.registry import get_app_action_spec
        for action in ("add_document_to_basket", "add_excerpt_to_basket"):
            for source in ("button", "shortcut", "palette", "system", "model_tool", "a2ui"):
                with self.subTest(action=action, source=source):
                    app = SimpleNamespace(_dispatch_add_document_to_basket_from_payload=Mock(return_value=AppActionResult("completed", "Added")),
                        _dispatch_add_excerpt_to_basket_from_payload=Mock(return_value=AppActionResult("completed", "Added")))
                    payload = {"document": "memo", "excerpt": "Passage", "start": 0, "end": 7}
                    result = await QualShellApp._execute_app_action(app, get_app_action_spec(action), payload, source=source, confirmed=False)
                    self.assertEqual(result.status, "completed")
                    handler = app._dispatch_add_document_to_basket_from_payload if action == "add_document_to_basket" else app._dispatch_add_excerpt_to_basket_from_payload
                    handler.assert_called_once_with(payload, confirmed=source in {"button", "shortcut", "palette"}, source=source, confirmation_source=source)

    async def test_model_basket_requests_cannot_skip_confirmation(self):
        for action in ("add_document_to_basket", "add_excerpt_to_basket"):
            for source in ("model_tool", "notebook", "a2ui", "provider:openai"):
                with self.subTest(action=action, source=source):
                    app = SimpleNamespace(_locking_project=False, _data_handling_acknowledged=True, _sharing_choice_recorded=True,
                        _project_ready=True, _preflight_confirm_required_action=Mock(return_value=None), _execute_app_action=AsyncMock())
                    result = await QualShellApp.dispatch_app_action(app, action, {"document": "memo"}, source=source)
                    self.assertEqual(result.status, "pending_confirmation")
                    self.assertEqual(result.card["action_id"], action)
                    app._execute_app_action.assert_not_awaited()

    async def test_palette_dispatches_quit_once_and_carries_save_approval(self):
        from textual.app import App
        from exegesis_textual.commands.palette import ExegesisCommandProvider

        app = object.__new__(QualShellApp)
        App.__init__(app)
        app.dispatch_app_action = AsyncMock(return_value=AppActionResult("completed", "Done"))
        app.run_worker = Mock()
        screen = SimpleNamespace(app=app, query=lambda _: [], maximized=None, focused=None)
        commands = {command.title: command for command in app.get_system_commands(screen)}
        self.assertNotIn("Theme", commands)
        self.assertNotIn("Quit", commands)
        self.assertIn("Screenshot", commands)
        [quit_hit] = [hit async for hit in ExegesisCommandProvider(screen).search("Quit") if hit.text == "Quit"]
        self.assertEqual(quit_hit.match_display.plain, "Application > Quit [ctrl+q]")
        quit_hit.command()
        await app.run_worker.call_args.args[0]
        app.dispatch_app_action.assert_awaited_once_with("quit", source="palette")

        app.dispatch_app_action.reset_mock()
        app.run_worker.reset_mock()
        [save_hit] = [
            hit async for hit in ExegesisCommandProvider(screen).search("Save document")
            if hit.text == "Save document"
        ]
        save_hit.command()
        await app.run_worker.call_args.args[0]
        app.dispatch_app_action.assert_awaited_once_with("save_current_document", source="palette", confirmed=True)

    def test_shell_has_no_shadowed_method_definitions(self):
        import ast
        import inspect
        tree = ast.parse(inspect.getsource(QualShellApp))
        names = [node.name for node in tree.body[0].body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.assertEqual(len(names), len(set(names)))

    async def test_every_registered_textual_alias_dispatches_once(self):
        for spec in app_action_specs(include_local_developer=True):
            with self.subTest(action=spec.id):
                app = SimpleNamespace(check_action=Mock(return_value=True), _set_status=Mock(),
                    _focus_is_inside=Mock(return_value=False), query_one=Mock(),
                    dispatch_app_action=AsyncMock(return_value=AppActionResult("completed", "Done")))
                app._parse_action = Mock(return_value=(app, spec.action_name, ()))
                self.assertTrue(await QualShellApp.run_action(app, spec.action_name))
                if spec.id in {"save_current_document", "accept_proposal"}:
                    app.dispatch_app_action.assert_awaited_once_with(spec.id, source="shortcut", confirmed=True)
                else:
                    app.dispatch_app_action.assert_awaited_once_with(spec.id, source="shortcut")

    async def test_contextual_close_resolves_chat_before_dispatch(self):
        app = SimpleNamespace(check_action=Mock(return_value=True), _set_status=Mock(),
            _focus_is_inside=Mock(return_value=True), query_one=Mock(),
            dispatch_app_action=AsyncMock(return_value=AppActionResult("completed", "Done")))
        app._parse_action = Mock(return_value=(app, "close_document_tab", ()))
        await QualShellApp.run_action(app, "close_document_tab")
        app.dispatch_app_action.assert_awaited_once_with("close_chat", source="shortcut")

    async def test_disabled_or_parameterized_shortcuts_never_execute(self):
        for allowed, params in ((False, ()), (True, ("untrusted",))):
            app = SimpleNamespace(check_action=Mock(return_value=allowed), dispatch_app_action=AsyncMock())
            app._parse_action = Mock(return_value=(app, "focus_project", params))
            self.assertFalse(await QualShellApp.run_action(app, "focus_project"))
            app.dispatch_app_action.assert_not_awaited()

    async def test_registered_ui_messages_use_button_source(self):
        cases = {
            "on_document_pane_save_requested": "save_current_document",
            "on_document_pane_close_requested": "close_document_tab",
            "on_project_pane_new_project_requested": "new_project",
            "on_project_pane_open_project_requested": "open_project_browser",
            "on_project_pane_rename_project_requested": "rename_project",
            "on_project_pane_update_item_requested": "update_selected_project_item",
            "on_project_pane_import_requested": "import_document",
            "on_project_pane_restore_requested": "restore_trash_item",
        }
        for method, action in cases.items():
            with self.subTest(method=method):
                app = SimpleNamespace(dispatch_app_action=AsyncMock())
                await getattr(QualShellApp, method)(app, SimpleNamespace())
                if action == "save_current_document":
                    app.dispatch_app_action.assert_awaited_once_with(action, source="button", confirmed=True)
                else:
                    app.dispatch_app_action.assert_awaited_once_with(action, source="button")
        for category, action in {"Folder": "create_folder", "Drafts": "create_draft", "Memos": "create_memo",
                                 "Summaries": "create_summary", "Transcripts": "create_transcript", "Literature": "create_literature"}.items():
            with self.subTest(category=category):
                app = SimpleNamespace(dispatch_app_action=AsyncMock())
                await QualShellApp.on_project_pane_create_requested(app, SimpleNamespace(category=category))
                app.dispatch_app_action.assert_awaited_once_with(action, source="button")

    async def test_manual_actions_cannot_be_executed_by_model_sources(self):
        for spec in app_action_specs(include_local_developer=True):
            if spec.tool_visible:
                continue
            for source in ("model_tool", "notebook"):
                with self.subTest(action=spec.id, source=source), patch("exegesis_textual.layout.action_dispatcher.is_local_developer_mode", return_value=True):
                    app = SimpleNamespace(_locking_project=False, _data_handling_acknowledged=True,
                        _sharing_choice_recorded=True, _project_ready=True, _execute_app_action=AsyncMock())
                    result = await QualShellApp.dispatch_app_action(app, spec.id, source=source, confirmed=True)
                    self.assertEqual(result.status, "refused")
                    app._execute_app_action.assert_not_awaited()

    def test_every_registered_action_has_exactly_one_dispatcher_handler(self):
        from exegesis_textual.layout import action_dispatcher
        registered = {spec.id for spec in app_action_specs(include_local_developer=True)}
        self.assertEqual(action_dispatcher.app_action_handler_ids(), registered)
        dispatcher_methods = {name for name, value in vars(action_dispatcher.AppActionDispatcherMixin).items()
                              if callable(value) or isinstance(value, staticmethod)}
        self.assertIn("dispatch_app_action", dispatcher_methods)
        for cls in QualShellApp.__mro__:
            if cls is action_dispatcher.AppActionDispatcherMixin or not cls.__module__.startswith("exegesis_textual."):
                continue
            with self.subTest(cls=cls.__name__):
                self.assertEqual(dispatcher_methods & set(vars(cls)), set())

    def test_payload_helpers_live_with_their_handlers_outside_the_shell(self):
        import inspect
        from exegesis_textual.layout import action_dispatcher, action_handlers
        handler_modules = {inspect.getmodule(action_handlers.handler_for(action_id)).__name__
                           for action_id in action_dispatcher.app_action_handler_ids()}
        self.assertTrue(all(name.startswith("exegesis_textual.layout.action_handlers.") for name in handler_modules))
        self.assertGreater(len(handler_modules), 5)
        payload_helpers = {name for name in dir(QualShellApp)
                           if name.startswith("_dispatch_") and name.endswith("_from_payload")} | {"_dispatch_save_current_document"}
        self.assertGreater(len(payload_helpers), 8)
        for name in sorted(payload_helpers):
            with self.subTest(helper=name):
                self.assertNotIn(name, vars(QualShellApp))
                self.assertIn(inspect.getmodule(getattr(QualShellApp, name)).__name__, handler_modules)
        self.assertFalse(hasattr(QualShellApp, "_card_conflict_result"))

    async def test_confirmed_card_with_a_changed_reviewed_target_is_refused_before_its_handler(self):
        from exegesis_textual.actions.registry import get_app_action_spec
        pane = SimpleNamespace(active_document=SimpleNamespace(slug="memo"), active_chat=SimpleNamespace(slug="chat-a"))
        app = SimpleNamespace(_project_root="/project-a", query_one=Mock(return_value=pane),
            _document_id_by_slug={"memo": "Memos/a.md", "draft": "Drafts/d.md"}, _trash_id_by_slug={"old": ".trash/x"},
            _document_confirmation_source=Mock(return_value=("/project-a", "Memos/a.md", "new-hash")))
        cases = (
            ("rename_project", {"name": "B", "_reviewed_project": "/project-b"}, "project"),
            ("move_document_to_trash", {"document": "memo", "_reviewed_document": ("/project-a", "Memos/b.md")}, "document"),
            ("move_document_to_trash", {"document": "gone", "_reviewed_document": ("/project-a", "Memos/a.md")}, "document"),
            ("close_document_tab", {"document": "draft", "_reviewed_document": ("/project-a", "Drafts/d.md")}, "document"),
            ("restore_trash_item", {"trash_item": "old", "_reviewed_trash_item": ("/project-a", ".trash/y")}, "trash item"),
            ("close_chat", {"_reviewed_chat": ("/project-a", "chat-b")}, "chat"),
        )
        for action_id, payload, noun in cases:
            with self.subTest(action=action_id, payload=payload):
                result = await QualShellApp._execute_app_action(app, get_app_action_spec(action_id), payload, source="model_tool", confirmed=True)
                self.assertEqual((result.status, result.message), ("failed", f"The reviewed {noun} changed. Request a new confirmation."))
        result = await QualShellApp._execute_app_action(app, get_app_action_spec("add_document_to_basket"),
            {"document": "memo", "_basket_source": ("/project-a", "Memos/a.md", "old-hash")}, source="model_tool", confirmed=True)
        self.assertEqual((result.status, result.message), ("failed", "The basket source changed. Request a new confirmation."))

    async def test_unregistered_action_id_reaches_no_handler(self):
        from exegesis_textual.actions.registry import get_app_action_spec
        spec = get_app_action_spec("focus_project")
        app = SimpleNamespace(action_focus_project=Mock())
        result = await QualShellApp._execute_app_action(app, SimpleNamespace(id="not_registered"), {}, source="button", confirmed=False)
        self.assertEqual((result.status, result.message), ("failed", "No dispatcher implementation for not_registered."))
        result = await QualShellApp._execute_app_action(app, spec, {}, source="button", confirmed=False)
        self.assertEqual((result.status, result.message), ("completed", "Focused Project."))
        app.action_focus_project.assert_called_once_with()

    async def test_document_and_inspector_controls_dispatch_exact_targets(self):
        app = SimpleNamespace(dispatch_app_action=AsyncMock(return_value=AppActionResult("completed", "Done")), _set_status=Mock())
        await BasketControllerMixin.on_document_pane_excerpt_requested(app,
            SimpleNamespace(slug="memo", excerpt_text="A passage", start=12, end=21))
        app.dispatch_app_action.assert_awaited_once_with("add_excerpt_to_basket",
            {"document": "memo", "excerpt": "A passage", "start": 12, "end": 21}, source="button")
        app.dispatch_app_action.reset_mock()
        await BasketControllerMixin.on_document_pane_document_requested(app, SimpleNamespace(slug="memo"))
        app.dispatch_app_action.assert_awaited_once_with("add_document_to_basket", {"document": "memo"}, source="button")
        for size in ("short", "medium", "long"):
            app.dispatch_app_action.reset_mock()
            await InspectorControllerMixin.on_inspector_pane_summary_requested(app, SimpleNamespace(size=size))
            app.dispatch_app_action.assert_awaited_once_with(f"save_{size}_summary", source="button")

    async def test_notebook_controls_dispatch_and_never_fall_back_without_dispatcher(self):
        from exegesis_textual.workflow import workflow_pane as module
        for control, action in ((module.WORKFLOW_SEARCH_ID, "search_documents"), (module.WORKFLOW_DRAFT_ID, "draft_into_document"),
                                (module.WORKFLOW_REWRITE_SELECTION_ID, "rewrite_selection"), (module.WORKFLOW_NEW_CHAT_ID, "new_chat"),
                                (module.WORKFLOW_SAVE_CHAT_ID, "save_transcript"), (module.WORKFLOW_COMPACT_CHAT_ID, "compact_chat"),
                                (module.WORKFLOW_CLOSE_CHAT_ID, "close_chat")):
            with self.subTest(control=control):
                pane = SimpleNamespace(_dispatch_manual_action=AsyncMock())
                event = SimpleNamespace(button=SimpleNamespace(id=control), stop=Mock())
                await WorkflowPane.on_button_pressed(pane, event)
                pane._dispatch_manual_action.assert_awaited_once_with(action)
                event.stop.assert_called_once_with()
        pane = SimpleNamespace(app=SimpleNamespace(), set_status=Mock())
        result = await WorkflowPane._dispatch_manual_action(pane, "draft_into_document")
        self.assertEqual(result.status, "failed")

    async def test_action_request_cancel_dispatches_reject_only_for_the_active_card(self):
        request = SimpleNamespace(request_id="active", action_id="create_draft")
        for present, active_id, patch_id, expected in ((0, "active", None, True), (None, "active", None, False),
                                                      (0, "newer", None, False), (0, None, None, False), (0, "active", "patch", False)):
            with self.subTest(present=present, active_id=active_id, patch_id=patch_id):
                chat = SimpleNamespace(pending_patch_id=patch_id)
                pane = SimpleNamespace(active_chat=chat, _pending_action_request_index=Mock(return_value=present),
                    _active_action_request_entry=Mock(return_value=SimpleNamespace(request_id=active_id) if active_id else None),
                    _dispatch_manual_action=AsyncMock(), set_status=Mock(), _sync_status=Mock())
                await WorkflowPane.on_action_request_card_cancel_requested(pane, SimpleNamespace(entry=request))
                if expected:
                    pane._dispatch_manual_action.assert_awaited_once_with("reject_proposal")
                    pane.set_status.assert_not_called()
                else:
                    pane._dispatch_manual_action.assert_not_awaited()
                    pane.set_status.assert_called_once()

    async def test_notebook_decision_keys_dispatch_once_with_shortcut_attribution(self):
        for key, action in (("escape", "reject_proposal"), ("shift+enter", "accept_proposal")):
            with self.subTest(key=key):
                pane = SimpleNamespace(_dispatch_manual_action=AsyncMock(return_value=AppActionResult("completed", "Resolved.")), set_status=Mock())
                event = SimpleNamespace(key=key, stop=Mock(), prevent_default=Mock())
                await WorkflowPane.on_key(pane, event)
                pane._dispatch_manual_action.assert_awaited_once_with(action, source="shortcut")
                event.stop.assert_called_once()
                event.prevent_default.assert_called_once()

    async def test_stale_patch_buttons_never_apply_the_active_proposal(self):
        stale = RewriteReviewHistoryCard(HistoryRewriteEntry("stale", "Draft", "Revise", "chat", "Original", "Proposed"))
        current = RewriteReviewHistoryCard(HistoryRewriteEntry("current", "Draft", "Revise", "chat", "Original", "Proposed"))
        for method, event, action in (
            ("on_rewrite_review_history_card_apply_requested", RewriteReviewHistoryCard.ApplyRequested, "accept_proposal"),
            ("on_rewrite_review_history_card_reject_requested", RewriteReviewHistoryCard.RejectRequested, "reject_proposal"),
        ):
            pane = SimpleNamespace(active_chat=SimpleNamespace(pending_patch_id="current"), _dispatch_manual_action=AsyncMock())
            await getattr(WorkflowPane, method)(pane, event(stale, stale.entry.patch_id))
            pane._dispatch_manual_action.assert_not_awaited()
            await getattr(WorkflowPane, method)(pane, event(current, current.entry.patch_id))
            pane._dispatch_manual_action.assert_awaited_once_with(action, generated_card=current)
