"""Tree widget whose long labels continue on extra, non-selectable rows.

This module is the project's one adapter over Textual's private Tree
internals (``_TreeLine``, ``_build``, ``_render_line``, ``_tree_lines``,
``_toggle_node``, ``_on_click`` and the underscore node attributes).
Subclasses use the named members below instead, so a Textual upgrade that
changes those internals is confined to this file.
"""

from __future__ import annotations

from textwrap import wrap
from typing import ClassVar, TypeVar

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual._loop import loop_last
from textual._segment_tools import line_pad
from textual.geometry import Size
from textual.strip import Strip
from textual.widgets import Tree
from textual.widgets._tree import _TreeLine

TreeDataType = TypeVar("TreeDataType")


class WrappedLabelTree(Tree[TreeDataType]):
    """Tree that renders wrapped label text on continuation rows.

    Subclasses decide which nodes wrap through ``_wrapped_node_label``. The
    continuation rows belong to their node for clicks and styling, but the
    cursor always skips them so keyboard navigation stays one row per node.
    """

    label_wrap_width: ClassVar[int] = 33

    def __init__(self, *args, **kwargs) -> None:
        self._wrapped_continuations: dict[int, Text] = {}
        super().__init__(*args, **kwargs)

    def _wrapped_node_label(self, node: Tree.Node[TreeDataType], width: int) -> tuple[Text, tuple[str, ...]] | None:
        """Return the first-row label and continuation rows for a wrapping node, or None."""
        return None

    def _claim_click(self, event: events.Click) -> bool:
        """Return True when the subclass handled ``event`` and Tree must not see it."""
        return False

    def _sync_tree_lines(self) -> None:
        """Build any pending tree lines now, so every node's ``line`` is current."""
        _ = self._tree_lines

    def _toggle_expansion(self, node: Tree.Node[TreeDataType]) -> None:
        """Expand or collapse ``node`` exactly as Tree's own toggle does."""
        self._toggle_node(node)

    async def _on_click(self, event: events.Click) -> None:
        if self._claim_click(event):
            return
        await super()._on_click(event)
        # Tree's handler has run once here; stop Textual dispatching it again.
        event.prevent_default()

    def _wrapped_title_lines(self, title: str, *, width: int | None = None, prefix_width: int = 0) -> tuple[str, ...]:
        usable_width = max(8, (width or self.label_wrap_width) - prefix_width)
        lines = wrap(
            title,
            width=usable_width,
            break_long_words=True,
            break_on_hyphens=False,
        )
        return tuple(lines) or (title,)

    def _available_label_width(self, path: list[Tree.Node[TreeDataType]]) -> int:
        line = _TreeLine(path, True)
        indent_width = line._get_guide_width(self.guide_depth, self.show_root)
        # Tree labels include the entry text after guide/branch characters.
        return max(8, min(self.label_wrap_width, self.size.width - indent_width - 1))

    def _build(self) -> None:
        """Build visible tree lines, including continuation rows for long labels."""
        self._wrapped_continuations.clear()
        lines: list[_TreeLine[TreeDataType]] = []
        add_line = lines.append

        def add_node(
            path: list[Tree.Node[TreeDataType]],
            node: Tree.Node[TreeDataType],
            last: bool,
        ) -> None:
            child_path = [*path, node]
            node._line = len(lines)
            wrapped = self._wrapped_node_label(node, self._available_label_width(child_path))
            if wrapped is not None:
                node.set_label(wrapped[0])
            add_line(_TreeLine(child_path, last))
            for continuation in () if wrapped is None else wrapped[1]:
                self._wrapped_continuations[len(lines)] = Text(continuation)
                add_line(_TreeLine(child_path, last))
            if node._expanded:
                for child_last, child in loop_last(node._children):
                    add_node(child_path, child, child_last)

        if self.show_root:
            add_node([], self.root, True)
        else:
            for last, node in loop_last(self.root._children):
                add_node([], node, last)

        self._tree_lines_cached = lines

        def get_line_width(line: _TreeLine[TreeDataType]) -> int:
            return self.get_label_width(line.node) + line._get_guide_width(
                self.guide_depth,
                self.show_root,
            )

        width = max([get_line_width(line) for line in lines], default=self.size.width)
        self.virtual_size = Size(width, len(lines))
        if self.cursor_line != -1:
            if self.cursor_node is not None:
                self.cursor_line = self.cursor_node._line
            if self.cursor_line >= len(lines):
                self.cursor_line = -1

    def _render_line(self, y: int, x1: int, x2: int, base_style) -> Strip:
        continuation = self._wrapped_continuations.get(y)
        if continuation is None:
            return super()._render_line(y, x1, x2, base_style)
        width = self.size.width
        line = self._tree_lines[y]
        indent_width = line._get_guide_width(self.guide_depth, self.show_root)
        line_style = (base_style or Style.null()) + Style(meta={"line": y})
        label_style = self.get_component_rich_style("tree--label", partial=True)
        if line.node._selected and self.has_focus:
            label_style += self.get_component_rich_style("tree--cursor", partial=False)
        label_style += Style(meta={"node": line.node._id})
        fallback_style = line_style
        text = Text(" " * indent_width, style=line_style)
        continuation_text = continuation.copy()
        continuation_text.stylize(label_style)
        text.append(continuation_text)
        segments = [
            Segment(segment.text, segment.style or fallback_style, segment.control)
            for segment in text.render(self.app.console)
        ]
        segments = line_pad(segments, 0, max(width - text.cell_len, 0), fallback_style)
        return Strip(segments).crop(x1, x2)

    def validate_cursor_line(self, value: int) -> int:
        line = super().validate_cursor_line(value)
        while line > 0 and line in self._wrapped_continuations:
            line -= 1
        return line

    def action_cursor_down(self) -> None:
        if self.cursor_line == -1:
            self.cursor_line = 0
        else:
            line = self.cursor_line + 1
            while line in self._wrapped_continuations:
                line += 1
            if line <= self.last_line:
                self.cursor_line = line
        self.scroll_to_line(self.cursor_line, animate=False)

    def action_cursor_up(self) -> None:
        line = self.last_line if self.cursor_line == -1 else self.cursor_line - 1
        while line > 0 and line in self._wrapped_continuations:
            line -= 1
        self.cursor_line = line
        self.scroll_to_line(self.cursor_line, animate=False)
