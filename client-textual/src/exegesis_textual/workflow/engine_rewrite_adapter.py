"""Engine-backed rewrite session: selection, patch proposal, apply and reject.

Split from :mod:`exegesis_textual.engine_adapter`, which re-exports
:class:`ShellEngineRewriteAdapter` for existing callers.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from exegesis_engine.api import PatchProposal, is_trusted_confirmation_source

from exegesis_textual.workflow.rewrite_adapter import (
    DocumentSelectionLike,
    PatchProposalLike,
    SavedRejectionTarget,
    UpdatedDocumentLike,
    _mock_rewrite,
)

if TYPE_CHECKING:
    from exegesis_textual.engine_adapter import ShellEngineAdapter


@dataclass(frozen=True)
class _PendingPatchTarget:
    """Where a pending engine proposal points, for a patch this adapter did not cache."""

    proposal: PatchProposal
    metadata: dict[str, Any]
    document_id: str


def _block_insert_metadata(block_insert: bool) -> dict[str, object]:
    return {"block_insert": True} if block_insert else {}


def _proposal_from_engine(
    proposal: PatchProposal,
    *,
    document_id: str,
    instruction_text: str,
    source_chat_slug: str,
) -> PatchProposalLike:
    """The shell view of a proposal the engine has just recorded."""
    return PatchProposalLike(
        patch_id=proposal.patch_id,
        document_id=document_id,
        target_range=proposal.target_range,
        original_text=proposal.original_text,
        proposed_text=proposal.proposed_text,
        instruction_text=instruction_text,
        source_chat_slug=source_chat_slug,
        metadata=proposal.metadata,
    )


def _proposal_without_project(
    *,
    document_id: str,
    selection: DocumentSelectionLike | None,
    proposed_text: str,
    instruction_text: str,
    source_chat_slug: str,
    block_insert: bool,
) -> PatchProposalLike:
    """A proposal made with no open project, so nothing is recorded in the engine."""
    return PatchProposalLike(
        patch_id=f"patch-{uuid4()}",
        document_id=document_id,
        target_range=(selection.start, selection.end) if selection else (0, 0),
        original_text=selection.selected_text if selection else "",
        proposed_text=proposed_text,
        instruction_text=instruction_text,
        source_chat_slug=source_chat_slug,
        metadata={"source": "shell_engine_rewrite_adapter", **_block_insert_metadata(block_insert)},
    )


def _proposal_from_pending(patch_id: str, pending: _PendingPatchTarget) -> PatchProposalLike:
    """The shell view of a pending engine proposal this adapter did not cache."""
    return PatchProposalLike(
        patch_id=patch_id,
        document_id=pending.document_id,
        target_range=pending.proposal.target_range,
        original_text=pending.proposal.original_text,
        proposed_text=pending.proposal.proposed_text,
        instruction_text=str(pending.metadata.get("instruction") or pending.metadata.get("prompt") or ""),
        source_chat_slug=str(pending.metadata.get("source_chat_slug") or ""),
        metadata=pending.metadata,
    )


def _unknown_proposal(patch_id: str) -> PatchProposalLike:
    """What a rejected patch reads as when neither this adapter nor the engine knew it."""
    return PatchProposalLike(
        patch_id=patch_id,
        document_id="",
        target_range=(0, 0),
        original_text="",
        proposed_text="",
        instruction_text="",
        source_chat_slug="",
    )


class ShellEngineRewriteAdapter:
    """Engine-backed rewrite session adapter that connects Textual rewrite flows
    to ExegesisAppService and AppAction execution.

    Revision and Apply use the active document. Reject uses the engine's stored
    proposal target and leaves a different active document intact.
    """

    def __init__(self, engine_adapter: ShellEngineAdapter) -> None:
        self.engine_adapter = engine_adapter
        self._document_id_mapping: dict[str, str] = {}
        self._selections: dict[str, DocumentSelectionLike] = {}
        self._cached_proposals: dict[str, PatchProposalLike] = {}

    def set_document_mapping(self, slug_to_id: dict[str, str]) -> None:
        self._document_id_mapping = slug_to_id

    def _resolve_document_id(self, slug_or_id: str) -> str:
        return self._document_id_mapping.get(slug_or_id, slug_or_id)

    def _project_is_open(self) -> bool:
        return self.engine_adapter.service.state.project.current_project_id_or_path is not None

    def _ensure_active_document(self, document_id: str) -> str:
        canonical_id = self._resolve_document_id(document_id)
        if self._project_is_open():
            if self.engine_adapter.state.document.current_document_id != canonical_id:
                self.engine_adapter.open_document(canonical_id)
            active_id = self.engine_adapter.state.document.current_document_id
            if active_id != canonical_id:
                raise RuntimeError(
                    f"Document '{canonical_id}' failed to become the active document (currently active: '{active_id}')"
                )
        return canonical_id

    def _select_saved_text(self, start: int, end: int, selected_text: str) -> None:
        content = self.engine_adapter.state.document.current_document_content
        if not 0 <= start <= end <= len(content) or content[start:end] != selected_text:
            raise ValueError("The selected text no longer matches the saved document.")
        self.engine_adapter.set_document_selection(start, end)

    def _pending_patch_target(self, patch_id: str) -> _PendingPatchTarget | None:
        proposal = self.engine_adapter.service.pending_patch(patch_id)
        if proposal is None:
            return None
        metadata = proposal.metadata if isinstance(proposal.metadata, dict) else {}
        target_document_id = proposal.target_document_id or metadata.get("doc_id")
        return _PendingPatchTarget(
            proposal=proposal,
            metadata=metadata,
            document_id=str(metadata.get("document_slug") or target_document_id or ""),
        )

    def set_selection(
        self,
        *,
        document_id: str,
        start: int,
        end: int,
        selected_text: str,
    ) -> DocumentSelectionLike:
        with self.engine_adapter.service.proposal_editor_staging():
            self._ensure_active_document(document_id)
            if self._project_is_open():
                self._select_saved_text(start, end, selected_text)
        selection = DocumentSelectionLike(
            document_id=document_id,
            start=start,
            end=end,
            selected_text=selected_text,
        )
        self._selections[document_id] = selection
        return selection

    def revise_selection(
        self,
        *,
        document_id: str,
        instruction_text: str,
        source_chat_slug: str,
        proposed_text: str | None = None,
        generation: dict[str, object] | None = None,
        block_insert: bool = False,
    ) -> PatchProposalLike:
        with self.engine_adapter.service.proposal_editor_staging():
            self._ensure_active_document(document_id)

            normalized_instruction = instruction_text.strip()
            selection = self._selections.get(document_id)
            resolved_proposed = (
                proposed_text.strip()
                if proposed_text is not None
                else _mock_rewrite(selection.selected_text if selection else "", normalized_instruction)
            )

            if self._project_is_open():
                if selection is not None:
                    self._select_saved_text(selection.start, selection.end, selection.selected_text)
                confirmation = self.engine_adapter._resolve_confirmation(None, None, None)
                confirmation_fields = (
                    {"confirm": confirmation.confirmed, "confirmation_source": confirmation.channel}
                    if confirmation.in_dispatch_context else {}
                )
                proposal = self.engine_adapter.service.revise_selection(
                    proposed_text=resolved_proposed,
                    instruction=normalized_instruction,
                    generation=generation,
                    metadata={
                        "source_chat_slug": source_chat_slug,
                        "document_slug": document_id,
                        "source": confirmation.source or "user_ui",
                        **_block_insert_metadata(block_insert),
                    },
                    source=confirmation.source,
                    **confirmation_fields,
                )
                self.engine_adapter.service.preview_patch(proposal.patch_id, source=confirmation.source)
                prop_like = _proposal_from_engine(
                    proposal,
                    document_id=document_id,
                    instruction_text=normalized_instruction,
                    source_chat_slug=source_chat_slug,
                )
            else:
                prop_like = _proposal_without_project(
                    document_id=document_id,
                    selection=selection,
                    proposed_text=resolved_proposed,
                    instruction_text=normalized_instruction,
                    source_chat_slug=source_chat_slug,
                    block_insert=block_insert,
                )

        self._cached_proposals[prop_like.patch_id] = prop_like
        return prop_like

    def _resolve_patch_decision_confirmation(
        self,
        confirm: bool | None,
        source: str | None,
        confirmation_source: str | None,
    ) -> tuple[bool | None, str | None]:
        resolved = self.engine_adapter._resolve_confirmation(confirm, source, confirmation_source)
        if not resolved.channel_trusted:
            return False, (resolved.source or "standalone_adapter")
        if (
            resolved.confirmed is True
            and resolved.source is not None
            and not is_trusted_confirmation_source(resolved.source)
            and resolved.channel is not None
        ):
            return True, resolved.channel
        return resolved.confirmed, (resolved.source or "user_ui")

    def apply_patch(
        self,
        patch_id: str,
        *,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
        from_generated_card: bool = False,
    ) -> UpdatedDocumentLike:
        cached = self._cached_proposals.get(patch_id)
        target_range = cached.target_range if cached else (0, 0)
        proposed_text = cached.proposed_text if cached else ""
        doc_id = cached.document_id if cached else ""
        project_open = self._project_is_open()
        if from_generated_card and not project_open:
            raise RuntimeError("Open the proposal's project before applying it from its generated card")
        if project_open:
            pending = self._pending_patch_target(patch_id)
            if cached is not None and pending is None:
                raise RuntimeError("The cached proposal is no longer pending in the open project.")
            if cached is None and pending is not None:
                doc_id = pending.document_id
                target_range = pending.proposal.target_range
                proposed_text = pending.proposal.proposed_text
            resolved_confirm, resolved_source = self._resolve_patch_decision_confirmation(
                confirm, source, confirmation_source
            )
            self.engine_adapter.service.apply_patch(
                patch_id,
                confirm=resolved_confirm,
                persist=True,
                source=resolved_source,
                metadata={"a2ui_candidate_id": patch_id} if from_generated_card else None,
                from_generated_card=from_generated_card,
            )
        self._cached_proposals.pop(patch_id, None)
        return UpdatedDocumentLike(
            document_id=doc_id,
            patch_id=patch_id,
            target_range=target_range,
            proposed_text=proposed_text,
        )

    def reject_patch(
        self,
        patch_id: str,
        *,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
        from_generated_card: bool = False,
    ) -> PatchProposalLike:
        proposal = self._cached_proposals.get(patch_id)
        saved_target = None
        project_open = self._project_is_open()
        if from_generated_card and not project_open:
            raise RuntimeError("Open the proposal's project before rejecting it from its generated card")
        if project_open:
            pending = self._pending_patch_target(patch_id)
            if proposal is not None and pending is None:
                raise RuntimeError("The cached proposal is no longer pending in the open project.")
            if proposal is None and pending is not None:
                proposal = _proposal_from_pending(patch_id, pending)
            resolved_confirm, resolved_source = self._resolve_patch_decision_confirmation(
                confirm, source, confirmation_source
            )
            resolution = self.engine_adapter.service.reject_patch(
                patch_id,
                confirm=resolved_confirm,
                persist=False,
                source=resolved_source,
                metadata={"a2ui_candidate_id": patch_id} if from_generated_card else None,
                from_generated_card=from_generated_card,
            )
            version_id = resolution.metadata.get("resulting_version_id")
            if not resolution.dirty and isinstance(version_id, str) and version_id:
                saved_target = SavedRejectionTarget(resolution.target_document_id, version_id, resolution.document_content)
        self._cached_proposals.pop(patch_id, None)
        proposal = proposal or _unknown_proposal(patch_id)
        if saved_target is None:
            return proposal
        return replace(proposal, saved_rejection_target=saved_target)


__all__ = ["ShellEngineRewriteAdapter"]
