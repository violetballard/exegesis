from __future__ import annotations

import unittest

from exegesis_textual.workflow.workflow_pane import WorkflowPane


class NotebookCreationIntentTests(unittest.TestCase):
    def test_named_draft_file_requests_remain_chat_tool_requests(self):
        for prompt in ("Please create a new draft named qa_notebook_draft.md.",
                       "Create a draft document called Methods", "Create new draft file titled Discussion",
                       "Could you create a new draft named Results?", "  PLEASE CREATE A DRAFT NAMED Methods.md"):
            with self.subTest(prompt=prompt):
                self.assertFalse(WorkflowPane._prompt_requests_active_document_draft(prompt))

    def test_ordinary_writing_still_targets_the_current_document(self):
        for prompt in ("Write an abstract", "Please create an introduction", "Create a new draft section",
                       "Compose a conclusion", "Add a paragraph"):
            with self.subTest(prompt=prompt):
                self.assertTrue(WorkflowPane._prompt_requests_active_document_draft(prompt))
