"""Bind Draft and Revise output to its producing run and publish saved proposals."""

from __future__ import annotations

import functools
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable, Protocol

from exegesis_engine.api.app_service_support import _patch_card_actions
from exegesis_engine.api.instruction_messages import _is_notebook_request_source, display_model_instruction_id
from exegesis_engine.api.mutation_checkpoint import (
    _MutationCheckpoint,
    _RevisionAfterSaveCheckpoint,
    _RevisionPrerequisiteSaveCheckpoint,
)
from exegesis_engine.api.patch_targets import read_active_editor_owner, read_revision_target, read_saved_document_head
from exegesis_engine.state.models import WorkflowCard
from exegesis_shared.contracts.generation_limits import validate_proposal_text_size

if TYPE_CHECKING:
    from exegesis_engine.api.app_service import ExegesisAppService
    from exegesis_engine.api.app_service_support import _BasketCardRequest
    from exegesis_engine.api.instruction_messages import PreparedDraftInstruction
    from exegesis_engine.api.provenance_records import _WorkflowRecordFields
    from exegesis_engine.patches.patch_model import PatchProposal
    from exegesis_engine.state.models import DocumentSelection
    from exegesis_engine.storage.project_store import ProjectStore
    from exegesis_engine.workflow.executor.executor import AppActionRequest
    from exegesis_engine.workflow.revise_service import ReviseService


class _PersistProducingRun(Protocol):
    def __call__(
        self,
        *,
        source_run_id: str,
        adapter_metadata: dict[str, Any],
        instruction_message_id: str | None,
        action: str,
        output_text: str | None,
    ) -> dict[str, Any] | None: ...


def generate_basket_draft(
    revise_service: ReviseService,
    request: _BasketCardRequest,
    *,
    prior_context_summary: str | None,
    instruction: PreparedDraftInstruction,
    persist_producing_run: _PersistProducingRun,
) -> tuple[WorkflowCard, object]:
    """Bind the generated card to its instruction and persist its producing run.

    The caller owns the registered-action checkpoint and publishes the card
    after the run identity is available.
    """
    card = revise_service.draft_from_basket(
        request.context_items,
        context_snippets=request.context_snippets,
        prior_context_summary=prior_context_summary,
        metadata=request.card_metadata,
        instruction=instruction.text,
    )
    instruction_reference = instruction.reference
    dispatched = instruction.dispatch_binding is not None
    metadata = card.metadata
    if instruction_reference and isinstance(metadata, dict):
        instruction_id = instruction_reference["instruction_message_id"]
        if dispatched:
            metadata["model_request_instruction_message_id"] = instruction_id
        metadata["instruction_message_id"] = display_model_instruction_id(instruction_id)

    source_run_id = (
        (metadata.get("source_run_id") if isinstance(metadata, dict) else None)
        or request.action_run_id
    )
    if isinstance(metadata, dict):
        metadata["source_run_id"] = source_run_id
        metadata["intended_target"] = request.intended_target
        metadata["target_document_id"] = request.intended_target

    if (
        dispatched and metadata.get("generation_mode") == "model"
        and metadata.get("model_outcome") == "success"
    ):
        persisted = persist_producing_run(
            source_run_id=source_run_id,
            adapter_metadata=metadata,
            instruction_message_id=(
                metadata.get("model_request_instruction_message_id")
                or instruction_reference.get("instruction_message_id")
            ),
            action="draft_from_basket",
            output_text=getattr(card, "body", None) or getattr(card, "content", None),
        )
        if persisted and "model_run_id" in persisted:
            source_run_id = persisted["model_run_id"]
            if isinstance(metadata, dict):
                metadata["source_run_id"] = source_run_id
    return card, source_run_id


@dataclass(frozen=True)
class GeneratedRevision:
    """Generated patch and producing evidence awaiting proposal publication."""

    patch: PatchProposal
    preview: str
    metadata: dict[str, Any]
    source_run_id: str
    producing_run: dict[str, Any] | None


def generate_revision(
    revise_service: ReviseService,
    *,
    action: str,
    document_id: str,
    selection: DocumentSelection,
    proposed_text: str,
    context_snippets: dict[str, list[str]],
    metadata: dict[str, object],
    instruction: str | None,
    instruction_reference: dict[str, str],
    dispatched: bool,
    intended_target: str,
    action_run_id: str,
    persist_producing_run: _PersistProducingRun,
) -> GeneratedRevision:
    """Generate from the admitted selection and tie model output to its signed run."""
    patch, preview = revise_service.revise_selection(
        document_id=document_id,
        original_text=selection.selected_text,
        proposed_text=proposed_text,
        target_range=(selection.start, selection.end),
        context_snippets=context_snippets,
        metadata=metadata,
        instruction=instruction,
    )
    proposal_metadata = dict(patch.metadata)
    if instruction_reference:
        proposal_metadata.update(instruction_reference)
        canonical_instruction_id = instruction_reference["instruction_message_id"]
        if dispatched:
            proposal_metadata["model_request_instruction_message_id"] = canonical_instruction_id
        proposal_metadata["instruction_message_id"] = display_model_instruction_id(canonical_instruction_id)

    source_run_id = (
        proposal_metadata.get("source_run_id") or metadata.get("source_run_id") or action_run_id
    )
    proposal_metadata["source_run_id"] = source_run_id
    proposal_metadata["intended_target"] = intended_target
    producing_run = None
    if (
        dispatched and proposal_metadata.get("generation_mode") == "model"
        and proposal_metadata.get("model_outcome") == "success"
    ):
        producing_run = persist_producing_run(
            source_run_id=source_run_id,
            adapter_metadata=proposal_metadata,
            instruction_message_id=(
                proposal_metadata.get("model_request_instruction_message_id")
                or instruction_reference.get("instruction_message_id")
            ),
            action=action,
            output_text=getattr(patch, "proposed_text", None) or getattr(patch, "replacement_text", None),
        )
        if producing_run and "model_run_id" in producing_run:
            source_run_id = producing_run["model_run_id"]
            proposal_metadata["source_run_id"] = source_run_id
    return GeneratedRevision(patch, preview, proposal_metadata, source_run_id, producing_run)


class _RecordRevisionProposal(Protocol):
    def __call__(
        self,
        *,
        proposal_id: str,
        document_id: str,
        base_version_id: str | None,
        instruction_message_id: str | None,
        model_run_id: str | None,
        status: str,
        proposal_type: str,
        diff_text: str,
        proposed_content: str,
        affected_start_char: int,
        affected_end_char: int,
        metadata: dict[str, Any],
    ) -> object: ...


def publish_generated_revision(
    opening: ProjectStore | None,
    generation: GeneratedRevision,
    *,
    document_id: str,
    document_label: str | None,
    base_version_id: str | None,
    selection: DocumentSelection,
    proposed_text: str,
    check_saved_head: bool,
    record_proposal: _RecordRevisionProposal,
) -> None:
    """Recheck an explicit target and bind its proposal while holding the same store lock."""
    lock = opening._project_store_lock() if check_saved_head and opening is not None else nullcontext()
    with lock:
        if check_saved_head:
            document_label, current_version_id, _ = read_saved_document_head(opening, document_id)
            if current_version_id != base_version_id:
                raise ValueError("The saved revision target has changed.")
        run = generation.producing_run
        if not run or getattr(opening, "db", None) is None or not document_label:
            return
        patch = generation.patch
        metadata = generation.metadata
        proposal_id = str(metadata.get("proposal_id") or patch.patch_id)
        metadata["proposal_id"] = proposal_id
        replacement = getattr(patch, "proposed_text", None) or getattr(patch, "replacement_text", None) or proposed_text
        record_proposal(
            proposal_id=proposal_id,
            document_id=document_label,
            base_version_id=base_version_id,
            instruction_message_id=run.get("instruction_message_id"),
            model_run_id=run.get("model_run_id"),
            status="pending",
            proposal_type="patch",
            diff_text=generation.preview or replacement,
            proposed_content=replacement,
            affected_start_char=selection.start,
            affected_end_char=selection.end,
            metadata=dict(metadata),
        )


def revise_proposal(
    service: ExegesisAppService,
    session: ProjectStore,
    *,
    action: str,
    parent_request: AppActionRequest,
    use_basket: bool,
    proposed_text: str,
    prompt: str | None,
    instruction: str | None,
    metadata: dict[str, object] | None,
    initiator: str | None,
    actor: str | None,
    document_id: str | None = None,
    target_range: tuple[int, int] | list[int] | None = None,
    opening: ProjectStore | None = None,
) -> PatchProposal:
    """Propose a revision of the current selection in the open project's session."""
    store = session
    document = service.state.document
    target_document_id, target_label, base_version_id, selection, uses_editor = read_revision_target(
        store, document.snapshot(), document_id=document_id, target_range=target_range,
    )
    validate_proposal_text_size(selection.selected_text, proposed_text)
    notebook = _is_notebook_request_source(service._current_action_trace.get("source"))
    if service._revise_service.model_adapter is not None:
        service._refuse_transcript_selection_dispatch(target_label, opening=opening)
    saves_dirty_editor = (
        uses_editor and service._revise_service.model_adapter is not None and document.dirty and not notebook
    )
    if (
        saves_dirty_editor and opening is not None and parent_request.source in {"button", "palette"}
        and parent_request.confirmed is True and parent_request._prerequisite_save_consent is not None
    ):
        checkpoint = _RevisionPrerequisiteSaveCheckpoint.for_revision(service, target_label, parent_request, opening)
    else:
        checkpoint = _MutationCheckpoint(
            service, doc_id=target_label if uses_editor else None, request_id=parent_request.request_id,
        )
    try:
        if saves_dirty_editor:
            service._save_dirty_document_before_model_proposal(parent_request, action=action, opening=opening)
        if isinstance(checkpoint, _RevisionPrerequisiteSaveCheckpoint):
            checkpoint = _RevisionAfterSaveCheckpoint(checkpoint)
        if use_basket:
            context_items, context_snippets = service._basket_context_items_and_snippets(opening=opening)
            snippet_count = sum(len(v) for v in context_snippets.values())
            basket_item_ids = [item.id for item in context_items]
            basket_counts: dict[str, object] = {
                "basket_item_ids": basket_item_ids,
                "basket_item_count": len(basket_item_ids),
            }
        else:
            context_items, context_snippets = None, {}
            snippet_count, basket_item_ids, basket_counts = 0, [], {}
        plan_card_id = service.state.workflow.last_plan_card_id
        user_meta = metadata or {}
        trace_req_id = service._current_action_trace.get("request_id")
        auto_source_run_id = service._extract_canonical_source_run_id(
            default_prefix="rewrite",
            trace_req_id=trace_req_id,
        )
        auto_target = service._resolve_intended_target(
            user_meta,
            target_document_id,
        )
        clean_caller_run = service._resolve_caller_run_id(user_meta)
        action_run_id = auto_source_run_id
        revise_meta: dict[str, object] = {
            "source": action,
            "intended_target": auto_target,
            **basket_counts,
            **({"snippet_count": snippet_count} if use_basket else {}),
        }
        if plan_card_id is not None:
            revise_meta["plan_card_id"] = plan_card_id
        revise_meta.update(service._last_patch_continuation_metadata())
        if metadata is not None:
            revise_meta.update(service._workflow_untrusted_metadata(metadata))
        clean_initiator = service.resolve_execution_principal(initiator or actor)
        revise_meta["initiator"] = clean_initiator
        if clean_caller_run is not None:
            revise_meta["caller_run_id"] = clean_caller_run
        revise_meta["action_run_id"] = action_run_id
        revise_meta["source_run_id"] = auto_source_run_id
        revise_meta["intended_target"] = auto_target
        revise_meta["target_document_id"] = target_document_id
        instruction_reference: dict[str, str] = {}
        effective_instruction: str | None = None
        dispatched_model_request: tuple[str, dict[str, str]] | None = None
        if service._revise_service.model_adapter is not None:
            before_binding: Callable[[], None] | None = None
            if uses_editor and notebook and document.dirty:
                before_binding = functools.partial(
                    service._save_dirty_document_before_model_proposal, parent_request, action=action, opening=opening,
                )
            (
                instruction_reference,
                effective_instruction,
                dispatch_request_id,
            ) = service._prepare_model_instruction_before_dispatch(
                action=action,
                request=revise_meta,
                instruction_metadata=metadata,
                before_binding=before_binding,
                instruction_text=service._caller_dispatch_instruction(
                    metadata,
                    proposed_text,
                    prompt=prompt,
                    instruction=instruction,
                ),
            )
            dispatched_model_request = (dispatch_request_id, dict(instruction_reference))
        else:
            (
                instruction_reference,
                effective_instruction,
            ) = service._prepare_instruction_without_dispatch(
                action=action,
                request=revise_meta,
                metadata=metadata,
                proposed_text=proposed_text,
                prompt=prompt,
                instruction=instruction,
                fallback_instruction=proposed_text,
            )
        if uses_editor:
            active_owner = read_active_editor_owner(
                store, document.current_document_id, document.last_saved_version_id,
            )
            if active_owner != target_document_id:
                raise ValueError("The revision target is no longer the active saved document.")
            base_version_id = document.last_saved_version_id
        generation = generate_revision(
            service._revise_service,
            action=action,
            document_id=target_document_id,
            selection=selection,
            proposed_text=proposed_text,
            context_snippets=context_snippets,
            metadata=revise_meta,
            instruction=effective_instruction,
            instruction_reference=instruction_reference,
            dispatched=dispatched_model_request is not None,
            intended_target=auto_target,
            action_run_id=action_run_id,
            persist_producing_run=service._persist_producing_model_run_for_dispatch,
        )
        patch, preview = generation.patch, generation.preview
        proposal_metadata = generation.metadata
        authoritative_source_run = generation.source_run_id
        if opening is not None and opening is not service._project_store:
            raise RuntimeError("The action's project opening is no longer current.")
        publish_generated_revision(
            store,
            generation,
            document_id=target_document_id,
            document_label=target_label,
            base_version_id=base_version_id,
            selection=selection,
            proposed_text=proposed_text,
            check_saved_head=document_id is not None,
            record_proposal=service.record_proposal,
        )
        patch = replace(patch, metadata=proposal_metadata)
        service._pending_patches[patch.patch_id] = patch
        service._remember_workflow_card(
            WorkflowCard(
                id=patch.patch_id,
                card_type="patch",
                title="Revision From Basket" if use_basket else "Revision Proposal",
                body=preview or proposed_text,
                metadata={
                    **dict(patch.metadata or {}),
                    "document_id": target_document_id,
                    "action_run_id": action_run_id,
                    "source_run_id": authoritative_source_run,
                    "patch_id": patch.patch_id,
                    "proposal_id": patch.metadata.get("proposal_id") if isinstance(patch.metadata, dict) else patch.patch_id,
                    "intended_target": auto_target,
                    **({"basket_item_ids": basket_item_ids} if use_basket else {}),
                },
                actions=_patch_card_actions(patch.patch_id, include_preview=True),
            )
        )
        # Both records name the document before adding the shared fields.
        record_fields: _WorkflowRecordFields = {
            "metadata": metadata,
            "instruction_fields": {},
            "caller_run_id": clean_caller_run,
            "intended_target": auto_target,
            "action_run_id": action_run_id,
            "source_run_id": authoritative_source_run,
            "include_document_id": False,
        }
        request_data = service._complete_workflow_record(
            {
                "document_id": target_document_id,
                "target_range": [selection.start, selection.end],
                "original_text": selection.selected_text,
                "proposed_text": proposed_text,
                **basket_counts,
            },
            **record_fields,
        )
        request_data.update(instruction_reference)
        provenance = service._patch_proposal_provenance(
            action=action,
            patch=patch,
            preview_text=preview or proposed_text,
            request=request_data,
            context_snippets=context_snippets,
            context_items=context_items,
            dispatched_model_request=dispatched_model_request,
            opening=opening,
        )
        service._record_workflow_action(
            action=action,
            request=request_data,
            result={
                "patch_id": patch.patch_id,
                "preview_text": preview or proposed_text,
                **({"snippet_count": snippet_count} if use_basket else {}),
                "provenance": provenance,
            },
        )
        revise_audit: dict[str, object] = {
            "patch_id": patch.patch_id,
            "document_id": target_document_id,
            "intended_target": auto_target,
            "target_document_id": target_document_id,
            "action_run_id": action_run_id,
            "source_run_id": authoritative_source_run,
            "original_text": selection.selected_text,
            "proposed_text": proposed_text,
            "target_range": [selection.start, selection.end],
            **basket_counts,
            **({"snippet_count": snippet_count} if use_basket else {}),
        }
        if plan_card_id is not None:
            revise_audit["plan_card_id"] = plan_card_id
        if instruction_reference:
            record_fields["instruction_fields"] = {
                "instruction_message_id": instruction_reference["instruction_message_id"],
            }
        service._record_workflow_completion(action, revise_audit, provenance, **record_fields)
        service._release_checkpoint_outside_executor(checkpoint)
        return patch
    except Exception as err:
        service._rollback_checkpoint(checkpoint, err, action)
        raise
