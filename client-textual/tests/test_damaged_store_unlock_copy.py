"""A damaged project store is reported as damage, never as a password problem; a wrong password still is."""

import os
import shutil
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from textual.widgets import Input

from exegesis_engine.api.app_service import ExegesisAppService
from exegesis_engine.storage import sqlite_store
from exegesis_engine.storage.project_store import ProjectStore
from exegesis_textual.engine_adapter import ShellEngineAdapter
from exegesis_textual.layout.modals import OpenProjectModal
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.layout.trust_modals import ChoiceModal, ProjectRecoveryModal, ProjectUnlockModal
from exegesis_textual.panes.document_pane import DOCUMENT_FIXTURES
from exegesis_textual.services import setup
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.project_security import ProjectCredentials, ProjectCredentialStore
from exegesis_textual.workflow.mistral_chat import MistralChatBackend

PASSWORD, RECOVERY = "synthetic-password", "synthetic-recovery-key"
STORE, ENVELOPES = ".exegesis_trust.db.enc", ".exegesis_trust.envelopes.json"
DAMAGED_TITLE = "Project Could Not Be Opened"
DAMAGED_MESSAGE = "The project file appears to be damaged and could not be opened.\n\nExisting project data has been preserved."
PASSWORD_MESSAGE = ("The project could not be unlocked. Check the password or choose Forgot Password.\n\n"
                    "Existing project data has been preserved.")


def _truncate(path: Path) -> None:
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])


def _invert_4k(path: Path) -> None:
    data = bytearray(path.read_bytes())
    for index in range(32, min(len(data) - 16, 32 + 4096)):
        data[index] ^= 0xFF
    path.write_bytes(bytes(data))


def _flip_version(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[0] ^= 0xFF
    path.write_bytes(bytes(data))


def _empty(path: Path) -> None:
    path.write_bytes(b"")


DAMAGE = {"truncated": _truncate, "4 KiB inverted": _invert_4k, "version byte flipped": _flip_version, "emptied": _empty}


class DamagedStoreClassificationTests(unittest.TestCase):
    """What the unlock path raises, and how it is classified, for each damage and credential."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"EXEGESIS_HERMETIC_TESTS": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.base = self.root / "base"
        store = ProjectStore(self.base, password=PASSWORD, recovery_key=RECOVERY)
        store.create_document("memos/a.md", "Alpha")
        self.project_id = store.project_id

    def _open_error(self, name, damage, **credentials):
        root = self.root / name
        shutil.copytree(self.base, root)
        if damage is not None:
            damage(root / STORE)
        service = ExegesisAppService(confidentiality_profile="standard")
        try:
            ShellEngineAdapter(service, trusted_ui_boundary=True).open_existing_project_for_unlock(
                root, expected_project_id=self.project_id, **credentials)
        except Exception as exc:  # the classification under test
            return exc
        finally:
            service.close()
        self.fail(f"{name} opened")

    def test_damage_is_classified_only_after_the_credentials_were_accepted(self):
        from exegesis_engine.api.project_credentials import credentials_were_rejected, store_image_was_damaged
        right = {"password": {"password": PASSWORD}, "recovery key": {"recovery_key": RECOVERY}}
        wrong = {"wrong password": {"password": "wrong-synthetic-password"},
                 "wrong recovery key": {"recovery_key": "wrong-synthetic-recovery"}}
        for kind, damage in DAMAGE.items():
            for label, credentials in right.items():
                with self.subTest(damage=kind, credentials=label):
                    exc = self._open_error(f"{kind}-{label}", damage, **credentials)
                    self.assertTrue(store_image_was_damaged(exc), repr(exc))
                    self.assertFalse(credentials_were_rejected(exc))
            for label, credentials in wrong.items():
                with self.subTest(damage=kind, credentials=label):
                    # The envelope refuses a wrong credential before the store file is read: never "damaged".
                    exc = self._open_error(f"{kind}-{label}", damage, **credentials)
                    self.assertFalse(store_image_was_damaged(exc), repr(exc))
                    self.assertTrue(credentials_were_rejected(exc))

    def test_wrong_credentials_unreadable_missing_or_bad_envelope_are_not_damage(self):
        from exegesis_engine.api.project_credentials import store_image_was_damaged
        with self.subTest("intact store, wrong password"):
            self.assertFalse(store_image_was_damaged(self._open_error("intact-wrong", None, password="wrong-synthetic-password")))
        with self.subTest("store file missing"):
            self.assertFalse(store_image_was_damaged(self._open_error("missing", lambda path: path.unlink(), password=PASSWORD)))
        with self.subTest("envelope file malformed"):
            # Refused while the project is being identified, before any credential or store file is used.
            self.assertFalse(store_image_was_damaged(self._open_error(
                "bad-envelope", lambda path: (path.parent / ENVELOPES).write_bytes(b"{not json"), password=PASSWORD)))
        with self.subTest("store file unreadable"):
            real = sqlite_store._read_regular_diagnostic_file

            def unreadable(path):
                if Path(path).name == STORE:
                    raise PermissionError(13, "synthetic unreadable store")
                return real(path)

            with patch.object(sqlite_store, "_read_regular_diagnostic_file", side_effect=unreadable):
                exc = self._open_error("unreadable", None, password=PASSWORD)
            # The refusal comes from loading the store file, but a read failure is not damage.
            self.assertIs(getattr(exc, "store_image_damaged", None), True, repr(exc))
            self.assertIsInstance(exc.__cause__, PermissionError)
            self.assertFalse(store_image_was_damaged(exc), repr(exc))


class DamagedStoreUnlockDialogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures = {slug: deepcopy(fixture) for slug, fixture in DOCUMENT_FIXTURES.items()
                    if not (slug.startswith("memo-") and slug[5:].isdigit())}
        self.enterContext(patch.dict(DOCUMENT_FIXTURES, fixtures, clear=True))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"EXEGESIS_TEXTUAL_SETTINGS_PATH": str(self.root / "settings.json"),
                                      "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.project = self.root / "projects" / "damaged-store"
        store = ProjectStore(self.project, password=PASSWORD, recovery_key=RECOVERY)
        store.create_document("drafts/current_draft.md", "Original test content")
        self.credentials = ProjectCredentialStore(InMemoryCredentialStore())
        self.credentials.remember_verified(self.project, ProjectCredentials(password=PASSWORD, remember=True), store.db)
        for target in ("exegesis_textual.layout.trust_controller.ProjectCredentialStore",
                       "exegesis_textual.services.project_security.ProjectCredentialStore"):
            credentials_patch = patch(target, return_value=self.credentials)
            credentials_patch.start()
            self.addCleanup(credentials_patch.stop)
        for step in setup.STEPS:
            setup.complete_setup_step(step)
        setup.save_sharing_preference(False)

    def make_app(self):
        app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=self.project.parent)
        app._set_status = Mock()
        return app

    async def wait_for(self, pilot, predicate, what):
        for _ in range(160):
            await pilot.pause(0.05)
            if predicate():
                await pilot.pause()
                return
        self.fail(f"{what}: screen={type(pilot.app.screen).__name__}")

    def _files(self):
        return {path.name: path.read_bytes() for path in self.project.iterdir() if path.is_file() and path.suffix != ".lock"}

    async def _lock(self, app, pilot):
        await self.wait_for(pilot, lambda: app._project_ready, "the project did not open")
        await pilot.click("#shell-footer-lock")
        await self.wait_for(pilot, lambda: isinstance(app.screen, OpenProjectModal) and not app._locking_project, "lock did not finish")
        return app.screen

    async def _submit_password(self, app, pilot, password):
        await pilot.click("#project-picker-open")
        await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal), "the unlock form did not open")
        field = app.screen.query_one("#project-password", Input)
        field.value = password
        await pilot.press("enter")
        await self.wait_for(pilot, lambda: isinstance(app.screen, ChoiceModal) and not isinstance(app.screen, ProjectUnlockModal)
                            or app._project_ready, "the unlock did not finish")
        return field

    async def test_damaged_store_says_damaged_and_a_wrong_password_still_says_password(self):
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            browser = await self._lock(app, pilot)
            intact = (self.project / STORE).read_bytes()
            for kind in ("truncated", "4 KiB inverted"):
                with self.subTest(damage=kind):
                    (self.project / STORE).write_bytes(intact)
                    DAMAGE[kind](self.project / STORE)
                    before = self._files()
                    field = await self._submit_password(app, pilot, PASSWORD)
                    self.assertFalse(app._project_ready)
                    dialog = app.screen
                    self.assertIsInstance(dialog, ChoiceModal)
                    self.assertEqual((dialog.title_text, dialog.message_text, dialog.choices),
                                     (DAMAGED_TITLE, DAMAGED_MESSAGE, (("ok", "OK"),)))
                    self.assertNotIn("Forgot Password", dialog.message_text)
                    self.assertNotIn("password", dialog.message_text.casefold())
                    self.assertTrue(dialog.has_class("unlock-failed"))
                    self.assertEqual(field.value, "")
                    self.assertNotIn(PASSWORD, dialog.message_text)
                    self.assertNotIn(str(self.project), dialog.message_text)
                    await pilot.click("#trust-ok")
                    # No password retry is offered for damage: back to the browser, files untouched.
                    await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening, "did not return to the browser")
                    self.assertFalse(app._project_ready)
                    self.assertEqual(self._files(), before)
            with self.subTest("wrong password on a damaged store"):
                await self._submit_password(app, pilot, "wrong-synthetic-password")
                dialog = app.screen
                self.assertEqual((dialog.title_text, dialog.message_text), ("Project Unlock Failed", PASSWORD_MESSAGE))
                await pilot.click("#trust-ok")
                await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal), "the wrong password was not offered a retry")
                await pilot.press("escape")
                await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening, "cancel did not return to the browser")
            # Restored bytes open again with the same password.
            (self.project / STORE).write_bytes(intact)
            await self._submit_password(app, pilot, PASSWORD)
            await self.wait_for(pilot, lambda: app._project_ready and app.screen is app.default_screen, "the restored store did not open")

    async def test_forgot_password_with_the_right_recovery_key_reports_damage_and_changes_nothing(self):
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            browser = await self._lock(app, pilot)
            _truncate(self.project / STORE)
            before = self._files()
            await pilot.click("#project-picker-open")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal), "the unlock form did not open")
            await pilot.click("#trust-forgot")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectRecoveryModal), "the recovery form did not open")
            field = app.screen.query_one("#project-recovery", Input)
            field.value = RECOVERY
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ChoiceModal)
                                and not isinstance(app.screen, (ProjectUnlockModal, ProjectRecoveryModal)),
                                "the recovery key on a damaged store did not finish")
            dialog = app.screen
            self.assertEqual((dialog.title_text, dialog.message_text), (DAMAGED_TITLE, DAMAGED_MESSAGE))
            self.assertEqual(field.value, "")
            await pilot.click("#trust-ok")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ProjectUnlockModal), "the unlock form did not return")
            await pilot.press("escape")
            await self.wait_for(pilot, lambda: app.screen is browser and not browser._opening, "cancel did not return to the browser")
            self.assertFalse(app._project_ready)
            self.assertEqual(self._files(), before)

    async def test_wrong_password_on_an_intact_store_keeps_the_password_copy(self):
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self._lock(app, pilot)
            await self._submit_password(app, pilot, "wrong-synthetic-password")
            dialog = app.screen
            self.assertEqual((dialog.title_text, dialog.message_text), ("Project Unlock Failed", PASSWORD_MESSAGE))

    async def test_remembered_access_to_a_damaged_store_reports_damage_instead_of_asking_for_the_password(self):
        _truncate(self.project / STORE)
        before = self._files()
        app = self.make_app()
        async with app.run_test(size=(180, 52)) as pilot:
            await self.wait_for(pilot, lambda: isinstance(app.screen, (ChoiceModal, ProjectUnlockModal)) or app._project_ready,
                                "startup did not finish")
            dialog = app.screen
            self.assertNotIsInstance(dialog, ProjectUnlockModal, "remembered access to a damaged store asked for the password again")
            self.assertIsInstance(dialog, ChoiceModal)
            self.assertEqual((dialog.title_text, dialog.message_text), (DAMAGED_TITLE, DAMAGED_MESSAGE))
            await pilot.click("#trust-ok")
            await pilot.pause(0.3)
            self.assertFalse(app._project_ready)
        self.assertEqual(self._files(), before)
        self.assertIsNotNone(self.credentials.remembered(self.project))


if __name__ == "__main__":
    unittest.main()
