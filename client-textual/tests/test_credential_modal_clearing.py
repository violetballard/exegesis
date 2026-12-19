import unittest

from textual.app import App

from exegesis_textual.layout.trust_modals import ChangeProjectPasswordModal, ProjectRecoveryModal, ProjectUnlockModal
from exegesis_textual.services.project_security import ProjectCredentials
from exegesis_textual.widgets import SystemClipboardInput as Input
from exegesis_textual.widgets.presentation import ViewStatic as Static


class CredentialModalClearingTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, modal, fill, action):
        app = App()
        results = []
        async with app.run_test() as pilot:
            await app.push_screen(modal, callback=results.append)
            await pilot.pause()
            fields = {selector: modal.query_one(selector, Input) for selector in fill}
            for selector, value in fill.items():
                fields[selector].value = value
            modal.choose(action)
            await pilot.pause()
            return results, {selector: field.value for selector, field in fields.items()}

    async def test_every_exit_clears_typed_secrets(self):
        cases = (
            (ProjectUnlockModal(), {"#project-password": "synthetic-secret"}, "cancel", None),
            (ProjectUnlockModal(), {"#project-password": "synthetic-secret"}, "forgot", "forgot"),
            (ChangeProjectPasswordModal(), {"#project-password": "a", "#project-password-confirm": "b"}, "cancel", None),
            (ProjectRecoveryModal(), {"#project-recovery": "synthetic-recovery-key"}, "cancel", None),
        )
        for modal, fill, action, expected in cases:
            with self.subTest(modal=type(modal).__name__, action=action):
                results, values = await self._run(modal, fill, action)
                self.assertEqual(results, [expected])
                self.assertEqual(set(values.values()), {""})

    async def test_recovery_returns_credentials_and_clears_the_key(self):
        modal = ProjectRecoveryModal()
        results, values = await self._run(modal, {"#project-recovery": "  synthetic-recovery-key  "}, "recover")
        self.assertEqual(len(results), 1)
        self.assertIsInstance(results[0], ProjectCredentials)
        self.assertEqual(results[0].recovery_key, "synthetic-recovery-key")
        self.assertEqual(values, {"#project-recovery": ""})

    async def test_empty_recovery_key_keeps_the_dialog_open_with_an_error(self):
        app = App()
        results = []
        async with app.run_test() as pilot:
            modal = ProjectRecoveryModal()
            await app.push_screen(modal, callback=results.append)
            await pilot.pause()
            modal.choose("recover")
            await pilot.pause()
            self.assertEqual(results, [])
            self.assertIs(app.screen, modal)
            self.assertEqual(str(modal.query_one("#trust-message", Static).content), "Enter your recovery key.")


if __name__ == "__main__":
    unittest.main()
