from __future__ import annotations

import unittest

from textual.app import App
from textual.color import Color
from textual.widgets import Button, Static

from exegesis_textual.layout.modals import TranscriptWarningModal
from exegesis_textual.layout.styles import SHELL_CSS


class TranscriptDenialTests(unittest.IsolatedAsyncioTestCase):
    async def test_red_denial_alert_has_one_centered_blue_acknowledgement(self):
        class ModalApp(App):
            CSS = SHELL_CSS

        app = ModalApp()
        results = []
        async with app.run_test(size=(120, 40)) as pilot:
            modal = TranscriptWarningModal()
            await app.push_screen(modal, callback=results.append)
            await pilot.pause()
            dialog = modal.query_one("#transcript-warning-modal")
            text = modal.query_one("#transcript-warning-text", Static)
            button = modal.query_one("#transcript-warning-dismiss", Button)
            error = Color.parse(app.get_css_variables()["error"])
            self.assertEqual(dialog.styles.border_top[1], error)
            self.assertEqual(text.styles.color, error)
            self.assertIn("Operation Denied", str(modal.query_one("#project-modal-title", Static).content))
            self.assertIn("Nothing was added or sent to a model.", str(text.content))
            self.assertIn("anonymize the excerpt and save it in a summary or memo first", str(text.content))
            self.assertNotIn("approved excerpt", str(text.content))
            self.assertEqual([(b.label.plain, b.variant) for b in modal.query(Button)], [("OK", "primary")])
            self.assertLessEqual(abs(button.region.center[0] - dialog.region.center[0]), 1)
            self.assertTrue(await pilot.click("#transcript-warning-dismiss"))
            await pilot.pause()
            self.assertEqual(results, [None])
