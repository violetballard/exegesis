"""Marking, multi-select and click routing rules for the project browser.

Nothing here touches a widget. ``ProjectBrowserTree`` owns one ``EntryMarks``
and one ``ClickDeduplicator`` and applies their decisions to its rows: label
prefixes, the cursor line and the messages it posts. Keeping the rules apart
from the Tree subclass lets them be read, and tested, without a running app.
"""

from __future__ import annotations

from typing import Literal

ENTRY_KINDS = frozenset({"entry", "trash_entry"})
CONTAINER_KINDS = frozenset({"section", "folder", "trash_category", "trash_folder"})

# Two click events with the same signature this close together are treated as
# one click delivered twice, and the second is swallowed.
DUPLICATE_CLICK_WINDOW_SECONDS = 0.025

ClickSignature = tuple[int | None, bool, bool, bool, int, int]
ClickRoute = Literal["extend_marks", "open", "toggle_container", "select"]


def project_browser_click_route(kind: str | None, *, shift: bool, chain: int) -> ClickRoute | None:
    """Return what a click on a row of ``kind`` does, or None to leave it to Tree.

    A Shift-click on a document extends the marks, a double click opens it and
    a plain click selects it. A click of any kind on a section or folder row
    toggles it open or closed.
    """
    if kind in ENTRY_KINDS:
        if shift:
            return "extend_marks"
        if chain >= 2:
            return "open"
        return "select"
    if kind in CONTAINER_KINDS:
        return "toggle_container"
    return None


class ClickDeduplicator:
    """Recognise the second delivery of one click by its signature and time."""

    def __init__(self) -> None:
        self.signature: ClickSignature | None = None
        self.time: float = 0.0

    def reset(self) -> None:
        self.signature = None
        self.time = 0.0

    def is_duplicate(self, signature: ClickSignature, event_time: float) -> bool:
        is_duplicate = (
            self.signature == signature
            and event_time >= self.time
            and event_time - self.time < DUPLICATE_CLICK_WINDOW_SECONDS
        )
        self.signature = signature
        self.time = event_time
        return is_duplicate


class EntryMarks:
    """The marked document slugs and the anchor that Shift-click extends from.

    The anchor is the document last chosen with a plain or double click. When a
    multi-selection shrinks to one document, that document stops being marked
    and becomes the anchor instead: a single remaining mark is a selection.
    """

    def __init__(self) -> None:
        self.slugs: set[str] = set()
        self.anchor_slug: str | None = None

    def reset(self) -> None:
        self.slugs.clear()
        self.anchor_slug = None

    def toggle(self, slug: str) -> int:
        """Flip ``slug``'s mark and return the mark count from before."""
        previous_count = len(self.slugs)
        if slug in self.slugs:
            self.slugs.remove(slug)
        else:
            self.slugs.add(slug)
        return previous_count

    def toggle_from_anchor(self, anchor_slug: str, slug: str) -> int:
        """Mark the anchor, flip ``slug``'s mark and return the count from before."""
        previous_count = len(self.slugs)
        if anchor_slug != slug:
            self.slugs.add(anchor_slug)
        if slug in self.slugs:
            self.slugs.remove(slug)
        else:
            self.slugs.add(slug)
        return previous_count

    def collapse_single(self, *, previous_count: int) -> str | None:
        """Turn a multi-selection that shrank to one mark into that selection.

        Returns the slug that is now the anchor, or None when nothing collapsed.
        """
        if previous_count <= 1 or len(self.slugs) != 1:
            return None
        remaining_slug = next(iter(self.slugs))
        self.slugs.clear()
        self.anchor_slug = remaining_slug
        return remaining_slug


__all__ = [
    "CONTAINER_KINDS",
    "ClickDeduplicator",
    "ClickRoute",
    "ClickSignature",
    "DUPLICATE_CLICK_WINDOW_SECONDS",
    "ENTRY_KINDS",
    "EntryMarks",
    "project_browser_click_route",
]
