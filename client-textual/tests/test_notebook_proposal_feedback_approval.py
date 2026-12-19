"""Feedback typed on a pending draft or rewrite proposal is reviewed on an approval card before it regenerates."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from textual.widgets import Button, Input

from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG, DocumentPane
from exegesis_textual.workflow.workflow_pane import (
    PROPOSAL_FEEDBACK_PATCH_KEY,
    WORKFLOW_COMPOSER_INPUT_ID,
    WORKFLOW_SEND_ID,
    ActionRequestCard,
    HistoryActionRequestEntry,
    HistoryActionResultEntry,
    HistoryRewriteEntry,
    WorkflowPane,
)
from test_terminal_mistral_chat import SequencedDraftBackend, SequencedRewriteBackend, ShellWorkflowTestApp

DRAFT_FEEDBACK = "Make it more concrete and keep it shorter"
REWRITE_FEEDBACK = "Make it sharper"


class NotebookProposalFeedbackApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def _wait(self, pilot, condition, message):
        deadline = asyncio.get_running_loop().time() + 20
        while not condition():
            self.assertLess(asyncio.get_running_loop().time(), deadline, message)
            await pilot.pause(0.05)

    def _proposal_cards(self, workflow):
        return [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)]

    async def _pending_proposal(self, app, pilot, *, draft):
        workflow = app.query_one(WorkflowPane)
        workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Draft a body section" if draft else "Tighten this opening"
        if draft:
            workflow.draft_into_document()
        else:
            workflow.rewrite_selection()
        pane = app.query_one(DocumentPane)
        await self._wait(pilot, lambda: pane.has_pending_preview(CURRENT_DRAFT_SLUG), "No proposal became pending")
        await self._wait(pilot, lambda: not workflow.active_chat.generating, "The proposal did not finish")
        [proposal] = self._proposal_cards(workflow)
        return proposal

    async def _type_feedback(self, app, pilot, feedback, *, press_enter):
        workflow = app.query_one(WorkflowPane)
        composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
        composer.value = feedback
        with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
            if press_enter:
                composer.focus()
                await pilot.press("enter")
            else:
                self.assertTrue(await pilot.click(f"#{WORKFLOW_SEND_ID}"))
            await self._wait(pilot, lambda: workflow.query(ActionRequestCard), "No approval card appeared for the feedback")
            await pilot.pause()
        return dispatch

    def _assert_feedback_held_for_review(self, app, backend, dispatch, proposal, action_id, feedback, kind, original):
        workflow = app.query_one(WorkflowPane)
        # Nothing reached the provider: only the request that made the first proposal was sent.
        self.assertEqual(len(backend.prompts), 1)
        self.assertFalse(workflow.active_chat.generating)
        self.assertEqual([(call.args[0], call.kwargs.get("source"), call.kwargs.get("confirmed")) for call in dispatch.await_args_list],
                         [(action_id, "user_ui", False)])
        [entry] = [item for item in workflow.active_chat.history_entries if isinstance(item, HistoryActionRequestEntry)]
        self.assertEqual((entry.action_id, entry.source, entry.payload["instruction"]), (action_id, "user_ui", feedback))
        self.assertEqual(entry.payload[PROPOSAL_FEEDBACK_PATCH_KEY], proposal.patch_id)
        self.assertIn("_reviewed_proposal", entry.payload)
        body = workflow.query_one(ActionRequestCard)._confirmation_body()
        self.assertIn(f"revise the pending {kind} proposal for {proposal.document_title}", body)
        self.assertIn(f"Feedback: {feedback}", body)
        self._assert_proposal_unchanged(app, proposal, original)
        self.assertEqual(workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value, "")
        return entry

    def _assert_proposal_unchanged(self, app, proposal, original):
        workflow, pane = app.query_one(WorkflowPane), app.query_one(DocumentPane)
        self.assertEqual(self._proposal_cards(workflow), [proposal])
        self.assertEqual(workflow.active_chat.pending_patch_id, proposal.patch_id)
        self.assertEqual(pane.pending_preview_for(CURRENT_DRAFT_SLUG).patch_id, proposal.patch_id)
        self.assertEqual(pane.pending_preview_for(CURRENT_DRAFT_SLUG).proposed_text, proposal.proposed_text)
        self.assertEqual(pane.active_document.content, original)

    async def _confirm(self, app, pilot, proposal):
        workflow = app.query_one(WorkflowPane)
        with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
            workflow.query_one(ActionRequestCard).query_one("#action-request-confirm", Button).press()
            await self._wait(pilot, lambda: self._proposal_cards(workflow) and self._proposal_cards(workflow)[-1] is not proposal,
                             "Confirmed feedback did not regenerate the proposal")
            await self._wait(pilot, lambda: not workflow.active_chat.generating, "The revised proposal did not finish")
        return dispatch

    async def test_feedback_on_a_pending_draft_asks_first_and_cancel_keeps_the_proposal(self) -> None:
        backend = SequencedDraftBackend(["First draft proposal.", "Revised draft proposal."])
        app = ShellWorkflowTestApp(backend)
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test(size=(160, 64)) as pilot:
            await pilot.pause()
            original = app.query_one(DocumentPane).active_document.content
            proposal = await self._pending_proposal(app, pilot, draft=True)
            dispatch = await self._type_feedback(app, pilot, DRAFT_FEEDBACK, press_enter=False)
            self._assert_feedback_held_for_review(app, backend, dispatch, proposal, "draft_into_document", DRAFT_FEEDBACK, "draft", original)

            workflow = app.query_one(WorkflowPane)
            workflow.query_one(ActionRequestCard).query_one("#action-request-cancel", Button).press()
            await self._wait(pilot, lambda: not workflow.query(ActionRequestCard), "Cancel did not close the card")
            await pilot.pause()
            self.assertEqual(len(backend.prompts), 1)
            self.assertFalse(workflow.active_chat.generating)
            self._assert_proposal_unchanged(app, proposal, original)

    async def test_confirmed_draft_feedback_regenerates_what_the_card_showed_as_the_persons_request(self) -> None:
        backend = SequencedDraftBackend(["First draft proposal.", "Revised draft proposal."])
        app = ShellWorkflowTestApp(backend)
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test(size=(160, 64)) as pilot:
            await pilot.pause()
            pane = app.query_one(DocumentPane)
            original = pane.active_document.content
            proposal = await self._pending_proposal(app, pilot, draft=True)
            await self._type_feedback(app, pilot, DRAFT_FEEDBACK, press_enter=False)
            service = app._engine_adapter.service
            with patch.object(service, "register_draft_proposal", wraps=service.register_draft_proposal) as register:
                dispatch = await self._confirm(app, pilot, proposal)
                await self._wait(pilot, lambda: register.call_count, "The revised proposal was not registered")
            self.assertEqual([(call.args[0], call.kwargs.get("source"), call.kwargs.get("confirmed")) for call in dispatch.await_args_list],
                             [("draft_into_document", "user_ui", True)])
            self.assertEqual(len(backend.prompts), 2)
            self.assertIn("Current pending draft proposal:\nFirst draft proposal.", backend.prompts[-1])
            self.assertIn(f"User feedback:\n{DRAFT_FEEDBACK}", backend.prompts[-1])
            # The stored proposal names the person as requester, as the direct route did.
            self.assertEqual((register.call_args.kwargs["source"], register.call_args.kwargs["metadata"]["source"]),
                             ("user_ui", "user_ui"))
            [revised] = self._proposal_cards(app.query_one(WorkflowPane))
            self.assertEqual((revised.proposed_text, revised.instruction_text), ("Revised draft proposal.", DRAFT_FEEDBACK))
            self.assertEqual((revised.target_range, revised.block_insert), (proposal.target_range, proposal.block_insert))
            self.assertEqual(pane.pending_preview_for(CURRENT_DRAFT_SLUG).patch_id, revised.patch_id)
            self.assertEqual(pane.active_document.content, original)

    async def test_feedback_on_a_pending_rewrite_typed_with_enter_asks_first(self) -> None:
        backend = SequencedRewriteBackend(["First rewrite proposal.", "Revised rewrite proposal."])
        app = ShellWorkflowTestApp(backend)
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test() as pilot:
            await pilot.pause()
            original = app.query_one(DocumentPane).active_document.content
            proposal = await self._pending_proposal(app, pilot, draft=False)
            dispatch = await self._type_feedback(app, pilot, REWRITE_FEEDBACK, press_enter=True)
            self._assert_feedback_held_for_review(app, backend, dispatch, proposal, "rewrite_selection", REWRITE_FEEDBACK, "rewrite", original)

            dispatch = await self._confirm(app, pilot, proposal)
            self.assertEqual([(call.args[0], call.kwargs.get("source"), call.kwargs.get("confirmed")) for call in dispatch.await_args_list],
                             [("rewrite_selection", "user_ui", True)])
            self.assertIn("Current pending rewrite proposal:\nFirst rewrite proposal.", backend.prompts[-1])
            self.assertIn(f"User feedback:\n{REWRITE_FEEDBACK}", backend.prompts[-1])
            [revised] = self._proposal_cards(app.query_one(WorkflowPane))
            self.assertEqual((revised.proposed_text, revised.instruction_text), ("Revised rewrite proposal.", REWRITE_FEEDBACK))
            self.assertEqual((revised.document_slug, revised.target_range), (proposal.document_slug, proposal.target_range))

    async def test_a_feedback_card_whose_proposal_was_decided_does_not_regenerate(self) -> None:
        backend = SequencedDraftBackend(["First draft proposal.", "Revised draft proposal."])
        app = ShellWorkflowTestApp(backend)
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test(size=(160, 64)) as pilot:
            await pilot.pause()
            workflow, pane = app.query_one(WorkflowPane), app.query_one(DocumentPane)
            original = pane.active_document.content
            proposal = await self._pending_proposal(app, pilot, draft=True)
            await self._type_feedback(app, pilot, DRAFT_FEEDBACK, press_enter=False)
            app.on_workflow_pane_patch_decision_requested(WorkflowPane.PatchDecisionRequested(workflow, proposal.patch_id, "reject"))
            await self._wait(pilot, lambda: workflow.active_chat.pending_patch_id is None, "The proposal was not rejected")

            await pilot.pause()
            workflow.query_one(ActionRequestCard).query_one("#action-request-confirm", Button).press()

            def outcome():
                return [entry for entry in workflow.active_chat.history_entries
                        if isinstance(entry, HistoryActionResultEntry) and entry.action_id == "draft_into_document"]
            await self._wait(pilot, outcome, "Confirm on the stale feedback card reported nothing")
            await pilot.pause()
            [result] = outcome()
            self.assertEqual((result.status, result.message),
                             ("failed", "The reviewed proposal target changed. Request a new confirmation."))
            self.assertFalse(workflow.query(ActionRequestCard))
            self.assertEqual(len(backend.prompts), 1)
            self.assertFalse(workflow.active_chat.generating)
            self.assertFalse(pane.has_pending_preview(CURRENT_DRAFT_SLUG))
            self.assertEqual(pane.active_document.content, original)

    async def test_the_accept_and_reject_shortcuts_decide_the_newer_feedback_card(self) -> None:
        backend = SequencedDraftBackend(["First draft proposal.", "Revised draft proposal."])
        app = ShellWorkflowTestApp(backend)
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test(size=(160, 64)) as pilot:
            await pilot.pause()
            workflow, pane = app.query_one(WorkflowPane), app.query_one(DocumentPane)
            original = pane.active_document.content
            proposal = await self._pending_proposal(app, pilot, draft=True)
            await self._type_feedback(app, pilot, DRAFT_FEEDBACK, press_enter=False)
            # Reject cancels the feedback card, not the proposal.
            result = await app.dispatch_app_action("reject_proposal", source="shortcut")
            self.assertEqual(result.status, "completed")
            await self._wait(pilot, lambda: not workflow.query(ActionRequestCard), "Reject did not cancel the card")
            await pilot.pause()
            self.assertEqual(len(backend.prompts), 1)
            self._assert_proposal_unchanged(app, proposal, original)

            # Accept confirms the feedback card, so it regenerates rather than applying the proposal.
            await self._type_feedback(app, pilot, DRAFT_FEEDBACK, press_enter=False)
            result = await app.dispatch_app_action("accept_proposal", source="shortcut", confirmed=True)
            self.assertEqual(result.status, "completed")
            await self._wait(pilot, lambda: self._proposal_cards(workflow) and self._proposal_cards(workflow)[-1] is not proposal,
                             "Accept did not confirm the feedback card")
            await self._wait(pilot, lambda: not workflow.active_chat.generating, "The revised proposal did not finish")
            [revised] = self._proposal_cards(workflow)
            self.assertEqual((revised.proposed_text, revised.instruction_text), ("Revised draft proposal.", DRAFT_FEEDBACK))
            self.assertIn(f"User feedback:\n{DRAFT_FEEDBACK}", backend.prompts[-1])
            self.assertEqual(pane.active_document.content, original)

    async def test_a_model_request_cannot_use_the_feedback_key(self) -> None:
        backend = SequencedDraftBackend(["First draft proposal.", "Revised draft proposal."])
        app = ShellWorkflowTestApp(backend)
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test(size=(160, 64)) as pilot:
            await pilot.pause()
            original = app.query_one(DocumentPane).active_document.content
            proposal = await self._pending_proposal(app, pilot, draft=True)
            payload = {"instruction": DRAFT_FEEDBACK, PROPOSAL_FEEDBACK_PATCH_KEY: proposal.patch_id}
            unconfirmed = await app.dispatch_app_action("draft_into_document", dict(payload), source="model_tool")
            # The private key is stripped from a model's request, so its card is an ordinary draft card.
            self.assertEqual(unconfirmed.status, "pending_confirmation")
            self.assertNotIn(PROPOSAL_FEEDBACK_PATCH_KEY, unconfirmed.card["payload"])
            # Even with the exact reviewed binding, a model source cannot regenerate the proposal.
            binding = app._model_proposal_binding("draft_into_document", payload)
            self.assertIsNotNone(binding)
            forged = await app.dispatch_app_action("draft_into_document", {**payload, "_reviewed_proposal": binding},
                                                   source="model_tool", confirmed=True)
            await pilot.pause()
            self.assertEqual(forged.status, "refused")
            self.assertEqual(len(backend.prompts), 1)
            self._assert_proposal_unchanged(app, proposal, original)

    async def test_feedback_cannot_regenerate_without_its_reviewed_card(self) -> None:
        backend = SequencedRewriteBackend(["First rewrite proposal.", "Revised rewrite proposal."])
        app = ShellWorkflowTestApp(backend)
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test() as pilot:
            await pilot.pause()
            original = app.query_one(DocumentPane).active_document.content
            proposal = await self._pending_proposal(app, pilot, draft=False)
            composer = app.query_one(WorkflowPane).query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = REWRITE_FEEDBACK
            bare = {PROPOSAL_FEEDBACK_PATCH_KEY: proposal.patch_id}
            attempts = (
                (bare, "user_ui", None), (bare, "button", None), (bare, "button", True),
                ({**bare, "instruction": REWRITE_FEEDBACK}, "user_ui", True),
            )
            for payload, source, confirmed in attempts:
                with self.subTest(source=source, confirmed=confirmed, keys=sorted(payload)):
                    result = await app.dispatch_app_action("rewrite_selection", dict(payload), source=source, confirmed=confirmed)
                    await pilot.pause()
                    self.assertIn(result.status, {"refused", "failed"})
                    self.assertEqual(len(backend.prompts), 1)
                    self.assertEqual(composer.value, REWRITE_FEEDBACK)
                    self._assert_proposal_unchanged(app, proposal, original)


if __name__ == "__main__":
    unittest.main()
