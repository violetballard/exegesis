"""Decide a pending patch proposal: accept or reject it in the open project."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from exegesis_engine.api.mutation_checkpoint import _MutationCheckpoint
from exegesis_engine.api.patch_publication import (
    bind_patch_result_version,
    publish_patch_resolution_decision,
    read_rejected_editor_version,
    save_accepted_editor_patch,
)
from exegesis_engine.api.patch_results import PatchResolution
from exegesis_engine.api.patch_targets import (
    admit_foreground_patch_target,
    admit_saved_patch_decision,
    patch_save_confirmation_channel,
)
from exegesis_engine.state.models import WorkflowCard

if TYPE_CHECKING:
    from exegesis_engine.api.app_service import ExegesisAppService
    from exegesis_engine.api.patch_results import PatchDecision
    from exegesis_engine.patches.patch_model import PatchProposal
    from exegesis_engine.storage.project_store import ProjectStore
    from exegesis_engine.workflow.executor.executor import AppActionRequest


def resolve_patch(
    service: ExegesisAppService,
    session: ProjectStore | None,
    /,
    patch_id: str,
    *,
    decision: PatchDecision,
    persist: bool = False,
    reason: str | None = None,
    metadata: dict[str, object] | None = None,
    action: str = "resolve_patch",
    decision_maker: str | None = None,
    actor: str | None = None,
    parent_request: AppActionRequest | None = None,
    opening: ProjectStore | None = None,
    **kwargs: Any,
) -> PatchResolution:
    """Accept or reject one pending patch in ``session``, the open project's store."""
    if not isinstance(persist, bool):
        raise TypeError("persist must be a boolean")
    if reason is not None:
        reason = reason.strip()
        if not reason:
            reason = None
    raw_actor = decision_maker or actor or service.execution_principal
    resolution_actor: str = service.resolve_execution_principal(raw_actor)
    service._ensure_project_open()
    if decision not in {"accepted", "rejected"}:
        raise ValueError("patch decision must be accepted or rejected")
    if opening is not None and opening is not service._project_store:
        raise RuntimeError("The action's project opening is no longer current.")
    store = session
    doc_id = service.state.document.current_document_id
    pending_patch = service._pending_patches.get(patch_id)
    targets_editor = False
    proposal_target_id = None
    if pending_patch is not None:
        proposal_target_id = service._pending_proposal_target_id(pending_patch, opening=opening)
        if decision == "rejected":
            if proposal_target_id != pending_patch.target_document_id:
                pending_patch = replace(pending_patch, target_document_id=proposal_target_id)
            editor_owner = service._active_saved_document_id(service.state.document, opening=opening)
            targets_editor = editor_owner == proposal_target_id
        else:
            targets_editor = service._patch_targets_current_document(pending_patch, opening=opening)
    saved_target = None
    if persist and decision == "accepted" and pending_patch is not None and not targets_editor:
        saved_target = admit_saved_patch_decision(
            store,
            pending_patch,
            action=action,
            patch_id=patch_id,
            request=parent_request,
            trace=service._current_action_trace,
            read_reviewed_preview=lambda preview_patch_id, allow_foreground: service._enforce_matching_patch_preview(
                preview_patch_id,
                decision="accepted",
                allow_saved_target=True,
                allow_foreground_saved_target=allow_foreground,
            ),
            resolve_document_id=service._canonical_document_id,
            preview_content=service._patch_service.preview_content,
        )
        if saved_target is not None:
            pending_patch = replace(pending_patch, target_document_id=saved_target.document_id)
    save_channel = None
    if (
        persist
        and (decision == "accepted" or service.state.document.dirty)
        and targets_editor
    ):
        save_channel = patch_save_confirmation_channel(
            parent_request, trace=service._current_action_trace, action=action, patch_id=patch_id,
        )
    checkpoint = _MutationCheckpoint(
        service, doc_id=saved_target.label if saved_target is not None else doc_id, patch_id=patch_id,
        extra_doc_ids=[saved_target.document_id] if saved_target is not None else None,
        request_id=parent_request.request_id if parent_request is not None else None,
    )
    patch: PatchProposal | None = None
    rebased_proposal_id: str | None = None

    persisted = False
    tx_boundary = (
        store.document_write_transaction()
        if opening is not None or service._open_trust_db() is not None
        else nullcontext()
    )

    try:
        enforce_preview = kwargs.get("enforce_preview", True)
        if decision == "accepted" and saved_target is None and pending_patch is not None:
            # A proposal belongs to one document.  Check that invariant
            # before preview freshness so a document switch cannot be
            # reported as an unrelated source-text mismatch.
            admit_foreground_patch_target(
                store,
                pending_patch,
                proposal_target_id=proposal_target_id,
                editor_document_id=service.state.document.current_document_id,
                editor_version_id=service.state.document.last_saved_version_id,
                resolve_document_id=service._canonical_document_id,
            )
        if enforce_preview is not False and saved_target is None:
            service._enforce_matching_patch_preview(
                patch_id,
                decision=decision,
                audit_stale_text_mismatch=action == "resolve_patch",
            )
        else:
            # The same refusals the preview check gives, so an unknown or
            # already decided id is not a bare KeyError on this path.
            if patch_id in service._resolved_patches:
                raise PermissionError(f"patch has already been resolved: {patch_id!r}")
            if patch_id not in service._pending_patches:
                raise ValueError(f"patch_id not found in pending patches: {patch_id!r}")
        assert pending_patch is not None  # Checked by the preview and pending-state gates above.
        patch = pending_patch
        decision_metadata = dict(patch.metadata)
        original_initiator = decision_metadata.get("initiator")
        if metadata:
            decision_metadata.update(service._patch_resolution_untrusted_metadata(metadata))
        if original_initiator:
            decision_metadata["initiator"] = original_initiator
        else:
            decision_metadata.pop("initiator", None)
        decision_metadata["actor"] = resolution_actor
        decision_metadata["decision_maker"] = resolution_actor
        decision_metadata["resolution_actor"] = resolution_actor
        patch = replace(patch, metadata=decision_metadata)
        pre_content = service.state.document.current_document_content or ""

        if decision == "accepted" and saved_target is None:
            # Validate and apply in memory before opening the write
            # transaction. The apply records durable failure provenance
            # (``patch.apply_failed``) that a transaction rollback would
            # otherwise discard, and it touches no persistent store, so the
            # crash-atomic boundary below still covers every durable write.
            service._ensure_patch_targets_current_document(patch, opening=opening)
            if service._patch_service.is_noop(patch):
                raise ValueError("accepted patch decision requires a non-empty patch proposal")
            service._apply_patch_to_document(patch)

        with tx_boundary:
            # Another service can decide the proposal before this service
            # gets the project write lock. Recheck before publishing it.
            if service._pending_proposal_target_id(patch, opening=opening) != proposal_target_id:
                raise ValueError("The stored proposal target has changed.")
            resulting_version_id = None
            if saved_target is not None:
                pre_content = saved_target.content
                resulting_version_id = service._write_saved_patch_target(
                    saved_target, patch, service._accepted_patch_mutation_metadata(
                        patch, original_initiator=original_initiator, resolution_actor=resolution_actor,
                    ),
                    opening=opening,
                )
                persisted = True
            elif not targets_editor:
                _, resulting_version_id, pre_content = service._read_saved_document_head(
                    patch.target_document_id, opening=opening,
                )
            elif decision == "accepted":
                service._ensure_patch_targets_current_document(patch, opening=opening)
                mutation_metadata = service._accepted_patch_mutation_metadata(
                    patch,
                    original_initiator=original_initiator,
                    resolution_actor=resolution_actor,
                )
                service._remember_pending_acceptance(
                    patch,
                    previous_content=pre_content,
                    mutation_metadata=mutation_metadata,
                    resolution_actor=resolution_actor,
                    reason=reason,
                    persist=persist,
                )
                if save_channel is not None:
                    service._unpersisted_applied_patches.append((patch, None))
                    patch, resulting_version_id, rebased_proposal_id = save_accepted_editor_patch(
                        store,
                        patch,
                        document_id=doc_id,
                        confirmation_source=save_channel,
                        save_document=service.save_document,
                        read_editor=lambda: service.state.document,
                        read_pending_patch=lambda: service._pending_patches[patch_id],
                    )
                    persisted = True
            else:
                # A rejection changes no text. What an accepted proposal
                # left for the next save stays: it says whose text the
                # unsaved change is and which proposal that save closes.
                # Cleared here, the save recorded the accepted text as
                # typed by a person and left its proposal pending.
                if save_channel is not None:
                    service.save_document(
                        confirm=True, confirmation_source=save_channel,
                        document_id=doc_id,
                    )
                    persisted = True

                verified_version_id = read_rejected_editor_version(
                    store,
                    patch,
                    editor_version_id=service.state.document.last_saved_version_id,
                    editor_content=service.state.document.current_document_content or "",
                    editor_dirty=service.state.document.dirty,
                    verify_version_owner=service._stored_patch_version_id,
                )
                if verified_version_id is not None:
                    resulting_version_id = str(verified_version_id)

            patch = bind_patch_result_version(patch, resulting_version_id)
            if decision == "accepted":
                service._patch_service.record_applied(patch, actor=resolution_actor)
            else:
                service._patch_service.reject(patch, actor=resolution_actor)

            resolution_document_content = (
                service.state.document.current_document_content if targets_editor else pre_content
            )
            if saved_target is not None:
                resolution_document_content = saved_target.result_content
            resolution_dirty = targets_editor and service.state.document.dirty
            stats_metadata = {
                **service._patch_statistics(patch, pre_content, resolution_document_content),
                "pre_document_hash": service._sha256_text(pre_content),
                "post_document_hash": service._sha256_text(resolution_document_content),
            }

            service._pending_patches.pop(patch_id)
            combined_extra = dict(metadata or {})
            combined_extra.update(stats_metadata)
            pending = service._pending_document_mutation_metadata
            if not persist and decision == "accepted" and pending is not None:
                service._pending_document_mutation_metadata = replace(pending, decision_metadata=combined_extra)
            decision_record = service._patch_decision_record(
                patch=patch,
                decision=decision,
                persisted=persisted,
                dirty=resolution_dirty,
                resolved_document_content=resolution_document_content,
                continuation_document_id=service.state.document.current_document_id,
                continuation_document_content=service.state.document.current_document_content,
            )
            resolution_metadata = service._patch_resolution_metadata(
                patch=patch,
                decision=decision,
                persisted=persisted,
                reason=reason,
                extra_metadata=combined_extra,
                resolution_actor=resolution_actor,
            )
            resolution_metadata.update(stats_metadata)
            resolution_metadata["decision_record"] = decision_record
            resolution_metadata["decision_fingerprint"] = decision_record["decision_fingerprint"]
            db = opening.db if opening is not None else service._open_trust_db()
            if db is not None:
                recorded = publish_patch_resolution_decision(
                    db,
                    patch,
                    decision=decision,
                    resolution_actor=resolution_actor,
                    reason=reason,
                    metadata=combined_extra,
                    write_decision=service._persist_proposal_decision,
                )
                if recorded is False:
                    if saved_target is not None:
                        raise ValueError("The stored background proposal was no longer pending.")
                    if rebased_proposal_id is not None:
                        raise ValueError("The rebased proposal was no longer pending.")
            service._remember_workflow_card(
                WorkflowCard(
                    id=f"{patch.patch_id}:resolution",
                    card_type="patch_resolution",
                    title="Patch Accepted" if decision == "accepted" else "Patch Rejected",
                    body=patch.proposed_text if decision == "accepted" else patch.original_text,
                    metadata=resolution_metadata,
                )
            )
        if targets_editor:
            service.state.document.current_selection = None
        service.state.workflow.last_resolved_patch_id = patch.patch_id

        resolution = PatchResolution(
            patch_id=patch.patch_id,
            decision=decision,
            target_document_id=patch.target_document_id,
            document_content=resolution_document_content,
            dirty=resolution_dirty,
            persisted=persisted,
            metadata=resolution_metadata,
            continuation_document_id=service.state.document.current_document_id,
            continuation_document_content=service.state.document.current_document_content,
        )
        service._resolved_patches[patch.patch_id] = resolution
        service._record_patch_resolution_observations(
            action=action,
            patch=patch,
            resolution=resolution,
            resolution_actor=resolution_actor,
            doc_id=doc_id if targets_editor else patch.target_document_id,
            persist=persist,
            reason=reason,
            metadata=metadata,
            stats_metadata=stats_metadata,
        )
        if not persisted and patch.metadata.get("resulting_version_id") is None:
            service._unpersisted_applied_patches.append((patch, resolution))
        service._release_checkpoint_outside_executor(checkpoint)
        return resolution
    except Exception as err:
        service._roll_back_failed_patch_resolution(
            err,
            checkpoint=checkpoint,
            patch_id=patch_id,
            patch=patch,
            doc_id=doc_id,
            resolution_actor=resolution_actor,
        )
        raise
