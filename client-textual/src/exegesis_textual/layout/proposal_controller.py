"""Notebook draft and rewrite proposals: target preparation, validation, engine registration and apply/reject."""

from __future__ import annotations

import hashlib
import sqlite3

from contextlib import nullcontext
from dataclasses import replace
from uuid import uuid4

from exegesis_engine.api.app_service import StalePatchPreviewError
from exegesis_textual.cards.patch_card import PatchReviewCardData
from exegesis_textual.panes.document_pane import (
    DocumentPane,
    PendingRewritePreview,
    clean_generated_draft_text,
    clean_generated_rewrite_text,
    draft_repeats_neighboring_paragraph,
)
from exegesis_textual.workflow.mistral_chat import DRAFT_INSERTION_MARKER
from exegesis_textual.workflow.rewrite_adapter import PatchProposalLike, SavedRejectionTarget, UpdatedDocumentLike
from exegesis_textual.workflow.workflow_pane import (
    WorkflowPane,
    RewriteRequestTarget,
    DraftRequestTarget,
)


class NotebookProposalControllerMixin:
    def on_workflow_pane_rewrite_proposal_ready(self, message: WorkflowPane.RewriteProposalReady) -> None:
        document_pane = self.query_one(DocumentPane)
        workflow_pane = self.query_one(WorkflowPane)
        try:
            with self._engine_adapter.service.proposal_editor_staging(retain_on_success=False):
                target = message.request_target
                if target is not None:
                    self._validate_rewrite_target(target)
                self._rewrite_adapter.set_selection(
                    document_id=message.document_slug,
                    start=message.target_range[0],
                    end=message.target_range[1],
                    selected_text=message.original_text,
                )
                approval = target.approval if target is not None else None
                confirmation = (
                    self._engine_adapter.confirmation_context(True, approval.source, approval.confirmation_source)
                    if approval is not None else nullcontext()
                )
                with confirmation:
                    patch = self._rewrite_adapter.revise_selection(
                        document_id=message.document_slug,
                        instruction_text=message.instruction_text,
                        source_chat_slug=message.chat_slug,
                        generation=message.generation.engine_payload() if message.generation is not None else None,
                        block_insert=message.block_insert,
                        proposed_text=clean_generated_rewrite_text(
                            self.document_registry[message.document_slug].content,
                            message.proposed_text,
                        ),
                    )
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            workflow_pane.set_status(f"Rewrite discarded: {exc}", label="Rewrite discarded")
            return
        preview = PendingRewritePreview(
            patch_id=patch.patch_id,
            document_slug=patch.document_id,
            target_range=patch.target_range,
            original_text=patch.original_text,
            proposed_text=patch.proposed_text,
            instruction_text=patch.instruction_text,
            source_chat_slug=patch.source_chat_slug,
            block_insert=message.block_insert,
        )
        document_pane.show_pending_rewrite(preview)
        workflow_pane.show_patch_review(
            PatchReviewCardData(
                patch_id=patch.patch_id,
                document_title=message.document_title,
                instruction_text=patch.instruction_text,
                source_chat_slug=patch.source_chat_slug,
                original_text=patch.original_text,
                proposed_text=patch.proposed_text,
                document_slug=patch.document_id,
                target_range=patch.target_range,
                block_insert=preview.block_insert,
            )
        )
        self._show_subject(
            "Revision Proposal",
            f"Pending rewrite for {message.document_title}.",
            (
                "Original and proposed text are shown inline in the document.",
                "The document stays read-only until you apply or reject the revision.",
                "Apply or reject the change from the Notebook card.",
            ),
            None,
        )

    def on_workflow_pane_draft_requested(self, message: WorkflowPane.DraftRequested) -> None:
        # This is the only class that defines this handler, so Textual calls it
        # once per message. The flag still refuses a repeated delivery:
        # preparing the same generated text twice would leave a second pending
        # preview whose patch id no engine proposal is bound to, stranding the
        # draft's model provenance on the discarded first preview.
        if message.preview_prepared:
            return
        message.preview_prepared = True
        document_pane = self.query_one(DocumentPane)
        workflow_pane = self.query_one(WorkflowPane)
        active_document = document_pane.active_document
        try:
            with self._engine_adapter.service.proposal_editor_staging(retain_on_success=False):
                self._validate_draft_target(message.request_target)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            workflow_pane.set_status(f"Draft proposal could not be registered: {exc}", label="Draft proposal unavailable")
            return
        start, end = message.request_target.target_range
        if start == end:
            proposed_text = clean_generated_draft_text(active_document.content, message.generated_text)
            if DRAFT_INSERTION_MARKER in proposed_text or draft_repeats_neighboring_paragraph(
                active_document.content, start, proposed_text
            ):
                workflow_pane.set_status("The model copied document context into the draft. Request a new draft to try again.", label="Draft blocked: copied context")
                return
        preview = document_pane.show_pending_generated_text(
            slug=active_document.slug,
            patch_id=f"draft-{uuid4()}",
            generated_text=message.generated_text,
            instruction_text=message.instruction_text,
            source_chat_slug=message.chat_slug,
            target_range=message.request_target.target_range,
            block_insert=message.block_insert,
        )
        if preview is None:
            workflow_pane.set_status("Draft generation finished, but the proposal could not be prepared.", label="Draft proposal unavailable")
            return
        message.preview_patch_id = preview.patch_id
        workflow_pane.show_patch_review(
            PatchReviewCardData(
                patch_id=preview.patch_id,
                document_title=active_document.title,
                instruction_text=preview.instruction_text,
                source_chat_slug=preview.source_chat_slug,
                original_text=preview.original_text,
                proposed_text=preview.proposed_text,
                document_slug=preview.document_slug,
                target_range=preview.target_range,
                block_insert=preview.block_insert,
            )
        )
        self._show_subject(
            "Draft Proposal",
            f"Pending draft suggestion for {active_document.title}.",
            (
                "The generated text is shown inline before it becomes part of the document.",
                "Apply or reject the draft from the Notebook card.",
                "Drafting uses the basket plus the current document as context.",
            ),
            None,
        )
        self._register_draft_proposal(message)

    def _register_draft_proposal(self, message: WorkflowPane.DraftRequested) -> None:
        """Bind the prepared preview to an engine proposal, or withdraw it so no unregistered draft stays pending."""
        if self._engine_adapter.service.state.project.current_project_id_or_path is None:
            return
        document_pane = self.query_one(DocumentPane)
        target = message.request_target
        if target is None or message.preview_patch_id is None:
            return
        preview = document_pane.pending_preview_for(target.document_slug)
        if preview is not None and preview.patch_id == message.preview_patch_id:
            doc_id = target.document_id
            service = self._engine_adapter.service
            try:
                with service.proposal_editor_staging():
                    self._validate_draft_target(target)
                    generation = getattr(message, "generation", None)
                    approval = target.approval
                    request_source = approval.source if approval is not None else self._engine_adapter._request_source()
                    service.register_draft_proposal(
                        patch_id=preview.patch_id,
                        document_id=doc_id,
                        proposed_text=preview.proposed_text,
                        original_text=preview.original_text,
                        target_range=preview.target_range,
                        instruction=preview.instruction_text or None,
                        generation=generation.engine_payload() if generation is not None else None,
                        metadata={
                            "instruction_text": preview.instruction_text,
                            "source_chat_slug": preview.source_chat_slug,
                            "block_insert": preview.block_insert,
                            "source": request_source or "user_ui",
                        },
                        source=request_source,
                        confirm=True if approval is not None else None,
                        confirmation_source=approval.confirmation_source if approval is not None else None,
                    )
                    service.preview_patch(preview.patch_id, source=request_source)
            except Exception:
                document_pane.reject_pending_rewrite(preview.patch_id)
                workflow_pane = self.query_one(WorkflowPane)
                workflow_pane.clear_patch_review(preview.patch_id)
                workflow_pane.set_status(
                    "Draft proposal could not be registered. Reopen the target document and try again.",
                    label="Draft proposal unavailable",
                )
                return

    def on_workflow_pane_patch_decision_requested(self, message: WorkflowPane.PatchDecisionRequested) -> None:
        # This is the only class that defines this handler; the flag refuses a
        # repeated delivery so one decision never reaches the engine twice.
        if getattr(message, "_handled", False):
            return
        message._handled = True
        if hasattr(message, "stop"):
            message.stop()
        workflow_pane = self.query_one(WorkflowPane)
        card = message.generated_card
        if card is not None and (card.entry.patch_id != message.patch_id or not workflow_pane.is_active_generated_proposal(card)):
            message.prevent_default()
            workflow_pane.set_status("The generated proposal card is no longer active.", label="Card no longer active")
            return
        if message.reviewed_action is not None:
            source, reviewed_entry = message.reviewed_action
            if (
                source not in {"button", "shortcut"} or message.decision != "apply"
                or reviewed_entry.patch_id != message.patch_id or message.patch_id not in self._rendered_candidates
                or workflow_pane._pending_proposal_review_entry(workflow_pane.active_chat) is not reviewed_entry
            ):
                message.prevent_default()
                workflow_pane.set_status("The reviewed proposal is no longer active.", label="Card no longer active")
                return
        document_pane = self.query_one(DocumentPane)
        slug, existing_preview = document_pane._find_preview_by_patch_id(message.patch_id)
        if slug is None or existing_preview is None or not self._record_draft_decision(message):
            return
        is_draft_patch = message.patch_id.startswith("draft-")
        if message.decision == "apply":
            if not is_draft_patch:
                try:
                    self._resolve_rewrite_decision(message)
                except StalePatchPreviewError:
                    message.prevent_default()
                    workflow_pane.note_stale_patch(existing_preview.source_chat_slug, is_draft=False)
                    return
                except Exception:
                    if hasattr(message, "prevent_default"):
                        message.prevent_default()
                    workflow_pane.set_status(
                        "Rewrite decision could not be completed. The proposal is still available. "
                        "Check the document and project, then try again.",
                        label="Rewrite decision failed: retry",
                    )
                    return
            preview = document_pane.apply_pending_rewrite(message.patch_id, focus_selection=False)
            if preview is not None:
                document_id = self._document_id_by_slug.get(preview.document_slug)
                committed = False
                try:
                    if document_id is not None:
                        committed = self._engine_adapter.read_document(document_id) == self.document_registry[preview.document_slug].content
                except (OSError, RuntimeError, ValueError, sqlite3.Error):
                    # A failed verification must never hide potentially unsaved text:
                    # the document stays marked unsaved below.
                    committed = False
                if committed:
                    self._dirty_document_slugs.discard(preview.document_slug)
                    self._unverified_proposal_document_slugs.discard(preview.document_slug)
                else:
                    self._dirty_document_slugs.add(preview.document_slug)
                    self._unverified_proposal_document_slugs.add(preview.document_slug)
                self._sync_save_controls()
                self._refresh_notebook_context_meter()
                action_label = "draft" if is_draft_patch else "rewrite"
                workflow_pane.set_status(f"Applied {action_label} to {self.document_registry[preview.document_slug].title}.")
                workflow_pane.clear_patch_review(message.patch_id)
                workflow_pane.note_patch_resolution(
                    preview.source_chat_slug,
                    f"Applied {action_label} to {self.document_registry[preview.document_slug].title}.",
                )
        else:
            saved_target = None
            if not is_draft_patch:
                try:
                    rejected = self._resolve_rewrite_decision(message)
                    if isinstance(rejected, PatchProposalLike):
                        saved_target = rejected.saved_rejection_target
                except Exception:
                    if hasattr(message, "prevent_default"):
                        message.prevent_default()
                    workflow_pane.set_status(
                        "Rewrite decision could not be completed. The proposal is still available. "
                        "Check the document and project, then try again.",
                        label="Rewrite decision failed: retry",
                    )
                    return
            self._refresh_rejected_preview_cache(slug, message.patch_id, saved_target, is_draft=is_draft_patch)
            preview = document_pane.reject_pending_rewrite(message.patch_id)
            if preview is not None:
                action_label = "draft" if is_draft_patch else "rewrite"
                workflow_pane.set_status(f"Rejected {action_label} for {self.document_registry[preview.document_slug].title}.")
                workflow_pane.clear_patch_review(message.patch_id)
                workflow_pane.note_patch_resolution(
                    preview.source_chat_slug,
                    f"Rejected {action_label} for {self.document_registry[preview.document_slug].title}.",
                )
        self._sync_terminal_patch_card()
        if preview is not None:
            self._show_document_subject(document_pane.active_document, refresh_notebook_context=False)
            promotion = getattr(self, "shell_generated_ui_completed", None)
            if message.generated_card is not None and callable(promotion):
                self.call_after_refresh(promotion, message.patch_id, preview.source_chat_slug, self._engine_adapter.service)
        workflow_pane.focus_editor()

    def _refresh_rejected_preview_cache(
        self, slug: str, patch_id: str, saved_target: SavedRejectionTarget | None, *, is_draft: bool,
    ) -> None:
        """Refresh a clean preview cache with newer text for the same stored target."""
        recorded = self._engine_adapter.service.patch_preview_base(patch_id)
        label = self._document_id_by_slug.get(slug)
        fixture = self.document_registry[slug]
        if (
            recorded is None or not label
            or slug in self._dirty_document_slugs
            or hashlib.sha256(fixture.content.encode("utf-8")).hexdigest() != recorded.content_sha256
        ):
            return
        if is_draft:
            saved = self._engine_adapter.state.document
            if (saved.current_document_id == label and saved.last_saved_version_id
                    and saved.last_saved_version_id != recorded.version_id and not saved.dirty):
                fixture.content = saved.current_document_content
            return
        if saved_target is None or saved_target.version_id == recorded.version_id:
            return
        try:
            current = self._engine_adapter.active_document_version_at_label(label)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            return  # The rejection already succeeded; only the optional cache refresh failed.
        if current == (label, saved_target.document_id, saved_target.version_id):
            fixture.content = saved_target.content

    def _resolve_rewrite_decision(
        self, message: WorkflowPane.PatchDecisionRequested,
    ) -> PatchProposalLike | UpdatedDocumentLike:
        resolve = self._rewrite_adapter.apply_patch if message.decision == "apply" else self._rewrite_adapter.reject_patch
        if message.generated_card is not None:
            return resolve(message.patch_id, confirm=True, source="button", from_generated_card=True)
        if message.reviewed_action is not None:
            source, _ = message.reviewed_action
            return resolve(message.patch_id, confirm=True, source=source)
        if message.decision == "reject" and message.rejection_source is not None:
            return resolve(message.patch_id, confirm=True, source=message.rejection_source)
        return resolve(message.patch_id)

    def _record_draft_decision(self, message: WorkflowPane.PatchDecisionRequested) -> bool:
        """Record a draft decision with the engine first; False leaves the proposal pending in the editor."""
        if not message.patch_id.startswith("draft-"):
            return True
        service = self._engine_adapter.service
        from_generated_card = message.generated_card is not None
        if not from_generated_card and service.state.project.current_project_id_or_path is None:
            return True
        applying = message.decision == "apply"
        resolve = service.apply_patch if applying else service.reject_patch
        source = "button" if from_generated_card else "user_ui"
        if not applying and not from_generated_card and message.rejection_source is not None:
            source = message.rejection_source
        try:
            resolve(
                message.patch_id,
                confirm=True,
                persist=applying,
                source=source,
                metadata={"a2ui_candidate_id": message.patch_id} if from_generated_card else None,
                from_generated_card=from_generated_card,
            )
        except StalePatchPreviewError:
            message.prevent_default()
            workflow = self.query_one(WorkflowPane)
            _, preview = self.query_one(DocumentPane)._find_preview_by_patch_id(message.patch_id)
            workflow.note_stale_patch(preview.source_chat_slug if preview is not None else workflow.active_chat.slug, is_draft=True)
            return False
        except Exception:
            # Leave the editor and card untouched until the engine decision has succeeded.
            message.prevent_default()
            self.query_one(WorkflowPane).set_status(
                "Draft decision could not be completed. The proposal is still available. "
                "Check the document and project, then try again.",
                label="Draft decision failed: retry",
            )
            return False
        return True

    def _draft_insertion_range(self, target_range: tuple[int, int] | None) -> tuple[int, int]:
        pane = self.query_one(DocumentPane)
        document = pane.active_document
        pending = pane.pending_preview_for(document.slug)
        if pending is not None:
            return pending.target_range
        if target_range is not None:
            return target_range
        start, end = pane._editor_selection_offsets(document.slug)
        return (start, end) if end > 0 else (len(document.content), len(document.content))

    def shell_prepare_draft(self, target_range: tuple[int, int] | None = None) -> DraftRequestTarget:
        document = self.query_one(DocumentPane).active_document
        target_range = self._draft_insertion_range(target_range)
        self._save_dirty_documents({document.slug})
        if document.slug in self._dirty_document_slugs:
            raise RuntimeError("Save the target document and retry.")
        document_id = self._document_id_by_slug[document.slug]
        opened = self._engine_adapter.service.open_document(document_id)
        if opened.current_document_id != document_id or opened.current_document_content != document.content:
            raise ValueError("The target document is out of sync. Save it and retry.")
        return DraftRequestTarget(
            project_id=self._engine_adapter.state.project.current_project_id_or_path,
            document_id=document_id,
            document_slug=document.slug,
            document_content=document.content,
            document_version_id=opened.last_saved_version_id,
            target_range=target_range,
        )

    def _validate_draft_target(self, target: DraftRequestTarget | None) -> None:
        if target is None:
            raise ValueError("Draft generation lost its document target. Request a new draft.")
        state = self._engine_adapter.state
        if (
            state.project.current_project_id_or_path != target.project_id
            or self.query_one(DocumentPane).active_document.slug != target.document_slug
            or self._document_id_by_slug.get(target.document_slug) != target.document_id
        ):
            raise ValueError("The active project or document changed. Request a new draft.")
        if self.document_registry[target.document_slug].content != target.document_content:
            raise ValueError("The document changed during generation. Request a new draft.")
        document = self._engine_adapter.service.open_document(target.document_id)
        if (
            document.current_document_id != target.document_id
            or document.current_document_content != target.document_content
            or document.last_saved_version_id != target.document_version_id
        ):
            raise ValueError("The document version changed during generation. Request a new draft.")

    def shell_prepare_rewrite(self, target: RewriteRequestTarget | None) -> RewriteRequestTarget:
        if target is None:
            raise ValueError("Select text in the document before requesting a rewrite.")
        fixture = self.document_registry[target.document_slug]
        start, end = target.target_range
        if not 0 <= start <= end <= len(fixture.content) or fixture.content[start:end] != target.original_text:
            raise ValueError("The selected text changed. Select it again and retry.")
        self._save_dirty_documents({target.document_slug})
        if target.document_slug in self._dirty_document_slugs:
            raise RuntimeError("The document could not be saved. Retry after saving it.")
        document_id = self._document_id_by_slug[target.document_slug]
        opened = self._engine_adapter.service.open_document(document_id)
        if opened.current_document_id != document_id or opened.current_document_content != fixture.content:
            raise ValueError("The document is out of sync. Save it and retry.")
        return replace(
            target,
            project_id=self._engine_adapter.state.project.current_project_id_or_path,
            document_id=document_id,
            document_content=fixture.content,
            document_version_id=opened.last_saved_version_id,
        )

    def _validate_rewrite_target(self, target: RewriteRequestTarget) -> None:
        if (
            target.project_id is None
            or target.document_id is None
            or self._engine_adapter.state.project.current_project_id_or_path != target.project_id
            or self._document_id_by_slug.get(target.document_slug) != target.document_id
        ):
            raise ValueError("The active project or document changed. Request a new rewrite.")
        fixture = self.document_registry[target.document_slug]
        if target.document_content is None or fixture.content != target.document_content:
            raise ValueError("The document changed during generation. Request a new rewrite.")
        opened = self._engine_adapter.service.open_document(target.document_id)
        if (
            opened.current_document_id != target.document_id
            or opened.current_document_content != target.document_content
            or opened.last_saved_version_id != target.document_version_id
        ):
            raise ValueError("The document version changed during generation. Request a new rewrite.")

    def shell_rewrite_context(self) -> dict[str, object] | None:
        document_pane = self.query_one(DocumentPane)
        active = document_pane.active_document
        selection = document_pane.current_selection_snapshot()
        if selection is None:
            return None
        return {
            "document_slug": active.slug,
            "document_title": active.title,
            "target_range": (selection.start, selection.end),
            "original_text": selection.selected_text,
        }
