import unittest

from textual.app import App

from exegesis_textual.panes.project_browser_marks import (
    ClickDeduplicator,
    EntryMarks,
    project_browser_click_route,
)
from exegesis_textual.panes.project_pane import ProjectBrowserTree


class ProjectBrowserClickRouteTests(unittest.TestCase):
    def test_document_rows_extend_open_or_select(self):
        for kind in ("entry", "trash_entry"):
            self.assertEqual(project_browser_click_route(kind, shift=True, chain=1), "extend_marks")
            self.assertEqual(project_browser_click_route(kind, shift=True, chain=2), "extend_marks")
            self.assertEqual(project_browser_click_route(kind, shift=False, chain=2), "open")
            self.assertEqual(project_browser_click_route(kind, shift=False, chain=1), "select")

    def test_container_rows_toggle_for_every_click(self):
        for kind in ("section", "folder", "trash_category", "trash_folder"):
            for shift in (False, True):
                for chain in (1, 2, 3):
                    self.assertEqual(project_browser_click_route(kind, shift=shift, chain=chain), "toggle_container")

    def test_other_rows_are_left_to_the_tree(self):
        for kind in (None, "root", ""):
            self.assertIsNone(project_browser_click_route(kind, shift=False, chain=1))
            self.assertIsNone(project_browser_click_route(kind, shift=True, chain=2))


class ClickDeduplicatorTests(unittest.TestCase):
    def test_same_signature_inside_the_window_is_a_duplicate(self):
        clicks = ClickDeduplicator()
        signature = (4, False, False, False, 1, 1)
        self.assertFalse(clicks.is_duplicate(signature, 10.0))
        self.assertTrue(clicks.is_duplicate(signature, 10.01))

    def test_late_earlier_or_different_clicks_are_not_duplicates(self):
        clicks = ClickDeduplicator()
        signature = (4, False, False, False, 1, 1)
        clicks.is_duplicate(signature, 10.0)
        self.assertFalse(clicks.is_duplicate(signature, 10.03))
        self.assertFalse(clicks.is_duplicate(signature, 10.0))
        self.assertFalse(clicks.is_duplicate(signature, 9.99))
        self.assertFalse(clicks.is_duplicate((5, False, False, False, 1, 1), 9.995))

    def test_reset_forgets_the_last_click(self):
        clicks = ClickDeduplicator()
        signature = (4, True, False, False, 1, 1)
        clicks.is_duplicate(signature, 3.0)
        clicks.reset()
        self.assertFalse(clicks.is_duplicate(signature, 3.001))


class EntryMarksTests(unittest.TestCase):
    def test_toggle_reports_the_previous_count(self):
        marks = EntryMarks()
        self.assertEqual(marks.toggle("a"), 0)
        self.assertEqual(marks.toggle("b"), 1)
        self.assertEqual(marks.slugs, {"a", "b"})
        self.assertEqual(marks.toggle("a"), 2)
        self.assertEqual(marks.slugs, {"b"})

    def test_toggle_from_anchor_marks_the_anchor_too(self):
        marks = EntryMarks()
        self.assertEqual(marks.toggle_from_anchor("a", "b"), 0)
        self.assertEqual(marks.slugs, {"a", "b"})
        self.assertEqual(marks.toggle_from_anchor("a", "b"), 2)
        self.assertEqual(marks.slugs, {"a"})

    def test_a_shrunk_multi_selection_collapses_into_the_anchor(self):
        marks = EntryMarks()
        marks.toggle("a")
        previous = marks.toggle("b")
        self.assertIsNone(marks.collapse_single(previous_count=previous))
        previous = marks.toggle("a")
        self.assertEqual(marks.collapse_single(previous_count=previous), "b")
        self.assertEqual(marks.slugs, set())
        self.assertEqual(marks.anchor_slug, "b")

    def test_a_single_first_mark_does_not_collapse(self):
        marks = EntryMarks()
        previous = marks.toggle("a")
        self.assertIsNone(marks.collapse_single(previous_count=previous))
        self.assertEqual(marks.slugs, {"a"})
        self.assertIsNone(marks.anchor_slug)

    def test_reset_clears_marks_and_anchor_in_place(self):
        marks = EntryMarks()
        slugs = marks.slugs
        marks.toggle("a")
        marks.anchor_slug = "a"
        marks.reset()
        self.assertIs(marks.slugs, slugs)
        self.assertEqual(slugs, set())
        self.assertIsNone(marks.anchor_slug)


class TreeProbe(App):
    def compose(self):
        yield ProjectBrowserTree()


class ProjectBrowserTreeMarkStateTests(unittest.IsolatedAsyncioTestCase):
    async def test_tree_mark_attributes_are_the_live_mark_state(self):
        app = TreeProbe()
        async with app.run_test(size=(100, 40)):
            tree = app.query_one(ProjectBrowserTree)
            tree._normal_click_anchor_slug = "project-demo-essay"
            tree.toggle_marked_entry("project-lit-review")
            self.assertIs(tree._marked_slugs, tree._marks.slugs)
            self.assertEqual(tree._marked_slugs, {"project-lit-review"})
            self.assertEqual(tree._marks.anchor_slug, "project-demo-essay")
            self.assertTrue(tree._entry_nodes["project-lit-review"].label.plain.startswith("[*] "))
            tree.toggle_marked_entry("not-a-slug")
            tree.mark_entry("project-demo-essay")
            self.assertEqual(tree._marked_slugs, {"project-lit-review", "project-demo-essay"})
            tree.clear_marked_entries({"project-lit-review"})
            self.assertEqual(tree._marked_slugs, {"project-demo-essay"})
            self.assertFalse(tree._entry_nodes["project-lit-review"].label.plain.startswith("[*] "))
            tree.reset_entries(())
            self.assertEqual(tree._marked_slugs, set())
            self.assertIsNone(tree._normal_click_anchor_slug)
            self.assertIsNone(tree._clicks.signature)


if __name__ == "__main__":
    unittest.main()
