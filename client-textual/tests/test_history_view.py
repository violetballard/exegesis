from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from textual.app import App
from textual.selection import SELECT_ALL
from textual.widgets import Button, Markdown, Static, TextArea

from exegesis_textual.layout.history_view import format_history, format_history_text, format_rejection, history_change_text
from exegesis_textual.layout.trust_modals import ReadOnlyTextModal


def sample_history():
    from exegesis_textual.services.project_fixtures import default_project_fixture_content
    content = default_project_fixture_content("project-root-memo")
    return [
        {"version_id": "fixture-version-2", "created_at": "2026-10-06T22:17:05+00:00", "content": content + "\n!",
         "parent_version_ids": ["fixture-version-1"],
         "metadata": {"content_origin_actor": "human"}, "authorship": {"author_principal_id": "fixture-local-author",
         "signature_valid": True, "envelope_valid": True}},
        {"version_id": "fixture-version-1", "created_at": "2026-10-06T22:16:13+00:00", "content": content,
         "metadata": {"content_origin_actor": "import"}},
    ]


class HistoryViewTests(unittest.IsolatedAsyncioTestCase):
    def test_paragraph_insertion_and_removal_preserve_the_full_text(self):
        before = "# Current Draft\n\nThis project is a synthetic fixture.\n\nThe original body stays.\n"
        added = "This disposable fixture verifies that a reviewed proposal matches the saved draft."
        after = before.replace("This project", added + "\n\nThis project")
        for previous, current, label in ((before, after, "Added text"), (after, before, "Removed text")):
            with self.subTest(label=label):
                parent = {"version_id": "v1", "content": previous}
                row = {"version_id": "v2", "parent_version_ids": ["v1"], "content": current}
                self.assertEqual(history_change_text(row, {"v1": parent}),
                                 f"### {label}\n\n```markdown\n{added}\n```")

    def test_verified_lifecycle_displays_original_and_new_names_and_locations(self):
        from exegesis_textual.layout.history_view import _code
        for old, new, heading in (("memos/old.md", "memos/new.md", "Renamed document"),
                                  ("memos/old.md", "memos/folder/old.md", "Moved document"),
                                  ("memos/old.md", "memos/folder/new.md", "Renamed and moved document"),
                                  ("old.md", "new.md", "Renamed document")):
            for origin in ("human", "model"):
                with self.subTest(old=old, new=new, origin=origin):
                    row = {"version_id": "v2", "content": "Unchanged.", "metadata": {"operation": "rename", "content_origin_actor": origin},
                        "authorship": {"envelope_valid": True, "signature_valid": True,
                            "lifecycle": {"operation": "rename", "original_label": old, "new_label": new}}}
                    if origin == "model":
                        row["authorship"].update(producing_model_id="fixture-model", producing_provider="fixture-provider", producing_runtime="fixture-runtime")
                    original = copy.deepcopy(row)
                    text = format_history([row])
                    self.assertTrue(text.startswith(f"## {heading}\n"))
                    self.assertIn("**Original name:** " + _code("old.md"), text)
                    self.assertIn("**New name:** " + _code(new.rsplit("/", 1)[-1]), text)
                    self.assertIn("**Original location:** " + _code("memos" if "/" in old else "Project root"), text)
                    self.assertIn("**New location:** " + _code(new.rsplit("/", 1)[0] if "/" in new else "Project root"), text)
                    if origin == "model":
                        self.assertIn("fixture-provider", text)
                        self.assertIn("fixture-runtime", text)
                    self.assertEqual(row, original)

    def test_lifecycle_names_never_come_from_unverified_or_current_metadata(self):
        from exegesis_textual.layout.history_view import _code
        for evidence in ({}, {"envelope_valid": False, "lifecycle": {"operation": "rename", "original_label": "forged-old.md", "new_label": "forged-new.md"}},
                         {"envelope_valid": True, "lifecycle": "invalid"}):
            row = {"version_id": "v2", "content": "Text.", "metadata": {"operation": "rename", "original_label": "invented-old.md", "new_label": "current-name.md"}, "authorship": evidence}
            original = copy.deepcopy(row)
            text = format_history([row])
            self.assertIn("**Original name:** " + _code("Not recorded"), text)
            self.assertIn("**New name:** " + _code("Not recorded"), text)
            for value in ("forged-old.md", "forged-new.md", "invented-old.md", "current-name.md"):
                self.assertNotIn(value, text)
            self.assertEqual(row, original)

    def test_lifecycle_names_are_inert_markdown_and_preserve_missing_values(self):
        from exegesis_textual.layout.history_view import _code
        old = "memos/old`[link].md"
        row = {"version_id": "v2", "content": "Text.", "metadata": {"operation": "rename"},
            "authorship": {"envelope_valid": True, "lifecycle": {"operation": "rename", "original_label": old, "new_label": None}}}
        text = format_history([row])
        self.assertIn("**Original name:** " + _code("old`[link].md"), text)
        self.assertIn("**New name:** " + _code("Not recorded"), text)

    def test_lifecycle_evidence_uses_the_verified_event_without_republishing_history(self):
        from types import SimpleNamespace
        from exegesis_engine.api.app_service import ExegesisAppService
        from exegesis_engine.storage.sqlite_store import TrustStoreDB
        with tempfile.TemporaryDirectory() as temporary:
            db = TrustStoreDB(Path(temporary), password="synthetic-lifecycle-password")
            db.system_write_document("fixture-doc", "Same text.", label="memos/original.md")
            version = db.system_rename_document("fixture-doc", "memos/folder/updated.md", "Same text.")
            service = ExegesisAppService()
            service._project_store = SimpleNamespace(db=db)
            later = db.system_rename_document("fixture-doc", "memos/latest.md", "Same text.")
            before = db._db_path.read_bytes()
            history = db.get_document_history("fixture-doc")
            evidence = service.get_mutation_authorship_evidence(version)
            self.assertTrue(evidence["envelope_valid"])
            self.assertEqual(evidence["lifecycle"], {"operation": "rename", "original_label": "memos/original.md", "new_label": "memos/folder/updated.md"})
            self.assertEqual(service.get_mutation_authorship_evidence(later)["lifecycle"],
                             {"operation": "rename", "original_label": "memos/folder/updated.md", "new_label": "memos/latest.md"})
            self.assertEqual(db.get_document_history("fixture-doc"), history)
            self.assertEqual(db._db_path.read_bytes(), before)
            with db._connect() as conn:
                payload = json.loads(conn.execute("SELECT payload FROM audit_provenance WHERE event_id=?", (evidence["event_id"],)).fetchone()[0])
                payload["original_label"] = "forged-name.md"
                conn.execute("UPDATE audit_provenance SET payload=? WHERE event_id=?", (json.dumps(payload), evidence["event_id"]))
            tampered = db._db_path.read_bytes()
            invalid = service.get_mutation_authorship_evidence(version)
            self.assertFalse((invalid or {}).get("envelope_valid"))
            self.assertNotIn("lifecycle", invalid or {})
            self.assertNotIn("forged-name.md", json.dumps(invalid))
            self.assertEqual(db._db_path.read_bytes(), tampered)

    def test_plain_history_includes_the_same_verified_lifecycle_details(self):
        for origin in ("human", "model"):
            row = {"version_id": "v2", "content": "Saved text.", "metadata": {"operation": "rename", "content_origin_actor": origin},
                "authorship": {"envelope_valid": True, "lifecycle": {"operation": "rename", "original_label": "memos/old.md", "new_label": "memos/folder/new.md"}}}
            text = format_history_text([row])
            self.assertIn("Renamed and moved document", text)
            for value in ("Original name: old.md", "New name: new.md", "Original location: memos", "New location: memos/folder"):
                self.assertIn(value, text)
            self.assertNotIn("##", text)
            self.assertNotIn("**", text)

    def test_rename_heading_distinguishes_lifecycle_from_writing_without_relabeling_origin(self):
        from exegesis_textual.layout.history_view import _code
        for origin in ("human", "model"):
            with self.subTest(origin=origin):
                row = {"version_id": "rename-v2", "content": "Same saved text.", "metadata": {"operation": "rename", "content_origin_actor": origin},
                    "authorship": {"author_principal_id": "author-1", "signature_valid": True, "envelope_valid": True}}
                if origin == "model":
                    row["authorship"].update(producing_model_id="qa-producer-v2", producing_provider="mistral", producing_runtime="provider-api")
                original = copy.deepcopy(row)
                rendered = format_history([row])
                self.assertTrue(rendered.startswith("## Renamed document\n"))
                self.assertNotIn("## Manual edit\n", rendered)
                self.assertNotIn("## Model-assisted writing\n", rendered)
                self.assertIn("**Origin:** " + _code("Model-assisted writing" if origin == "model" else "Manual edit"), rendered)
                self.assertIn("**Writing model:** " + _code("qa-producer-v2" if origin == "model" else "Not recorded"), rendered)
                self.assertEqual(row, original)

    def test_model_versions_and_rejections_share_all_attribution_fields(self):
        from exegesis_textual.layout.history_view import model_history_fields
        version = {"version_id": "v2", "metadata": {"content_origin_actor": "model"}, "content": "Saved writing",
            "proposal_ids": ["p2"], "base_version_ids": ["v1"], "authorship": {"producing_model_id": "qa-producer-v2",
            "producing_provider": "provider-2", "producing_runtime": "runtime-2", "author_principal_id": "author-2",
            "decision_maker": "user", "signature_valid": True, "envelope_valid": True}}
        rejection = {"status": "rejected", "origin": "model", "proposal_id": "p1", "base_version_id": "v1",
            "model_id": "qa-producer-v1", "provider": "provider-1", "runtime": "runtime-1", "decision_actor": "user",
            "author_principal_id": "unverified-claim", "proposed_content": "Not saved", "verified": True}
        original = copy.deepcopy((version, rejection))
        saved_fields, rejected_fields = dict(model_history_fields(version)), dict(model_history_fields(rejection, rejected=True))
        self.assertEqual(list(saved_fields), list(rejected_fields))
        self.assertEqual(set(saved_fields), {"Origin", "Writing model", "Provider", "Runtime", "Author identity",
            "Decision by", "Verification", "Version ID", "Proposal ID", "Based on version"})
        self.assertEqual(saved_fields["Provider"], "provider-2")
        self.assertEqual(rejected_fields["Runtime"], "runtime-1")
        self.assertEqual(saved_fields["Origin"], rejected_fields["Origin"])
        self.assertEqual(saved_fields["Proposal ID"], "p2")
        self.assertEqual(rejected_fields["Author identity"], "Not recorded")
        self.assertEqual(rejected_fields["Version ID"], "Not created")
        rendered = format_history([version], decisions=[rejection])
        for label in saved_fields:
            self.assertEqual(rendered.count(f"**{label}:**"), 2)
        self.assertNotIn("unverified-claim", rendered)
        self.assertEqual((version, rejection), original)
        missing = copy.deepcopy(version)
        missing["authorship"].pop("producing_provider")
        missing["metadata"]["provider"] = "do-not-infer"
        self.assertEqual(dict(model_history_fields(missing))["Provider"], "Not recorded")

    def test_saved_model_history_projects_only_verified_matching_proposal_links(self):
        from contextlib import nullcontext
        from exegesis_engine.api import ExegesisAppService
        from exegesis_engine.storage.project_transactions import StoreTransaction
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        service = ExegesisAppService()
        store = service._project_store = Mock()
        store.db.store_transaction.return_value = nullcontext(
            StoreTransaction(Mock(), "read_only", outermost=True),
        )
        store.get_document_history.return_value = [{"version_id": "v2", "metadata": {"content_origin_actor": "model"}}]
        service.get_mutation_authorship_evidence = Mock(return_value={
            "model_run_id": "run-2", "instruction_message_id": "inst-2", "parent_version_ids": ["v1"],
        })
        good = {"proposal_id": "p2", "status": "accepted", "resulting_version_id": "v2", "base_version_id": "v1", "model_run_id": "run-2", "instruction_message_id": "inst-2"}
        store.db.get_proposals_for_document.return_value = [good, {**good, "proposal_id": "wrong-run", "model_run_id": "run-1"}, {**good, "proposal_id": "rejected", "status": "rejected"}]
        service.verify_proposal_link = Mock(return_value=True)
        row = ShellEngineAdapter(service=service).document_history("doc")[0]
        self.assertEqual(row["proposal_ids"], ["p2"])
        self.assertEqual(row["base_version_ids"], ["v1"])
        service.verify_proposal_link.assert_called_once_with("p2")
        store.write_document.assert_not_called()

    def test_proposal_getters_work_inside_readonly_snapshot_without_republishing_database(self):
        from exegesis_engine.storage.project_store import ProjectStore
        with tempfile.TemporaryDirectory() as temporary:
            store = ProjectStore(Path(temporary), password="synthetic-history-password")
            store.create_document("memo.md", "Fixture text")
            path = Path(temporary) / ".exegesis_trust.db.enc"
            before = path.read_bytes()
            with store.db._connect_readonly():
                self.assertIsNone(store.db.get_proposal("missing-proposal"))
                self.assertEqual(store.db.get_proposals_for_document("memo.md"), [])
                self.assertFalse(store.db.verify_proposal_link("missing-proposal"))
            self.assertEqual(path.read_bytes(), before)

    def test_rejected_proposals_are_distinct_chronological_events_not_saved_versions(self):
        rows = sample_history()
        rejection = {"proposal_id": "proposal-2", "status": "rejected", "proposal_type": "patch", "created_at": "2026-10-06T20:00:00+00:00",
            "decided_at": "2026-10-06T22:18:00+00:00", "decision_actor": "researcher",
            "base_version_id": "fixture-version-2", "proposed_content": "Not accepted.\n```\n# Not metadata",
            "model_id": "qa-producer-v1", "verified": True}
        original = copy.deepcopy((rows, rejection))
        rendered = format_history(rows, decisions=[rejection])
        self.assertLess(rendered.index("## Rejected rewrite"), rendered.index("## Manual edit"))
        for label in ("**Decision by:**", "qa-producer-v1", "researcher", "Not applied. No saved version was created.",
                      "### Proposed text (not saved)", "Request and source links verified", "proposal-2"):
            self.assertIn(label, rendered)
        rejected_section = rendered.split("## Manual edit")[0]
        self.assertNotIn("### Saved text", rejected_section)
        self.assertIn("**Version ID:** ` Not created `", rejected_section)
        self.assertIn("````markdown", rejected_section)
        self.assertEqual((rows, rejection), original)
        unverified = {**rejection, "verified": False, "model_id": None}
        self.assertIn("Not verified", format_history([], decisions=[unverified]))
        self.assertIn("Not recorded", format_history([], decisions=[unverified]))
        plain = format_rejection(rejection, formatted=False)
        self.assertIn("Rejected rewrite", plain)
        self.assertIn("Saved version created: no", plain)
        self.assertNotIn("Not accepted.", plain)
        self.assertNotIn("##", plain.split("Not accepted.")[0])
        self.assertNotIn("Rejected", format_history(rows, decisions=[{**rejection, "status": "pending"}]))

    def test_rejection_adapter_reads_only_rejected_decisions_without_changing_versions(self):
        from contextlib import nullcontext
        from exegesis_engine.api import ExegesisAppService
        from exegesis_engine.storage.project_transactions import StoreTransaction
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        service = ExegesisAppService()
        store = service._project_store = Mock()
        store.db.store_transaction.return_value = nullcontext(
            StoreTransaction(Mock(), "read_only", outermost=True),
        )
        rejected = {"proposal_id": "proposal-2", "status": "rejected", "model_run_id": "run-2", "resulting_version_id": None,
            "decision_actor": "researcher", "decided_at": "2026-10-06T22:18:00+00:00"}
        store.db.get_proposals_for_document.return_value = [rejected, {**rejected, "status": "pending"}, {**rejected, "status": "accepted"}]
        store.db.get_model_run.return_value = {"model_id": "qa-producer-v1"}
        store.db.verify_proposal_link.return_value = True
        adapter = ShellEngineAdapter(service=service)
        result = adapter.document_history_decisions("fixture-document")
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0]["verified"])
        self.assertEqual(result[0]["model_id"], "qa-producer-v1")
        self.assertNotIn("model_id", rejected)
        store.db.get_proposals_for_document.assert_called_once_with("fixture-document")
        store.db.verify_proposal_link.assert_called_once_with("proposal-2")
        store.get_document_history.assert_not_called()
        store.write_document.assert_not_called()
        store.db.verify_proposal_link.return_value = False
        self.assertFalse(adapter.document_history_decisions("fixture-document")[0]["verified"])
        store.db.verify_proposal_link.return_value = True
        store.db.get_proposals_for_document.return_value = [{**rejected, "model_run_id": None}]
        self.assertFalse(adapter.document_history_decisions("fixture-document")[0]["verified"])
        store.db.get_proposals_for_document.return_value = [{**rejected, "resulting_version_id": "unexpected-version"}]
        self.assertFalse(adapter.document_history_decisions("fixture-document")[0]["verified"])
        service._project_store = None
        self.assertEqual(adapter.document_history_decisions("fixture-document"), [])

    async def test_removed_source_notice_is_explicit_and_active_history_has_no_warning(self):
        for status, label, style in (("permanently_deleted", "Deleted", "history-source-deleted"),
                                     ("trashed", "In trash", "history-source-trashed"), ("active", None, None)):
            with self.subTest(status=status):
                app = App()
                modal = ReadOnlyTextModal("Document History", format_history(sample_history()), formatted=True, source_status=status)
                async with app.run_test(size=(120, 48)) as pilot:
                    await app.push_screen(modal)
                    await pilot.pause()
                    notices = list(modal.query("#history-source-status"))
                    self.assertEqual(len(notices), 1 if label else 0)
                    if label:
                        notice = modal.query_one("#history-source-status", Static)
                        self.assertIn(f"Source status: {label}", str(notice.content))
                        self.assertTrue(notice.has_class(style))
                        self.assertLessEqual(notice.region.bottom, modal.query_one(".trust-content").region.y)

    def test_formatter_is_readable_nonmutating_and_does_not_invent_attribution(self):
        rows = sample_history()
        original = copy.deepcopy(rows)
        text = format_history(rows)
        for label in ("## Manual edit", "## Imported source", "**Writing model:**", "**Author identity:**",
                      "**Approved by:**", "**Verification:**", "**Version ID:**", "### Added text", "### Document preview"):
            self.assertIn(label, text)
        self.assertIn("2026-10-06 at 22:17:05 UTC", text)
        self.assertIn("Signature and history links verified", text)
        self.assertIn("Not verified", text)
        self.assertIn("Not recorded", text)
        self.assertEqual(rows, original)
        self.assertEqual(format_history([]), "No saved versions yet.")

    def test_saved_markdown_cannot_escape_its_code_block(self):
        text = format_history([{"version_id": "` [link](https://invalid.example)", "content": "```\n# Not metadata\n```"}])
        self.assertIn("````markdown\n```\n# Not metadata\n```\n````", text)
        self.assertIn("- **Version ID:** `` ` [link](https://invalid.example) ``", text)

    def test_model_history_remains_plain_text(self):
        decisions = [{"status": "rejected", "proposal_type": "patch", "proposed_content": "UNSAVED_REJECTED_TEXT",
            "decision_actor": "user", "decided_at": "2026-10-06T22:18:00+00:00", "model_id": "qa-producer-v1", "verified": True}]
        model = {"version_id": "v-model", "content": "Saved model text", "metadata": {"content_origin_actor": "model"},
            "authorship": {"producing_model_id": "qa-producer-v2", "producing_provider": "provider-2", "producing_runtime": "runtime-2"}}
        text = format_history_text(sample_history() + [model], decisions=decisions)
        self.assertIn("Origin: human; Model: Unknown", text)
        self.assertNotIn("## Manual edit", text)
        self.assertIn("Rejected rewrite", text)
        self.assertIn("Saved versions created by rejected proposals: 0", text)
        self.assertNotIn("UNSAVED_REJECTED_TEXT", text)
        self.assertIn("The local Document History view has the proposal ID and proposed text.", text)
        self.assertIn("Provider: provider-2", text)
        self.assertIn("Runtime: runtime-2", text)
        self.assertIn("Origin: Model-assisted writing", text)
        self.assertFalse(any("UNSAVED_REJECTED_TEXT" in r["content"] for r in sample_history()))

    async def test_plain_modal_uses_readonly_clipboard_text_area(self):
        from exegesis_textual.widgets.clipboard_input import SystemClipboardTextArea
        modal = ReadOnlyTextModal("Plain text", "First sentence. Second sentence.")
        app = App()
        async with app.run_test(size=(120, 40)) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            self.assertEqual(len(modal.query(Markdown)), 0)
            field = modal.query_one(".trust-readonly", SystemClipboardTextArea)
            self.assertTrue(field.read_only)
            field.focus()
            await pilot.press("!")
            self.assertEqual(field.text, "First sentence. Second sentence.")
            self.assertTrue(await pilot.click("#trust-close"))
            await pilot.pause()
            self.assertEqual(len(app.screen_stack), 1)

    async def test_formatted_modal_spacing_copy_readonly_and_close(self):
        modal = ReadOnlyTextModal("Document History", format_history(sample_history()), formatted=True)
        with patch.dict(os.environ):
            os.environ.pop("NO_COLOR", None)
            app = App()
        app.theme = "textual-dark"
        frames = []
        capture_dir = os.environ.get("EXEGESIS_UI_HISTORY_CAPTURE_DIR")
        async with app.run_test(size=(200, 80)) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            self.assertEqual(len(modal.query(TextArea)), 0)
            self.assertFalse(modal.query_one(Markdown)._open_links)
            rows = list(modal.query_one("MarkdownBulletList").query("Horizontal"))
            self.assertEqual(len(rows), 7)
            self.assertTrue(all(row.region.height == 1 for row in rows))
            self.assertTrue(all(b.region.y == a.region.bottom for a, b in zip(rows, rows[1:])))
            for block in modal.query("HistoryTextBlock"):
                self.assertFalse(block.allow_horizontal_scroll)
                self.assertGreater(block.virtual_size.height, 0)
                self.assertLessEqual(block.query_one("Label").region.width, block.region.width)
                self.assertEqual(block.query_one("Label").styles.padding.height, 0)
                self.assertEqual(block.query_one("Label").styles.margin.height, 0)
            original = modal.content
            await pilot.press("!")
            self.assertEqual(modal.content, original)
            for size, name in (((200, 80), "01-formatted-history"), ((90, 24), "02-short-history")):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                dialog, viewport, button = (modal.query_one(s) for s in (".trust-dialog", ".trust-content", "#trust-close"))
                self.assertEqual(button.region.y - viewport.region.bottom, 1)
                self.assertEqual(dialog.region.bottom - 1 - button.region.bottom, 1)
                self.assertTrue(modal.region.contains_region(button.region))
                self.assertTrue(modal.query_one(".trust-actions").region.contains_region(button.region))
                self.assertEqual(button.region.x + button.region.width // 2, dialog.region.x + dialog.region.width // 2)
                if capture_dir:
                    payload = app.export_screenshot(title="Exegesis | History layout preview (synthetic records)")
                    path = Path(capture_dir) / (name + ".svg")
                    path.write_text(payload, encoding="utf-8")
                    frames.append({"artifact": path.name, "sha256": hashlib.sha256(payload.encode()).hexdigest()})
            heading = modal.query_one("MarkdownH2")
            modal.selections = {heading: SELECT_ALL}
            with patch.object(app, "copy_to_clipboard") as app_copy, \
                 patch("exegesis_textual.services.clipboard.write_system_clipboard") as host_copy:
                for shortcut in ("ctrl+c", "super+c"):
                    await pilot.press(shortcut)
                    self.assertIn("Manual edit", app_copy.call_args.args[0])
                    self.assertEqual(host_copy.call_args, app_copy.call_args)
            self.assertTrue(await pilot.click("#trust-close"))
            await pilot.pause()
            self.assertEqual(len(app.screen_stack), 1)
        if capture_dir:
            root = Path(__file__).resolve().parents[2]
            (Path(capture_dir) / "report.json").write_text(json.dumps({"assertion_status": "PASS", "frames": frames,
                "evidence_method": "Headless formatting preview; synthetic history over stock memo content, not full persistence qualification",
                "desktop_coverage": False, "complete_case_status": "NOT_RUN", "visual_approval": "PENDING",
                "build_id": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=10).strip(),
                "working_tree": subprocess.check_output(["git", "status", "--short"], cwd=root, text=True, timeout=10).splitlines(),
                "manifest_sha256": hashlib.sha256((root / "docs/ui-testing/manifest.json").read_bytes()).hexdigest(),
                "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "history_content_sha256": [hashlib.sha256(row["content"].encode()).hexdigest() for row in sample_history()],
            }, indent=2) + "\n", encoding="utf-8")
