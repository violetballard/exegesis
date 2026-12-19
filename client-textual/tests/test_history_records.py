import unittest
from unittest.mock import Mock

from exegesis_engine.api.history_records import (
    is_model_authored,
    link_accepted_proposals,
    rejected_decision_record,
    rejection_is_verified,
    same_document_display_parent,
)


class ModelAuthoredTests(unittest.TestCase):
    def test_only_versions_with_a_model_run_in_their_evidence_are_model_authored(self):
        self.assertTrue(is_model_authored({"authorship": {"model_run_id": "run-1"}}))
        for row in ({}, {"authorship": None}, {"authorship": {}}, {"authorship": {"model_run_id": ""}}):
            with self.subTest(row=row):
                self.assertFalse(is_model_authored(row))


class AcceptedProposalLinkTests(unittest.TestCase):
    def version(self):
        return {"version_id": "v2", "authorship": {"model_run_id": "run-1", "instruction_message_id": "msg-1"}}

    def proposal(self, proposal_id, **overrides):
        return {"proposal_id": proposal_id, "status": "accepted", "resulting_version_id": "v2",
                "model_run_id": "run-1", "instruction_message_id": "msg-1", "base_version_id": "v1", **overrides}

    def test_links_only_matching_verified_proposals_and_checks_only_matches(self):
        proposals = [
            self.proposal("p-good"),
            self.proposal("p-unverified", base_version_id="v0"),
            self.proposal("p-other-run", model_run_id="run-2"),
            self.proposal("p-other-version", resulting_version_id="v3"),
            self.proposal("p-other-instruction", instruction_message_id="msg-2"),
            self.proposal("p-rejected", status="rejected"),
        ]
        verify = Mock(side_effect=lambda proposal_id: proposal_id == "p-good")
        version = self.version()
        link_accepted_proposals(version, proposals, verify)
        self.assertEqual(version["proposal_ids"], ["p-good"])
        self.assertEqual(version["base_version_ids"], ["v1"])
        self.assertEqual([call.args[0] for call in verify.call_args_list], ["p-good", "p-unverified"])

    def test_no_link_leaves_empty_lists(self):
        version = self.version()
        link_accepted_proposals(version, [], Mock(return_value=True))
        self.assertEqual((version["proposal_ids"], version["base_version_ids"]), ([], []))


class RejectedDecisionTests(unittest.TestCase):
    def rejected(self, **overrides):
        return {"proposal_id": "p1", "status": "rejected", "model_run_id": "run-1", "decision_actor": "user",
                "decided_at": "2026-01-01T00:00:00Z", "resulting_version_id": None, **overrides}

    def test_verified_only_when_model_proposal_verifies_and_the_decision_saved_nothing(self):
        yes = Mock(return_value=True)
        self.assertTrue(rejection_is_verified(self.rejected(), yes))
        yes.assert_called_once_with("p1")
        self.assertFalse(rejection_is_verified(self.rejected(), Mock(return_value=False)))
        for overrides in ({"model_run_id": None}, {"decision_actor": ""}, {"decided_at": None},
                          {"resulting_version_id": "v9"}):
            with self.subTest(overrides=overrides):
                self.assertFalse(rejection_is_verified(self.rejected(**overrides), yes))

    def test_record_prefers_producing_fields_and_does_not_invent_a_model(self):
        run = {"model_id": "qa-model", "metadata": {"producing_provider": "local", "provider": "other",
                                                     "runtime": "fallback-runtime"}}
        record = rejected_decision_record(self.rejected(), run, verified=True)
        self.assertEqual((record["origin"], record["model_id"], record["provider"], record["runtime"], record["verified"]),
                         ("model", "qa-model", "local", "fallback-runtime", True))
        missing = rejected_decision_record(self.rejected(), None, verified=False)
        self.assertEqual((missing["origin"], missing["model_id"], missing["provider"], missing["runtime"]),
                         (None, None, None, None))


class DisplayParentTests(unittest.TestCase):
    def test_parent_is_shown_only_for_versions_of_the_same_document(self):
        parent = {"version_id": "v1", "content": "Old.", "document_id": "doc", "label": "memo.md"}
        child = {"version_id": "v2", "content": "New.", "document_id": "doc"}
        self.assertEqual(same_document_display_parent(parent, child), {"version_id": "v1", "content": "Old."})
        for candidate_parent, candidate_child in (
            (parent, {**child, "document_id": "other"}),
            ({**parent, "document_id": None}, {**child, "document_id": None}),
            (None, child),
            (parent, None),
        ):
            with self.subTest(parent=candidate_parent, child=candidate_child):
                self.assertIsNone(same_document_display_parent(candidate_parent, candidate_child))


if __name__ == "__main__":
    unittest.main()
