import unittest

from exegesis_textual.panes.document_preview import PendingRewritePreview
from exegesis_textual.panes.document_records import DocumentRecords


def _preview(slug: str, patch_id: str) -> PendingRewritePreview:
    return PendingRewritePreview(
        patch_id=patch_id,
        document_slug=slug,
        target_range=(0, 0),
        original_text="",
        proposed_text="new",
        instruction_text="draft",
        source_chat_slug="chat-main",
    )


def _filled_records() -> DocumentRecords:
    records = DocumentRecords()
    for slug in ("one", "two"):
        records.pending_previews[slug] = _preview(slug, f"patch-{slug}")
        records.search_selection_ranges[slug] = (1, 3)
        records.set_view_status(slug, "trashed")
        records.set_snapshot_source(slug, f"memos/{slug}.md")
    return records


class DocumentRecordsTests(unittest.TestCase):
    def test_view_status_and_snapshot_source_none_or_empty_drop_the_record(self):
        records = DocumentRecords()
        records.set_view_status("doc", "trashed")
        records.set_snapshot_source("doc", "memos/doc.md")
        self.assertEqual(records.view_statuses, {"doc": "trashed"})
        self.assertEqual(records.snapshot_source_document_ids, {"doc": "memos/doc.md"})
        records.set_view_status("doc", None)
        records.set_snapshot_source("doc", "")
        self.assertEqual(records.view_statuses, {})
        self.assertEqual(records.snapshot_source_document_ids, {})
        records.set_snapshot_source("doc", None)
        self.assertEqual(records.snapshot_source_document_ids, {})

    def test_read_only_while_previewing_or_trashed_or_source_deleted(self):
        records = DocumentRecords()
        self.assertFalse(records.is_read_only("doc"))
        records.set_view_status("doc", "live")
        self.assertFalse(records.is_read_only("doc"))
        for status in ("trashed", "source_deleted"):
            records.set_view_status("doc", status)
            self.assertTrue(records.is_read_only("doc"))
        records.set_view_status("doc", None)
        records.pending_previews["doc"] = _preview("doc", "patch-1")
        self.assertTrue(records.is_read_only("doc"))

    def test_find_preview_by_patch_id(self):
        records = _filled_records()
        slug, preview = records.find_preview("patch-two")
        self.assertEqual(slug, "two")
        self.assertIs(preview, records.pending_previews["two"])
        self.assertEqual(records.find_preview("missing"), (None, None))

    def test_forget_drops_every_record_for_one_document_only(self):
        records = _filled_records()
        records.forget("one")
        for mapping in (
            records.pending_previews,
            records.search_selection_ranges,
            records.view_statuses,
            records.snapshot_source_document_ids,
        ):
            self.assertEqual(list(mapping), ["two"])
        records.forget("absent")

    def test_clear_drops_every_record(self):
        records = _filled_records()
        records.clear()
        self.assertEqual(records, DocumentRecords())


if __name__ == "__main__":
    unittest.main()
