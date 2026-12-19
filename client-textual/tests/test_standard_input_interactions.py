import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from textual.app import App, ComposeResult
from textual.color import Color
from textual import events
from textual.widgets import Button, Markdown, ProgressBar, Static
from exegesis_textual.widgets import SystemClipboardInput as Input
from exegesis_textual.panes.document_pane import SystemClipboardTextArea, sentence_bounds
from exegesis_textual.layout.trust_modals import (
    ChoiceModal, ProjectUnlockModal, RecoveryKeyModal, ResearchConsentModal, SharingPreferenceModal,
)
from exegesis_textual.services import projects, setup
from exegesis_textual.layout.trust_modals import SearchDownloadModal
from exegesis_textual.services.local_search import DownloadProgress
from types import SimpleNamespace


class FormApp(App):
    def compose(self) -> ComposeResult:
        yield Input("Alpha beta. Second sentence.", id="field")
        yield SystemClipboardTextArea("Alpha beta. Second sentence.\nThird line.", id="editor", show_line_numbers=False)
        yield Button("Continue", id="continue")


class StandardInputTests(unittest.IsolatedAsyncioTestCase):
    def test_loose_sentence_bounds_and_standalone_line_fallback(self):
        cases = [
            ("First sentence. Second one!", "First", "First sentence."),
            ("First sentence. Second one!", "Second", "Second one!"),
            ("First sentence. Second one!", " ", "Second one!"),
            ("Dr. Violet wrote it. Then left.", "Violet", "Dr. Violet wrote it."),
            ("A. B. Smith wrote it. Next.", "Smith", "A. B. Smith wrote it."),
            ("It measured 3.14 units. Next.", "14", "It measured 3.14 units."),
            ("No. Try again.", "No", "No."),
            ("See No. 4 for details. Next.", "details", "See No. 4 for details."),
            ('She said "Go!" Then left.', "Go", 'She said "Go!"'),
            ('"Go!" she said. Then left.', "said", '"Go!" she said.'),
            ("We paused... then continued. Next.", "continued", "We paused... then continued."),
            ("One\u3002Two\uff01", "Two", "Two\uff01"),
            ("## A standalone heading", "heading", "## A standalone heading"),
            ("  - A standalone bullet", "bullet", "  - A standalone bullet"),
            ("1. A numbered item", "item", "1. A numbered item"),
            ("Plain standalone text", "text", "Plain standalone text"),
            ("- First sentence. Second one.", "Second", "Second one."),
        ]
        for text, needle, expected in cases:
            with self.subTest(text=text, needle=needle):
                offset = text.index(needle)
                if text == "First sentence. Second one!" and needle == " ":
                    offset = text.index(". ") + 1
                start, end = sentence_bounds(text, offset)
                self.assertEqual(text[start:end], expected)
                self.assertLessEqual(0, start)
                self.assertLessEqual(end, len(text))
        self.assertEqual(sentence_bounds("", 0), (0, 0))

    async def test_triple_click_selects_complete_unpunctuated_heading_bullet_and_label(self):
        lines = ["## Standalone heading", "- Standalone bullet", "1. Numbered item", "Standalone label"]
        app = App()
        async with app.run_test(size=(80, 20)) as pilot:
            editor = SystemClipboardTextArea("\n".join(lines), id="prose", show_line_numbers=True)
            await app.mount(editor)
            editor.focus()
            for row, expected in enumerate(lines):
                editor.move_cursor((row, 6))
                editor.scroll_cursor_visible(animate=False)
                await pilot.pause()
                point = editor.cursor_screen_offset
                self.assertTrue(await pilot.click(editor, offset=(point.x - editor.region.x, point.y - editor.region.y), times=3))
                self.assertEqual(editor.selected_text, expected)
            self.assertEqual(editor.text, "\n".join(lines))

    async def test_download_progress_tracks_bytes_and_finishes_with_centered_close(self):
        progress = DownloadProgress(state="downloading", received=20, total=100, message="Downloading Nomic Q8.")
        app = App()
        async with app.run_test(size=(100, 35)) as pilot:
            modal = SearchDownloadModal(SimpleNamespace(snapshot=lambda: progress))
            await app.push_screen(modal)
            await pilot.pause()
            bar = modal.query_one(ProgressBar)
            self.assertEqual((bar.progress, bar.total), (20, 100))
            self.assertFalse(list(modal.query(Markdown)))
            self.assertEqual(modal.query_one("#trust-close", Button).variant, "default")
            self.assertEqual(modal.query_one("#trust-cancel_download", Button).variant, "warning")
            progress = DownloadProgress(state="downloading", received=70, total=100, message="Downloading Nomic Q8.")
            await pilot.pause(0.3)
            self.assertEqual(bar.progress, 70)
            progress = DownloadProgress(state="verifying", received=100, total=100, message="Verifying model integrity.")
            await pilot.pause(0.3)
            self.assertEqual((bar.progress, bar.total), (100, 100))
            progress = DownloadProgress(state="ready", received=100, total=100, message="Nomic Q8 verified.")
            await pilot.pause(0.3)
            self.assertEqual((bar.progress, bar.total), (100, 100))
            self.assertEqual(modal.choices, (("close", "Close"),))
            self.assertTrue(modal.query_one(".trust-actions").has_class("single-action"))
            await pilot.click("#trust-close")
            progress = DownloadProgress(state="ready", received=100, total=100, message="Completed.")
            await modal._refresh_progress()

    async def test_download_now_keeps_modal_and_completion_keeps_widgets_and_geometry(self):
        progress = DownloadProgress(state="downloading", received=10, total=100, message="Downloading Nomic Q8.")
        download = SimpleNamespace(snapshot=lambda: progress)
        started, results = [], []
        def start_download():
            started.append(True)
            return download
        app = App()
        async with app.run_test(size=(100, 35)) as pilot:
            modal = SearchDownloadModal(introduction=setup.LOCAL_SEARCH_NOTICE, start_download=start_download)
            await app.push_screen(modal, callback=results.append)
            await pilot.pause()
            bar = modal.query_one(ProgressBar)
            close = modal.query_one("#trust-close", Button)
            cancel = modal.query_one("#trust-cancel_download", Button)
            await pilot.click("#trust-download")
            await pilot.pause()
            self.assertEqual(started, [True])
            self.assertIs(app.screen, modal)
            self.assertEqual(results, [])
            self.assertFalse(modal.query_one("#search-download-intro").display)
            self.assertTrue(close.display)
            self.assertTrue(cancel.display)
            geometry = modal.query_one(".trust-dialog").region
            for state in ("verifying", "ready"):
                progress = DownloadProgress(state=state, received=100, total=100, message="Verifying model integrity." if state == "verifying" else "Nomic Q8 verified.")
                await modal._refresh_progress()
                await pilot.pause()
                self.assertEqual((bar.progress, bar.total), (100, 100))
                self.assertIs(app.screen, modal)
                self.assertIs(modal.query_one(ProgressBar), bar)
                self.assertIs(modal.query_one("#trust-close"), close)
                self.assertEqual(modal.query_one(".trust-dialog").region, geometry)
            self.assertFalse(cancel.display)
            row = modal.query_one(".trust-actions")
            self.assertLessEqual(abs((close.region.x * 2 + close.region.width) - (row.region.x * 2 + row.region.width)), 1)
            await pilot.click("#trust-close")
            self.assertEqual(results, ["close"])
    async def test_notices_fill_available_height_before_scrolling(self):
        for modal, short_size in (
            (ChoiceModal("Data Handling", setup.DATA_HANDLING_NOTICE,
                         (("ack", "I Understand"), ("quit", "Quit")), markdown=True), (100, 35)),
            (SharingPreferenceModal(required=True), (100, 18)),
            (ResearchConsentModal(), (100, 20)),
        ):
            with self.subTest(notice=modal.title_text):
                app = App()
                async with app.run_test(size=(100, 90)) as pilot:
                    await app.push_screen(modal)
                    dialog = modal.query_one(".trust-dialog")
                    content = modal.query_one(".trust-content")
                    actions = modal.query_one(".trust-actions")
                    for size in ((100, 90), short_size, (100, 90)):
                        await pilot.resize_terminal(*size)
                        await pilot.pause()
                        self.assertEqual(actions.region.y - content.region.bottom, 1)
                        self.assertEqual(dialog.region.bottom - actions.region.bottom, 2)
                        self.assertTrue(all(dialog.content_region.contains_region(button.region)
                                            for button in actions.query(Button)))
                        if size == short_size:
                            self.assertGreater(content.max_scroll_y, 0)
                            self.assertEqual(dialog.region.height, size[1] - 2)
                            content.scroll_end(animate=False)
                            await pilot.pause()
                            self.assertEqual(content.scroll_y, content.max_scroll_y)
                            self.assertEqual(actions.region.y - content.region.bottom, 1)
                        else:
                            self.assertEqual(content.max_scroll_y, 0)
                            self.assertEqual(content.scroll_y, 0)
                            self.assertLess(dialog.region.height, size[1] - 2)
    async def test_typing_and_paste_events_insert_once(self):
        app = FormApp()
        async with app.run_test() as pilot:
            field = app.query_one("#field", Input)
            field.value = ""
            field.focus()
            await pilot.press("a", "b")
            self.assertEqual(field.value, "ab")
            field.post_message(events.Paste("cd"))
            await pilot.pause()
            self.assertEqual(field.value, "abcd")

    async def test_word_line_selection_and_tab_focus(self):
        app = FormApp()
        async with app.run_test() as pilot:
            for selector, line in (("#field", "Alpha beta. Second sentence."), ("#editor", "Alpha beta.")):
                widget = app.query_one(selector)
                offset = (widget.content_region.x - widget.region.x + 7, widget.content_region.y - widget.region.y)
                await pilot.click(selector, offset=offset, times=2)
                self.assertEqual(widget.selected_text, "beta")
                await pilot.click(selector, offset=offset, times=3)
                self.assertEqual(widget.selected_text, line)
            app.query_one("#field").focus()
            await pilot.press("tab")
            self.assertEqual(app.focused.id, "editor")
            await pilot.press("tab")
            self.assertEqual(app.focused.id, "continue")
            await pilot.press("shift+tab")
            self.assertEqual(app.focused.id, "editor")

    async def test_password_enter_advances_then_validates_and_submits(self):
        app = App()
        results = []
        async with app.run_test() as pilot:
            await app.push_screen(ProjectUnlockModal(creating=True), callback=results.append)
            await pilot.pause()
            message = app.screen.query_one("#trust-message", Static)
            self.assertFalse(message.has_class("validation-error"))
            app.screen.query_one("#project-password", Input).value = "synthetic-password"
            await pilot.press("enter")
            self.assertEqual(app.focused.id, "project-password-confirm")
            await pilot.press("enter")
            self.assertEqual(results, [])
            self.assertEqual(message.content, "Passwords do not match.")
            self.assertTrue(message.has_class("validation-error"))
            self.assertEqual(message.styles.color, Color.parse(app.get_css_variables()["error"]))
            app.screen.query_one("#project-password-confirm", Input).value = "synthetic-password"
            await pilot.press("enter")
            self.assertEqual(results[0].password, "synthetic-password")

    async def test_real_shell_allows_password_tab_and_enter_before_project_ready(self):
        from exegesis_textual.layout.shell import QualShellApp
        from exegesis_textual.workflow.mistral_chat import MistralChatBackend
        from exegesis_textual.services.credentials import InMemoryCredentialStore
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json"),
            "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0", "EXEGESIS_HERMETIC_TESTS": "1",
        }), patch.object(QualShellApp, "_run_startup_prompts", new_callable=AsyncMock):
            app = QualShellApp(MistralChatBackend(InMemoryCredentialStore()), projects_base_dir=Path(tmp) / "projects")
            results = []
            async with app.run_test(size=(120, 52)) as pilot:
                await app.push_screen(ProjectUnlockModal(creating=True), callback=results.append)
                await pilot.pause()
                self.assertFalse(app._project_ready)
                app.screen.query_one("#project-password", Input).value = "synthetic-password"
                await pilot.press("tab")
                self.assertEqual(app.focused.id, "project-password-confirm")
                await pilot.press("shift+tab")
                self.assertEqual(app.focused.id, "project-password")
                await pilot.press("enter")
                self.assertEqual(app.focused.id, "project-password-confirm")
                app.focused.value = "synthetic-password"
                await pilot.press("enter")
                self.assertEqual(results[0].password, "synthetic-password")

    async def test_recovery_copy_preserves_readonly_key_and_does_not_dismiss(self):
        app = App()
        key = "synthetic-recovery-key"
        results = []
        async with app.run_test() as pilot:
            modal = RecoveryKeyModal(key)
            await app.push_screen(modal, callback=results.append)
            await pilot.pause()
            self.assertIn("It can unlock the project without its password in case you forget it.", modal.message_text)
            warning = modal.query_one("#project-recovery-loss-warning", Static)
            self.assertEqual(warning.content, "If you forget your password and lose the recovery key, you will be unable to access or restore your project.")
            self.assertEqual(warning.styles.color, Color.parse(app.get_css_variables()["error"]))
            self.assertLess(warning.region.y, modal.query_one(".recovery-key-row").region.y)
            await pilot.press("a", "backspace", "delete", "ctrl+x")
            self.assertEqual(modal.query_one(Input).value, key)
            await pilot.press("enter")
            self.assertIs(app.screen, modal)
            self.assertEqual(app.focused.id, "trust-ack")
            field = modal.query_one(Input)
            field.focus()
            await pilot.pause()
            before_region = field.region
            before_border = field.styles.border
            before_dialog = modal.query_one(".trust-dialog").region
            with patch("exegesis_textual.widgets.clipboard_input.write_system_clipboard", return_value=True) as copy:
                await pilot.press("ctrl+a", "ctrl+c")
                copy.assert_called_once_with(key)
            self.assertEqual(app.clipboard, key)
            self.assertEqual(field.region, before_region)
            self.assertEqual(field.styles.border, before_border)
            self.assertEqual(modal.query_one(".trust-dialog").region, before_dialog)
            self.assertIs(app.screen, modal)
            self.assertEqual(results, [])

            with patch("exegesis_textual.services.clipboard.write_system_clipboard", return_value=True) as copy:
                await pilot.click("#project-recovery-copy-button")
                copy.assert_called_once_with(key)
            self.assertEqual(field.region, before_region)
            self.assertEqual(field.styles.border, before_border)
            self.assertEqual(modal.query_one(".trust-dialog").region, before_dialog)
            self.assertEqual(modal.query_one("#project-recovery-copy-button", Button).label.plain, "Copied")
            self.assertIs(app.screen, modal)
            self.assertEqual(app.clipboard, key)
            await pilot.press("escape")
            self.assertIs(app.screen, modal)
            self.assertEqual(field.value, key)
            self.assertEqual(results, [])
            self.assertEqual(str(modal.query_one("#trust-message", Static).content), "Save the recovery key before continuing.")
            await pilot.click("#trust-ack")
            await pilot.pause()
            self.assertEqual(modal._recovery_key, "")
            self.assertEqual(field.value, "")
            self.assertEqual(results, ["ack"])
            self.assertIsNot(app.screen, modal)

    async def test_notice_renders_markdown_and_enter_acknowledges(self):
        app = App()
        results = []
        async with app.run_test(size=(100, 35)) as pilot:
            await app.push_screen(ChoiceModal("Data Handling", setup.DATA_HANDLING_NOTICE,
                (("ack", "I Understand"), ("quit", "Quit")), markdown=True), callback=results.append)
            await pilot.pause()
            self.assertTrue(app.screen.query_one(".trust-title").styles.text_style.bold)
            self.assertIsInstance(app.screen.query_one("#trust-message"), Markdown)
            self.assertEqual(app.focused.id, "trust-ack")
            self.assertLess(app.focused.region.bottom, 35)
            await pilot.press("enter")
            self.assertEqual(results, ["ack"])

    async def test_model_settings_ignores_late_mount_and_resize_after_removal(self):
        from exegesis_textual.layout.modals import ModelSettingsModal
        from exegesis_textual.services.model_settings import ModelSettings
        app = App()
        modal = ModelSettingsModal(settings=ModelSettings(), has_api_key=False)
        async with app.run_test(size=(120, 64)) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            self.assertTrue(modal.is_attached)
            self.assertTrue(list(modal.query("#model-settings-model")))
            await app.pop_screen()
            await pilot.pause()
            self.assertFalse(modal.is_attached)
            modal.on_mount()
            modal.on_resize()

    def test_model_settings_missing_children_on_active_mount_still_raise(self):
        from unittest.mock import PropertyMock
        from textual.css.query import NoMatches
        from exegesis_textual.layout.modals import ModelSettingsModal
        from exegesis_textual.services.model_settings import ModelSettings
        modal = ModelSettingsModal(settings=ModelSettings(), has_api_key=False)
        with patch.object(ModelSettingsModal, "is_attached", new_callable=PropertyMock, return_value=True):
            with self.assertRaises(NoMatches):
                modal.on_mount()

    async def test_single_close_centers_after_download_completes(self):
        app = App()
        async with app.run_test(size=(100, 35)) as pilot:
            modal = ChoiceModal("Local Search", "Downloading model.", (("download", "Download Now"), ("later", "Download Later")))
            await app.push_screen(modal)
            await pilot.pause()
            self.assertTrue(modal.query_one(".trust-title").styles.text_style.bold)
            await modal.set_choices((("close", "Close"),))
            await pilot.pause()
            row = modal.query_one(".trust-actions")
            close = modal.query_one("#trust-close")
            self.assertLessEqual(abs((close.region.x * 2 + close.region.width) - (row.region.x * 2 + row.region.width)), 1)
            self.assertFalse(list(modal.query("#trust-download, #trust-later")))

    def test_other_setup_steps_cannot_acknowledge_revised_notice(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(tmp) / "settings.json")}):
            projects.save_textual_settings({"setup": {"version": setup.SETUP_VERSION,
                "notice_version": "developer-data-handling-2", "steps": {"privacy": "completed"}}})
            setup.complete_setup_step("models")
            self.assertTrue(setup.needs_setup_step("privacy"))
            setup.complete_setup_step("privacy")
            self.assertFalse(setup.needs_setup_step("privacy"))
