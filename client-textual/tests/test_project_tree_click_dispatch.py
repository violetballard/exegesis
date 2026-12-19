import unittest
from unittest.mock import patch

from textual.app import App

from exegesis_textual.panes.project_pane import ProjectBrowserTree


class TreeProbe(App):
    def __init__(self):
        super().__init__()
        self.selected = []
        self.double_selected = []

    def compose(self):
        yield ProjectBrowserTree()

    def on_tree_node_selected(self, event):
        self.selected.append(event.node.data.slug)

    def on_project_browser_tree_double_selected(self, event):
        self.double_selected.append(event.info.slug)


class ProjectTreeClickDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def click(self, pilot, tree, node, **kwargs):
        tree.scroll_to_node(node, animate=False)
        await pilot.pause()
        self.assertIs(tree.get_node_at_line(node.line), node)
        offset = (tree.content_region.x - tree.region.x + 12,
                  tree.content_region.y - tree.region.y + node.line - int(tree.scroll_offset.y))
        self.assertTrue(await pilot.click(tree, offset=offset, **kwargs))
        await pilot.pause()

    async def test_single_click_selects_once_without_inherited_default(self):
        app = TreeProbe()
        async with app.run_test(size=(100, 40)) as pilot:
            tree = app.query_one(ProjectBrowserTree)
            with patch.object(tree, "action_select_cursor", wraps=tree.action_select_cursor) as default:
                await self.click(pilot, tree, tree._entry_nodes["project-demo-essay"])
                self.assertEqual(app.selected, ["project-demo-essay"])
                default.assert_not_called()

    async def test_double_click_has_one_selection_and_one_double_action(self):
        app = TreeProbe()
        async with app.run_test(size=(100, 40)) as pilot:
            tree = app.query_one(ProjectBrowserTree)
            await self.click(pilot, tree, tree._entry_nodes["project-demo-essay"], times=2)
            self.assertEqual(app.selected, ["project-demo-essay"])
            self.assertEqual(app.double_selected, ["project-demo-essay"])

    async def test_folder_click_and_following_select_each_toggle_once(self):
        app = TreeProbe()
        async with app.run_test(size=(100, 40)) as pilot:
            tree = app.query_one(ProjectBrowserTree)
            folder = tree._folder_nodes[("Memos", "fieldwork")]
            self.assertTrue(folder.is_expanded)
            await self.click(pilot, tree, folder)
            self.assertFalse(folder.is_expanded)
            await tree.run_action("select_cursor")
            self.assertTrue(folder.is_expanded)
            self.assertEqual(app.selected, [])

    async def test_shift_click_marks_without_open_selection(self):
        app = TreeProbe()
        async with app.run_test(size=(100, 40)) as pilot:
            tree = app.query_one(ProjectBrowserTree)
            await self.click(pilot, tree, tree._entry_nodes["project-demo-essay"], shift=True)
            self.assertEqual(app.selected, [])

    async def test_select_action_still_selects_once(self):
        app = TreeProbe()
        async with app.run_test(size=(100, 40)) as pilot:
            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._entry_nodes["project-demo-essay"], animate=False)
            await tree.run_action("select_cursor")
            await pilot.pause()
            self.assertEqual(app.selected, ["project-demo-essay"])
