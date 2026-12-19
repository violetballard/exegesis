from __future__ import annotations

import unittest

from textual.app import App
from textual.binding import Binding
from textual.widgets import Button, Input, Static

from exegesis_textual.layout.modals import DuplicateDocumentModal
from exegesis_textual.layout.styles import SHELL_CSS


class DuplicateModalTests(unittest.IsolatedAsyncioTestCase):
    class ModalApp(App):
        CSS = SHELL_CSS

    async def test_escape_cancels_single_conflict_from_input_or_buttons_without_global_reject(self):
        class ShortcutApp(self.ModalApp):
            BINDINGS = [Binding("escape", "reject_proposal", "Reject")]
            rejected = False

            def action_reject_proposal(self):
                self.rejected = True

        app = ShortcutApp()
        results = []
        async with app.run_test(size=(140, 50)) as pilot:
            for selector in ("#duplicate-rename-input", "#duplicate-replace", "#duplicate-rename", "#duplicate-cancel"):
                modal = DuplicateDocumentModal("memo.md", "memos/memo.md")
                await app.push_screen(modal, callback=results.append)
                await pilot.pause()
                modal.query_one(selector).focus()
                await pilot.press("escape")
                await pilot.pause()
                self.assertEqual(len(app.screen_stack), 1)
                self.assertIsNone(results[-1])
                self.assertFalse(app.rejected)

    async def test_escape_cancels_multi_file_batch_instead_of_skipping(self):
        app = self.ModalApp()
        results = []
        async with app.run_test(size=(140, 50)) as pilot:
            modal = DuplicateDocumentModal("memo.md", "memos/memo.md", cancel_label="Skip", cancel_result=("skip", None),
                cancel_import_label="Cancel", cancel_import_result=("cancel_import", None))
            await app.push_screen(modal, callback=results.append)
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(results, [("cancel_import", None)])

    async def test_single_conflict_has_neutral_cancel_and_balanced_field_spacing(self):
        app = self.ModalApp()
        results = []
        async with app.run_test(size=(140, 50)) as pilot:
            modal = DuplicateDocumentModal("memo.md", "memos/memo.md", cancel_result=("cancel", None))
            await app.push_screen(modal, callback=results.append)
            await pilot.pause()
            details = modal.query_one("#duplicate-document-details", Static)
            field = modal.query_one("#duplicate-rename-input", Input)
            replace = modal.query_one("#duplicate-replace", Button)
            self.assertNotIn("skip", str(details.content))
            self.assertNotIn("import", str(details.content))
            self.assertEqual([b.label.plain for b in modal.query(Button)], ["Replace", "Rename", "Cancel"])
            self.assertEqual(modal.query_one("#duplicate-cancel", Button).variant, "default")
            self.assertEqual(field.region.y - details.region.bottom, 1)
            self.assertEqual(field.region.y - details.region.bottom, replace.region.y - field.region.bottom)
            self.assertTrue(await pilot.click("#duplicate-cancel"))
            await pilot.pause()
            self.assertEqual(results, [("cancel", None)])

    async def test_multi_file_skip_and_cancel_dispatch_distinct_results(self):
        app = self.ModalApp()
        results = []
        async with app.run_test(size=(140, 50)) as pilot:
            for selector, expected in (("#duplicate-cancel", ("skip", None)), ("#duplicate-cancel-import", ("cancel_import", None))):
                modal = DuplicateDocumentModal("memo.md", "memos/memo.md", cancel_label="Skip", cancel_result=("skip", None),
                    replace_all_label="Replace all", replace_all_result=("replace_all", None),
                    skip_all_label="Skip all", skip_all_result=("skip_all", None),
                    cancel_import_label="Cancel", cancel_import_result=("cancel_import", None))
                await app.push_screen(modal, callback=results.append)
                await pilot.pause()
                self.assertIn("or skip.", str(modal.query_one("#duplicate-document-details", Static).content))
                self.assertNotIn("skip this file", str(modal.query_one("#duplicate-document-details", Static).content))
                self.assertEqual(modal.query_one("#duplicate-cancel", Button).label.plain, "Skip")
                self.assertEqual(modal.query_one("#duplicate-cancel-import", Button).variant, "default")
                self.assertTrue(await pilot.click(selector))
                await pilot.pause()
                self.assertEqual(results[-1], expected)
