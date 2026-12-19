"""Confirmed feedback on a pending draft or rewrite registers its regenerated proposal in the project store.

The request carries the live request observer and an open project, as the app does: the observer records the
instruction before the model is called, and registration then names that instruction for the new proposal.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import Button, Input

from exegesis_engine.audit.redaction import sanitize_audit_payload
from exegesis_textual.layout import project_controller
from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG, DocumentPane
from exegesis_textual.services.credentials import InMemoryCredentialStore
from exegesis_textual.services.model_run_observer import ModelRunObserver
from exegesis_textual.services.model_settings import LOCAL_OPENAI_PROVIDER, ModelSettings
from exegesis_textual.workflow.mistral_chat import ChatEvent, MistralChatBackend
from exegesis_textual.workflow.workflow_pane import (
    WORKFLOW_COMPOSER_INPUT_ID,
    WORKFLOW_SEND_ID,
    ActionRequestCard,
    HistoryRewriteEntry,
    WorkflowPane,
)
from test_terminal_mistral_chat import FakeBackend, ShellWorkflowTestApp

FEEDBACK = {"draft": "Make it more concrete and keep it shorter", "rewrite": "Make it sharper"}
OUTPUTS = {
    "draft": ["First draft proposal.", "Revised draft proposal."],
    "rewrite": ["First rewrite proposal.", "Revised rewrite proposal."],
}
FAILURE_STATUSES = ("Draft proposal could not be registered", "Rewrite discarded")


class NotebookProposalFeedbackRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def _wait(self, pilot, condition, message):
        deadline = asyncio.get_running_loop().time() + 20
        while not condition():
            self.assertLess(asyncio.get_running_loop().time(), deadline, message)
            await pilot.pause(0.05)

    def _proposals(self, workflow):
        return [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)]

    async def _feedback_regenerates_a_registered_proposal(self, kind: str) -> None:
        draft = kind == "draft"
        backend = FakeBackend()
        app = ShellWorkflowTestApp(backend, projects_base_dir=Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(app._engine_adapter.service.close)
        service = app._engine_adapter.service
        model_backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        observer = ModelRunObserver(app)
        model_backend.request_observer = observer
        settings = ModelSettings(provider=LOCAL_OPENAI_PROVIDER, model="synthetic-local", endpoint_url="http://127.0.0.1:1234")
        outputs = list(OUTPUTS[kind])
        requests: list[tuple[str, str]] = []
        instruction_ids: list[str] = []
        begin = observer.begin

        async def observed_begin(*args, **kwargs):
            token = await begin(*args, **kwargs)
            instruction_ids.append(token[1])
            return token

        async def reply(chat_slug, messages, context, request_mode, tools, settings):
            requests.append((request_mode, next(message.content for message in reversed(messages) if message.role == "user")))
            yield ChatEvent(kind="assistant_delta", text=outputs.pop(0))
            yield ChatEvent(kind="assistant_done", replay_content={"model": f"synthetic-{kind}-model"})

        register_name = "register_draft_proposal" if draft else "revise_selection"
        feedback = FEEDBACK[kind]
        with patch.object(backend, "stream_reply", model_backend.stream_reply), \
                patch.object(project_controller, "load_model_settings", return_value=settings), \
                patch.object(model_backend, "model_settings", return_value=settings), \
                patch.object(model_backend, "_stream_reply_with_settings", reply), \
                patch.object(observer, "begin", observed_begin), \
                patch.object(service, register_name, wraps=getattr(service, register_name)) as register:
            async with app.run_test(size=(160, 64)) as pilot:
                await pilot.pause()
                workflow, pane = app.query_one(WorkflowPane), app.query_one(DocumentPane)
                original = pane.active_document.content
                composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)

                # One pending proposal from the direct route, registered under the instruction the observer recorded.
                composer.value = "Draft a body section" if draft else "Tighten this opening"
                if draft:
                    workflow.draft_into_document()
                else:
                    workflow.rewrite_selection()
                await self._wait(pilot, lambda: pane.has_pending_preview(CURRENT_DRAFT_SLUG) and not workflow.active_chat.generating,
                                 "No first proposal became pending")
                await pilot.pause()
                [first] = self._proposals(workflow)
                self.assertEqual(register.call_count, 1)
                self.assertEqual(len(instruction_ids), 1)

                # Typed feedback asks first; Confirm on the card regenerates the reviewed proposal.
                composer.value = feedback
                if draft:
                    self.assertTrue(await pilot.click(f"#{WORKFLOW_SEND_ID}"))
                else:
                    composer.focus()
                    await pilot.press("enter")
                await self._wait(pilot, lambda: workflow.query(ActionRequestCard), "No approval card appeared for the feedback")
                await pilot.pause()
                self.assertEqual(len(requests), 1)
                workflow.query_one(ActionRequestCard).query_one("#action-request-confirm", Button).press()
                await self._wait(pilot, lambda: len(requests) == 2 and not workflow.active_chat.generating,
                                 "Confirmed feedback did not run a second request")
                await self._wait(pilot, lambda: register.call_count == 2, "The regenerated proposal was not offered for registration")
                await pilot.pause()

                # The provider saw the full feedback prompt built around the person's words.
                self.assertEqual(requests[1][0], kind)
                self.assertIn(f"Current pending {kind} proposal:\n{first.proposed_text}", requests[1][1])
                self.assertIn(f"User feedback:\n{feedback}", requests[1][1])

                # The regenerated proposal was registered and is the one under review.
                status = workflow._status_message or ""
                self.assertFalse(status.startswith(FAILURE_STATUSES), status)
                self.assertEqual(register.call_count, 2)
                revised = self._proposals(workflow)[-1]
                self.assertIsNot(revised, first)
                self.assertEqual((revised.proposed_text, revised.instruction_text), (OUTPUTS[kind][1], feedback))
                self.assertEqual(workflow.active_chat.pending_patch_id, revised.patch_id)
                self.assertEqual(pane.pending_preview_for(CURRENT_DRAFT_SLUG).patch_id, revised.patch_id)
                self.assertEqual(pane.active_document.content, original)
                # The person who confirmed the card stays the requester of the stored proposal.
                if draft:
                    self.assertEqual((register.call_args.kwargs["source"], register.call_args.kwargs["metadata"]["source"]),
                                     ("user_ui", "user_ui"))
                else:
                    self.assertEqual(register.call_args.kwargs["source"], "user_ui")

                # What was asked: the request's instruction is the person's feedback, named by the stored proposal.
                self.assertEqual(len(instruction_ids), 2)
                feedback_instruction = service.get_instruction_message(instruction_ids[1])
                self.assertEqual(feedback_instruction["instruction_text"], feedback)
                self.assertEqual((feedback_instruction["status"], feedback_instruction["origin"]), ("active", "notebook"))
                # It names the proposal it revises, as the audit boundary stores it (fingerprinted).
                linkage = sanitize_audit_payload({"metadata": {"revises_patch_id": first.patch_id}})["metadata"]
                self.assertEqual(len(linkage), 1)
                self.assertLessEqual(linkage.items(), feedback_instruction["metadata"].items())
                self.assertFalse(sanitize_audit_payload({"metadata": {"revises_patch_id": revised.patch_id}})["metadata"].items()
                                 <= feedback_instruction["metadata"].items())
                [stored] = [proposal for proposal in service._project_store.db.get_proposals_for_document(
                    app._document_id_by_slug[CURRENT_DRAFT_SLUG]) if proposal["instruction_message_id"] == instruction_ids[1]]
                self.assertEqual((stored["proposal_id"], stored["status"]), (revised.patch_id, "pending"))
                # The first proposal's instruction is untouched.
                self.assertEqual(service.get_instruction_message(instruction_ids[0])["instruction_text"],
                                 "Draft a body section" if draft else "Tighten this opening")

    async def test_confirmed_draft_feedback_registers_the_regenerated_proposal(self) -> None:
        await self._feedback_regenerates_a_registered_proposal("draft")

    async def test_confirmed_rewrite_feedback_registers_the_regenerated_proposal(self) -> None:
        await self._feedback_regenerates_a_registered_proposal("rewrite")


if __name__ == "__main__":
    unittest.main()
