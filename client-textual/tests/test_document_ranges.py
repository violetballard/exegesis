import unittest

from exegesis_textual.panes.document_pane import (
    DocumentFixture,
    _location_from_offset,
    _offset_from_location,
    store_snapshot_fixture,
)
from exegesis_textual.panes.document_ranges import (
    clamp_range,
    first_excerpt_line,
    generated_insert_range,
    generated_preview_target,
    location_from_offset,
    offset_from_location,
    selection_offsets,
)

TEXT = "# Title\n\nFirst line.\nSecond"


class OffsetLocationTests(unittest.TestCase):
    def test_document_pane_names_are_the_shared_helpers(self):
        self.assertIs(_offset_from_location, offset_from_location)
        self.assertIs(_location_from_offset, location_from_offset)

    def test_round_trip_and_clamping(self):
        for offset in range(len(TEXT) + 1):
            self.assertEqual(offset_from_location(TEXT, location_from_offset(TEXT, offset)), offset)
        self.assertEqual(location_from_offset(TEXT, -5), (0, 0))
        self.assertEqual(location_from_offset(TEXT, 999), (3, 6))
        self.assertEqual(offset_from_location(TEXT, (99, 0)), len(TEXT) - len("Second"))
        self.assertEqual(offset_from_location(TEXT, (0, 99)), len(TEXT))

    def test_selection_offsets_are_ordered(self):
        self.assertEqual(selection_offsets(TEXT, (2, 5), (2, 0)), (9, 14))
        self.assertEqual(selection_offsets(TEXT, (2, 0), (2, 5)), (9, 14))
        self.assertEqual(selection_offsets(TEXT, (1, 0), (1, 0)), (8, 8))


class RangeRuleTests(unittest.TestCase):
    def test_clamp_range_orders_then_clamps(self):
        self.assertEqual(clamp_range((5, 2), 10), (2, 5))
        self.assertEqual(clamp_range((-3, 40), 10), (0, 10))
        self.assertEqual(clamp_range((40, -3), 10), (0, 10))
        self.assertEqual(clamp_range((12, 15), 10), (10, 10))

    def test_generated_insert_range(self):
        self.assertEqual(generated_insert_range(2, 6), (2, 6))
        self.assertEqual(generated_insert_range(4, 4), (4, 4))
        self.assertIsNone(generated_insert_range(0, 0))

    def test_generated_preview_target(self):
        self.assertEqual(generated_preview_target(TEXT, 9, 14), ((9, 14), "First"))
        self.assertEqual(generated_preview_target(TEXT, 9, 9), ((9, 9), ""))
        self.assertEqual(generated_preview_target(TEXT, 0, 0), ((len(TEXT), len(TEXT)), ""))

    def test_first_excerpt_line_skips_blanks_and_headings(self):
        self.assertEqual(first_excerpt_line(TEXT, "fallback"), "First line.")
        self.assertEqual(first_excerpt_line("# Only\n\n   \n## Heading", "fallback"), "fallback")
        self.assertEqual(first_excerpt_line("", "fallback"), "fallback")


class StoreSnapshotFixtureTests(unittest.TestCase):
    def test_new_snapshot_is_registered_read_only_with_transcript_rule(self):
        registry = {}
        store_snapshot_fixture(registry, slug="snap", title="Snap", content="body", document_type="memo",
                               source_document_id="transcripts/one.md")
        fixture = registry["snap"]
        self.assertEqual((fixture.title, fixture.location, fixture.content, fixture.document_type),
                         ("Snap", "snap", "body", "memo"))
        self.assertEqual(fixture.summary, "Read-only basket snapshot.")
        self.assertTrue(fixture.is_transcript)

    def test_existing_snapshot_is_refreshed_and_transcript_flag_resynchronised(self):
        existing = DocumentFixture(slug="snap", title="Old", location="memos/old.md", summary="kept",
                                   content="old", document_type="transcript", is_transcript=True)
        registry = {"snap": existing}
        store_snapshot_fixture(registry, slug="snap", title="New", content="new", document_type="memo",
                               source_document_id="memos/new.md")
        self.assertIs(registry["snap"], existing)
        self.assertEqual((existing.title, existing.content, existing.document_type, existing.location, existing.summary),
                         ("New", "new", "memo", "memos/old.md", "kept"))
        self.assertFalse(existing.is_transcript)
        store_snapshot_fixture(registry, slug="snap", title="New", content="new", document_type="memo",
                               source_document_id=None)
        self.assertFalse(existing.is_transcript)
        store_snapshot_fixture(registry, slug="transcript-snap", title="T", content="t", document_type="memo",
                               source_document_id=None)
        self.assertTrue(registry["transcript-snap"].is_transcript)


if __name__ == "__main__":
    unittest.main()
