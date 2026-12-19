import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from textual.app import App

from exegesis_textual.actions.registry import get_app_action_spec
from exegesis_textual.layout.modals import ImportMarkdownModal
from exegesis_textual.layout.shell import QualShellApp


class FolderDispatchProbe(App):
    CSS = QualShellApp.CSS
    _locking_project = False
    _data_handling_acknowledged = True
    _sharing_choice_recorded = True
    _project_ready = True
    dispatch_app_action = QualShellApp.dispatch_app_action
    _execute_app_action = QualShellApp._execute_app_action


class ImportFolderDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_folder_button_dispatches_once_and_retains_nested_sources(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "nested").mkdir()
            sources = {root / "alpha.md": "# Alpha\n", root / "nested/beta.md": "# Beta\n"}
            for source, content in sources.items():
                source.write_text(content)
            app, results = FolderDispatchProbe(), []
            async with app.run_test(size=(120, 60)) as pilot:
                modal = ImportMarkdownModal(start_dir=root)
                await app.push_screen(modal, results.append)
                await pilot.pause()
                with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch, \
                        patch.object(app, "_execute_app_action", wraps=app._execute_app_action) as execute, \
                        patch.object(modal, "import_current_folder", wraps=modal.import_current_folder) as activate:
                    self.assertTrue(await pilot.click("#import-browser-import-folder"))
                    await pilot.pause()
                    dispatch.assert_awaited_once_with("import_folder", source="button")
                    self.assertEqual(execute.await_count, 1)
                    self.assertEqual(execute.await_args.args, (get_app_action_spec("import_folder"), {}))
                    self.assertEqual(execute.await_args.kwargs, {"source": "button", "confirmed": False})
                    activate.assert_called_once_with()
                self.assertEqual(results, [(tuple(str(source) for source in sources), "Memos", "folder_tree", str(root))])
                self.assertFalse(modal.is_attached)
            self.assertEqual({source: source.read_text() for source in sources}, sources)

    async def test_model_requests_are_refused_before_executor(self):
        for source in ("model_tool", "notebook", "provider:openai", "a2ui"):
            with self.subTest(source=source):
                app = SimpleNamespace(_locking_project=False, _data_handling_acknowledged=True,
                    _sharing_choice_recorded=True, _project_ready=True, _execute_app_action=AsyncMock())
                result = await QualShellApp.dispatch_app_action(app, "import_folder", source=source)
                self.assertEqual(result.status, "refused")
                app._execute_app_action.assert_not_awaited()

    async def test_executor_refuses_payloads_and_missing_picker_without_browsing(self):
        with patch("exegesis_textual.layout.import_modals.importable_markdown_files_in_folder") as collect:
            for payload, source in (({"path": "/untrusted"}, "button"), ({}, "model_tool"), ({}, "button")):
                with self.subTest(payload=bool(payload), source=source):
                    app = SimpleNamespace(screen=object(), action_import_document=AsyncMock())
                    result = await QualShellApp._execute_app_action(app, get_app_action_spec("import_folder"), payload,
                        source=source, confirmed=False)
                    self.assertEqual(result.status, "refused")
                    app.action_import_document.assert_not_awaited()
            collect.assert_not_called()

    async def test_empty_folder_keeps_picker_open_without_callback(self):
        with tempfile.TemporaryDirectory() as temporary:
            app, results = FolderDispatchProbe(), []
            async with app.run_test(size=(120, 60)) as pilot:
                modal = ImportMarkdownModal(start_dir=Path(temporary))
                await app.push_screen(modal, results.append)
                with patch.object(modal, "notify", new=Mock()):
                    result = await app.dispatch_app_action("import_folder", source="button")
                    await pilot.pause()
                self.assertEqual((result.status, result.message), ("refused", "No Markdown files to import."))
                self.assertIs(app.screen, modal)
                self.assertEqual(results, [])

    async def test_host_without_dispatcher_cannot_import_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "note.md").write_text("# Note\n")
            app, results = App(), []
            async with app.run_test(size=(120, 60)) as pilot:
                modal = ImportMarkdownModal(start_dir=root)
                await app.push_screen(modal, results.append)
                with patch.object(modal, "notify") as notice, patch.object(modal, "import_current_folder") as activate:
                    await pilot.click("#import-browser-import-folder")
                    await pilot.pause()
                    activate.assert_not_called()
                    notice.assert_called_once_with("Folder import is unavailable.", severity="error")
                self.assertIs(app.screen, modal)
                self.assertEqual(results, [])
