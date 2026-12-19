import unittest

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Button, Static

from exegesis_textual.layout.modals import NewProjectFolderModal
from exegesis_textual.widgets import SystemClipboardInput


class FolderModalHost(App):
    BINDINGS = [Binding("escape", "global_escape", "Global Escape", priority=True)]

    def __init__(self):
        super().__init__()
        self.results = []
        self.global_escape_calls = 0

    def compose(self) -> ComposeResult:
        yield Static("Disposable folder modal host")

    def action_global_escape(self):
        self.global_escape_calls += 1


class ProjectFolderModalTests(unittest.IsolatedAsyncioTestCase):
    async def test_escape_cancels_from_each_control_without_priority_host_action(self):
        for tabs, control_id in ((0, "project-folder-input"), (1, "project-folder-create"), (2, "project-folder-cancel")):
            with self.subTest(control_id=control_id):
                app = FolderModalHost()
                async with app.run_test(size=(100, 40)) as pilot:
                    workspace = app.screen
                    modal = NewProjectFolderModal("Memos")
                    await app.push_screen(modal, app.results.append)
                    await pilot.pause()
                    await pilot.press(*"qa_cancelled_folder")
                    for _ in range(tabs):
                        await pilot.press("tab")
                    self.assertEqual(app.focused.id, control_id)
                    self.assertEqual(modal.query_one("#project-folder-input", SystemClipboardInput).value, "qa_cancelled_folder")
                    await pilot.press("escape")
                    await pilot.pause()
                    self.assertIs(app.screen, workspace)
                    self.assertEqual(app.results, [None])
                    self.assertEqual(app.global_escape_calls, 0)

    async def test_cancel_button_keeps_the_same_none_result(self):
        app = FolderModalHost()
        async with app.run_test(size=(100, 40)) as pilot:
            workspace = app.screen
            modal = NewProjectFolderModal("Memos")
            await app.push_screen(modal, app.results.append)
            await pilot.pause()
            await pilot.press(*"qa_cancelled_folder")
            self.assertTrue(await pilot.click(modal.query_one("#project-folder-cancel", Button)))
            await pilot.pause()
            self.assertIs(app.screen, workspace)
            self.assertEqual(app.results, [None])
            self.assertEqual(app.global_escape_calls, 0)

    async def test_enter_submission_still_works_from_input_and_create_button(self):
        for tabs in (0, 1):
            with self.subTest(tabs=tabs):
                app = FolderModalHost()
                async with app.run_test(size=(100, 40)) as pilot:
                    workspace = app.screen
                    modal = NewProjectFolderModal("Memos")
                    await app.push_screen(modal, app.results.append)
                    await pilot.pause()
                    await pilot.press(*"qa_kept_folder")
                    if tabs:
                        await pilot.press("tab")
                    await pilot.press("enter")
                    await pilot.pause()
                    self.assertIs(app.screen, workspace)
                    self.assertEqual(app.results, ["qa_kept_folder"])
                    self.assertEqual(app.global_escape_calls, 0)
