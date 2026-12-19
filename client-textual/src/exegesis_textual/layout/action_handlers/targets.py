"""Resolve the document or trash item an action payload names.

These lookups only read the live project mappings on the app; they never fall
back to fixture objects that may outlive the open project.
"""

from __future__ import annotations

from pathlib import Path
import re

from exegesis_textual.panes.document_pane import DocumentPane
from exegesis_textual.panes.project_browser_tree import ProjectBrowserTree


# Phrases that mean "the document open in the editor" rather than a document name.
_ACTIVE_DOCUMENT_PHRASES = frozenset({
    "active",
    "active document",
    "active file",
    "current",
    "current document",
    "current file",
    "open document",
    "opened document",
    "selected document",
    "this document",
    "this file",
    "active transcript",
    "current transcript",
    "open transcript",
    "opened transcript",
    "selected transcript",
    "this transcript",
})
_LOOKUP_STOP_WORDS = frozenset({
    "a",
    "an",
    "and",
    "document",
    "file",
    "from",
    "in",
    "item",
    "of",
    "recover",
    "restore",
    "the",
    "this",
    "trash",
    "trashed",
})


class ActionTargetsMixin:
    def _find_document_slug(self, document: str) -> str | None:
        if not document:
            return None
        needle = document.casefold()
        # Global fixture objects may outlive a project. Resolve only live project mappings.
        exact, partial = [], []
        for slug, document_id in self._document_id_by_slug.items():
            fixture = self.document_registry.get(slug)
            if fixture is None:
                continue
            candidates = {slug.casefold(), document_id.casefold(), fixture.title.casefold(), fixture.location.casefold()}
            if needle in candidates:
                exact.append(slug)
            elif any(needle in candidate for candidate in candidates):
                partial.append(slug)
        matches = exact or partial
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _lookup_variants(value: object) -> set[str]:
        text = str(value or "").strip()
        if not text:
            return set()
        normalized = " ".join(text.replace("\\", "/").split()).casefold()
        path = Path(normalized)
        variants = {normalized}
        if path.name:
            variants.add(path.name)
            variants.add(Path(path.name).stem)
        if path.stem:
            variants.add(path.stem)
        if normalized.endswith(".md"):
            variants.add(normalized[:-3])
        return {variant for variant in variants if variant}

    @staticmethod
    def _lookup_tokens(value: object) -> set[str]:
        text = str(value or "").casefold()
        if not text:
            return set()
        return {
            token
            for token in re.findall(r"[a-z0-9]+", text)
            if token not in _LOOKUP_STOP_WORDS and (len(token) > 2 or token.isdigit())
        }

    @staticmethod
    def _coerce_dispatch_int(value: object) -> int | None:
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _find_project_document_slug(self, document: object) -> str | None:
        document_text = str(document or "").strip()
        active_slug = self.query_one(DocumentPane).active_document.slug
        active_project_slug = active_slug if active_slug in self._document_id_by_slug else None
        if document_text:
            if document_text.casefold() in _ACTIVE_DOCUMENT_PHRASES:
                return active_project_slug
            slug = self._find_document_slug(document_text)
            if slug in self._document_id_by_slug:
                return slug
            return None
        if active_project_slug is not None:
            return active_project_slug
        selected = self.query_one(ProjectBrowserTree).selected_entry_info()
        if selected is not None and selected.kind == "entry" and selected.slug in self._document_id_by_slug:
            return selected.slug
        return None

    def _find_trash_slug(self, item: object, *, allow_selected: bool = True) -> str | None:
        requested = str(item or "").strip().replace("\\", "/")
        if not requested:
            if not allow_selected:
                return None
            selected = self.query_one(ProjectBrowserTree).selected_entry_info()
            return selected.slug if selected is not None and selected.slug in self._trash_id_by_slug else None

        identities = {
            slug: (slug, trash_id, str(self._trash_metadata_by_slug.get(slug, {}).get("original_id") or ""))
            for slug, trash_id in self._trash_id_by_slug.items()
        }
        exact = [slug for slug, candidates in identities.items() if requested in candidates]
        if exact:
            return exact[0] if len(exact) == 1 else None

        folded = requested.casefold()
        canonical = [
            slug for slug, candidates in identities.items()
            if any(value.casefold() == folded for value in candidates)
        ]
        if canonical:
            return canonical[0] if len(canonical) == 1 else None
        if "/" in requested:
            # An explicit path may omit .md but must never resolve by basename.
            paths = [
                slug for slug, (_, _, original_id) in identities.items()
                if original_id.casefold().removesuffix(".md") == folded
            ]
            return paths[0] if len(paths) == 1 else None

        needles = self._lookup_variants(requested)
        needle_tokens = self._lookup_tokens(item)
        names, partial = [], []
        for slug, trash_id in self._trash_id_by_slug.items():
            parts = self._trash_search_parts(
                slug, trash_id, self.document_registry.get(slug), self._trash_metadata_by_slug.get(slug, {}),
            )
            if any(needles & self._lookup_variants(part) for part in parts):
                names.append(slug)
                continue
            haystack = " ".join(parts).casefold()
            if any(needle in haystack for needle in needles) or (
                needle_tokens and needle_tokens.issubset(self._lookup_tokens(haystack))
            ):
                partial.append(slug)
        matches = names or partial
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _trash_search_parts(slug: str, trash_id: str, fixture: object | None, metadata: dict[str, object]) -> tuple[str, ...]:
        original_id = str(metadata.get("original_id") or "")
        display_label = str(metadata.get("display_label") or "")
        original_path = Path(original_id) if original_id else Path()
        fixture_title = str(getattr(fixture, "title", "") or "")
        fixture_location = str(getattr(fixture, "location", "") or "")
        return tuple(
            part
            for part in (
                slug,
                trash_id,
                original_id,
                original_path.name if original_id else "",
                original_path.stem if original_id else "",
                " ".join(original_path.parts) if original_id else "",
                display_label,
                Path(display_label).stem if display_label else "",
                fixture_title,
                Path(fixture_title).stem if fixture_title else "",
                fixture_location,
            )
            if part
        )
