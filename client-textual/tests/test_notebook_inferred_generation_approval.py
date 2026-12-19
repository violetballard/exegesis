"""A draft or rewrite typed into the Notebook is reviewed on an approval card before anything is generated."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from textual.widgets import Button, Input

from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG, DocumentPane
from exegesis_textual.workflow.workflow_pane import (
    WORKFLOW_COMPOSER_INPUT_ID,
    WORKFLOW_DRAFT_ID,
    WORKFLOW_REWRITE_SELECTION_ID,
    ActionRequestCard,
    HistoryActionRequestEntry,
    HistoryRewriteEntry,
    WorkflowPane,
)
from test_terminal_mistral_chat import FakeBackend, ShellWorkflowTestApp

DRAFT_PROMPT = "I'd like you to write an abstract."
REWRITE_PROMPT = "Make it shorter"


class NotebookInferredGenerationApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def _wait(self, pilot, condition, message):
        deadline = asyncio.get_running_loop().time() + 20
        while not condition():
            self.assertLess(asyncio.get_running_loop().time(), deadline, message)
            await pilot.pause(0.05)

    async def _send(self, app, pilot, prompt):
        workflow = app.query_one(WorkflowPane)
        workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = prompt
        with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
            workflow.send_active_message()
            await self._wait(pilot, lambda: workflow.query(ActionRequestCard), "No approval card appeared")
            await pilot.pause()
        return workflow, dispatch

    async def _confirm(self, app, pilot, workflow):
        with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
            workflow.query_one(ActionRequestCard).query_one("#action-request-confirm", Button).press()
            pane = app.query_one(DocumentPane)
            await self._wait(pilot, lambda: pane.has_pending_preview(CURRENT_DRAFT_SLUG), "Confirmed request did not generate")
        return dispatch

    def _assert_nothing_generated(self, app, original):
        workflow, pane = app.query_one(WorkflowPane), app.query_one(DocumentPane)
        self.assertIsNone(app._backend.last_mode)
        self.assertFalse(workflow.active_chat.generating)
        self.assertFalse(pane.has_pending_preview(CURRENT_DRAFT_SLUG))
        self.assertFalse([entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)])
        self.assertEqual(pane.active_document.content, original)

    def _assert_reviewed_request(self, workflow, dispatch, action_id, prompt):
        # The person who typed the request stays its requester; it is held for review, not run.
        self.assertEqual([(call.args[0], call.kwargs.get("source"), call.kwargs.get("confirmed")) for call in dispatch.await_args_list],
                         [(action_id, "user_ui", False)])
        [entry] = [item for item in workflow.active_chat.history_entries if isinstance(item, HistoryActionRequestEntry)]
        self.assertEqual((entry.action_id, entry.source, entry.payload["instruction"]), (action_id, "user_ui", prompt))
        self.assertIn(f"Instruction: {prompt}", entry.payload["_reviewed_proposal_note"])
        self.assertIn("_reviewed_proposal", entry.payload)
        return entry

    def _assert_confirmed_as_the_persons_request(self, dispatch, action_id, workflow, prompt):
        self.assertEqual([(call.args[0], call.kwargs.get("source"), call.kwargs.get("confirmed")) for call in dispatch.await_args_list],
                         [(action_id, "user_ui", True)])
        user_messages = [message.content for message in workflow.active_chat.messages if message.role == "user"]
        self.assertEqual(user_messages.count(prompt), 1)

    async def test_typed_draft_request_asks_first_and_cancel_changes_nothing(self) -> None:
        prompt = "Could you propose writing an abstract?"
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            original = app.query_one(DocumentPane).active_document.content
            workflow, dispatch = await self._send(app, pilot, prompt)
            self._assert_nothing_generated(app, original)
            entry = self._assert_reviewed_request(workflow, dispatch, "draft_into_document", prompt)
            self.assertIn("under the heading Abstract", entry.payload["_reviewed_proposal_note"])

            workflow.query_one(ActionRequestCard).query_one("#action-request-cancel", Button).press()
            await pilot.pause()
            await pilot.pause()
            self.assertFalse(workflow.query(ActionRequestCard))
            self._assert_nothing_generated(app, original)

    async def test_typed_draft_request_generates_at_the_named_heading_after_confirm(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            pane = app.query_one(DocumentPane)
            original = pane.active_document.content
            workflow, _dispatch = await self._send(app, pilot, DRAFT_PROMPT)
            self._assert_nothing_generated(app, original)

            service = app._engine_adapter.service
            with patch.object(service, "register_draft_proposal", wraps=service.register_draft_proposal) as register:
                dispatch = await self._confirm(app, pilot, workflow)
                await self._wait(pilot, lambda: register.call_count, "The draft proposal was not registered")
            self._assert_confirmed_as_the_persons_request(dispatch, "draft_into_document", workflow, DRAFT_PROMPT)
            # The stored proposal names the person as requester, as the direct route did.
            self.assertEqual((register.call_args.kwargs["source"], register.call_args.kwargs["metadata"]["source"],
                              register.call_args.kwargs["confirm"]), ("user_ui", "user_ui", None))
            self.assertEqual(app._backend.last_mode, "draft")
            [card] = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)]
            start = original.index("## Abstract") + len("## Abstract\n")
            self.assertEqual((card.target_range, card.block_insert), ((start, start), True))
            self.assertEqual(card.instruction_text, DRAFT_PROMPT)
            self.assertEqual(pane.active_document.content, original)
            self.assertIsNotNone(pane.apply_pending_rewrite(card.patch_id))
            self.assertIn("## Abstract\n\nDrafted paragraph.", pane.active_document.content)

    async def test_typed_draft_for_missing_heading_is_refused_before_generation(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow, pane = app.query_one(WorkflowPane), app.query_one(DocumentPane)
            original = pane.active_document.content
            workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = (
                "Draft a sentence under the Missing Appendix heading."
            )
            workflow.send_active_message()
            await self._wait(pilot, lambda: "Draft target heading not found" in workflow._status_message,
                             "Missing heading was not reported")
            self.assertFalse(workflow.query(ActionRequestCard))
            self._assert_nothing_generated(app, original)

    async def test_typed_rewrite_of_the_selection_asks_first(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            pane = app.query_one(DocumentPane)
            original = pane.active_document.content
            start = original.index("This paper reports")
            end = original.index("\n", start)
            await pane.open_document_with_selection(CURRENT_DRAFT_SLUG, (start, end), focus=False)
            await pilot.pause()
            workflow, dispatch = await self._send(app, pilot, REWRITE_PROMPT)
            self._assert_nothing_generated(app, original)
            self._assert_reviewed_request(workflow, dispatch, "rewrite_selection", REWRITE_PROMPT)
            dispatch = await self._confirm(app, pilot, workflow)
            self._assert_confirmed_as_the_persons_request(dispatch, "rewrite_selection", workflow, REWRITE_PROMPT)
            self.assertEqual(app._backend.last_mode, "rewrite")
            [card] = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)]
            self.assertEqual((card.target_range, card.original_text), ((start, end), original[start:end]))

    async def test_a_typed_instruction_cannot_be_confirmed_without_review(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            original = app.query_one(DocumentPane).active_document.content
            result = await app.dispatch_app_action("draft_into_document", {"instruction": DRAFT_PROMPT},
                                                   source="user_ui", confirmed=True)
            self.assertEqual((result.status, result.message),
                             ("failed", "Review the proposal target before confirming generation."))
            await pilot.pause()
            self._assert_nothing_generated(app, original)

    async def test_notebook_buttons_palette_and_shortcut_generation_still_start_directly(self) -> None:
        routes = (
            ("draft_into_document", "notebook-button", WORKFLOW_DRAFT_ID), ("rewrite_selection", "notebook-button", WORKFLOW_REWRITE_SELECTION_ID),
            ("draft_into_document", "button", None), ("draft_into_document", "palette", None),
            ("draft_into_document", "shortcut", None), ("rewrite_selection", "palette", None),
        )
        for action_id, source, button_id in routes:
            with self.subTest(action=action_id, source=source):
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
                    content = pane.active_document.content
                    if action_id == "rewrite_selection":
                        start = content.index("This paper reports")
                        await pane.open_document_with_selection(CURRENT_DRAFT_SLUG, (start, content.index("\n", start)), focus=False)
                        await pilot.pause()
                    workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = (
                        DRAFT_PROMPT if action_id == "draft_into_document" else REWRITE_PROMPT)
                    if button_id is not None:
                        workflow.query_one(f"#{button_id}", Button).press()
                    else:
                        result = await app.dispatch_app_action(action_id, source=source)
                        self.assertEqual(result.status, "completed")
                    await self._wait(pilot, lambda: pane.has_pending_preview(CURRENT_DRAFT_SLUG), "Explicit route did not generate")
                    self.assertEqual(app._backend.last_mode, "draft" if action_id == "draft_into_document" else "rewrite")
                    self.assertFalse(workflow.query(ActionRequestCard))


if __name__ == "__main__":
    unittest.main()
