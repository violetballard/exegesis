"""Offset and range rules behind the document pane's selections and insertions.

Nothing here touches a widget. ``DocumentPane`` reads the editor's text and
selection, asks these helpers which character range a selection, an excerpt or
a generated draft covers, and then applies the answer to its editor and
previews. Offsets are character offsets into the document text; locations are
the editor's ``(line, column)`` pairs.
"""

from __future__ import annotations


def offset_from_location(text: str, location: tuple[int, int]) -> int:
    line, column = location
    lines = text.split("\n")
    line = max(0, min(line, len(lines) - 1))
    offset = 0
    for index in range(line):
        offset += len(lines[index]) + 1
    return min(offset + column, len(text))


def location_from_offset(text: str, offset: int) -> tuple[int, int]:
    offset = max(0, min(offset, len(text)))
    before = text[:offset]
    return (before.count("\n"), len(before.rsplit("\n", 1)[-1]))


def selection_offsets(text: str, start: tuple[int, int], end: tuple[int, int]) -> tuple[int, int]:
    """Return an editor selection as ordered character offsets into ``text``."""
    start_offset = offset_from_location(text, start)
    end_offset = offset_from_location(text, end)
    if end_offset < start_offset:
        start_offset, end_offset = end_offset, start_offset
    return start_offset, end_offset


def clamp_range(target_range: tuple[int, int], length: int) -> tuple[int, int]:
    """Order a range and clamp both ends into a text of ``length`` characters."""
    start, end = target_range
    if end < start:
        start, end = end, start
    return max(0, min(start, length)), max(0, min(end, length))


def generated_insert_range(start: int, end: int) -> tuple[int, int] | None:
    """Where directly inserted generated text goes for an ordered selection.

    A selection is replaced and a caret after the first character inserts at
    the caret. A caret at the very start returns None, which appends the text
    to the end of the document.
    """
    if end > start:
        return (start, end)
    if start > 0:
        return (start, start)
    return None


def generated_preview_target(content: str, start: int, end: int) -> tuple[tuple[int, int], str]:
    """The target range and original text a pending draft previews against.

    It follows ``generated_insert_range`` except that a caret at the very start
    targets the end of the document explicitly, since a preview always needs a
    concrete range.
    """
    if end > start:
        return (start, end), content[start:end]
    if start > 0:
        return (start, start), ""
    return (len(content), len(content)), ""


def first_excerpt_line(content: str, fallback: str) -> str:
    """The first non-blank line that is not a markdown heading, else ``fallback``."""
    for line in content.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return fallback


__all__ = [
    "clamp_range",
    "first_excerpt_line",
    "generated_insert_range",
    "generated_preview_target",
    "location_from_offset",
    "offset_from_location",
    "selection_offsets",
]
