from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from exegesis_textual.layout.history_view import format_history, history_change_text, PREVIEW_CHARS, PREVIEW_LINES


class HistoryChangeTests(unittest.TestCase):
    def row(self, content, parents=("base",)):
        return {"version_id": "edit", "content": content, "parent_version_ids": list(parents), "metadata": {"content_origin_actor": "human"}}

    def test_unchanged_versions_omit_the_redundant_sentence_without_extra_gaps(self):
        for origin in ("human", "model"):
            for operation in (None, "rename", "restore_as"):
                with self.subTest(origin=origin, operation=operation):
                    base = {"version_id": "base", "content": "Same saved text.", "metadata": {"content_origin_actor": "human"}}
                    child = self.row(base["content"])
                    child["metadata"].update(content_origin_actor=origin, operation=operation)
                    child["authorship"] = {"envelope_valid": True, "lifecycle": {"operation": "rename", "original_label": "memos/old.md", "new_label": "memos/new.md"}}
                    rows, original = [child, base], deepcopy([child, base])
                    rendered = format_history(rows)
                    self.assertNotIn("No text changes.", rendered)
                    self.assertEqual(rendered.count("Same saved text."), 1)
                    self.assertNotIn("\n\n\n##", rendered)
                    self.assertFalse(rendered.endswith("\n"))
                    if operation == "rename":
                        self.assertIn("**Original name:**", rendered)
                        self.assertIn("**New name:**", rendered)
                    self.assertEqual(rows, original)

    def test_authored_text_matching_the_omitted_sentence_is_not_hidden(self):
        rows = [{"version_id": "base", "content": "", "metadata": {}}, self.row("No text changes.")]
        text = format_history(rows)
        self.assertIn("```markdown\nNo text changes.\n```", text)

    def test_accepted_addition_and_manual_replacement_exclude_unchanged_document(self):
        for origin, before, after, heading, expected in (
            ("model", "Unchanged beginning.\nUnchanged ending.", "Unchanged beginning.\nNew abstract.\nUnchanged ending.", "Added text", "New abstract."),
            ("human", "Unchanged beginning. Old wording. Unchanged ending.", "Unchanged beginning. Better wording. Unchanged ending.", "Changed text", "Better"),
        ):
            with self.subTest(origin=origin):
                row = self.row(after)
                row["metadata"]["content_origin_actor"] = origin
                original = deepcopy(row)
                text = history_change_text(row, {"base": {"content": before}})
                self.assertIn("### " + heading, text)
                self.assertIn(expected, text)
                self.assertNotIn("Unchanged beginning.", text)
                self.assertNotIn("Unchanged ending.", text)
                self.assertEqual(row, original)

    def test_separate_changes_are_not_joined_with_unchanged_middle(self):
        before = "Start old.\nMiddle stays exactly the same.\nEnd old."
        text = history_change_text(self.row("Start new.\nMiddle stays exactly the same.\nEnd revised."), {"base": {"content": before}})
        self.assertIn("new.", text)
        self.assertIn("revised.", text)
        self.assertNotIn("Middle stays exactly the same.", text)

    def test_whole_document_has_bounded_preview_and_rejected_excerpts_stay_intact(self):
        content = "Beginning of document.\n" + "Long body. " * 1_000 + "END_OF_FULL_CONTENT"
        row = self.row(content, ())
        original = deepcopy(row)
        text = format_history([row])
        self.assertIn("### Document preview", text)
        self.assertIn("Beginning of document.", text)
        self.assertNotIn("More text not shown.", text)
        self.assertNotIn("END_OF_FULL_CONTENT", text)
        self.assertLess(len(text), PREVIEW_CHARS + 1_000)
        self.assertEqual(row, original)
        from exegesis_textual.layout.history_view import format_rejection
        rejected = format_rejection({"proposal_type": "draft", "proposed_content": content})
        self.assertIn("Proposed text (not saved)", rejected)
        self.assertIn("END_OF_FULL_CONTENT", rejected)

    def test_preview_line_limit_and_whole_removal_use_the_heading_without_a_footer(self):
        lines = [f"Line {index:02d}." for index in range(PREVIEW_LINES + 1)]
        content = "\n".join(lines)
        for row, parents, heading in (
            (self.row(content, ()), {}, "Document preview"),
            (self.row(""), {"base": {"content": content}}, "Removed text preview"),
        ):
            with self.subTest(heading=heading):
                text = history_change_text(row, parents)
                self.assertEqual(text.splitlines(), [f"### {heading}", "", "```markdown", *lines[:PREVIEW_LINES], "```"])
        self.assertEqual(history_change_text(self.row(""), {"base": {"content": "Short removal."}}).splitlines()[0],
                         "### Removed text")

    def test_long_added_excerpts_are_not_confused_with_whole_document_snapshots(self):
        added = "New passage. " * 1_000 + "LAST_ADDED_WORD"
        for before in ("Existing material.", "Existing material.\n"):
            with self.subTest(trailing_newline=before.endswith("\n")):
                text = history_change_text(self.row(before + "\n\n" + added), {"base": {"content": before}})
                self.assertIn("### Added text", text)
                self.assertIn("LAST_ADDED_WORD", text)
                self.assertNotIn("Existing material.", text)

    def test_recorded_parent_wins_over_timestamp_order_and_nearby_versions(self):
        row = self.row("Recorded parent. Added sentence.")
        row["created_at"] = "2026-01-01T00:00:00+00:00"
        rows = [row, {"version_id": "unrelated", "content": "Do not compare against me.", "created_at": "2026-02-01T00:00:00+00:00"}, {"version_id": "base", "content": "Recorded parent.", "created_at": "2026-03-01T00:00:00+00:00"}]
        text = history_change_text(row, {item["version_id"]: item for item in rows})
        self.assertIn("Added sentence.", text)
        self.assertNotIn("Recorded parent.", text)
        self.assertNotIn("Do not compare", text)

    def test_missing_and_multiple_parents_do_not_invent_a_diff(self):
        for parents, notice in ((("missing",), "earlier version is unavailable"), (("base", "other"), "multiple parents")):
            with self.subTest(parents=parents):
                text = history_change_text(self.row("Current document.", parents), {"base": {"content": "Earlier content."}})
                self.assertIn(notice, text)
                self.assertIn("Document preview", text)
                self.assertNotIn("### Added text", text)

    def test_deletions_formatting_and_noop_versions_are_explicit(self):
        self.assertIn("### Removed text", history_change_text(self.row("Keep. End."), {"base": {"content": "Keep. Removed phrase. End."}}))
        self.assertEqual(history_change_text(self.row("Same text."), {"base": {"content": "Same text."}}), "No text changes.")
        self.assertEqual(history_change_text(self.row("Same\n\ntext."), {"base": {"content": "Same text."}}), "Formatting changed.")

    def test_heavy_rewrites_do_not_run_unbounded_sequence_comparison(self):
        with patch("exegesis_textual.layout.history_view.SequenceMatcher", side_effect=AssertionError("Unbounded diff")):
            text = history_change_text(self.row("New " * 10_000), {"base": {"content": "Old " * 10_000}})
        self.assertIn("Large text change", text)
        self.assertIn("### Document preview", text)
        self.assertNotIn("More text not shown.", text)

    def test_parent_outside_history_window_is_same_document_and_read_only(self):
        from exegesis_engine.api import ExegesisAppService
        from exegesis_engine.storage.project_store import ProjectStore
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        with tempfile.TemporaryDirectory() as tmp:
            store = ProjectStore(Path(tmp), password="history-test-password")
            store.create_document("memo.md", "Original paragraph.")
            store.write_document("memo.md", "Original paragraph. New addition.")
            rows = store.get_document_history("memo.md")
            service = ExegesisAppService()
            service._project_store = store
            adapter = ShellEngineAdapter(service=service)
            encrypted = store.db._db_path.read_bytes()
            with patch.object(service, "read_document_history", return_value=rows[:1]):
                history, decisions = adapter.document_history_view("memo.md")
            self.assertEqual(decisions, [])
            self.assertIn("history_display_parent", history[0])
            self.assertNotIn("history_display_parent", rows[0])
            text = format_history(history)
            self.assertIn("New addition.", text)
            self.assertNotIn("Original paragraph.", text)
            self.assertEqual(store.db._db_path.read_bytes(), encrypted)
            store.create_document("other.md", "Other document secret.")
            foreign = store.get_document_history("other.md")[0]
            row = {**rows[0], "parent_version_ids": [foreign["version_id"]]}
            with patch.object(service, "read_document_history", return_value=[row]):
                history, _ = adapter.document_history_view("memo.md")
            self.assertNotIn("history_display_parent", history[0])
            self.assertNotIn("Other document secret.", format_history(history))
