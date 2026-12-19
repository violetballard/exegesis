from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from textual.widgets import Static
from exegesis_textual.actions.registry import AppActionResult, ToolCallRequest
from exegesis_textual.layout.modals import TranscriptWarningModal
from exegesis_textual.layout.notebook_controller import NotebookControllerMixin
from exegesis_textual.panes.document_pane import DOCUMENT_FIXTURES, register_document_fixture
from exegesis_textual.services.model_settings import MISTRAL_PROVIDER, default_model_settings_for_provider
from exegesis_textual.workflow.workflow_pane import HistorySearchEntry, SearchResultItem, SearchResultMatch, SearchResultsCard, WorkflowPane
from test_terminal_mistral_chat import FakeBackend, ShellWorkflowTestApp, ToolCallBackend


class SearchRangeContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_result_controls_preserve_editor_selection_for_pointer_and_keyboard(self):
        from textual.app import App
        from textual.document._document import Selection
        from textual.widgets import TextArea

        body = "Unrelated selected memo text.\nKeep this document open."
        result = SearchResultItem("source", "Source", "memo", "Selectable source passage", 10, "memos/source.md",
                                  matches=(SearchResultMatch("Selectable source passage", (0, 6), (0, 25)),), source_version_id="current")
        entry = HistorySearchEntry("source", [result])

        class SearchHost(App):
            CSS = """
            TextArea { height: 6; }
            SearchResultsCard, .workflow-search-result { height: auto; }
            .workflow-search-result-row { height: 1; }
            .workflow-search-result-row > Static { width: 1fr; height: 1; }
            .workflow-search-bulk-actions { height: 3; }
            """

            def compose(self):
                yield TextArea(body)
                yield SearchResultsCard(entry)

            def on_search_results_card_add_to_basket_requested(self, event):
                event.stop()
                received.append((event.result, event.match_index, event.excerpt, self.query_one(TextArea).selection))

            def on_search_results_card_result_selected(self, event):
                opened.append(event)

        received, opened = [], []
        async with SearchHost().run_test(size=(100, 30)) as pilot:
            app = pilot.app
            editor = app.query_one(TextArea)
            expected = Selection((0, 0), (0, 9))
            editor.focus()
            editor.selection = expected
            await pilot.pause()
            for selector, excerpt in (("#search-result-excerpt-1", True), ("#search-result-add-1", False)):
                control = app.query_one(selector)
                for route in ("pointer", "enter", "space"):
                    with self.subTest(selector=selector, route=route):
                        editor.focus()
                        editor.selection = expected
                        await pilot.pause()
                        self.assertEqual(editor.selection, expected)
                        count = len(received)
                        if route == "pointer":
                            # Click rendered label text, not empty widget padding.
                            self.assertTrue(await pilot.click(control, offset=(8, 0)))
                        else:
                            control.focus()
                            await pilot.press(route)
                        await pilot.pause()
                        self.assertEqual(received[count:], [(result, 0, excerpt, expected)])
                        self.assertEqual(editor.selection, expected)
                        self.assertEqual(editor.selected_text, body[:9])
                        self.assertEqual(editor.text, body)
                        self.assertFalse(opened)
            # The action fix must leave ordinary passage text selectable.
            snippet = app.query_one("#search-result-snippet-1")
            self.assertTrue(snippet.allow_select)
            self.assertTrue(await pilot.click(snippet, offset=(8, 0)))
            await pilot.pause()
            self.assertTrue(editor.selection.is_empty)
            self.assertEqual(len(received), 6)

    def search_open_host(self, lifecycle="active"):
        from exegesis_textual.panes.document_pane import DocumentPane
        workflow = SimpleNamespace(set_status=Mock())
        pane = SimpleNamespace(active_document=SimpleNamespace(slug="qa-source"))
        read_heads = Mock(return_value={"memos/qa.md": ("current-version", None)} if lifecycle == "active" else {})
        class Host(NotebookControllerMixin):
            async def _trust_io(self, function, *args, **kwargs):
                return function(*args, **kwargs)
        host = Host()
        host._project_root, host._document_id_by_slug = "qa-project", {"qa-source": "memos/qa.md"}
        host._engine_adapter = SimpleNamespace(
            current_project_opening=object(), read_search_source_heads=read_heads,
        )
        host.dispatch_app_action = AsyncMock(return_value=AppActionResult("completed", "Opened QA."))
        host._save_dirty_documents, host._set_status, host._sync_save_controls, host._show_document_subject = Mock(), Mock(), Mock(), Mock()
        host.query_one = Mock(side_effect=lambda widget: workflow if widget is WorkflowPane else pane if widget is DocumentPane else None)
        return host, workflow, pane, read_heads

    async def test_unavailable_open_refuses_current_version_before_navigation(self):
        from exegesis_textual.workflow.status import notebook_status_label
        for lifecycle in ("trashed", "permanently_deleted", None, "deletion_state_anomaly"):
            with self.subTest(lifecycle=lifecycle):
                host, workflow, _, read_heads = self.search_open_host(lifecycle)
                await host.on_workflow_pane_search_result_selected(SimpleNamespace(document_slug="qa-source", document_title="QA",
                    match_range=(0, 4), source_version_id="current-version", source_location=""))
                host.dispatch_app_action.assert_not_called()
                read_heads.assert_called_once_with(host._engine_adapter.current_project_opening, ("memos/qa.md",))
                message = "This search source is no longer available. Run the search again before opening it."
                workflow.set_status.assert_called_once_with(message)
                host._set_status.assert_called_once_with(message)
                self.assertEqual(notebook_status_label(message), "Source unavailable: search again")

    async def test_stale_open_updates_notebook_feedback_without_navigation(self):
        host, workflow, _, read_heads = self.search_open_host()
        await host.on_workflow_pane_search_result_selected(SimpleNamespace(document_slug="qa-source", source_version_id="old-version", source_location=""))
        host.dispatch_app_action.assert_not_called()
        read_heads.assert_called_once_with(host._engine_adapter.current_project_opening, ("memos/qa.md",))
        host._save_dirty_documents.assert_called_once_with()
        message = "This search result is from an older document version. Run the search again before opening it."
        workflow.set_status.assert_called_once_with(message)
        host._set_status.assert_called_once_with(message)
        from exegesis_textual.workflow.status import notebook_status_label
        self.assertEqual(notebook_status_label(message), "Source changed: search again")

    async def test_current_active_search_result_still_opens_its_verified_selection(self):
        host, workflow, pane, read_heads = self.search_open_host()
        await host.on_workflow_pane_search_result_selected(SimpleNamespace(document_slug="old-tab", document_title="QA",
            match_range=(0, 4), source_version_id="current-version", source_location="memos/qa.md"))
        host.dispatch_app_action.assert_awaited_once_with(
            "open_search_result", {"document_slug": "qa-source", "start": 0, "end": 4}, source="button",
        )
        host._show_document_subject.assert_called_once_with(pane.active_document, refresh_notebook_context=False)
        host._set_status.assert_called_once_with("Opened search result: QA. Selection is ready to add to the basket.")
        read_heads.assert_called_once_with(host._engine_adapter.current_project_opening, ("memos/qa.md",))
        workflow.set_status.assert_not_called()

    async def test_missing_saved_location_does_not_fall_back_to_reused_tab_id(self):
        host, workflow, _, read_heads = self.search_open_host()
        await host.on_workflow_pane_search_result_selected(SimpleNamespace(
            document_slug="qa-source", source_location="memos/removed.md", source_version_id="old-version",
        ))
        host.dispatch_app_action.assert_not_called()
        read_heads.assert_not_called()
        workflow.set_status.assert_called_once_with("This search source is no longer available. Run the search again before opening it.")

    async def test_search_open_verification_failure_is_generic_and_does_not_navigate(self):
        from exegesis_textual.workflow.status import notebook_status_label
        host, workflow, _, read_heads = self.search_open_host()
        read_heads.side_effect = RuntimeError("private backend error")
        await host.on_workflow_pane_search_result_selected(SimpleNamespace(document_slug="qa-source", source_version_id="current-version", source_location=""))
        host.dispatch_app_action.assert_not_called()
        message = "This search source could not be verified. Nothing was opened. Search again."
        workflow.set_status.assert_called_once_with(message)
        self.assertEqual(notebook_status_label(message), "Source verification failed")

    async def test_search_open_does_not_navigate_after_project_transition(self):
        from exegesis_textual.workflow.status import notebook_status_label
        host, workflow, _, _ = self.search_open_host()
        async def transition(function, *args):
            result = function(*args)
            host._engine_adapter.current_project_opening = object()
            return result
        host._trust_io = transition
        await host.on_workflow_pane_search_result_selected(SimpleNamespace(document_slug="qa-source", source_version_id="current-version", source_location=""))
        host.dispatch_app_action.assert_not_called()
        message = "Project changed. Search again before opening results."
        workflow.set_status.assert_called_once_with(message)
        self.assertEqual(notebook_status_label(message), "Project changed: search again")

    async def test_nested_span_preserves_each_occurrence_and_shared_passage(self):
        slug = "qa-search-contract"
        content = "alpha and alpha"
        registry = {}
        register_document_fixture(slug=slug, title="QA", location="memos/qa.md", summary="", content=content, document_type="memo",
                                  registry=registry)
        hit = SimpleNamespace(doc_id="memos/qa.md", excerpt_text=content, span={"char_range": {"start": 0, "end": len(content)}},
                              source_strategy="fts", provenance={"doc_version": "qa-version"})
        class Host(NotebookControllerMixin):
            _estimate_tokens = staticmethod(lambda text: len(text) // 4)
            _document_id_by_slug = {slug: "memos/qa.md"}
            document_registry = registry
            _engine_adapter = SimpleNamespace(search_documents=lambda query: SimpleNamespace(hits=[hit, hit], result_fingerprint="qa-fingerprint"))
            async def _trust_io(self, function, *args):
                return function(*args)
        results = await Host().shell_search_documents("alpha")
        self.assertEqual([m["match_range"] for m in results[0]["matches"]], [(0, 5), (10, 15)])
        self.assertTrue(all(m["excerpt_range"] == (0, 15) for m in results[0]["matches"]))
        hit.span = {"char_range": {"start": True, "end": len(content)}}
        self.assertEqual((await Host().shell_search_documents("alpha"))[0]["matches"], [])

    async def test_multiline_term_preview_is_visible_and_keeps_the_original_excerpt_range(self):
        from textual.app import App
        from exegesis_textual.layout.styles import SHELL_CSS

        slug = "qa-match-preview"
        path = "drafts/qa-match-preview.md"
        content = "use.\n\n## Trial Notes\n\n" + "Earlier reading session. " * 12 + "The Moonfern marker identified the sample logs."
        start = content.index("Moonfern")
        registry = {}
        register_document_fixture(slug=slug, title="QA", location=path, summary="", content=content, document_type="draft",
                                  registry=registry)
        hit = SimpleNamespace(doc_id=path, excerpt_text=content, span={"char_range": {"start": 0, "end": len(content)}},
                              source_strategy="fts", provenance={"doc_version": "qa-version"})
        host = NotebookControllerMixin()
        host.document_registry = registry
        host._document_id_by_slug = {slug: path}
        host._estimate_tokens = len
        host._engine_adapter = SimpleNamespace(search_documents=Mock())
        host._trust_io = AsyncMock(return_value=SimpleNamespace(hits=[hit], result_fingerprint="qa"))
        results = await host.shell_search_documents("Moonfern", exact_only=True)
        match = results[0]["matches"][0]
        self.assertEqual(match["match_range"], (start, start + len("Moonfern")))
        self.assertEqual(match["excerpt_range"], (0, len(content)))
        entry = HistorySearchEntry("Moonfern", WorkflowPane._search_result_items(None, results))

        class SearchHost(App):
            CSS = SHELL_CSS

            def compose(self):
                yield SearchResultsCard(entry)

        async with SearchHost().run_test(size=(100, 25)) as pilot:
            app = pilot.app
            snippet = app.query_one("#search-result-snippet-1")
            self.assertIn("Moonfern", "\n".join(row.text for row in app.screen._compositor.render_strips()[snippet.region.y:snippet.region.bottom]))

    async def test_hybrid_search_prioritizes_verified_terms_caps_related_and_honors_exact_only(self):
        from exegesis_textual.services.notebook_state import decode, encode
        from textual.app import App

        contents = {
            "related-one": "Flashlight and lanternfish",
            "related-two": "A lamp at night",
            "related-three": "A green light",
            "related-four": "Something bright",
            "literal": "A lamp. A LANTERN and a lantern.",
        }
        hits = []
        mapping = {}
        registry = {}
        for slug, content in contents.items():
            location = f"memos/{slug}.md"
            mapping[slug] = location
            register_document_fixture(slug=slug, title=slug, location=location, summary="", content=content, document_type="memo",
                                      registry=registry)
            passage = "A lamp." if slug == "literal" else content
            hits.append(SimpleNamespace(doc_id=location, excerpt_text=passage, span={"char_range": {"start": 0, "end": len(passage)}},
                                        source_strategy="vector", provenance={"doc_version": "current"}))
        hits.append(SimpleNamespace(doc_id=mapping["literal"], excerpt_text=contents["literal"],
                                    span={"char_range": {"start": 0, "end": len(contents["literal"])}},
                                    source_strategy="fts", provenance={"doc_version": "current"}))
        host = NotebookControllerMixin()
        host.document_registry = registry
        host._document_id_by_slug = mapping
        host._estimate_tokens = len
        async def trust_io(function, query):
            return function(query)
        host._trust_io = trust_io
        search = Mock(return_value=SimpleNamespace(hits=hits, result_fingerprint="qa"))
        host._engine_adapter = SimpleNamespace(search_documents=search)
        results = await host.shell_search_documents("lantern")
        self.assertEqual([(r["document_slug"], r["match_kind"]) for r in results], [
            ("literal", "term"), ("related-one", "related"), ("related-two", "related"), ("related-three", "related"),
        ])
        self.assertEqual([contents["literal"][slice(*m["match_range"])] for m in results[0]["matches"]], ["LANTERN", "lantern"])
        self.assertEqual(results[1]["matches"][0]["match_range"], (0, len(contents["related-one"])))
        exact = await host.shell_search_documents("lantern", exact_only=True)
        search.assert_called_with("exact-only: lantern")
        self.assertEqual(exact, results[:1])
        self.assertEqual(await host.shell_search_documents("exact: lantern"), exact)

        entry = HistorySearchEntry("lantern", WorkflowPane._search_result_items(None, results))
        saved = decode(encode(entry))
        class SearchHost(App):
            def compose(self):
                yield SearchResultsCard(saved)
        async with SearchHost().run_test() as pilot:
            card = pilot.app.query_one(SearchResultsCard)
            labels = [str(widget.content) for widget in card.children if isinstance(widget, Static)]
            self.assertEqual(labels, ['Search: "lantern"', "Term matches (1)", "Related results (3)"])
            self.assertEqual(str(card.query_one("#search-result-1").content), "Open literal")
        self.assertEqual(list(saved.result_groups())[1][1][0][1].location, "memos/related-one.md")


class SearchBasketControlsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.enterContext(patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(root / "settings.json"),
            "EXEGESIS_TEXTUAL_PROJECTS_DIR": str(root / "projects"),
        }))
        # Backend doubles do not set the active provider used by the privacy policy.
        settings = patch(
            "exegesis_textual.layout.project_controller.load_model_settings",
            return_value=default_model_settings_for_provider(MISTRAL_PROVIDER),
        )
        settings.start()
        self.addCleanup(settings.stop)

    async def test_notebook_search_discloses_actual_keyword_only_mode(self):
        from textual.widgets import Input
        from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG, DocumentPane
        from exegesis_textual.workflow.workflow_pane import WORKFLOW_COMPOSER_INPUT_ID
        from tests.fixtures.scripted_vector_strategy import script_vector_strategy

        fixture = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG]
        self.addCleanup(setattr, fixture, "content", fixture.content)
        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        app.shell_search_documents = NotebookControllerMixin.shell_search_documents.__get__(app)
        async with app.run_test(size=(150, 80), notifications=True) as pilot:
            await pilot.pause()
            pane = app.query_one(DocumentPane)
            await pane.open_document(CURRENT_DRAFT_SLUG, focus=False)
            pane._editor_for_slug(CURRENT_DRAFT_SLUG).load_text("Moonfern is the sample search term.\n")
            await pilot.pause()
            self.assertTrue(app._save_dirty_documents({CURRENT_DRAFT_SLUG}))

            workflow = app.query_one(WorkflowPane)
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            retrieval = app._engine_adapter.service._retrieval_service
            shortcut = "Keyword search requested. Semantic search was skipped."
            fallback = "Keyword search used because semantic search was unavailable."
            private = "Synthetic private retrieval detail"
            cases = (
                ("keyword: Moonfern", (True, None), (), shortcut, 0),
                ("exact: Moonfern", (True, None), (), shortcut, 0),
                ("Moonfern", (False, private), (), fallback, 0),
                ("Moonfern", (True, None), RuntimeError(private), fallback, 1),
                ("Moonfern", (True, None), (), None, 1),
            )
            for query, availability, hits, notice, vector_searches in cases:
                with self.subTest(query=query, available=availability[0], notice=notice):
                    app.clear_notifications()
                    await pilot.pause()
                    strategy = script_vector_strategy(retrieval, availability=availability, hits=hits)
                    prior_searches = len(strategy.searches)
                    composer.value = query
                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        await self.click(app, pilot, "#workflow-search")
                        await workflow._search_worker.wait()
                        dispatch.assert_awaited_once_with("search_documents", source="button")
                    await pilot.pause()

                    entry = workflow.active_chat.history_entries[-1]
                    self.assertIsInstance(entry, HistorySearchEntry)
                    self.assertEqual(entry.query, query)
                    result = next(item for item in entry.results if item.document_slug == CURRENT_DRAFT_SLUG)
                    self.assertEqual(result.match_kind, "term")
                    self.assertEqual([match.match_range for match in result.matches], [(0, 8)])
                    self.assertEqual(len(strategy.searches) - prior_searches, vector_searches)
                    self.assertEqual([toast.render().plain for toast in app.screen.query("Toast")], [notice] if notice else [])

    async def test_bulk_preflight_checks_every_source_in_one_snapshot_without_publication(self):
        from exegesis_engine.storage.cipher import ProjectImageKey
        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test(size=(150, 80)) as pilot:
            await pilot.pause()
            store = app._engine_adapter.service._project_store
            service = app._engine_adapter.service
            requests = []
            for slug, document_id in app._document_id_by_slug.items():
                fixture = DOCUMENT_FIXTURES.get(slug)
                if fixture and fixture.content:
                    version = store.get_document_history(document_id, limit=1)[0]["version_id"]
                    requests.append((slug, (0, min(25, len(fixture.content))), version, document_id))
            self.assertGreaterEqual(len(requests), 4)
            self.assertTrue(any(DOCUMENT_FIXTURES[slug].is_transcript for slug, *_ in requests))
            snapshot = store.db.get_manual_basket_snapshot()
            encrypted_before = store.db._db_path.read_bytes()
            store.db.clear_decrypted_cache()
            with patch.object(ProjectImageKey, "open", autospec=True, side_effect=ProjectImageKey.open) as decrypt, \
                 patch.object(ProjectImageKey, "seal", autospec=True, side_effect=ProjectImageKey.seal) as encrypt, \
                 patch.object(store.db, "resolve_active_document_id", wraps=store.db.resolve_active_document_id) as active, \
                 patch.object(store.db, "get_exact_document_history", wraps=store.db.get_exact_document_history) as history, \
                 patch.object(service, "read_search_source_heads", create=True,
                              wraps=getattr(service, "read_search_source_heads", None)) as read_heads, \
                 patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                await app._add_search_result_material(tuple(requests), excerpt=True)
                read_heads.assert_called_once_with(service.current_project_opening, tuple(item[3] for item in requests), include_content=True)
                self.assertEqual(active.call_count, len(requests))
                self.assertEqual(history.call_count, len(requests))
                self.assertEqual(decrypt.call_count, 1)
                self.assertEqual(encrypt.call_count, 0)
                dispatch.assert_not_called()
            self.assertIsInstance(app.screen, TranscriptWarningModal)
            self.assertEqual(store.db._db_path.read_bytes(), encrypted_before)
            self.assertEqual(store.db.get_manual_basket_snapshot(), snapshot)
            self.assertFalse(app._engine_adapter.state.basket.items)

    async def click(self, app, pilot, selector):
        control = app.query_one(selector)
        control.scroll_visible(animate=False)
        await pilot.pause()
        self.assertTrue(await pilot.click(control))
        await pilot.pause(0.5)

    def result(self, app, slug):
        fixture = DOCUMENT_FIXTURES[slug]
        version = app._engine_adapter.document_history(app._document_id_by_slug[slug])[0]["version_id"]
        end = min(25, len(fixture.content))
        return SearchResultItem(slug, fixture.title, fixture.document_type, fixture.content[:end], 10, fixture.location,
                                matches=(SearchResultMatch(fixture.content[:end], (0, min(5, end)), (0, end)),), source_version_id=version)

    async def test_search_result_surviving_read_is_refused_after_same_path_reopen(self):
        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test(size=(150, 80)) as pilot:
            await pilot.pause()
            adapter = app._engine_adapter
            opening = adapter.current_project_opening
            slug = next(s for s in app._document_id_by_slug if DOCUMENT_FIXTURES[s].document_type == "memo")
            source = app._document_id_by_slug[slug]
            result = self.result(app, slug)

            async def reopen_after_read(function, *args, **kwargs):
                heads = function(*args, **kwargs)
                self.assertEqual(heads[source][0], result.source_version_id)
                adapter.open_project(app._project_root)
                return heads

            with patch.object(app, "_trust_io", side_effect=reopen_after_read), \
                 patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch, \
                 patch.object(app, "_set_status", wraps=app._set_status) as status:
                await app.on_workflow_pane_search_result_selected(SimpleNamespace(
                    document_slug=slug, source_location=source, source_version_id=result.source_version_id,
                ))
            self.assertIsNot(adapter.current_project_opening, opening)
            dispatch.assert_not_called()
            status.assert_called_once_with("Project changed. Search again before opening results.")

    async def test_model_open_result_uses_saved_range_and_refuses_a_stale_result(self):
        from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG, DocumentPane
        from exegesis_textual.workflow.mistral_chat import ChatMessage
        from exegesis_textual.workflow.workflow_pane import HistoryActionResultEntry

        backend = ToolCallBackend(ToolCallRequest("mistral", "open_document", {}))
        app = ShellWorkflowTestApp(backend)
        async with app.run_test(size=(150, 80)) as pilot:
            await pilot.pause()
            pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
            slug = next(s for s in app._document_id_by_slug if DOCUMENT_FIXTURES[s].document_type == "memo")
            result = replace(self.result(app, slug), location=app._document_id_by_slug[slug], document_slug="old-tab")
            backend.tool_call = replace(backend.tool_call, arguments={"document": result.title})
            workflow.active_chat.history_entries.append(HistorySearchEntry("fixture", [result]))
            chat = workflow.active_chat
            chat.messages.append(ChatMessage("user", f"Open the search result in {result.title} and highlight the matched text."))
            chat.active_request_id = 1
            with patch.object(workflow, "_start_follow_up_after_tool"):
                await workflow._handle_tool_call(chat.slug, 1, backend.tool_call)
            await pilot.pause()
            entry = next(e for e in workflow.active_chat.history_entries if isinstance(e, HistoryActionResultEntry))
            self.assertEqual((entry.action_id, entry.status), ("open_search_result", "completed"))
            self.assertEqual(pane.active_document.slug, slug)
            self.assertEqual(pane.selected_text, DOCUMENT_FIXTURES[slug].content[:5])
            await pane.open_document(CURRENT_DRAFT_SLUG)
            stale = replace(result, source_version_id="old-version")
            workflow.active_chat.history_entries.append(HistorySearchEntry("fixture", [stale]))
            refused = await app.dispatch_app_action("open_search_result", {"document_slug": result.title}, source="model_tool")
            self.assertEqual(refused.status, "failed")
            self.assertIn("older document version", refused.message)
            self.assertEqual(pane.active_document.slug, CURRENT_DRAFT_SLUG)

    async def test_restored_results_rebind_open_and_basket_actions_to_stored_locations(self):
        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test(size=(150, 80)) as pilot:
            await pilot.pause()
            slugs = [s for s in app._document_id_by_slug if DOCUMENT_FIXTURES.get(s) and DOCUMENT_FIXTURES[s].document_type == "memo"][:2]
            self.assertEqual(len(slugs), 2)
            workflow = app.query_one(WorkflowPane)
            from exegesis_textual.services.notebook_state import decode, encode
            saved_results = [
                replace(self.result(app, slugs[0]), document_slug=slugs[1]),
                replace(self.result(app, slugs[1]), document_slug="old-memo-tab"),
            ]
            workflow.active_chat.history_entries.append(decode(encode(HistorySearchEntry("QA", saved_results))))
            workflow._render_chat(workflow.active_chat.slug)
            await pilot.pause()
            await self.click(app, pilot, "#search-result-1")
            from exegesis_textual.panes.document_pane import DocumentPane
            document = app.query_one(DocumentPane)
            self.assertEqual(document.active_document.slug, slugs[0])
            self.assertEqual(document.selected_text, DOCUMENT_FIXTURES[slugs[0]].content[:5])
            await self.click(app, pilot, "#search-result-excerpt-1")
            self.assertEqual(len(app._engine_adapter.state.basket.items), 1)
            self.assertEqual(app._engine_adapter.state.basket.items[0].item_type, "excerpt")
            self.assertEqual(app._engine_adapter.state.basket.items[0].payload["selected_text"], DOCUMENT_FIXTURES[slugs[0]].content[:25].strip())
            await self.click(app, pilot, "#search-result-add-1")
            self.assertEqual(len(app._engine_adapter.state.basket.items), 2)
            await self.click(app, pilot, "#search-add-all-excerpts")
            await self.click(app, pilot, "#search-add-all-documents")
            items = app._engine_adapter.state.basket.items
            self.assertEqual(len(items), 4)
            self.assertEqual(sorted(item.item_type for item in items), ["document", "document", "excerpt", "excerpt"])
            ids = {item.id for item in items}
            await self.click(app, pilot, "#search-add-all-excerpts")
            await self.click(app, pilot, "#search-add-all-documents")
            self.assertEqual({item.id for item in app._engine_adapter.state.basket.items}, ids)
            self.assertEqual(len(app._engine_adapter.service._project_store.db.get_manual_basket_snapshot()["items"]), 4)
            app._engine_adapter.service._project_store.write_document(app._document_id_by_slug[slugs[1]], "Changed source version")
            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                await self.click(app, pilot, "#search-add-all-documents")
                self.assertEqual(dispatch.call_count, 0)
            self.assertEqual({item.id for item in app._engine_adapter.state.basket.items}, ids)

    async def test_current_result_without_a_range_clears_prior_highlight_and_refuses_excerpt(self):
        from exegesis_textual.panes.document_pane import DocumentPane
        from exegesis_textual.services.notebook_state import decode, encode

        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test(size=(150, 80)) as pilot:
            await pilot.pause()
            slug = next(slug for slug in app._document_id_by_slug if DOCUMENT_FIXTURES[slug].document_type == "memo")
            anchored = self.result(app, slug)
            no_range = replace(anchored, match_range=None, matches=())
            workflow = app.query_one(WorkflowPane)
            document = app.query_one(DocumentPane)

            for route in ("button", "model_tool"):
                with self.subTest(route=route):
                    await document.open_document_with_selection(slug, anchored.matches[0].match_range, focus=False)
                    await pilot.pause()
                    self.assertTrue(document.selected_text)
                    workflow.active_chat.history_entries[:] = [decode(encode(HistorySearchEntry("Current source", [no_range])))]
                    workflow._render_chat(workflow.active_chat.slug)
                    await pilot.pause()
                    if route == "button":
                        with patch.object(app, "_set_status", wraps=app._set_status) as status:
                            await self.click(app, pilot, "#search-result-1")
                        status.assert_any_call(f"Opened search result: {no_range.title}.")
                    else:
                        opened = await app.dispatch_app_action(
                            "open_search_result", {"document_slug": no_range.location, "start": 1, "end": 4},
                            source="model_tool",
                        )
                        self.assertEqual(opened.status, "completed")
                    self.assertEqual(document.active_document.slug, slug)
                    self.assertEqual(document.selected_text, "")

            self.assertTrue(app.query_one("#search-result-excerpt-1").disabled)
            await self.click(app, pilot, "#search-add-all-excerpts")
            self.assertFalse(app._engine_adapter.state.basket.items)
            await self.click(app, pilot, "#search-result-add-1")
            self.assertEqual([item.item_type for item in app._engine_adapter.state.basket.items], ["document"])

    async def test_bulk_document_preserves_long_canonical_body_beyond_short_excerpt(self):
        import copy
        import dataclasses
        import hashlib
        from textual.document._document import Selection
        from exegesis_textual.panes.basket_pane import BasketPane
        from exegesis_textual.panes.document_pane import DocumentPane

        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test(size=(150, 80)) as pilot:
            await pilot.pause()
            # Fixed existing synthetic source; this is a whole-source admission
            # contract, independent of any native semantic ranking or projection.
            slug = "project-compaction-filler-1"
            source_id = app._document_id_by_slug[slug]
            store = app._engine_adapter.service._project_store
            history = store.get_document_history(source_id, limit=1)[0]
            body = history["content"]
            self.assertEqual(body, DOCUMENT_FIXTURES[slug].content)
            result = self.result(app, slug)
            self.assertEqual(result.source_version_id, history["version_id"])
            self.assertEqual(result.snippet, body[:25])
            self.assertGreater(len(body), len(result.snippet) + 1000)
            self.assertEqual(result.matches[0].excerpt_range, (0, 25))
            workflow, pane = app.query_one(WorkflowPane), app.query_one(DocumentPane)
            editor = pane._editor_for_slug(pane.active_document.slug)
            original_text = editor.text
            self.assertTrue(original_text.splitlines()[0])
            editor.selection = Selection((0, 0), (0, min(8, len(original_text.splitlines()[0]))))
            active, tabs, selection = pane.active_document.slug, tuple(pane._open_tabs), pane.current_selection_snapshot()
            self.assertNotEqual(active, slug)
            self.assertIsNotNone(selection)
            self.assertTrue(selection.selected_text)
            self.assertNotEqual(selection.selected_text, body[:25].strip())
            entry = HistorySearchEntry("long-source admission contract", [result])
            workflow.active_chat.history_entries.append(entry)
            workflow._render_chat(workflow.active_chat.slug)
            await pilot.pause()
            self.assertFalse(app._engine_adapter.state.basket.items)
            await self.click(app, pilot, "#search-add-all-excerpts")
            self.assertEqual(pane.current_selection_snapshot(), selection)
            self.assertEqual(editor.text, original_text)
            saved_excerpt = copy.deepcopy(dataclasses.asdict(app._engine_adapter.state.basket.items[0]))
            self.assertEqual(saved_excerpt["id"], f"excerpt:{source_id}:0-25")
            self.assertEqual(saved_excerpt["payload"]["selected_text"], body[:25].strip())
            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch, \
                 patch.object(pane, "open_document", wraps=pane.open_document) as opened, \
                 patch.object(pane, "open_document_with_selection", wraps=pane.open_document_with_selection) as selected:
                await self.click(app, pilot, "#search-add-all-documents")
                dispatch.assert_awaited_once_with("add_document_to_basket", {"document": slug}, source="button", confirmed=True)
                opened.assert_not_called()
                selected.assert_not_called()
            items = {value.id: value for value in app._engine_adapter.state.basket.items}
            self.assertEqual(set(items), {saved_excerpt["id"], f"document:{source_id}"})
            document = items[f"document:{source_id}"]
            self.assertEqual(document.item_type, "document")
            self.assertEqual(document.payload["document_id"], source_id)
            self.assertEqual(document.payload["source_document_slug"], slug)
            self.assertEqual(document.payload["document_type"], "memo")
            self.assertEqual(document.payload["content"], body)
            self.assertEqual(hashlib.sha256(document.payload["content"].encode()).hexdigest(), hashlib.sha256(body.encode()).hexdigest())
            self.assertTrue(all(key not in document.payload for key in ("selected_text", "start", "end")))
            self.assertEqual(dataclasses.asdict(items[saved_excerpt["id"]]), saved_excerpt)
            self.assertEqual(set(app.query_one(BasketPane).entries), set(items))
            self.assertEqual((pane.active_document.slug, tuple(pane._open_tabs), pane.current_selection_snapshot()), (active, tabs, selection))
            self.assertEqual(editor.text, original_text)
            self.assertEqual(store.get_document_history(source_id, limit=1)[0], history)
            saved = copy.deepcopy([dataclasses.asdict(value) for value in app._engine_adapter.state.basket.items])
            self.assertEqual(store.db.get_manual_basket_snapshot()["items"], saved)
            await self.click(app, pilot, "#search-add-all-documents")
            self.assertEqual(pane.current_selection_snapshot(), selection)
            self.assertEqual(editor.text, original_text)
            self.assertEqual([dataclasses.asdict(value) for value in app._engine_adapter.state.basket.items], saved)
            self.assertEqual(store.db.get_manual_basket_snapshot()["items"], saved)

    async def test_mixed_transcript_bulk_is_denied_before_any_admission(self):
        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test(size=(150, 80)) as pilot:
            await pilot.pause()
            memo = next(s for s in app._document_id_by_slug if DOCUMENT_FIXTURES.get(s) and DOCUMENT_FIXTURES[s].document_type == "memo")
            transcript = next(s for s in app._document_id_by_slug if DOCUMENT_FIXTURES.get(s) and DOCUMENT_FIXTURES[s].is_transcript)
            workflow = app.query_one(WorkflowPane)
            workflow.active_chat.history_entries.append(HistorySearchEntry("QA", [self.result(app, memo), self.result(app, transcript)]))
            workflow._render_chat(workflow.active_chat.slug)
            await pilot.pause()
            store = app._engine_adapter.service._project_store
            snapshot = store.db.get_manual_basket_snapshot()
            for selector in ("#search-add-all-excerpts", "#search-add-all-documents"):
                with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                    await self.click(app, pilot, selector)
                    self.assertEqual(dispatch.call_count, 0)
                self.assertIsInstance(app.screen, TranscriptWarningModal)
                self.assertIn("Operation denied: Transcript", str(app.screen.query_one("#transcript-warning-text", Static).render()))
                self.assertFalse(app._engine_adapter.state.basket.items)
                self.assertEqual(store.db.get_manual_basket_snapshot(), snapshot)
                await pilot.click("#transcript-warning-dismiss")
                await pilot.pause()
