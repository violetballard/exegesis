from __future__ import annotations

import re
from textual import events
from textual.actions import SkipAction
from textual.binding import Binding
from textual.document._document import Selection as TextAreaSelection
from textual.geometry import Offset
from textual.widgets import Input, TextArea
from textual.widgets._input import Selection

from exegesis_textual.services.clipboard import read_system_clipboard, write_system_clipboard


INPUT_WORD_NAVIGATION_BINDINGS = [
    Binding("alt+left", "cursor_left_word", "Previous word", show=False),
    Binding("alt+right", "cursor_right_word", "Next word", show=False),
    Binding("alt+shift+left", "cursor_left_word(True)", "Select previous word", show=False),
    Binding("alt+shift+right", "cursor_right_word(True)", "Select next word", show=False),
]


class SystemClipboardInput(Input):
    """Input with host OS clipboard support for packaged terminal shells."""

    BINDINGS = [Binding("ctrl+a", "select_all", "Select all", show=False), *INPUT_WORD_NAVIGATION_BINDINGS]

    def __init__(self, *args, read_only: bool = False, **kwargs):
        self.read_only = read_only
        super().__init__(*args, **kwargs)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if self.read_only and (action.startswith("delete") or action in {"cut", "paste"}):
            return False
        return super().check_action(action, parameters)

    async def _on_key(self, event: events.Key) -> None:
        if self.read_only and event.is_printable:
            event.stop()
            event.prevent_default()
            return

    def _on_paste(self, event: events.Paste) -> None:
        if self.read_only:
            event.stop()
            event.prevent_default()
            return

    def on_click(self, event: events.Click) -> None:
        if event.button == 1 and event.chain >= 2:
            offset, _ = event.get_content_offset_capture(self)
            start, end = (0, len(self.value)) if event.chain >= 3 else word_bounds(self.value, self._cell_offset_to_index(offset))
            self.selection = Selection(start, end)
            event.stop()
            event.prevent_default()

    def action_copy(self) -> None:
        selected_text = self.selected_text
        if not selected_text:
            raise SkipAction()
        super().action_copy()
        write_system_clipboard(selected_text)

    def action_cut(self) -> None:
        if self.read_only:
            return
        selected_text = self.selected_text
        if not selected_text:
            raise SkipAction()
        super().action_cut()
        write_system_clipboard(selected_text)

    def action_paste(self) -> None:
        if self.read_only:
            return
        paste_single_line_from_clipboard(self)


def paste_single_line_from_clipboard(field: Input) -> None:
    clipboard = read_system_clipboard()
    if clipboard is None:
        clipboard = field.app.clipboard
    if not clipboard:
        raise SkipAction()
    start, end = field.selection
    field.replace(_single_line_clipboard_text(clipboard), start, end)


def word_bounds(text: str, offset: int) -> tuple[int, int]:
    offset = max(0, min(offset, len(text) - 1))
    for match in re.finditer(r"\w+(?:['\u2019]\w+)*|\s+|[^\w\s]+", text):
        if match.start() <= offset < match.end():
            return match.span()
    return offset, offset


def _single_line_clipboard_text(text: str) -> str:
    return " ".join(text.replace("\r\n", "\n").replace("\r", "\n").splitlines())


_SENTENCE_ABBREVIATIONS = frozenset({"dr", "mr", "mrs", "ms", "prof", "sr", "jr", "st", "vs", "fig", "vol", "pp", "e.g", "i.e"})
_FULL_WIDTH_TERMINATORS = "\u3002\uff01\uff1f"
_SENTENCE_TERMINATOR = re.compile(r"([.!?\u3002\uff01\uff1f]+)([\"'\u2019\u201d\u00bb)\]}]*)")


def _is_abbreviation_period(text: str, match: re.Match[str], following: str) -> bool:
    """Whether a period closes an abbreviation, initials or a "No. 5" style label."""
    token = re.search(r"[\w.]+$", text[:match.start() + 1])
    if not token:
        return False
    value = token.group()
    abbreviation = value.rstrip(".").casefold()
    return bool(abbreviation in _SENTENCE_ABBREVIATIONS or re.fullmatch(r"(?:[A-Za-z]\.)+", value)
                or (abbreviation == "no" and following[:1].isdigit()))


def _ends_sentence(text: str, match: re.Match[str], marker_end: int) -> bool:
    punctuation, closing = match.groups()
    end = match.end()
    if end <= marker_end:
        return False
    if end < len(text) and not text[end].isspace() and not any(char in punctuation for char in _FULL_WIDTH_TERMINATORS):
        return False
    following = text[end:].lstrip()
    if punctuation == "." and _is_abbreviation_period(text, match, following):
        return False
    return not (following and following[0].islower() and (closing or punctuation == "..."))


def _trimmed_sentence_spans(text: str, endings: list[int]) -> list[tuple[int, int]]:
    start = 0
    spans = []
    for end in [*endings, len(text)]:
        left, right = start, end
        while left < right and text[left].isspace():
            left += 1
        while right > left and text[right - 1].isspace():
            right -= 1
        if left < right:
            spans.append((left, right))
        start = end
    return spans


def sentence_bounds(text: str, offset: int) -> tuple[int, int]:
    """Loose sentence selection within one logical prose line."""
    if not text:
        return 0, 0
    offset = max(0, min(offset, len(text) - 1))
    marker = re.match(r"^\s*(?:#{1,6}\s+)?(?:\d+[.)]\s+)?", text)
    marker_end = marker.end() if marker else 0
    endings = [match.end() for match in _SENTENCE_TERMINATOR.finditer(text) if _ends_sentence(text, match, marker_end)]
    # Standalone labels and Markdown items keep their complete line, including markers.
    if not endings:
        return 0, len(text)
    spans = _trimmed_sentence_spans(text, endings)
    return next((span for span in spans if offset < span[1]), spans[-1])


class SystemClipboardTextArea(TextArea):
    """TextArea with host OS clipboard support for packaged terminal shells."""

    BINDINGS = [
        Binding("ctrl+a", "select_all", "Select all", show=False),
        Binding("ctrl+home", "cursor_document_start", "Document start", show=False),
        Binding("ctrl+end", "cursor_document_end", "Document end", show=False),
        Binding("alt+left", "cursor_word_left", "Previous word", show=False),
        Binding("alt+right", "cursor_word_right", "Next word", show=False),
        Binding("alt+shift+left", "cursor_word_left(True)", "Select previous word", show=False),
        Binding("alt+shift+right", "cursor_word_right(True)", "Select next word", show=False),
    ]

    def scroll_cursor_visible(self, center: bool = False, animate: bool = False) -> Offset:
        # Textual refreshes scrollbars during Undo/Redo before restoring the selection.
        if not 0 <= self.cursor_location[0] < self.document.line_count:
            return Offset(0, 0)
        return super().scroll_cursor_visible(center=center, animate=animate)

    def action_cursor_document_start(self) -> None:
        self.move_cursor((0, 0))
        self.scroll_cursor_visible()

    def action_cursor_document_end(self) -> None:
        self.move_cursor(self.document.end)
        self.scroll_cursor_visible()

    def on_click(self, event: events.Click) -> None:
        if event.button == 1 and event.chain >= 2:
            row, column = self.get_target_document_location(event)
            line = self.document[row]
            start, end = sentence_bounds(line, column) if event.chain >= 3 else word_bounds(line, column)
            self.selection = TextAreaSelection((row, start), (row, end))
            event.stop()
            event.prevent_default()

    def action_copy(self) -> None:
        selected_text = self.selected_text
        if not selected_text:
            raise SkipAction()
        super().action_copy()
        write_system_clipboard(selected_text)

    def action_cut(self) -> None:
        before_clipboard = self.app.clipboard
        super().action_cut()
        if self.app.clipboard != before_clipboard:
            write_system_clipboard(self.app.clipboard)

    def action_paste(self) -> None:
        if self.read_only:
            return
        clipboard = read_system_clipboard()
        if clipboard is None:
            clipboard = self.app.clipboard
        if not clipboard:
            raise SkipAction()
        if result := self._replace_via_keyboard(clipboard, *self.selection):
            self.move_cursor(result.end_location)


__all__ = ["SystemClipboardInput", "SystemClipboardTextArea", "paste_single_line_from_clipboard", "sentence_bounds", "word_bounds"]
