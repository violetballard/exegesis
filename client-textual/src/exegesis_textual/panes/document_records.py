"""Per-document records the document pane keeps beside its document registry.

The registry holds each document's title and content. ``DocumentRecords``
holds what the pane knows about a document while it is shown: a pending
rewrite or draft preview, the last search selection, the view status (live,
trashed or source deleted) and the stored document a read-only snapshot was
taken from. Keeping them in one place means a removed document or a project
reset drops every record together, and the read-only rule reads them in one
place. Nothing here touches a widget.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from exegesis_textual.panes.document_preview import PendingRewritePreview

READ_ONLY_VIEW_STATUSES = frozenset({"trashed", "source_deleted"})


@dataclass
class DocumentRecords:
    pending_previews: dict[str, PendingRewritePreview] = field(default_factory=dict)
    search_selection_ranges: dict[str, tuple[int, int]] = field(default_factory=dict)
    view_statuses: dict[str, str] = field(default_factory=dict)
    snapshot_source_document_ids: dict[str, str] = field(default_factory=dict)

    def set_view_status(self, slug: str, status: str | None) -> None:
        if status is None:
            self.view_statuses.pop(slug, None)
        else:
            self.view_statuses[slug] = status

    def set_snapshot_source(self, slug: str, source_document_id: str | None) -> None:
        if source_document_id:
            self.snapshot_source_document_ids[slug] = source_document_id
        else:
            self.snapshot_source_document_ids.pop(slug, None)

    def is_read_only(self, slug: str) -> bool:
        """A document is read-only while it previews a change or is trashed or deleted."""
        return slug in self.pending_previews or self.view_statuses.get(slug) in READ_ONLY_VIEW_STATUSES

    def find_preview(self, patch_id: str) -> tuple[str | None, PendingRewritePreview | None]:
        for slug, preview in self.pending_previews.items():
            if preview.patch_id == patch_id:
                return slug, preview
        return None, None

    def forget(self, slug: str) -> None:
        """Drop every record kept for one document."""
        self.view_statuses.pop(slug, None)
        self.snapshot_source_document_ids.pop(slug, None)
        self.pending_previews.pop(slug, None)
        self.search_selection_ranges.pop(slug, None)

    def clear(self) -> None:
        """Drop every record kept for every document."""
        self.pending_previews.clear()
        self.search_selection_ranges.clear()
        self.view_statuses.clear()
        self.snapshot_source_document_ids.clear()


__all__ = ["READ_ONLY_VIEW_STATUSES", "DocumentRecords"]
