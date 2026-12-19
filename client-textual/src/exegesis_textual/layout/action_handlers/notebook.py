"""Notebook proposal, summary and chat actions."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path

from textual.widgets import Input

from exegesis_engine.api import is_trusted_confirmation_source
from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.action_handlers.core import ActionCall, handles, manual_only_refusal
from exegesis_textual.layout.project_modals import DuplicateDocumentModal
from exegesis_textual.panes.document_pane import DocumentPane
from exegesis_textual.services import setup
from exegesis_textual.workflow.cards import RewriteReviewHistoryCard
from exegesis_textual.workflow.intent_coercion import document_section_body_range
from exegesis_textual.workflow.models import HistoryRewriteEntry, ModelProposalApproval
from exegesis_textual.workflow.workflow_pane import (
    PROPOSAL_FEEDBACK_PATCH_KEY, HistoryPromotionEntry, RewriteRequestTarget, WorkflowPane,
)


class NotebookActionsMixin:
    @staticmethod
    def _draft_heading_from_payload(payload: dict[str, object]) -> str:
        return str(payload.get("insert_after_heading") or payload.get("after_heading") or "").strip()

    def _draft_target_range_from_payload(self, payload: dict[str, object]) -> tuple[int, int] | None:
        heading = NotebookActionsMixin._draft_heading_from_payload(payload)
        if not heading:
            return None
        document = self.query_one(DocumentPane).active_document
        section = self._document_section_body_range(document.content, heading)
        return (section[0], section[0]) if section is not None else None

    @staticmethod
    def _rewrite_heading_from_payload(payload: dict[str, object]) -> str:
        return str(
            payload.get("target_heading")
            or payload.get("section_heading")
            or payload.get("rewrite_heading")
            or payload.get("heading")
            or ""
        ).strip()

    def _rewrite_target_from_payload(self, payload: dict[str, object]) -> RewriteRequestTarget | None:
        heading = self._rewrite_heading_from_payload(payload)
        if not heading:
            return None
        document = self.query_one(DocumentPane).active_document
        target_range = self._document_section_body_range(document.content, heading)
        if target_range is None:
            return None
        original_text = document.content[target_range[0] : target_range[1]]
        if not original_text.strip():
            return None
        return RewriteRequestTarget(
            document_slug=document.slug,
            document_title=document.title,
            target_range=target_range,
            original_text=original_text,
            block_insert=True,
        )

    _document_section_body_range = staticmethod(document_section_body_range)

    def _model_draft_target(self, payload: dict[str, object]) -> tuple[tuple[int, int], bool]:
        explicit_range = self._draft_target_range_from_payload(payload)
        if not self._draft_heading_from_payload(payload):
            workflow = self.query_one(WorkflowPane)
            explicit_range = workflow._draft_target_range_from_prompt(str(payload.get("instruction") or ""))
        return self._draft_insertion_range(explicit_range), explicit_range is not None

    def _model_rewrite_target(self, payload: dict[str, object]) -> RewriteRequestTarget | None:
        if self._rewrite_heading_from_payload(payload):
            return self._rewrite_target_from_payload(payload)
        pane = self.query_one(DocumentPane)
        selection = pane.current_selection_snapshot()
        if selection is None or not selection.selected_text.strip():
            return None
        document = pane.active_document
        return RewriteRequestTarget(
            document_slug=document.slug, document_title=document.title,
            target_range=(selection.start, selection.end), original_text=selection.selected_text,
        )

    def _pending_feedback_proposal(self, action_id: str, patch_id: object) -> HistoryRewriteEntry | None:
        """Return the pending proposal that feedback names, while it is still the one under review."""
        workflow = self.query_one(WorkflowPane)
        chat = workflow.active_chat
        proposal = workflow._pending_proposal_review_entry(chat)
        preview = self.query_one(DocumentPane).pending_preview_for()
        if (
            type(patch_id) is not str or patch_id.startswith("draft-") != (action_id == "draft_into_document")
            or proposal is None or preview is None
            or patch_id != proposal.patch_id or patch_id != preview.patch_id
            or preview.source_chat_slug != chat.slug or proposal.source_chat_slug != chat.slug
            or preview.document_slug != proposal.document_slug or preview.target_range != proposal.target_range
            or preview.block_insert != proposal.block_insert or preview.original_text != proposal.original_text
            or preview.proposed_text != proposal.proposed_text or preview.instruction_text != proposal.instruction_text
        ):
            return None
        return proposal

    def _proposal_feedback_binding(self, action_id: str, payload: dict[str, object]) -> tuple[str, ...] | None:
        """Bind typed feedback to the pending proposal, its document and the feedback text."""
        instruction = payload.get("instruction")
        proposal = self._pending_feedback_proposal(action_id, payload.get(PROPOSAL_FEEDBACK_PATCH_KEY))
        if proposal is None or not isinstance(instruction, str) or not instruction.strip():
            return None
        source = self._document_confirmation_source(proposal.document_slug)
        if source is None:
            return None
        chat_slug = self.query_one(WorkflowPane).active_chat.slug
        return (*source, chat_slug, proposal.patch_id, instruction.strip())

    def _model_proposal_binding(self, action_id: str, payload: dict[str, object]) -> tuple[str, ...] | None:
        if PROPOSAL_FEEDBACK_PATCH_KEY in payload:
            return self._proposal_feedback_binding(action_id, payload)
        instruction = payload.get("instruction")
        pane = self.query_one(DocumentPane)
        slug = pane.active_document.slug
        source = self._document_confirmation_source(slug)
        if (
            not isinstance(instruction, str) or not instruction.strip() or source is None
            or pane.document_view_status(slug) in {"trashed", "source_deleted"}
        ):
            return None
        if action_id == "draft_into_document":
            if self._draft_heading_from_payload(payload) and self._draft_target_range_from_payload(payload) is None:
                return None
            (start, end), block_insert = self._model_draft_target(payload)
        else:
            target = self._model_rewrite_target(payload)
            if target is None:
                return None
            start, end = target.target_range
            block_insert = target.block_insert
        pending = pane.pending_preview_for(slug)
        chat_slug = self.query_one(WorkflowPane).active_chat.slug
        return (*source, chat_slug, str(start), str(end), str(block_insert),
                pending.patch_id if pending is not None else "", instruction.strip())

    def _set_notebook_instruction(self, instruction: object) -> None:
        text = str(instruction or "").strip()
        if not text:
            return
        self.query_one("#workflow-composer-input", Input).value = text


def _regenerate_pending_proposal(app, call: ActionCall) -> AppActionResult:
    if call.source not in {"button", "user_ui"}:
        return manual_only_refusal(call)
    workflow = app.query_one(WorkflowPane)
    chat = workflow.active_chat
    proposal = app._pending_feedback_proposal(call.action_id, call.payload.get(PROPOSAL_FEEDBACK_PATCH_KEY))
    if proposal is None:
        return AppActionResult(
            "refused", "The pending proposal changed. Review the current proposal before sending feedback.",
            status_label="Proposal changed", audit_metadata=call.audit,
        )
    # Feedback the person typed is reviewed on its approval card; Confirm regenerates with exactly that feedback.
    instruction = call.payload.get("instruction")
    if (
        call.source != "user_ui" or call.confirmed is not True or "_reviewed_proposal" not in call.payload
        or not isinstance(instruction, str) or not instruction.strip()
    ):
        return AppActionResult(
            "refused", "Review the feedback on its approval card before regenerating the proposal.",
            status_label="Review feedback first", audit_metadata=call.audit,
        )
    if chat.generating:
        return AppActionResult(
            "refused", "Wait for the current response to finish.",
            status_label="Response in progress", audit_metadata=call.audit,
        )
    app._set_notebook_instruction(instruction)
    workflow.regenerate_pending_proposal(proposal, draft=call.action_id == "draft_into_document")
    if chat.generating:
        return AppActionResult("completed", "Proposal regeneration started.", audit_metadata=call.audit)
    return AppActionResult(
        "failed", workflow._status_message or "Proposal regeneration could not be started.",
        status_label=workflow._status_label, audit_metadata=call.audit,
    )


@handles("draft_into_document")
async def _draft_into_document(app, call: ActionCall) -> AppActionResult:
    if PROPOSAL_FEEDBACK_PATCH_KEY in call.payload:
        return _regenerate_pending_proposal(app, call)
    app._set_notebook_instruction(call.payload.get("instruction"))
    heading = app._draft_heading_from_payload(call.payload)
    target_range = app._draft_target_range_from_payload(call.payload)
    if heading and target_range is None:
        return AppActionResult("failed", f"Draft target heading not found: {heading}")
    workflow = app.query_one(WorkflowPane)
    show_user_prompt = is_trusted_confirmation_source(call.source)
    if call.from_model:
        if not call.confirmed or not is_trusted_confirmation_source(call.confirmation_source):
            return AppActionResult("failed", "Confirm the reviewed draft before generating.")
        target_range, block_insert = app._model_draft_target(call.payload)
        workflow.draft_into_document(
            target_range=target_range, block_insert=block_insert, show_user_prompt=False,
            approval=ModelProposalApproval(call.source, call.confirmation_source),
        )
    elif "_reviewed_proposal" in call.payload:
        # A draft the person typed and confirmed on its card generates the target the card reviewed.
        app._save_dirty_documents()
        target_range, block_insert = app._model_draft_target(call.payload)
        workflow.draft_into_document(target_range=target_range, block_insert=block_insert, show_user_prompt=show_user_prompt)
    elif target_range is None:
        app._save_dirty_documents()
        workflow.draft_into_document(show_user_prompt=show_user_prompt)
    else:
        app._save_dirty_documents()
        workflow.draft_into_document(target_range=target_range, block_insert=True, show_user_prompt=show_user_prompt)
    if workflow.active_chat.generating:
        return AppActionResult("completed", "Draft proposal generation started.")
    return AppActionResult("failed", workflow._status_message or "Draft proposal could not be started.")


@handles("rewrite_selection")
async def _rewrite_selection(app, call: ActionCall) -> AppActionResult:
    if PROPOSAL_FEEDBACK_PATCH_KEY in call.payload:
        return _regenerate_pending_proposal(app, call)
    app._set_notebook_instruction(call.payload.get("instruction"))
    document_pane = app.query_one(DocumentPane)
    heading = app._rewrite_heading_from_payload(call.payload)
    # A model's request, or one the person typed and confirmed on its card, rewrites the reviewed target.
    rewrite_target = (
        app._model_rewrite_target(call.payload) if call.from_model or "_reviewed_proposal" in call.payload
        else app._rewrite_target_from_payload(call.payload)
    )
    if heading and rewrite_target is None:
        return AppActionResult("failed", f"Rewrite target heading not found or empty: {heading}")
    if rewrite_target is None and not document_pane.selected_text.strip():
        return AppActionResult("failed", "Select text in the document before requesting a rewrite.", status_label="Select text to rewrite")
    workflow = app.query_one(WorkflowPane)
    show_user_prompt = is_trusted_confirmation_source(call.source)
    if call.from_model:
        if rewrite_target is None or not call.confirmed or not is_trusted_confirmation_source(call.confirmation_source):
            return AppActionResult("failed", "Confirm the reviewed selection before generating a rewrite.")
        rewrite_target = replace(
            rewrite_target, approval=ModelProposalApproval(call.source, call.confirmation_source),
        )
    if rewrite_target is None:
        workflow.rewrite_selection(show_user_prompt=show_user_prompt)
    else:
        workflow.rewrite_selection(target=rewrite_target, show_user_prompt=show_user_prompt)
    if workflow.active_chat.generating:
        return AppActionResult("completed", "Rewrite proposal generation started.")
    return AppActionResult("failed", workflow._status_message or "Rewrite proposal could not be started.")


@handles("accept_proposal", "reject_proposal")
async def _decide_proposal(app, call: ActionCall) -> AppActionResult:
    if call.from_model:
        return manual_only_refusal(call)
    decision = "apply" if call.action_id == "accept_proposal" else "reject"
    if "_generated_proposal_card" not in call.payload:
        if decision == "apply" and call.confirmed is True and call.source in {"button", "shortcut"}:
            return app._decide_active_notebook_proposal_or_card(decision, approval_source=call.source)
        if decision == "reject" and call.source in {"button", "shortcut", "palette"}:
            return app._decide_active_notebook_proposal_or_card(decision, rejection_source=call.source)
        return app._decide_active_notebook_proposal_or_card(decision)
    card = call.payload["_generated_proposal_card"]
    if call.source != "button" or call.confirmed is not True or not isinstance(card, RewriteReviewHistoryCard):
        return manual_only_refusal(call)
    return app._decide_active_notebook_proposal_or_card(decision, generated_card=card)


@handles("review_generated_a2ui_promotion")
async def _review_generated_a2ui_promotion(app, call: ActionCall) -> AppActionResult:
    if call.source != "button" or call.confirmed is not True:
        return manual_only_refusal(call)
    candidate_id = call.payload.get("candidate_id")
    decision = call.payload.get("decision")
    if not isinstance(candidate_id, str) or not isinstance(decision, str) or decision not in {"save", "reject"}:
        return AppActionResult("failed", "Choose Save or Reject on an active view suggestion.")
    if setup.view_sharing_choice(app._repo_root()) != "share":
        return AppActionResult("refused", "View sharing is disabled.")
    pane = app.query_one(WorkflowPane)
    if not any(
        isinstance(entry, HistoryPromotionEntry)
        and entry.candidate_id == candidate_id
        and entry.decision == "pending"
        and entry.interaction_completed is True
        for slug in pane._open_tabs for entry in pane.chats[slug].history_entries
    ):
        return AppActionResult("refused", "The view suggestion is no longer available.")
    service = app._engine_adapter.service
    await app._trust_io(service.review_generated_a2ui_promotion, candidate_id,
                        decision=decision, source=call.source, confirmed=call.confirmed)
    return AppActionResult("completed", "Recorded the view suggestion decision.")


@handles("save_summary")
async def _save_summary(app, call: ActionCall) -> AppActionResult:
    length = app._notebook_summary_length(call.payload.get("length"))
    if call.from_model:
        target = app._notebook_summary_target(str(call.payload.get("_summary_slug") or ""))
        if target is None or target[1] != call.payload.get("_summary_source"):
            return AppActionResult("failed", "The summary source changed. Request a new confirmation.")
        if app._engine_adapter.resolve_active_document_id(target[1][1]) is None:
            return AppActionResult("failed", "The summary source is no longer available. Request a new confirmation.")
        return await app._generate_summary_action(length, target[0], approval=call)
    return await app._generate_summary_action(length, approval=call)


@handles("save_short_summary")
async def _save_short_summary(app, call: ActionCall) -> AppActionResult:
    app.action_save_short_summary(approval=call)
    return AppActionResult("completed", "Short summary generation started.")


@handles("save_medium_summary")
async def _save_medium_summary(app, call: ActionCall) -> AppActionResult:
    app.action_save_medium_summary(approval=call)
    return AppActionResult("completed", "Medium summary generation started.")


@handles("save_long_summary")
async def _save_long_summary(app, call: ActionCall) -> AppActionResult:
    app.action_save_long_summary(approval=call)
    return AppActionResult("completed", "Long summary generation started.")


@handles("save_transcript", "compact_chat")
async def _save_notebook_archive(app, call: ActionCall) -> AppActionResult:
    if call.action_id == "save_transcript":
        return await _save_standalone_transcript(app, call)
    if call.from_model:
        return _save_reviewed_notebook_archive(app, call)

    def write_archive(chat, content: str, *, compacted: bool):
        with app._engine_adapter.confirmation_context(True, call.source, call.confirmation_source):
            return app.shell_store_notebook_transcript(chat, content, compacted=compacted)

    app._save_dirty_documents()
    workflow = app.query_one(WorkflowPane)
    if workflow.compact_active_chat(archive_writer=write_archive) is None:
        return AppActionResult("refused", workflow._status_message or "The chat could not be compacted.")
    return AppActionResult("completed", "Chat compacted. Full transcript saved.")


def _reviewed_archive_project_id(call: ActionCall) -> str | None:
    binding = call.payload.get("_reviewed_chat")
    if (call.confirmed is True and call.confirmation_source == "user_ui"
            and type(binding) is tuple and len(binding) == 3 and type(binding[2]) is str):
        return binding[2]
    return None


async def _save_standalone_transcript(app, call: ActionCall) -> AppActionResult:
    project_id = _reviewed_archive_project_id(call) if call.from_model else None
    if call.from_model and project_id is None:
        return AppActionResult("refused", "The Notebook archive requires a reviewed confirmation.")
    workflow = app.query_one(WorkflowPane)
    chat = workflow.active_chat
    adapter = app._engine_adapter
    opening = adapter.current_project_opening
    path = chat.transcript_location
    replacement = None
    if app._project_document_exists(path):
        replacement = app._active_document_identity_at_label(path)
        if replacement is None:
            return AppActionResult("failed", "The transcript destination changed. Save the transcript again.")
        content = workflow._transcript_markdown(chat)
        modal = DuplicateDocumentModal(Path(path).name, path, validate_name=app._duplicate_name_validator("Transcripts"))

        async def choose():
            try:
                return await app.push_screen_wait(modal)
            finally:
                if app.screen is modal:
                    app.pop_screen()

        choice = await app.run_worker(choose(), group="transcript-save").wait()
        if choice is None:
            return AppActionResult("refused", "Transcript save cancelled.", status_label="Transcript save cancelled")
        if (app._engine_adapter is not adapter or adapter.current_project_opening is not opening
                or workflow.active_chat is not chat or workflow._transcript_markdown(chat) != content):
            return AppActionResult("refused", "The project or Notebook chat changed. Save the transcript again.")
        if choice[0] == "rename" and choice[1] is not None:
            path = app._target_document_id("Transcripts", choice[1])
            replacement = None
        else:
            if any(app._document_id_by_slug.get(slug) == path for slug in app._dirty_document_slugs):
                return AppActionResult("refused", "Save the existing transcript edits before replacing it.")
            project_id = project_id or adapter.service.read_open_project_id()
            if project_id is None:
                return AppActionResult("refused", "Open and unlock a project first.")

    def write_archive(current, content: str, *, compacted: bool):
        with adapter.confirmation_context(True, call.source, call.confirmation_source):
            return app.shell_store_notebook_transcript(
                current, content, compacted=compacted, destination=path, replacement=replacement,
                _reviewed_archive=(project_id, call.source) if project_id is not None else None,
            )

    try:
        if project_id is None:
            app.action_terminal_save(archive_writer=write_archive)
        else:
            with adapter._reviewed_notebook_archive_scope(project_id):
                app.action_terminal_save(archive_writer=write_archive)
    except PermissionError:
        return AppActionResult("refused", "The reviewed Notebook project is no longer available.")
    return AppActionResult("completed", "Notebook transcript saved.")


def _save_reviewed_notebook_archive(app, call: ActionCall) -> AppActionResult:
    project_id = _reviewed_archive_project_id(call)
    if project_id is None:
        return AppActionResult("refused", "The Notebook archive requires a reviewed confirmation.")
    workflow = app.query_one(WorkflowPane)
    writer = partial(app.shell_store_notebook_transcript, _reviewed_archive=(project_id, call.source))
    try:
        with app._engine_adapter._reviewed_notebook_archive_scope(project_id):
            app._save_dirty_documents()
            if workflow.compact_active_chat(archive_writer=writer) is None:
                return AppActionResult("refused", workflow._status_message or "The chat could not be compacted.")
    except PermissionError:
        return AppActionResult("refused", "The reviewed Notebook project is unavailable. Request a new confirmation.")
    return AppActionResult("completed", "Chat compacted. Full transcript saved.")


@handles("start_new_chat_from_compaction")
async def _start_new_chat_from_compaction(app, call: ActionCall) -> AppActionResult:
    await app.action_terminal_new_chat()
    return AppActionResult("completed", "Started a new notebook chat.")


@handles("new_chat")
async def _new_chat(app, call: ActionCall) -> AppActionResult:
    await app.action_terminal_new_chat()
    return AppActionResult("completed", "New chat opened.")


@handles("close_chat")
async def _close_chat(app, call: ActionCall) -> AppActionResult:
    workflow_pane = app.query_one(WorkflowPane)
    closing_title = workflow_pane.active_chat.title
    if workflow_pane.active_chat.generating and call.source in {"button", "palette", "shortcut", "keyboard"}:
        await workflow_pane.close_active_chat()
        return AppActionResult("completed", "Stopped notebook response.")
    if not workflow_pane.active_chat.closable:
        return AppActionResult("refused", "Main Chat stays open as the anchor notebook chat.")
    closed = await workflow_pane.close_active_chat()
    if closed:
        active = workflow_pane.active_chat
        app._set_status(f"Closed chat. Active notebook chat: {active.title}")
        app._show_chat_subject(active)
        return AppActionResult("completed", f"Closed {closing_title}.", data={"closed_chat": closing_title})
    return AppActionResult("failed", f"Could not close {closing_title}.")
