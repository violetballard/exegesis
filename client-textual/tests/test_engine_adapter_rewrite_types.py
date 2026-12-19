from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class EngineAdapterRewriteTypesTests(unittest.TestCase):
    def test_published_metadata_is_read_only_for_recorded_and_uncached_proposals(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter, ShellEngineRewriteAdapter

        with TemporaryDirectory() as tmp:
            adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            self.addCleanup(adapter.service.close)
            adapter.open_project(Path(tmp), password="rewrite-metadata-test-password")
            doc = adapter.create_document(category="Drafts", title="Working", content="Original text", document_type="draft")
            rewrite = ShellEngineRewriteAdapter(adapter)
            rewrite.set_selection(document_id=doc.id, start=0, end=8, selected_text="Original")
            proposal = rewrite.revise_selection(
                document_id=doc.id,
                instruction_text="Revise",
                source_chat_slug="chat-main",
                proposed_text="Improved",
            )
            pending = adapter.service.pending_patch(proposal.patch_id)
            self.assertIsNotNone(pending)
            self.assertTrue(proposal.metadata)
            self.assertEqual(json.loads(json.dumps(proposal.metadata)), pending.metadata)
            with self.subTest(stage="new proposal"):
                with self.assertRaisesRegex(TypeError, "published metadata is read-only"):
                    proposal.metadata["source_chat_slug"] = "different-chat"
            rejection = ShellEngineRewriteAdapter(adapter).reject_patch(proposal.patch_id, confirm=True, source="user_ui")
            self.assertEqual(rejection.metadata, pending.metadata)
            self.assertEqual(adapter.read_document(doc.id), "Original text")
            with self.subTest(stage="uncached rejection"):
                with self.assertRaisesRegex(TypeError, "published metadata is read-only"):
                    rejection.metadata.clear()

    def test_published_metadata_preserves_nested_shapes_without_sharing_changes(self) -> None:
        from exegesis_textual.workflow.rewrite_adapter import PatchProposalLike

        source = {"source": {"excerpts": ["original"]}}
        proposal = PatchProposalLike("patch-1", "doc-1", (0, 8), "Original", "Improved", "Revise", "chat-main", source)
        source["source"]["excerpts"].append("changed input")
        proposal.metadata["source"]["excerpts"].append("changed read")
        self.assertEqual(proposal.metadata, {"source": {"excerpts": ["original"]}})
        self.assertEqual(json.loads(json.dumps(proposal.metadata)), proposal.metadata)

    def test_adapters_use_the_rewrite_session_types_when_imported_first(self) -> None:
        # A fresh interpreter imports the adapter before anything else, so a
        # circular import could not hide behind modules other tests loaded.
        probe = (
            "import exegesis_textual.engine_adapter as adapter\n"
            "from exegesis_textual.workflow import engine_rewrite_adapter as session\n"
            "from exegesis_textual.workflow import rewrite_adapter as rewrite\n"
            "names = ('DocumentSelectionLike', 'PatchProposalLike', 'UpdatedDocumentLike')\n"
            "assert all(getattr(adapter, name) is getattr(rewrite, name) for name in names)\n"
            "assert all(getattr(session, name) is getattr(rewrite, name) for name in names + ('_mock_rewrite',))\n"
            "assert adapter.ShellEngineRewriteAdapter is session.ShellEngineRewriteAdapter\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
