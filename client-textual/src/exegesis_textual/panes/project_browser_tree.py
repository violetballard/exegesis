"""Project browser tree: entry and folder rows, trash folders, marks and clicks.

The wrapped-label line building and rendering, and every other use of
Textual's private Tree internals, live in
``exegesis_textual.panes.wrapped_label_tree``; this class reaches them only
through that base's named members and Tree's public API. The marking,
multi-select and click routing rules live in
``exegesis_textual.panes.project_browser_marks``; this class applies them to
its rows.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from rich.text import Text
from textual import events, on
from textual.binding import Binding
from textual.message import Message
from textual.widgets import Tree

from exegesis_textual.panes.project_entries import (
    PROJECT_CATEGORY_FOLDERS,
    PROJECT_ENTRIES,
    PROJECT_SECTION_INFO,
    ProjectEntry,
    ProjectNodeInfo,
)
from exegesis_textual.panes.project_browser_marks import (
    CONTAINER_KINDS,
    ENTRY_KINDS,
    ClickDeduplicator,
    EntryMarks,
    project_browser_click_route,
)
from exegesis_textual.panes.wrapped_label_tree import WrappedLabelTree

PROJECT_BROWSER_ID = "project-browser"
PROJECT_BROWSER_LABEL_WRAP_WIDTH = 33


class ProjectBrowserTree(WrappedLabelTree[ProjectNodeInfo]):
    label_wrap_width = PROJECT_BROWSER_LABEL_WRAP_WIDTH
    BINDINGS = [
        *(binding for binding in Tree.BINDINGS if binding.key not in {"enter", "space"}),
        Binding("enter", "request_update", "Update item", priority=True),
        Binding("space", "toggle_marked_cursor", "Select", priority=True),
        Binding("delete", "request_delete", "Delete", priority=True),
        Binding("backspace", "request_delete", "Delete", priority=True),
    ]

    class DeleteRequested(Message):
        def __init__(self, project_browser: "ProjectBrowserTree") -> None:
            super().__init__()
            self.project_browser = project_browser

    class UpdateRequested(Message):
        def __init__(self, project_browser: "ProjectBrowserTree") -> None:
            super().__init__()
            self.project_browser = project_browser

    class DoubleSelected(Message):
        def __init__(self, project_browser: "ProjectBrowserTree", info: ProjectNodeInfo) -> None:
            super().__init__()
            self.project_browser = project_browser
            self.info = info

    def __init__(self) -> None:
        super().__init__("Project Browser", id=PROJECT_BROWSER_ID)
        self.show_root = False
        self.auto_expand = False
        self._section_nodes: dict[str, Tree.Node[ProjectNodeInfo]] = {}
        self._folder_nodes: dict[tuple[str, str], Tree.Node[ProjectNodeInfo]] = {}
        self._entry_nodes: dict[str, Tree.Node[ProjectNodeInfo]] = {}
        self._dynamic_slugs: set[str] = set()
        self._marks = EntryMarks()
        self._clicks = ClickDeduplicator()
        self._build_tree()

    @property
    def _marked_slugs(self) -> set[str]:
        """The live set of marked slugs, owned by this tree's ``EntryMarks``."""
        return self._marks.slugs

    @property
    def _normal_click_anchor_slug(self) -> str | None:
        return self._marks.anchor_slug

    @_normal_click_anchor_slug.setter
    def _normal_click_anchor_slug(self, slug: str | None) -> None:
        self._marks.anchor_slug = slug

    def _build_tree(self, entries: tuple[ProjectEntry, ...] = PROJECT_ENTRIES) -> None:
        root = self.root
        for category, section_info in PROJECT_SECTION_INFO.items():
            section = root.add(category, data=section_info)
            self._section_nodes[category] = section
            section.expand()
            for entry in entries:
                if entry.category != category:
                    continue
                parent = self._ensure_folder_node(category, str(Path(entry.location).parent))
                leaf = parent.add_leaf(
                    self._entry_label(entry.title, entry.slug),
                    data=ProjectNodeInfo(
                        "entry",
                        entry.title,
                        entry.summary,
                        entry.bullets,
                        entry.location,
                        entry.slug,
                    ),
                )
                self._entry_nodes[entry.slug] = leaf
        root.expand()

    def reset_entries(self, entries: tuple[ProjectEntry, ...]) -> None:
        self.root.remove_children()
        self._wrapped_continuations.clear()
        self._section_nodes.clear()
        self._folder_nodes.clear()
        self._entry_nodes.clear()
        self._dynamic_slugs.clear()
        self._marks.reset()
        self._clicks.reset()
        self._build_tree(entries)
        self.refresh()

    def add_dynamic_entry(
        self,
        *,
        category: str,
        slug: str,
        title: str,
        location: str,
        summary: str,
        bullets: tuple[str, ...],
    ) -> None:
        if slug in self._dynamic_slugs:
            return
        display_location = self._display_location(category, location)
        parent = self._ensure_folder_node(category, str(Path(display_location).parent))
        if parent is None:
            return
        leaf = parent.add_leaf(
            self._entry_label(title, slug),
            data=ProjectNodeInfo(
                "entry",
                title,
                summary,
                bullets,
                display_location,
                slug,
            ),
        )
        parent.expand()
        self._entry_nodes[slug] = leaf
        self._dynamic_slugs.add(slug)

    def _ensure_folder_node(self, category: str, folder_path: str | None) -> Tree.Node[ProjectNodeInfo] | None:
        section = self._section_nodes.get(category)
        if section is None:
            return None
        normalized = "" if folder_path in {None, "", "."} else str(Path(str(folder_path)))
        if not normalized or normalized == ".":
            return section
        current = section
        accumulated: list[str] = []
        for part in Path(normalized).parts:
            if part in {"", "."}:
                continue
            accumulated.append(part)
            key = (category, str(Path(*accumulated)))
            existing = self._folder_nodes.get(key)
            if existing is None:
                folder_info = ProjectNodeInfo(
                    "folder",
                    part,
                    f"Folder in {category.lower()}.",
                    (f"Folder path: {key[1]}",),
                    key[1],
                    None,
                )
                existing = current.add(Text(part), data=folder_info)
                existing.expand()
                self._folder_nodes[key] = existing
            current = existing
        section.expand()
        return current

    def _display_location(self, category: str, location: str) -> str:
        category_root = PROJECT_CATEGORY_FOLDERS.get(category)
        if not category_root:
            return location
        path = Path(location)
        parts = path.parts
        if parts and parts[0] == category_root:
            relative = Path(*parts[1:]) if len(parts) > 1 else Path("")
            return relative.as_posix()
        return location

    def add_folder(self, *, category: str, folder_path: str) -> None:
        self._ensure_folder_node(category, folder_path)
        self.refresh()

    def select_folder(self, *, category: str, folder_path: str) -> bool:
        normalized = str(Path(folder_path))
        node = self._folder_nodes.get((category, normalized))
        if node is None:
            return False
        current = node.parent
        while current is not None:
            current.expand()
            current = current.parent
        node.expand()
        self._sync_tree_lines()
        self.move_cursor(node, animate=False)
        self.refresh()
        return True

    def remove_folder(self, *, category: str, folder_path: str) -> bool:
        normalized = str(Path(folder_path))
        key = (category, normalized)
        node = self._folder_nodes.get(key)
        if node is None:
            return False
        for child in tuple(node.children):
            child.remove()
        node.remove()
        for folder_key in tuple(self._folder_nodes):
            folder_category, folder_note = folder_key
            if folder_category == category and (folder_note == normalized or folder_note.startswith(f"{normalized}/")):
                self._folder_nodes.pop(folder_key, None)
        self.refresh()
        return True

    def add_trash_entry(
        self,
        *,
        slug: str,
        title: str,
        location: str,
        summary: str,
        bullets: tuple[str, ...],
        category: str | None = None,
        folder_path: str = "",
    ) -> None:
        if slug in self._dynamic_slugs:
            return
        section = self._section_nodes.get("Trash")
        if section is None:
            return
        parent = self._ensure_trash_parent(section, category=category, folder_path=folder_path)
        leaf = parent.add_leaf(
            self._entry_label(title, slug),
            data=ProjectNodeInfo(
                "trash_entry",
                title,
                summary,
                bullets,
                location,
                slug,
            ),
        )
        parent.expand()
        self._entry_nodes[slug] = leaf
        self._dynamic_slugs.add(slug)

    def _ensure_trash_parent(
        self,
        section: Tree.Node[ProjectNodeInfo],
        *,
        category: str | None,
        folder_path: str,
    ) -> Tree.Node[ProjectNodeInfo]:
        if not category:
            section.expand()
            return section
        category_key = ("Trash", category)
        category_node = self._folder_nodes.get(category_key)
        if category_node is None:
            category_node = section.add(
                Text(category),
                data=ProjectNodeInfo(
                    "trash_category",
                    category,
                    f"Deleted {category.lower()} staged for restore or permanent deletion.",
                    ("Trash mirror category.",),
                    category,
                    None,
                ),
            )
            category_node.expand()
            self._folder_nodes[category_key] = category_node
        current = category_node
        normalized = "" if folder_path in {"", "."} else str(Path(folder_path))
        accumulated: list[str] = []
        for part in Path(normalized).parts:
            if part in {"", "."}:
                continue
            accumulated.append(part)
            key = ("Trash", str(Path(category, *accumulated)))
            existing = self._folder_nodes.get(key)
            if existing is None:
                folder_note = str(Path(category, *accumulated))
                existing = current.add(
                    Text(part),
                    data=ProjectNodeInfo(
                        "trash_folder",
                        part,
                        f"Deleted folder in {category.lower()}.",
                        (f"Trash folder path: {folder_note}",),
                        folder_note,
                        None,
                    ),
                )
                existing.expand()
                self._folder_nodes[key] = existing
            current = existing
        section.expand()
        return current

    def selected_entry_info(self) -> ProjectNodeInfo | None:
        info = self.selected_info()
        if info is None or info.kind not in ENTRY_KINDS:
            return None
        return info

    def rename_entry(self, slug: str, title: str) -> ProjectNodeInfo | None:
        node = self._entry_nodes.get(slug)
        if node is None or node.data is None or node.data.kind != "entry":
            return None
        new_location = str(Path(*(Path(node.data.note or title).parts[:-1])) / title) if node.data.note else title
        updated = replace(node.data, title=title, note=new_location)
        node.data = updated
        node.set_label(self._entry_label(title, slug))
        return updated

    def move_entry(self, slug: str, *, category: str, title: str, location: str) -> ProjectNodeInfo | None:
        old_node = self._entry_nodes.get(slug)
        if old_node is None or old_node.data is None or old_node.data.kind != "entry":
            return None
        old_summary = old_node.data.summary
        old_bullets = old_node.data.bullets
        display_location = self._display_location(category, location)
        old_node.remove()
        parent = self._ensure_folder_node(category, str(Path(display_location).parent))
        if parent is None:
            return None
        leaf = parent.add_leaf(
            self._entry_label(title, slug),
            data=ProjectNodeInfo("entry", title, old_summary, old_bullets, display_location, slug),
        )
        parent.expand()
        self._entry_nodes[slug] = leaf
        # Removing either conflict entry may select its parent. End on the moved
        # source so queued highlight messages leave its Inspector visible.
        self._sync_tree_lines()
        self.move_cursor(leaf, animate=False)
        return leaf.data

    def _entry_label(self, title: str, slug: str | None, *, width: int | None = None) -> Text:
        prefix = "[*] " if slug in self._marked_slugs else ""
        label = Text(f"{prefix}{self._wrapped_title_lines(title, width=width, prefix_width=len(prefix))[0]}")
        if slug == "current-draft":
            label.stylize("bold")
        return label

    def _wrapped_node_label(self, node: Tree.Node[ProjectNodeInfo], width: int) -> tuple[Text, tuple[str, ...]] | None:
        info = node.data
        if info is None or info.kind not in ENTRY_KINDS:
            return None
        prefix_width = len("[*] ") if info.slug in self._marked_slugs else 0
        continuations = self._wrapped_title_lines(info.title, width=width, prefix_width=prefix_width)[1:]
        return self._entry_label(info.title, info.slug, width=width), continuations

    def action_request_delete(self) -> None:
        self.post_message(self.DeleteRequested(self))

    def _cursor_row(self) -> tuple[Tree.Node[ProjectNodeInfo] | None, ProjectNodeInfo | None]:
        node = self.get_node_at_line(self.cursor_line) if self.cursor_line >= 0 else self.cursor_node
        return node, None if node is None else node.data

    def action_request_update(self) -> None:
        node, info = self._cursor_row()
        if info is not None and info.kind in CONTAINER_KINDS and node is not None:
            self._toggle_expansion(node)
            return
        if info is not None and info.kind == "entry":
            self.post_message(self.UpdateRequested(self))
            return
        super().action_select_cursor()

    def action_select_cursor(self) -> None:
        node, info = self._cursor_row()
        if info is not None and info.kind in CONTAINER_KINDS and node is not None:
            self._toggle_expansion(node)
            return
        super().action_select_cursor()

    def action_toggle_marked_cursor(self) -> None:
        node, info = self._cursor_row()
        if info is None:
            return
        if info.kind in CONTAINER_KINDS and node is not None:
            self._toggle_expansion(node)
            return
        if info.kind not in ENTRY_KINDS:
            return
        self.toggle_marked_entry(info.slug)

    def _claim_click(self, event: events.Click) -> bool:
        handled = self._handle_project_browser_click(event)
        if handled:
            self._mark_click_handled(event)
        return handled

    @on(events.Click)
    def on_click(self, event: events.Click) -> None:
        if self._click_was_handled(event):
            return
        if self._handle_project_browser_click(event):
            self._mark_click_handled(event)

    def _click_was_handled(self, event: events.Click) -> bool:
        return bool(getattr(event, "_exegesis_project_browser_handled", False))

    def _mark_click_handled(self, event: events.Click) -> None:
        setattr(event, "_exegesis_project_browser_handled", True)
        # Stopping bubbling alone still permits Textual's inherited click handler.
        event.prevent_default()

    def _handle_project_browser_click(self, event: events.Click) -> bool:
        line = self._event_line(event)
        if self._is_duplicate_click(event, line):
            event.stop()
            return True
        if line is None:
            return False
        node = self.get_node_at_line(line)
        info = None if node is None else node.data
        route = project_browser_click_route(None if info is None else info.kind, shift=event.shift, chain=event.chain)
        if route is None or node is None or info is None:
            return False
        if route == "extend_marks":
            self._extend_marks_to(node, info, line=line)
        elif route == "open":
            self.cursor_line = self._canonical_line_for_node(node, line)
            self._normal_click_anchor_slug = info.slug
            self.post_message(self.DoubleSelected(self, info))
        elif route == "toggle_container":
            self.cursor_line = self._canonical_line_for_node(node, line)
            self._toggle_expansion(node)
        else:
            self._select_entry_node(node, line=line, remember_anchor=True)
        event.stop()
        return True

    def _extend_marks_to(self, node: Tree.Node[ProjectNodeInfo], info: ProjectNodeInfo, *, line: int) -> None:
        anchor_info = self._multi_select_anchor_info(clicked_slug=info.slug)
        if anchor_info is None:
            self.cursor_line = self._canonical_line_for_node(node, line)
            self.toggle_marked_entry(info.slug)
            return
        previous_count = self._marks.toggle_from_anchor(anchor_info.slug, info.slug)
        self.cursor_line = self._canonical_line_for_node(node, line)
        self._collapse_single_marked_entry(previous_count=previous_count)
        self._refresh_entry_labels({anchor_info.slug, info.slug, *self._marked_slugs})

    def _is_duplicate_click(self, event: events.Click, line: int | None) -> bool:
        signature = (line, event.shift, event.ctrl, event.meta, event.chain, event.button)
        return self._clicks.is_duplicate(signature, event.time)

    def _select_entry_node(
        self,
        node: Tree.Node[ProjectNodeInfo],
        *,
        line: int,
        remember_anchor: bool,
    ) -> None:
        info = node.data
        self.cursor_line = self._canonical_line_for_node(node, line)
        if info is not None and remember_anchor:
            self._normal_click_anchor_slug = info.slug
        if self._marked_slugs:
            self.clear_marked_entries()
        self.post_message(Tree.NodeSelected(node))

    def _canonical_line_for_node(self, node: Tree.Node[ProjectNodeInfo], line: int) -> int:
        return node.line if node.line >= 0 else line

    def _multi_select_anchor_info(self, *, clicked_slug: str | None) -> ProjectNodeInfo | None:
        anchor_info = self._entry_info_for_slug(self._normal_click_anchor_slug)
        if anchor_info is not None and anchor_info.slug != clicked_slug:
            return anchor_info
        return None

    def _entry_info_for_slug(self, slug: str | None) -> ProjectNodeInfo | None:
        if slug is None:
            return None
        node = self._entry_nodes.get(slug)
        if node is None or node.data is None or node.data.kind not in ENTRY_KINDS:
            return None
        return node.data

    def _event_line(self, event: events.Click) -> int | None:
        line = event.style.meta.get("line")
        if isinstance(line, int):
            return line
        node_id = event.style.meta.get("node")
        if node_id is not None:
            try:
                node = self.get_node_by_id(node_id)
            except Exception:
                node = None
            if node is not None and node.line >= 0:
                return node.line
        return int(event.y + self.scroll_y)

    def selected_info(self) -> ProjectNodeInfo | None:
        node = self.cursor_node
        return None if node is None else node.data

    def toggle_marked_entry(self, slug: str | None) -> None:
        if self._entry_info_for_slug(slug) is None:
            return
        previous_count = self._marks.toggle(slug)
        self._collapse_single_marked_entry(previous_count=previous_count)
        self._refresh_entry_labels({slug, *self._marked_slugs})
        self.refresh()

    def mark_entry(self, slug: str | None) -> None:
        if slug is None or slug in self._marked_slugs:
            return
        info = self._entry_info_for_slug(slug)
        if info is None:
            return
        self._marked_slugs.add(slug)
        self._entry_nodes[slug].set_label(self._entry_label(info.title, slug))
        self.refresh()

    def _collapse_single_marked_entry(self, *, previous_count: int) -> None:
        remaining_slug = self._marks.collapse_single(previous_count=previous_count)
        if remaining_slug is None:
            return
        self._refresh_entry_labels({remaining_slug})
        # The remaining item becomes the single selection, without opening it.
        self._sync_tree_lines()
        remaining = self._entry_nodes[remaining_slug]
        self.cursor_line = remaining.line
        if self.is_mounted:
            self.scroll_to_node(remaining, animate=False)

    def _refresh_entry_labels(self, slugs: set[str]) -> None:
        for slug in slugs:
            marked_node = self._entry_nodes.get(slug)
            if marked_node is not None and marked_node.data is not None:
                marked_node.set_label(self._entry_label(marked_node.data.title, slug))

    def marked_entry_infos(self, *, kinds: set[str] | None = None) -> tuple[ProjectNodeInfo, ...]:
        infos: list[ProjectNodeInfo] = []
        for slug in self._marked_slugs:
            node = self._entry_nodes.get(slug)
            if node is None or node.data is None:
                continue
            if kinds is not None and node.data.kind not in kinds:
                continue
            infos.append(node.data)
        return tuple(sorted(infos, key=lambda info: info.title.casefold()))

    def clear_marked_entries(self, slugs: set[str] | None = None) -> None:
        clearing = set(self._marked_slugs if slugs is None else slugs)
        self._marked_slugs.difference_update(clearing)
        self._refresh_entry_labels(clearing)
        self.refresh()

    def selected_category(self) -> str | None:
        info = self.selected_info()
        if info is None:
            return None
        if info.kind == "section":
            return info.title
        if info.kind == "folder":
            return self._category_for_node(self.cursor_node)
        node = self.cursor_node
        return self._category_for_node(node)

    def selected_folder_path(self) -> str:
        info = self.selected_info()
        if info is None:
            return ""
        if info.kind == "folder":
            return info.note or ""
        if info.kind == "entry":
            parent = Path(info.note or info.title).parent
            return "" if str(parent) == "." else parent.as_posix()
        return ""

    def selected_container_info(self) -> ProjectNodeInfo | None:
        info = self.selected_info()
        if info is None or info.kind not in {"folder", "trash_category", "trash_folder"}:
            return None
        return info

    def selected_container_entry_infos(self, *, kinds: set[str]) -> tuple[ProjectNodeInfo, ...]:
        node = self.cursor_node
        if node is None or node.data is None or node.data.kind not in {"folder", "trash_category", "trash_folder"}:
            return ()
        return self.descendant_entry_infos(node, kinds=kinds)

    def descendant_entry_infos(
        self,
        node: Tree.Node[ProjectNodeInfo],
        *,
        kinds: set[str],
    ) -> tuple[ProjectNodeInfo, ...]:
        infos: list[ProjectNodeInfo] = []
        for child in node.children:
            if child.data is None:
                continue
            if child.data.kind in kinds:
                infos.append(child.data)
            elif child.children:
                infos.extend(self.descendant_entry_infos(child, kinds=kinds))
        return tuple(sorted(infos, key=lambda info: (info.note or "", info.title.casefold())))

    def _category_for_node(self, node: Tree.Node[ProjectNodeInfo] | None) -> str | None:
        current = node
        while current is not None:
            if current.data is not None and current.data.kind == "section":
                return current.data.title
            current = current.parent
        return None

    def remove_selected_entry(self) -> ProjectNodeInfo | None:
        node = self.cursor_node
        if node is None or node.data is None or node.data.kind != "entry" or node.data.slug == "current-draft":
            return None
        removed = node.data
        if removed.slug is not None:
            self._entry_nodes.pop(removed.slug, None)
            self._marked_slugs.discard(removed.slug)
        if removed.slug in self._dynamic_slugs:
            self._dynamic_slugs.remove(removed.slug)
        parent = node.parent
        sibling = node.previous_sibling or node.next_sibling or parent
        node.remove()
        if sibling is not None:
            self.move_cursor(sibling, animate=False)
        return removed

    def remove_entry(self, slug: str) -> ProjectNodeInfo | None:
        node = self._entry_nodes.get(slug)
        if node is None or node.data is None or node.data.slug == "current-draft":
            return None
        removed = node.data
        self._entry_nodes.pop(slug, None)
        self._marked_slugs.discard(slug)
        self._dynamic_slugs.discard(slug)
        parent = node.parent
        sibling = node.previous_sibling or node.next_sibling or parent
        node.remove()
        if removed.kind == "trash_entry" and parent is not None:
            self._prune_empty_trash_containers(parent)
            sibling = None
        if sibling is not None:
            self.move_cursor(sibling, animate=False)
        return removed

    def _prune_empty_trash_containers(self, node: Tree.Node[ProjectNodeInfo]) -> None:
        current = node
        while current is not None and current.data is not None and current.data.kind in {"trash_folder", "trash_category"}:
            parent = current.parent
            if current.children:
                break
            folder_note = current.data.note or current.data.title
            for folder_key, folder_node in tuple(self._folder_nodes.items()):
                if folder_node is current or (folder_key[0] == "Trash" and folder_key[1] == folder_note):
                    self._folder_nodes.pop(folder_key, None)
            current.remove()
            current = parent


__all__ = [
    "PROJECT_BROWSER_ID",
    "PROJECT_BROWSER_LABEL_WRAP_WIDTH",
    "ProjectBrowserTree",
]
