import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from textual.app import App
from textual.widgets import Static

from exegesis_textual.layout.modals import SelectProjectsDirectoryModal
from exegesis_textual.layout.styles import SHELL_CSS
from exegesis_textual.services.imports import document_filename_error
from exegesis_textual.widgets import SystemClipboardInput


class DirectoryApp(App):
    CSS = SHELL_CSS


class ProjectsDirectoryValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_leaf_names_fail_before_mkdir_and_keep_the_picker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, result, app = Path(tmp).resolve(), Mock(), DirectoryApp()
            async with app.run_test(size=(150, 60)) as pilot:
                modal = SelectProjectsDirectoryModal(root)
                await app.push_screen(modal, result)
                await pilot.pause()
                field = modal.query_one("#projects-directory-new-folder-input", SystemClipboardInput)
                for name in ("", "   ", ".", "..", "../escape", "nested/name", "a\\b", "bad:name", "NUL", "x" * 256):
                    with self.subTest(name=name):
                        field.value = name
                        await pilot.pause()
                        with patch.object(Path, "mkdir", side_effect=AssertionError("Invalid names must not reach filesystem creation")) as mkdir:
                            await pilot.click("#projects-directory-create-folder")
                            await pilot.pause()
                        mkdir.assert_not_called()
                        self.assertTrue(modal.query_one("#projects-directory-error", Static).display)
                        self.assertEqual(modal._current_dir, root)
                        self.assertIs(app.focused, field)
                        self.assertEqual(list(root.iterdir()), [])
                        result.assert_not_called()

    async def test_collision_permission_failure_and_trimmed_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, result, app = Path(tmp).resolve(), Mock(), DirectoryApp()
            (root / "existing").mkdir()
            (root / "file.txt").write_bytes(b"Keep existing file.")
            (root / "jump").symlink_to(root.parent, target_is_directory=True)
            async with app.run_test(size=(150, 60)) as pilot:
                modal = SelectProjectsDirectoryModal(root)
                await app.push_screen(modal, result)
                await pilot.pause()
                field = modal.query_one("#projects-directory-new-folder-input", SystemClipboardInput)
                for name in ("existing", "file.txt", "jump"):
                    field.value = name
                    await pilot.pause()
                    await pilot.click("#projects-directory-create-folder")
                    await pilot.pause()
                    self.assertIn("already exists", modal.query_one("#projects-directory-error", Static).render().plain)
                    self.assertEqual(modal._current_dir, root)
                    self.assertIs(app.focused, field)
                field.value = "new folder"
                await pilot.pause()
                self.assertFalse(modal.query_one("#projects-directory-error", Static).display)
                with patch.object(Path, "mkdir", side_effect=PermissionError("private diagnostic")):
                    await pilot.click("#projects-directory-create-folder")
                    await pilot.pause()
                self.assertNotIn("private diagnostic", modal.query_one("#projects-directory-error", Static).render().plain)
                self.assertEqual(modal._current_dir, root)
                self.assertIs(app.focused, field)
                field.value = "  New caf\u00e9 folder  "
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(modal._current_dir, root / "New caf\u00e9 folder")
                self.assertTrue(modal._current_dir.is_dir())
                self.assertEqual(field.value, "")
                self.assertFalse(modal.query_one("#projects-directory-error", Static).display)
                self.assertTrue((root / "jump").is_symlink())
                self.assertEqual((root / "file.txt").read_bytes(), b"Keep existing file.")
                result.assert_not_called()

    def test_folder_names_use_full_leaf_budget_without_changing_document_defaults(self):
        self.assertIsNone(document_filename_error("x" * 255, name_kind="folder", default_suffix_bytes=0))
        self.assertEqual(document_filename_error("x" * 255), "Keep the file name within 255 bytes.")
        self.assertEqual(document_filename_error(""), "Enter a file name.")
        self.assertEqual(document_filename_error("", name_kind="folder", default_suffix_bytes=0), "Enter a folder name.")
