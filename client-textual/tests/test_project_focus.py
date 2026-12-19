import unittest
from unittest.mock import Mock

from textual.app import App
from textual.geometry import Region
from textual.widgets import Button, Input, Markdown, OptionList, Static

from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.panes.basket_pane import BASKET_DOCUMENTS_LIST_ID, BASKET_EXCERPTS_LIST_ID, BasketEntry, BasketPane
from exegesis_textual.panes.document_pane import DocumentPane
from exegesis_textual.panes.inspector_pane import InspectorPane
from exegesis_textual.panes.project_pane import PROJECT_SECTION_INFO, ProjectBrowserTree, ProjectPane


class ProjectFocusApp(App):
    def __init__(self):
        super().__init__()
        self._save_dirty_documents = Mock(return_value=True)
        self._set_status = Mock()
        self._show_subject = Mock()
        self._show_document_subject = Mock()

    def compose(self):
        yield Input(id="origin")
        yield ProjectPane()
        yield DocumentPane()


class BasketFocusApp(App):
    def __init__(self):
        super().__init__()
        self._save_dirty_documents = Mock(return_value=True)
        self._set_status = Mock()
        self._show_basket_subject = Mock()

    def compose(self):
        yield Input(id="origin")
        yield BasketPane()


class InspectorFocusApp(App):
    from exegesis_textual.layout.styles import SHELL_CSS as CSS

    def __init__(self):
        super().__init__()
        self._save_dirty_documents = Mock(return_value=True)
        self._set_status = Mock()
        self.pressed = []

    def compose(self):
        yield Input(id="origin")
        yield InspectorPane()

    def on_button_pressed(self, event):
        self.pressed.append(event.button.id)


class ProjectFocusTests(unittest.IsolatedAsyncioTestCase):
    async def test_trash_buttons_keep_full_labels_and_edges_as_project_pane_resizes(self):
        from exegesis_textual.layout.styles import SHELL_CSS

        class ProjectLayoutApp(App):
            CSS = SHELL_CSS

            def compose(self):
                yield ProjectPane()

        app = ProjectLayoutApp()
        async with app.run_test(size=(80, 50)) as pilot:
            pane = app.query_one(ProjectPane)
            pane.set_trash_action_mode(True)
            restore = pane.query_one("#project-trash-restore", Button)
            delete = pane.query_one("#project-trash-delete", Button)
            for width in (45, 20, 45):
                pane.styles.width = pane.styles.min_width = width
                await pilot.pause()
                self.assertEqual(restore.region.y != delete.region.y, width == 20)
                for button in (restore, delete):
                    self.assertTrue(button.parent.content_region.contains_region(button.region))
                    self.assertEqual(button.region.height, 1)
                    line, = button.render_lines(Region(0, 0, button.region.width, 1))
                    self.assertTrue(line.text.startswith("\u258c") and line.text.endswith("\u2590"))
                    self.assertIn(button.label.plain, line.text)

    def test_category_inspector_copy_is_user_facing(self):
        descriptions = {
            "Drafts": "Drafts and other writing in this project.",
            "Memos": "Notes and reflections for this project.",
            "Summaries": "Summaries of documents and selected excerpts.",
            "Transcripts": "Interview transcripts and saved chats.",
            "Literature": "Articles and other reference material.",
            "Trash": "Restore items from trash or delete them permanently.",
        }
        self.assertEqual(set(PROJECT_SECTION_INFO), set(descriptions))
        for name, description in descriptions.items():
            with self.subTest(category=name):
                info = PROJECT_SECTION_INFO[name]
                self.assertEqual((info.kind, info.title, info.summary, info.bullets), ("section", name, description, ()))

    async def test_inspector_focus_selects_first_available_button_without_pressing(self):
        for scenario, expected in (("summary", "inspector-save-short-summary"), ("hidden-first", "inspector-save-medium-summary"),
                                   ("disabled-first", "inspector-save-medium-summary"), ("no-summaries", "inspector-document-history"),
                                   ("hidden-section", "inspector-document-history"), ("restore-only", "inspector-restore-chat"),
                                   ("no-buttons", "inspector-pane")):
            with self.subTest(scenario=scenario):
                app = InspectorFocusApp()
                async with app.run_test(size=(80, 60)) as pilot:
                    inspector = app.query_one(InspectorPane)
                    inspector.show_subject("Memo", "Current source", (), "Excerpt text.", selection_type="memo",
                        allow_summary_actions=scenario not in {"no-summaries", "restore-only"})
                    first = inspector.query_one("#inspector-save-short-summary", Button)
                    if scenario == "hidden-first":
                        first.display = False
                    elif scenario == "disabled-first":
                        first.disabled = True
                    elif scenario == "hidden-section":
                        inspector.query_one("#inspector-summary-actions").display = False
                    elif scenario == "restore-only":
                        inspector.query_one("#inspector-document-history", Button).disabled = True
                        inspector.set_restore_chat("saved-chat")
                    elif scenario == "no-buttons":
                        for button in inspector.query(Button):
                            button.disabled = True
                    self.assertTrue(await pilot.click("#origin"))
                    before = (inspector.query_one(Markdown).source, str(inspector.query_one("#inspector-excerpt-text", Static).content),
                              tuple((b.id, b.display, b.disabled) for b in inspector.query(Button)))
                    QualShellApp.action_focus_inspector(app)
                    await pilot.pause()
                    self.assertIs(app.focused, inspector if expected == inspector.id else inspector.query_one(f"#{expected}", Button))
                    self.assertEqual(app.pressed, [])
                    self.assertEqual((inspector.query_one(Markdown).source, str(inspector.query_one("#inspector-excerpt-text", Static).content),
                                      tuple((b.id, b.display, b.disabled) for b in inspector.query(Button))), before)
                    app._save_dirty_documents.assert_called_once_with()

    async def test_inspector_viewport_remains_keyboard_scrollable_without_activating_actions(self):
        app = InspectorFocusApp()
        async with app.run_test(size=(80, 30)) as pilot:
            inspector = app.query_one(InspectorPane)
            inspector.show_subject("Memo", "Current source", (), "\n".join(["Excerpt text."] * 100),
                selection_type="memo", allow_summary_actions=True)
            self.assertTrue(await pilot.click("#origin"))
            before = (inspector.query_one(Markdown).source, str(inspector.query_one("#inspector-excerpt-text", Static).content))
            border = inspector.styles.border_top
            inspector.focus()
            await pilot.pause()
            self.assertIs(app.focused, inspector)
            self.assertTrue(inspector.focusable and inspector.has_focus)
            self.assertNotEqual(inspector.styles.border_top, border)
            await pilot.press("pagedown")
            await pilot.pause()
            self.assertGreater(inspector.scroll_y, 0)
            await pilot.press("home")
            await pilot.pause()
            self.assertEqual(inspector.scroll_y, 0)
            self.assertEqual((inspector.query_one(Markdown).source, str(inspector.query_one("#inspector-excerpt-text", Static).content)), before)
            self.assertEqual(app.pressed, [])
            app._save_dirty_documents.assert_not_called()

    async def test_populated_basket_focus_selects_first_excerpt_or_first_document(self):
        def entry(slug, kind):
            return BasketEntry(slug, kind, slug, slug, None, "memo", "", (), f"Text for {slug}.")
        docs = [entry("first-document", "document"), entry("second-document", "document")]
        excerpts = [entry("first-excerpt", "excerpt"), entry("second-excerpt", "excerpt")]
        for name, entries, list_id, selected in (
            ("documents", docs, BASKET_DOCUMENTS_LIST_ID, docs[0]),
            ("excerpts", excerpts, BASKET_EXCERPTS_LIST_ID, excerpts[0]),
            ("both", [*docs, *excerpts], BASKET_EXCERPTS_LIST_ID, excerpts[0]),
        ):
            with self.subTest(name=name):
                app = BasketFocusApp()
                async with app.run_test(size=(120, 60)) as pilot:
                    basket = app.query_one(BasketPane)
                    for item in entries:
                        basket.add_entry(item)
                    lists = [basket.query_one(f"#{key}", OptionList) for key in (BASKET_EXCERPTS_LIST_ID, BASKET_DOCUMENTS_LIST_ID)]
                    for option_list in lists:
                        if option_list.option_count:
                            option_list.highlighted = option_list.option_count - 1
                    self.assertTrue(await pilot.click("#origin"))
                    before = dict(basket.entries)
                    QualShellApp.action_focus_basket(app)
                    await pilot.pause()
                    self.assertIs(app.focused, basket.query_one(f"#{list_id}", OptionList))
                    self.assertIs(basket.selected_entry(), selected)
                    self.assertEqual(basket.query_one(f"#{list_id}", OptionList).highlighted, 0)
                    self.assertTrue(all(item.highlighted is None for item in lists if item.id != list_id))
                    app._show_basket_subject.assert_called_once_with(selected)
                    self.assertEqual(basket.entries, before)
                    self.assertEqual(sum(item.option_count for item in lists), len(entries))

    async def test_empty_basket_navigation_targets_real_excerpt_list(self):
        app = BasketFocusApp()
        async with app.run_test(size=(120, 60)) as pilot:
            origin, basket = app.query_one("#origin", Input), app.query_one(BasketPane)
            excerpts = basket.query_one(f"#{BASKET_EXCERPTS_LIST_ID}", OptionList)
            documents = basket.query_one(f"#{BASKET_DOCUMENTS_LIST_ID}", OptionList)
            self.assertTrue(await pilot.click(origin))
            self.assertIs(app.focused, origin)
            self.assertFalse(basket.focusable)
            self.assertEqual((basket.entries, excerpts.option_count, documents.option_count), ({}, 0, 0))
            QualShellApp.action_focus_basket(app)
            await pilot.pause()
            self.assertIs(app.focused, excerpts)
            self.assertTrue(excerpts.has_focus and excerpts.focusable)
            self.assertEqual((basket.entries, excerpts.option_count, documents.option_count), ({}, 0, 0))
            self.assertIsNone(excerpts.highlighted)
            self.assertIsNone(documents.highlighted)
            self.assertIsNone(basket.selected_entry())
            app._save_dirty_documents.assert_called_once_with()
            app._show_basket_subject.assert_not_called()

    async def test_project_navigation_targets_real_tree_not_container(self):
        app = ProjectFocusApp()
        async with app.run_test(size=(120, 60)) as pilot:
            origin, tree = app.query_one("#origin", Input), app.query_one(ProjectBrowserTree)
            self.assertTrue(await pilot.click(origin))
            self.assertIs(app.focused, origin)
            self.assertFalse(app.query_one(ProjectPane).focusable)
            self.assertTrue(tree.focusable)
            QualShellApp.action_focus_project(app)
            await pilot.pause()
            self.assertIs(app.focused, tree)
            app._save_dirty_documents.assert_called_once_with()
            app._show_document_subject.assert_called_once_with(app.query_one(DocumentPane).active_document)
            app._show_subject.assert_not_called()
