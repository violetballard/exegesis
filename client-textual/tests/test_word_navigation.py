from copy import deepcopy
import unittest
from unittest.mock import patch

from textual.app import App
from textual.widgets import TextArea

from exegesis_textual.commands.palette import ExegesisCommandInput
from exegesis_textual.panes.document_pane import SystemClipboardTextArea
from exegesis_textual.widgets.clipboard_input import SystemClipboardInput


class WordNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_unicode_replacement_undo_redo_restores_text_and_caret(self):
        original = "Keychain smoke only."
        text = "\n".join(["START caf\u00e9 \u03b1", *[
            f"Row {number:03d}: caf\u00e9 \u03b1" for number in range(2, 120)
        ], "END r\u00e9sum\u00e9 \u03c9"])
        for suffix in ("", "\n"):
            with self.subTest(trailing_newline=bool(suffix)):
                replacement = text + suffix
                app = App()
                async with app.run_test(size=(120, 52)) as pilot:
                    editor = SystemClipboardTextArea(original, show_line_numbers=True, soft_wrap=True)
                    editor.styles.height = 12
                    await app.mount(editor)
                    editor.focus()
                    with patch("exegesis_textual.widgets.clipboard_input.read_system_clipboard", return_value=replacement):
                        await pilot.press("ctrl+a", "ctrl+v")
                    self.assertEqual(editor.text, replacement)
                    await pilot.press("ctrl+home")
                    self.assertEqual(editor.cursor_location, (0, 0))
                    await pilot.press("ctrl+end")
                    self.assertEqual(editor.cursor_location, editor.document.end)
                    self.assertGreater(editor.scroll_offset.y, 0)
                    self.assertTrue(editor.show_vertical_scrollbar)
                    self.assertEqual(editor.text, replacement)
                    await pilot.press("ctrl+z")
                    self.assertEqual(editor.text, original)
                    self.assertEqual(editor.selected_text, original)
                    self.assertEqual(editor.scroll_offset.y, 0)
                    self.assertFalse(editor.show_vertical_scrollbar)
                    await pilot.press("ctrl+y")
                    self.assertEqual(editor.text, replacement)
                    self.assertEqual(editor.cursor_location, editor.document.end)
                    await pilot.press("ctrl+a", "backspace", "ctrl+home", "ctrl+end")
                    self.assertEqual(editor.text, "")
                    self.assertEqual(editor.cursor_location, (0, 0))
                    await pilot.press("ctrl+z")
                    self.assertEqual(editor.text, replacement)
                    await pilot.press("ctrl+end", "ctrl+y")
                    self.assertEqual(editor.text, "")
                    self.assertEqual(editor.cursor_location, (0, 0))
                    self.assertIs(app.focused, editor)

    async def test_option_matches_control_without_editing_or_losing_focus(self):
        text = "caf\u00e9 \u03b1 Second line."
        factories = {
            "editor": lambda: SystemClipboardTextArea(text),
            "readonly-editor": lambda: SystemClipboardTextArea(text, read_only=True),
            "input": lambda: SystemClipboardInput(text),
            "readonly-input": lambda: SystemClipboardInput(text, read_only=True),
            "password-input": lambda: SystemClipboardInput(text, password=True),
            "palette": lambda: ExegesisCommandInput(value=text),
        }
        for name, factory in factories.items():
            with self.subTest(widget=name):
                app = App()
                async with app.run_test() as pilot:
                    field = factory()
                    await app.mount(field)
                    field.focus()
                    await pilot.pause()
                    for direction, reset in (("right", "home"), ("left", "end")):
                        for select in (False, True):
                            with self.subTest(direction=direction, select=select):
                                suffix = f"{'shift+' if select else ''}{direction}"
                                await pilot.press(reset)
                                initial = field.selection
                                await pilot.press(f"ctrl+{suffix}")
                                expected = field.selection
                                self.assertNotEqual(expected, initial)
                                await pilot.press(reset)
                                history = deepcopy((field.history.undo_stack, field.history.redo_stack)) if isinstance(field, TextArea) else None
                                await pilot.press(f"alt+{suffix}")
                                self.assertEqual(field.selection, expected)
                                self.assertEqual(bool(field.selected_text), select)
                                self.assertEqual(field.text if isinstance(field, TextArea) else field.value, text)
                                self.assertIs(app.focused, field)
                                if history is not None:
                                    self.assertEqual((field.history.undo_stack, field.history.redo_stack), history)

    async def test_option_handles_empty_and_multiline_editors(self):
        for text in ("", "caf\u00e9 \u03b1\nSecond line."):
            for read_only in (False, True):
                with self.subTest(text=text, read_only=read_only):
                    app = App()
                    async with app.run_test() as pilot:
                        field = SystemClipboardTextArea(text, read_only=read_only)
                        await app.mount(field)
                        field.focus()
                        await pilot.press("ctrl+end")
                        expected = field.get_cursor_word_left_location()
                        await pilot.press("alt+left")
                        self.assertEqual(field.cursor_location, expected)
                        await pilot.press("ctrl+home", "alt+shift+right")
                        self.assertEqual(field.selected_text, "caf\u00e9" if text else "")
                        self.assertEqual(field.text, text)
                        self.assertEqual(field.history.undo_stack, [])
