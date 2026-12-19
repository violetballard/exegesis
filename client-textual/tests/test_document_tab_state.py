from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from textual.app import App
from textual.widgets import Input, TabbedContent, TabPane, TextArea

from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG, DOCUMENT_FIXTURES, DocumentPane, DocumentTabs, PendingRewritePreview


class TabStateApp(App):
    def compose(self):
        yield DocumentPane()


class TabFocusApp(TabStateApp):
    def compose(self):
        yield from super().compose()
        yield Input(id="qa-composer")


class IsolatedRegistryApp(App):
    def __init__(self, registry):
        super().__init__()
        self.registry = registry

    def compose(self):
        yield DocumentPane(registry=self.registry)


class DocumentPaneRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_pane_reads_and_writes_only_its_supplied_registry(self):
        shared_before = {slug: replace(fixture) for slug, fixture in DOCUMENT_FIXTURES.items()}
        anchor = replace(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG], content="Isolated anchor.\n")
        memo = replace(anchor, slug="qa-isolated-memo", title="Isolated memo", content="Isolated memo.\n", closable=True)
        registry = {CURRENT_DRAFT_SLUG: anchor, memo.slug: memo}
        app = IsolatedRegistryApp(registry)
        async with app.run_test(size=(120, 52)) as pilot:
            pane = app.query_one(DocumentPane)
            self.assertIs(pane.active_document, anchor)
            await pane.open_document(memo.slug, focus=False)
            await pilot.pause()
            self.assertEqual(pane.active_document.slug, memo.slug)
            pane.rename_document(memo.slug, "Renamed memo")
            self.assertEqual(memo.title, "Renamed memo")
            await pane.open_readonly_snapshot(
                slug="qa-isolated-snapshot",
                title="Snapshot",
                content="Snapshot text.\n",
                document_type="memo",
                status="trashed",
                focus=False,
            )
            await pilot.pause()
            self.assertIn("qa-isolated-snapshot", registry)
            self.assertTrue(await pane.remove_document("qa-isolated-snapshot"))
            self.assertNotIn("qa-isolated-snapshot", registry)
            pane.clear_document_contents()
            self.assertEqual({fixture.content for fixture in registry.values()}, {""})
        self.assertEqual(DOCUMENT_FIXTURES, shared_before)

    async def test_pane_defaults_to_the_shared_registry(self):
        anchor = replace(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG], content="Shared anchor.\n")
        with patch.dict(DOCUMENT_FIXTURES, {CURRENT_DRAFT_SLUG: anchor}):
            app = TabStateApp()
            async with app.run_test(size=(120, 52)):
                pane = app.query_one(DocumentPane)
                self.assertIs(pane.active_document, anchor)
                pane.clear_document_contents()
                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, "")


class DocumentTabStateTests(unittest.IsolatedAsyncioTestCase):
    def test_late_tab_focus_after_screen_teardown_does_not_read_focus(self):
        class ClosedApp:
            screen_stack = []
            @property
            def focused(self):
                raise AssertionError("No focus read after final screen teardown")
        event = Mock()
        DocumentTabs._on_tab_pane_focused(SimpleNamespace(app=ClosedApp()), event)
        event.stop.assert_called_once()
        event.prevent_default.assert_called_once()

    async def test_apply_with_two_tabs_preserves_target_and_ignores_delayed_other_tab_focus(self):
        for delayed in (False, True):
            with self.subTest(delayed_focus=delayed), self.fixtures():
                app = TabFocusApp()
                async with app.run_test(size=(120, 52)) as pilot:
                    pane = app.query_one(DocumentPane)
                    await pane.open_document("qa-tab-memo", focus=False)
                    await pane.open_document(CURRENT_DRAFT_SLUG, focus=False)
                    await pilot.pause()
                    tabs = pane.query_one(TabbedContent)
                    composer = app.query_one("#qa-composer", Input)
                    composer.focus()
                    pane.show_pending_rewrite(PendingRewritePreview("draft-qa", CURRENT_DRAFT_SLUG, (0, 6), "Anchor", "Improved", "Revise", "main"))
                    await pilot.pause()
                    pane.apply_pending_rewrite("draft-qa", focus_selection=False)
                    composer.focus()
                    if delayed:
                        # Reproduce a queued framework focus signal, not a new
                        # user navigation or a model request to open a document.
                        tabs.post_message(TabPane.Focused(tabs.get_pane("qa-tab-memo")))
                    await pilot.pause()
                    self.assertEqual(tabs.active, CURRENT_DRAFT_SLUG)
                    self.assertEqual(pane.active_document.slug, CURRENT_DRAFT_SLUG)
                    self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, "Improved text.\n")
                    self.assertEqual(DOCUMENT_FIXTURES["qa-tab-memo"].content, "Memo baseline.\n")
                    self.assertIs(app.focused, composer)

    def fixtures(self):
        anchor = replace(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG], content="Anchor text.\n")
        memo = replace(anchor, slug="qa-tab-memo", title="Tab memo", content="Memo baseline.\n", closable=True)
        return patch.dict(DOCUMENT_FIXTURES, {CURRENT_DRAFT_SLUG: anchor, memo.slug: memo})

    async def prepare_edit(self, app, pilot):
        pane = app.query_one(DocumentPane)
        await pane.open_document("qa-tab-memo")
        await pilot.pause()
        editor = pane.query_one("#document-editor-qa-tab-memo", TextArea)
        self.assertTrue(await pilot.click(editor))
        await pilot.press("ctrl+home", "end", *" Added.", "shift+left", "shift+left", "shift+left")
        await pilot.pause()
        self.assertEqual(editor.text, "Memo baseline. Added.\n")
        self.assertTrue(editor.history.undo_stack)
        return pane, editor

    async def test_tab_roundtrip_preserves_selection_and_undo_history(self):
        with self.fixtures():
            app = TabStateApp()
            async with app.run_test(size=(120, 52)) as pilot:
                pane, editor = await self.prepare_edit(app, pilot)
                selection, undo = editor.selection, list(editor.history.undo_stack)
                tabs = pane.query_one(TabbedContent)
                self.assertTrue(await pilot.click(tabs.get_tab(CURRENT_DRAFT_SLUG)))
                await pilot.pause()
                self.assertEqual(pane.active_document.slug, CURRENT_DRAFT_SLUG)
                self.assertTrue(await pilot.click(tabs.get_tab("qa-tab-memo")))
                await pilot.pause()
                self.assertEqual(pane.active_document.slug, "qa-tab-memo")
                self.assertEqual(editor.text, "Memo baseline. Added.\n")
                self.assertEqual((editor.selection, editor.history.undo_stack), (selection, undo))

    async def test_reopening_existing_tab_preserves_selection_and_undo_history(self):
        with self.fixtures():
            app = TabStateApp()
            async with app.run_test(size=(120, 52)) as pilot:
                pane, editor = await self.prepare_edit(app, pilot)
                selection, undo = editor.selection, list(editor.history.undo_stack)
                await pane.open_document("qa-tab-memo")
                await pilot.pause()
                self.assertEqual((editor.selection, editor.history.undo_stack), (selection, undo))

    async def test_changed_fixture_still_reloads_and_clears_stale_undo(self):
        with self.fixtures():
            app = TabStateApp()
            async with app.run_test(size=(120, 52)) as pilot:
                pane, editor = await self.prepare_edit(app, pilot)
                DOCUMENT_FIXTURES["qa-tab-memo"].content = "Replacement text.\n"
                pane._apply_editor_state("qa-tab-memo")
                await pilot.pause()
                self.assertEqual(editor.text, "Replacement text.\n")
                self.assertFalse(editor.history.undo_stack)

    async def test_clicking_document_tabs_focuses_the_selected_editor_for_typing(self):
        with self.fixtures():
            app = TabStateApp()
            async with app.run_test(size=(120, 52)) as pilot:
                pane, memo = await self.prepare_edit(app, pilot)
                memo_before = memo.text
                tabs = pane.query_one(TabbedContent)
                self.assertTrue(await pilot.click(tabs.get_tab(CURRENT_DRAFT_SLUG)))
                await pilot.pause()
                draft = pane.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}", TextArea)
                self.assertIs(app.focused, draft)
                await pilot.press(*"Draft marker.", "enter")
                await pilot.pause()
                self.assertEqual((draft.text, memo.text), ("Draft marker.\nAnchor text.\n", memo_before))
                self.assertTrue(await pilot.click(tabs.get_tab("qa-tab-memo")))
                await pilot.pause()
                self.assertIs(app.focused, memo)
                await pilot.press("X")
                await pilot.pause()
                self.assertEqual((draft.text, memo.text), ("Draft marker.\nAnchor text.\n", "Memo baseline. AddX\n"))

    async def test_programmatic_document_switch_preserves_composer_focus(self):
        with self.fixtures():
            app = TabFocusApp()
            async with app.run_test(size=(120, 52)) as pilot:
                pane, memo = await self.prepare_edit(app, pilot)
                memo_before = memo.text
                composer = app.query_one("#qa-composer", Input)
                self.assertTrue(await pilot.click(composer))
                await pane.open_document(CURRENT_DRAFT_SLUG, focus=False)
                await pilot.pause()
                self.assertIs(app.focused, composer)
                await pilot.press(*"Notebook marker.")
                await pilot.pause()
                self.assertEqual(composer.value, "Notebook marker.")
                self.assertEqual(memo.text, memo_before)
                self.assertEqual(pane.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}", TextArea).text, "Anchor text.\n")

    async def test_draft_undo_redo_after_tab_roundtrip_leaves_memo_history_unchanged(self):
        with self.fixtures():
            app = TabStateApp()
            async with app.run_test(size=(120, 52)) as pilot:
                pane = app.query_one(DocumentPane)
                await pane.open_document("qa-tab-memo")
                await pilot.pause()
                memo = pane.query_one("#document-editor-qa-tab-memo", TextArea)
                await pilot.press(*"Memo marker.", "enter")
                await pilot.pause()
                memo_before = memo.text
                memo_history = (list(memo.history.undo_stack), list(memo.history.redo_stack))
                tabs = pane.query_one(TabbedContent)
                self.assertTrue(await pilot.click(tabs.get_tab(CURRENT_DRAFT_SLUG)))
                await pilot.pause()
                draft = pane.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}", TextArea)
                await pilot.press(*"Draft marker.", "enter")
                await pilot.pause()
                self.assertEqual(draft.text, "Draft marker.\nAnchor text.\n")
                for target in ("qa-tab-memo", CURRENT_DRAFT_SLUG):
                    self.assertTrue(await pilot.click(tabs.get_tab(target)))
                    await pilot.pause()
                self.assertIs(app.focused, draft)
                with patch.object(draft, "action_undo", wraps=draft.action_undo) as undo, patch.object(draft, "action_redo", wraps=draft.action_redo) as redo:
                    await pilot.press("ctrl+z")
                    await pilot.pause()
                    self.assertEqual(draft.text, "Draft marker.Anchor text.\n")
                    self.assertEqual((draft.selection.start, draft.selection.end), ((0, 13), (0, 13)))
                    self.assertEqual((memo.text, memo.history.undo_stack, memo.history.redo_stack), (memo_before, *memo_history))
                    await pilot.press("ctrl+y")
                    await pilot.pause()
                    self.assertEqual(draft.text, "Draft marker.\nAnchor text.\n")
                    self.assertEqual((draft.selection.start, draft.selection.end), ((1, 0), (1, 0)))
                    self.assertEqual((undo.call_count, redo.call_count), (1, 1))
                    self.assertEqual((memo.text, memo.history.undo_stack, memo.history.redo_stack), (memo_before, *memo_history))

    async def test_memo_undo_redo_after_tab_roundtrip_leaves_draft_history_unchanged(self):
        with self.fixtures():
            app = TabStateApp()
            async with app.run_test(size=(120, 52)) as pilot:
                pane = app.query_one(DocumentPane)
                await pane.open_document("qa-tab-memo")
                await pilot.pause()
                memo = pane.query_one("#document-editor-qa-tab-memo", TextArea)
                await pilot.press(*"Memo marker.", "enter")
                await pilot.pause()
                tabs = pane.query_one(TabbedContent)
                self.assertTrue(await pilot.click(tabs.get_tab(CURRENT_DRAFT_SLUG)))
                await pilot.pause()
                draft = pane.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}", TextArea)
                await pilot.press(*"Draft marker.", "enter")
                await pilot.pause()
                draft_before, draft_selection = draft.text, draft.selection
                draft_history = (list(draft.history.undo_stack), list(draft.history.redo_stack))
                for target in ("qa-tab-memo", CURRENT_DRAFT_SLUG, "qa-tab-memo"):
                    self.assertTrue(await pilot.click(tabs.get_tab(target)))
                    await pilot.pause()
                self.assertIs(app.focused, memo)
                with patch.object(memo, "action_undo", wraps=memo.action_undo) as undo, patch.object(memo, "action_redo", wraps=memo.action_redo) as redo:
                    for key, expected, endpoint in (("ctrl+z", "Memo marker.Memo baseline.\n", (0, 12)),
                                                     ("ctrl+y", "Memo marker.\nMemo baseline.\n", (1, 0))):
                        await pilot.press(key)
                        await pilot.pause()
                        self.assertEqual(memo.text, expected)
                        self.assertEqual((memo.selection.start, memo.selection.end), (endpoint, endpoint))
                        self.assertEqual((draft.text, draft.selection, draft.history.undo_stack, draft.history.redo_stack),
                                         (draft_before, draft_selection, *draft_history))
                    self.assertEqual((undo.call_count, redo.call_count), (1, 1))
