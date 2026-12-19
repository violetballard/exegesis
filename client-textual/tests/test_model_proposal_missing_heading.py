"""A model proposal that names a missing heading is refused with that heading's name."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from exegesis_textual.actions.registry import get_app_action_spec
from exegesis_textual.layout.shell import QualShellApp


def _app(*, heading_range=None, rewrite_target=None):
    return SimpleNamespace(
        _model_proposal_binding=Mock(return_value=None),
        _draft_heading_from_payload=QualShellApp._draft_heading_from_payload,
        _draft_target_range_from_payload=Mock(return_value=heading_range),
        _rewrite_heading_from_payload=QualShellApp._rewrite_heading_from_payload,
        _model_rewrite_target=Mock(return_value=rewrite_target),
    )


class ModelProposalMissingHeadingTests(unittest.TestCase):
    def _preflight(self, app, action_id, payload):
        return QualShellApp._preflight_confirm_required_action(
            app, get_app_action_spec(action_id), payload, source="model_tool", conversation_turn_id=None,
        )

    def test_draft_into_a_missing_heading_names_the_heading(self):
        result = self._preflight(_app(), "draft_into_document",
                                 {"instruction": "Add a paragraph.", "insert_after_heading": "Unpublished Recommendations"})
        self.assertEqual((result.status, result.message),
                         ("failed", "Draft target heading not found: Unpublished Recommendations"))

    def test_rewrite_of_a_missing_heading_names_the_heading(self):
        result = self._preflight(_app(), "rewrite_selection",
                                 {"instruction": "Tighten this.", "target_heading": "Unpublished Recommendations"})
        self.assertEqual((result.status, result.message),
                         ("failed", "Rewrite target heading not found or empty: Unpublished Recommendations"))

    def test_other_unbindable_proposals_keep_the_generic_refusal(self):
        for action_id, payload in (("draft_into_document", {"instruction": ""}), ("rewrite_selection", {"instruction": "x"})):
            with self.subTest(action=action_id):
                result = self._preflight(_app(), action_id, payload)
                self.assertEqual((result.status, result.message),
                                 ("failed", "Name a valid target and instruction for the proposal."))

    def test_unreviewable_proposals_never_reach_confirmation_with_a_heading(self):
        result = self._preflight(_app(heading_range=(4, 4)), "draft_into_document",
                                 {"instruction": "x", "insert_after_heading": "Present"})
        self.assertEqual(result.message, "Name a valid target and instruction for the proposal.")


if __name__ == "__main__":
    unittest.main()
