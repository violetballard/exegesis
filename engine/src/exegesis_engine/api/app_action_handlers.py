"""The handlers the application service registers for its mutating actions.

The executor dispatches each registered action to one of these handlers. A
handler checks the request, takes the checkpoint the action needs, calls the
service's internal method and returns the action result; when the action fails
it rolls the checkpoint back and reports the failure.

The service names these classes only where it registers them, and this module
names the service only in annotations, so it imports without the service.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import nullcontext
from copy import copy
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from exegesis_engine.api.mutation_checkpoint import (
    MutationRollbackError,
    _BasketCheckpoint,
    _CreateDocumentCheckpoint,
    _ImportDocumentCheckpoint,
    _CreateOnSaveCheckpoint,
    _DEFAULT_SESSION_ID,
    _MutationCheckpoint,
    _ReplaceImportCheckpoint,
    _SaveDocumentCheckpoint,
)
from exegesis_engine.services.a2ui_surface_lifecycle import A2UISurfaceLifecycle
from exegesis_engine.state.models import DocumentState, ProjectItem, ReadOnlyMetadata, WorkflowCard, _PublishedList
from exegesis_engine.storage._document_lookup import (
    DocumentLookup,
    DocumentSelectionError,
    DocumentSelector,
)
from exegesis_engine.storage.project_store import validate_document_name
from exegesis_engine.workflow.executor.executor import (
    AppActionRequest,
    AppActionResult,
    _GeneratedRevisionRegistrationRequest,
    _MERGE_DOCUMENT_REQUEST_ARGUMENTS,
    _PrerequisiteSavePending,
    _owns_reviewed_notebook_publication,
    is_model_or_provider_source,
    is_trusted_confirmation_source,
)
from exegesis_engine.workflow.metadata_keys import (
    _CALLER_UNTRUSTED_ACTION_METADATA_KEYS,
    _SAVE_TO_PROJECT_CALLER_METADATA_TYPES,
    _document_caller_metadata,
    _draft_registration_metadata,
    _patch_decision_metadata,
)
from exegesis_shared.models.a2ui_candidate import A2UICandidateRecord, normalize_promotion_reviewer_label

if TYPE_CHECKING:
    from weakref import ReferenceType

    from exegesis_engine.api.app_service import ExegesisAppService
    from exegesis_engine.storage.project_store import ProjectStore


def _sanitize_caller_action_metadata(metadata: Any) -> dict[str, Any] | None:
    if not isinstance(metadata, dict):
        return None
    return {k: v for k, v in metadata.items() if k not in _CALLER_UNTRUSTED_ACTION_METADATA_KEYS}


def _patch_decision_caller_metadata(service: ExegesisAppService, request: AppActionRequest) -> dict[str, Any] | None:
    metadata = _patch_decision_metadata(request.payload.get("metadata"))
    if metadata is not None and "a2ui_candidate_id" in metadata:
        service._prevalidate_generated_a2ui_action(request.action_id, request.payload)
    return metadata


def _make_action_result(service: ExegesisAppService, status: str, message: str, data: dict[str, Any]) -> AppActionResult:
    if "output_provenance" not in data:
        data["output_provenance"] = service.last_workflow_provenance
    if "version_link" not in data:
        data["version_link"] = service.last_version_link
    return AppActionResult(
        status=status,
        message=message,
        data={
            key: replace(value, metadata=ReadOnlyMetadata(value.metadata)) if isinstance(value, ProjectItem) else value
            for key, value in data.items()
        },
    )


def _failed_action_result(exc: Exception) -> AppActionResult:
    """The failed result a handler returns for ``exc``, marked when a rollback failed."""
    return AppActionResult._failed(str(exc), cause=exc, rollback_failed=isinstance(exc, MutationRollbackError))


def _roll_back_failed_action(checkpoint: _MutationCheckpoint | None, exc: Exception) -> AppActionResult:
    """Roll back a handler's active checkpoint after ``exc`` and return the failed result."""
    if checkpoint is not None and checkpoint._is_active:
        try:
            checkpoint.rollback()
        except Exception as rollback_exc:
            failure = MutationRollbackError(rollback_exc)
            failure.__cause__ = rollback_exc
            exc = failure
    return _failed_action_result(exc)


def _patch_request_confirmation_and_preview(
    service: ExegesisAppService, request: AppActionRequest
) -> tuple[bool | None, bool]:
    """A patch decision request's confirmation and whether it must match a preview.

    A preview setting the service holds for the current dispatch decides; with
    none, an explicit confirmation in the request turns enforcement on.
    """
    effective_confirm, explicit_preview = service._resolve_patch_request_confirmation(request)
    trusted_val = service._trusted_preview_enforcement_var.get()
    if trusted_val is not None:
        return effective_confirm, trusted_val is not False
    return effective_confirm, explicit_preview


def _registered_project_opening(
    service: ExegesisAppService,
    opening_ref: ReferenceType[ProjectStore] | None,
) -> ProjectStore | None:
    """Resolve the installed executor's opening, if registration bound one."""
    if opening_ref is None:
        return None
    opening = opening_ref()
    if opening is None or opening is not service._project_store:
        raise RuntimeError("The action's project opening is no longer current.")
    return opening


class PlanFromBasketHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            metadata = request.payload.get("metadata")
            prompt = request.payload.get("prompt")
            instruction = request.payload.get("instruction")
            card = self.service._plan_from_basket_internal(
                opening=_registered_project_opening(self.service, self._opening_ref),
                request_id=request.request_id,
                prompt=prompt,
                instruction=instruction,
                metadata=metadata,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Plan from basket completed successfully",
                data={"card": card.snapshot()}
            )
        except Exception as e:
            return _failed_action_result(e)


class DraftFromBasketHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            metadata = request.payload.get("metadata")
            prompt = request.payload.get("prompt")
            instruction = request.payload.get("instruction")
            initiator = request.principal or self.service.execution_principal
            card = self.service._draft_from_basket_internal(
                opening=_registered_project_opening(self.service, self._opening_ref),
                request_id=request.request_id,
                prompt=prompt,
                instruction=instruction,
                metadata=metadata,
                initiator=initiator,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Draft from basket completed successfully",
                data={"card": card.snapshot()}
            )
        except Exception as e:
            return _failed_action_result(e)


class ReviseSelectionHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            proposed_text = request.payload.get("proposed_text", "")
            prompt = request.payload.get("prompt")
            instruction = request.payload.get("instruction")
            metadata = request.payload.get("metadata")
            initiator = request.principal or self.service.execution_principal
            patch = self.service._revise_selection_internal(
                opening=_registered_project_opening(self.service, self._opening_ref),
                proposed_text=proposed_text,
                parent_request=request,
                prompt=prompt,
                instruction=instruction,
                metadata=metadata,
                generation=request.payload.get("generation"),
                document_id=request.payload.get("document_id"),
                target_range=request.payload.get("target_range"),
                initiator=initiator,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Revise selection completed successfully",
                data={"patch": patch}
            )
        except _PrerequisiteSavePending as pending:
            return AppActionResult(status="pending_confirmation", message=str(pending))
        except Exception as e:
            return _failed_action_result(e)


class ReviseFromBasketHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            proposed_text = request.payload.get("proposed_text", "")
            prompt = request.payload.get("prompt")
            instruction = request.payload.get("instruction")
            metadata = request.payload.get("metadata")
            initiator = request.principal or self.service.execution_principal
            patch = self.service._revise_from_basket_internal(
                opening=_registered_project_opening(self.service, self._opening_ref),
                proposed_text=proposed_text,
                parent_request=request,
                prompt=prompt,
                instruction=instruction,
                metadata=metadata,
                initiator=initiator,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Revise from basket completed successfully",
                data={"patch": patch}
            )
        except _PrerequisiteSavePending as pending:
            return AppActionResult(status="pending_confirmation", message=str(pending))
        except Exception as e:
            return _failed_action_result(e)


class ApplyPatchHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            patch_id = request.payload["patch_id"]
            persist = request.payload.get("persist", False)
            if not isinstance(persist, bool):
                raise TypeError("persist must be a boolean")
            reason = request.payload.get("reason")
            metadata = _patch_decision_caller_metadata(self.service, request)
            decision_maker = request.principal or self.service.execution_principal
            _, enforce_preview = _patch_request_confirmation_and_preview(self.service, request)
            resolution = self.service._apply_patch_internal(
                opening=_registered_project_opening(self.service, self._opening_ref),
                patch_id=patch_id,
                persist=persist,
                reason=reason,
                metadata=metadata,
                action="apply_patch",
                decision_maker=decision_maker,
                actor=decision_maker,
                parent_request=request,
                enforce_preview=enforce_preview,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Apply patch completed successfully",
                data={"resolution": resolution}
            )
        except _PrerequisiteSavePending as pending:
            return AppActionResult(status="pending_confirmation", message=str(pending))
        except Exception as e:
            return _failed_action_result(e)


class RejectPatchHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            patch_id = request.payload["patch_id"]
            persist = request.payload.get("persist", False)
            if not isinstance(persist, bool):
                raise TypeError("persist must be a boolean")
            reason = request.payload.get("reason")
            metadata = _patch_decision_caller_metadata(self.service, request)
            decision_maker = request.principal or self.service.execution_principal
            _, enforce_preview = _patch_request_confirmation_and_preview(self.service, request)
            resolution = self.service._reject_patch_internal(
                opening=_registered_project_opening(self.service, self._opening_ref),
                patch_id=patch_id,
                persist=persist,
                reason=reason,
                metadata=metadata,
                action="reject_patch",
                decision_maker=decision_maker,
                actor=decision_maker,
                parent_request=request,
                enforce_preview=enforce_preview,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Reject patch completed successfully",
                data={"resolution": resolution}
            )
        except _PrerequisiteSavePending as pending:
            return AppActionResult(status="pending_confirmation", message=str(pending))
        except Exception as e:
            return _failed_action_result(e)


class ResolvePatchHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            patch_id = request.payload["patch_id"]
            decision = request.payload["decision"]
            persist = request.payload.get("persist", False)
            if not isinstance(persist, bool):
                raise TypeError("persist must be a boolean")
            reason = request.payload.get("reason")
            metadata = _patch_decision_caller_metadata(self.service, request)
            decision_maker = request.principal or self.service.execution_principal
            _, enforce_preview = _patch_request_confirmation_and_preview(self.service, request)
            resolution = self.service._resolve_patch_internal(
                opening=_registered_project_opening(self.service, self._opening_ref),
                patch_id=patch_id,
                decision=decision,
                persist=persist,
                reason=reason,
                metadata=metadata,
                action="resolve_patch",
                decision_maker=decision_maker,
                actor=decision_maker,
                parent_request=request,
                enforce_preview=enforce_preview,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Resolve patch completed successfully",
                data={"resolution": resolution}
            )
        except _PrerequisiteSavePending as pending:
            return AppActionResult(status="pending_confirmation", message=str(pending))
        except Exception as e:
            return _failed_action_result(e)


class ResolvePatchAndSaveSessionHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            patch_id = request.payload["patch_id"]
            decision = request.payload["decision"]
            persist = request.payload.get("persist", False)
            if not isinstance(persist, bool):
                raise TypeError("persist must be a boolean")
            reason = request.payload.get("reason")
            session_id = request.payload.get("session_id", _DEFAULT_SESSION_ID)
            metadata = _patch_decision_caller_metadata(self.service, request)
            decision_maker = request.principal or self.service.execution_principal
            effective_confirm, enforce_preview = _patch_request_confirmation_and_preview(self.service, request)
            confirmation_source = request.payload.get("confirmation_source")
            if persist and not is_trusted_confirmation_source(
                request.source if confirmation_source is None else confirmation_source
            ):
                raise _PrerequisiteSavePending()
            snapshot = self.service._resolve_patch_and_save_session_internal(
                patch_id=patch_id,
                parent_request=request,
                decision=decision,
                persist=persist,
                reason=reason,
                session_id=session_id,
                metadata=metadata,
                decision_maker=decision_maker,
                actor=decision_maker,
                confirm=effective_confirm,
                confirmation_source=confirmation_source,
                enforce_preview=enforce_preview,
                opening=_registered_project_opening(self.service, self._opening_ref),
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Resolve patch and save session completed successfully",
                data={"snapshot": snapshot, "resolution": snapshot.resolution, "session": snapshot.session}
            )
        except _PrerequisiteSavePending as pending:
            return AppActionResult(status="pending_confirmation", message=str(pending))
        except Exception as e:
            return _failed_action_result(e)


class PreviewPatchHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            patch_id = request.payload["patch_id"]
            preview = self.service._preview_patch_internal(
                patch_id=patch_id,
                opening=_registered_project_opening(self.service, self._opening_ref),
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Preview patch completed successfully",
                data={"preview": preview}
            )
        except Exception as e:
            return _failed_action_result(e)


class MergeDocumentHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        checkpoint: _MutationCheckpoint | None = None
        try:
            if request.confirmed is False:
                raise ValueError("Confirmation required to commit document merge")
            if not is_trusted_confirmation_source(request.source) and request.confirmed is not True:
                raise ValueError("Confirmation required to commit document merge")

            arguments = {
                name: request.payload[name]
                for name in _MERGE_DOCUMENT_REQUEST_ARGUMENTS
                if name in request.payload
            }
            document_id = arguments.get("document_id")
            if not isinstance(document_id, str) or not document_id.strip():
                raise ValueError("document_id must be a non-empty string")
            metadata = arguments.get("metadata")
            opening = _registered_project_opening(self.service, self._opening_ref)
            if type(metadata) is dict:
                self.service._validate_merge_metadata_attribution(
                    metadata, arguments.get("model_run_id"), opening=opening,
                )
            arguments["metadata"] = _document_caller_metadata(metadata, operation="merge")
            # Taken once the request is known to be one the merge may run, so a
            # refused request snapshots nothing.
            checkpoint = _MutationCheckpoint(
                self.service, doc_id=document_id, request_id=request.request_id, opening=opening,
            )
            store = self.service._project_store if opening is None else opening
            with store.document_write_transaction():
                result = self.service._merge_document_internal(
                    **arguments,
                    confirm=True,  # Executor or handler has verified confirmation.
                    decision_maker=request.principal or self.service.execution_principal,
                    opening=opening,
                )
            return _make_action_result(
                self.service, status="completed", message="Document merge completed",
                data={"merge_result": result},
            )
        except Exception as exc:
            return _roll_back_failed_action(checkpoint, exc)


def _cli_document_selection(request: AppActionRequest) -> DocumentSelector | None:
    selector = request.payload.get("cli_document_selector")
    if selector is None:
        return None
    if request.source != "cli" or type(selector) is not DocumentSelector:
        raise PermissionError("An authenticated CLI document selector is required.")
    return selector


def _validate_cli_document_label(label: str) -> None:
    try:
        validate_document_name(label)
    except (TypeError, ValueError) as exc:
        raise DocumentSelectionError("The application does not accept this document name.") from exc


class SaveDocumentHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            content = request.payload.get("content")
            metadata = _document_caller_metadata(request.payload.get("metadata"), operation="save")
            document_id = request.payload.get("document_id")
            selector = _cli_document_selection(request)
            if selector is not None and document_id is not None:
                raise ValueError("A save must address the open document or use a CLI document selector.")
            opening = _registered_project_opening(self.service, self._opening_ref)
            if selector is not None:
                saved_id = self._save_selected_document(request, selector, content, opening=opening)
                return _make_action_result(
                    self.service, status="completed", message="Save document completed successfully",
                    data={"document_id": saved_id},
                )
            named_store: ProjectStore | None = None
            if document_id is not None:
                self.service._ensure_project_open()
                named_store = opening if opening is not None else self.service._project_store
            with named_store._project_store_lock() if named_store is not None else nullcontext():
                if named_store is not None and document_id is not None:
                    self.service._require_named_save_target(document_id, store=named_store)
                if isinstance(content, str) and is_model_or_provider_source(request.source):
                    metadata = self.service._relayed_model_text_save_metadata(content=content, caller_metadata=metadata)
                document_state = self.service._save_document_internal(
                    content=content, metadata=metadata, _save_request=request, opening=opening,
                )
            return _make_action_result(
                self.service,
                status="completed",
                message="Save document completed successfully",
                data={"document_state": document_state}
            )
        except Exception as e:
            return _failed_action_result(e)

    def _save_selected_document(
        self,
        request: AppActionRequest,
        selector: DocumentSelector,
        content: str,
        *,
        opening: ProjectStore | None,
    ) -> str:
        store = opening if opening is not None else self.service._project_store
        new_label = (request.payload.get("new_relative_path") or "").strip()
        with store._project_store_lock():
            creating = False
            with store._document_lookup() as lookup:
                try:
                    document_id, label = lookup.resolve_active_selection(selector)
                except DocumentSelectionError:
                    if selector.exact_id:
                        raise
                    creating = True
                    label = new_label or selector.value
                    self._check_new_document(lookup, selector.value, label)
                else:
                    if lookup.resolve_write_target(label, label=label, metadata={})[0] != document_id:
                        raise DocumentSelectionError("The document label cannot safely address this document.")
            _registered_project_opening(self.service, self._opening_ref)
            if creating:
                create_checkpoint = _CreateOnSaveCheckpoint.for_cli_edit(self.service, label, request.request_id)
                try:
                    with store.document_write_transaction():
                        create_checkpoint.open_provisional_editor(DocumentState(current_document_id=label))
                        self.service._save_document_internal(
                            content=content,
                            metadata={"item_type": "document", "event_id": create_checkpoint.create_event_id},
                            _compound_checkpoint=create_checkpoint, opening=opening,
                        )
                        with store._document_lookup(write=True) as lookup:
                            document_id, _ = lookup.resolve_active_selection(DocumentSelector(label, False))
                except Exception as err:
                    self.service._rollback_checkpoint(create_checkpoint, err, "save_document", {"doc_id": label})
                    raise
            elif new_label and new_label != label:
                _validate_cli_document_label(new_label)
                try:
                    self.service._require_unchanged_document_category(label, new_label)
                except PermissionError as exc:
                    raise DocumentSelectionError("A document cannot be moved to another category.") from exc
                self.service.open_document(label)
                checkpoint = _SaveDocumentCheckpoint.for_cli_edit(self.service, label, new_label, request.request_id)
                try:
                    with store.document_write_transaction():
                        checkpoint.assert_target()
                        self.service._relabel_document_internal(
                            label, new_label, observation_event="document.renamed",
                            _compound_checkpoint=checkpoint,
                        )
                        with store._document_lookup(write=True) as lookup:
                            if lookup.resolve_write_target(new_label, label=new_label, metadata={})[0] != document_id:
                                raise DocumentSelectionError("The document label cannot safely address this document.")
                        self.service._save_document_internal(
                            content=content, _compound_checkpoint=checkpoint, opening=opening,
                        )
                except Exception as err:
                    self.service._rollback_checkpoint(checkpoint, err, "save_document", {"doc_id": label})
                    raise
            else:
                self.service.open_document(label)
                self.service._save_document_internal(
                    content=content, request_id=request.request_id, opening=opening,
                )
        return document_id

    @staticmethod
    def _check_new_document(lookup: DocumentLookup, requested_label: str, label: str) -> None:
        # Only a free current label can create. An exact-ID edit never creates.
        _validate_cli_document_label(label)
        requested_id = lookup.current_document_id(requested_label)
        previous = lookup.label_and_deletion_state(requested_id)
        if previous and (previous[0] or requested_id) == requested_label and previous[1] != "permanently_deleted":
            raise DocumentSelectionError("The document is unavailable for editing.")
        try:
            document_id, _, _ = lookup.resolve_write_target(label, label=label, metadata={})
        except ValueError as exc:
            raise DocumentSelectionError("The document label is unavailable.") from exc
        if lookup.deletion_state(document_id) is not None:
            raise DocumentSelectionError("The document label is unavailable.")


class RecordProvenanceHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        writer: Callable[..., Any],
        record_name: str,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._writer = writer
        self._record_name = record_name
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        checkpoint: _MutationCheckpoint | None = None
        try:
            if not is_trusted_confirmation_source(request.source) or any(
                not is_trusted_confirmation_source(frame.get("source"))
                for frame in self.service._action_trace_stack_var.get()
            ):
                raise PermissionError("Recording provenance requires a trusted application source")
            opening = _registered_project_opening(self.service, self._opening_ref)
            if opening is None:
                self.service._require_trust_db()
            if not self.service._operation_active_checkpoints():
                # A relay nested in another action records under that action's checkpoint.
                checkpoint = _MutationCheckpoint(self.service, request_id=request.request_id, opening=opening)
            record = (
                self._writer(**request.payload)
                if opening is None
                else self._writer(**request.payload, opening=opening)
            )
            return AppActionResult(
                status="completed",
                message=f"{self._record_name} recorded",
                data={"record": record, "mutated": True},
            )
        except Exception as exc:
            return _roll_back_failed_action(checkpoint, exc)


class CaptureGeneratedA2UISurfaceHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        checkpoint: _MutationCheckpoint | None = None
        try:
            card = request.payload["card"]
            if not isinstance(card, WorkflowCard):
                raise TypeError("Generated surface capture requires an engine workflow card")
            opening = _registered_project_opening(self.service, self._opening_ref)
            if not self.service._operation_active_checkpoints():
                # Direct captures need a checkpoint through the terminal audit.
                # Workflow captures already register with the enclosing mutation.
                checkpoint = _MutationCheckpoint(self.service, request_id=request.request_id, opening=opening)
            candidate_id, validated_card = self.service._capture_and_validate_generated_a2ui_surface(
                card,
                surface_origin=request.payload["surface_origin"],
                review_version=request.payload["review_version"],
                **({"opening": opening} if opening is not None else {}),
            )
            return AppActionResult(
                status="completed",
                message="Generated surface captured",
                data={
                    "capture_result": (candidate_id, validated_card.snapshot()),
                    "candidate_id": candidate_id,
                    "mutated": (self.service._open_trust_db() if opening is None else opening.db) is not None,
                },
            )
        except Exception as exc:
            return _roll_back_failed_action(checkpoint, exc)


class ValidateA2UICandidatesHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        from exegesis_engine.api.commands.a2ui_command import (
            _A2uiStructuralValidationError,
            _a2ui_records_not_yet_stored,
            _candidate_review_handle,
            _load_a2ui_candidate_payload,
            _refuse_a2ui_payload_with_promotion_decision,
        )
        from exegesis_engine.storage.a2ui_candidates import _ProjectConnectionA2UICandidateStore

        checkpoint: _MutationCheckpoint | None = None
        try:
            enclosing = self.service._action_trace_stack_var.get()
            if request.source != "cli" or any(frame.get("source") != "cli" for frame in enclosing):
                raise PermissionError("Project candidate validation is a Developer CLI action")
            if set(request.payload) != {"candidate_file"} or not isinstance(request.payload["candidate_file"], str):
                raise ValueError("Project candidate validation requires one local input file")

            opening = _registered_project_opening(self.service, self._opening_ref)
            db = self.service._require_trust_db("A2UI candidate validation") if opening is None else opening.db
            records = _load_a2ui_candidate_payload(Path(request.payload["candidate_file"]))
            _refuse_a2ui_payload_with_promotion_decision(records)
            for record in records:
                if "_lifecycle_integrity_sig" in (record.provenance or {}):
                    raise _A2uiStructuralValidationError(
                        "A2UI validation payload cannot supply generated capture signatures"
                    )

            handles = tuple(_candidate_review_handle(record, db.a2ui_candidate_review_digest) for record in records)
            if not self.service._operation_active_checkpoints():
                checkpoint = _MutationCheckpoint(self.service, request_id=request.request_id, opening=opening)
            with db._connect() as conn, _ProjectConnectionA2UICandidateStore(conn) as store:
                fresh = _a2ui_records_not_yet_stored(store, records)
                for record in fresh:
                    store.save_candidate(record)
            for record in fresh:
                self.service._register_candidate_with_active_checkpoints(record.candidate_id)
            return AppActionResult(
                status="completed",
                message="A2UI candidates validated",
                data={"handles": handles, "candidate_count": len(handles), "mutated": bool(fresh)},
            )
        except Exception as exc:
            return _roll_back_failed_action(checkpoint, exc)


def _published_lifecycle_candidate(record: A2UICandidateRecord | None) -> A2UICandidateRecord | None:
    """Publish the validated candidate in its existing record and wire shapes."""
    if record is None:
        return None
    snapshot = copy(record)
    object.__setattr__(snapshot, "capability_set", ReadOnlyMetadata(record.capability_set))
    object.__setattr__(snapshot, "card_schema_ids", _PublishedList(record.card_schema_ids))
    object.__setattr__(
        snapshot,
        "action_refs",
        _PublishedList(ReadOnlyMetadata(action) for action in record.action_refs),
    )
    if record.schema_ids is not None:
        object.__setattr__(snapshot, "schema_ids", ReadOnlyMetadata(record.schema_ids))
    if record.validation_errors is not None:
        object.__setattr__(snapshot, "validation_errors", _PublishedList(record.validation_errors))
    if record.provenance is not None:
        object.__setattr__(snapshot, "provenance", ReadOnlyMetadata(record.provenance))
    if record.promotion_history is not None:
        object.__setattr__(
            snapshot,
            "promotion_history",
            _PublishedList(ReadOnlyMetadata(entry) for entry in record.promotion_history),
        )
    return snapshot


class GeneratedSurfaceLifecycleHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        checkpoint: _MutationCheckpoint | None = None
        try:
            review = request.action_id == "review_generated_a2ui_promotion"
            reviewer_label = None
            if review:
                self.service._require_human_promotion_review(request.source, request.confirmed)
                if set(request.payload) - {"reviewer_label"} != {"candidate_id", "decision"}:
                    raise ValueError("A promotion review requires a candidate and decision")
                if "reviewer_label" in request.payload:
                    if request.source != "cli":
                        raise PermissionError("Only CLI review accepts a reviewer label")
                    reviewer_label = normalize_promotion_reviewer_label(request.payload["reviewer_label"])
            else:
                self.service._refuse_untrusted_surface_acknowledgement(
                    request.source, "Only the researcher or their client can acknowledge a view"
                )
            candidate_id = request.payload["candidate_id"]
            opening = _registered_project_opening(self.service, self._opening_ref)
            bound = {"opening": opening} if opening is not None else {}
            if not self.service._operation_active_checkpoints():
                checkpoint = _MutationCheckpoint(self.service, request_id=request.request_id, opening=opening)

            if review:
                record = self.service._with_a2ui_surface_lifecycle(
                    lambda lifecycle: lifecycle.review_promotion(
                        candidate_id, decision=request.payload["decision"], reviewer_label=reviewer_label
                    ),
                    signed_review=(candidate_id, request.source),
                    **bound,
                )
                return AppActionResult(
                    status="completed",
                    message="Generated surface promotion review completed",
                    data={"candidate_id": candidate_id, "candidate": _published_lifecycle_candidate(record)},
                )

            def acknowledge(lifecycle: A2UISurfaceLifecycle) -> A2UICandidateRecord:
                match request.action_id:
                    case "acknowledge_generated_a2ui_surface_rendered":
                        return lifecycle.record_rendered(candidate_id)
                    case "acknowledge_generated_a2ui_surface_action":
                        return lifecycle.record_non_mutating_action(
                            candidate_id, action_id=request.payload["surface_action_id"]
                        )
                    case "dismiss_generated_a2ui_surface":
                        return lifecycle.record_dismissed(candidate_id)
                    case "acknowledge_generated_a2ui_surface_feedback":
                        return lifecycle.record_feedback(candidate_id, feedback=request.payload["feedback"])
                raise ValueError("Unknown generated surface acknowledgement")

            record = self.service._with_a2ui_surface_lifecycle(acknowledge, track_usage_for=candidate_id, **bound)
            return AppActionResult(
                status="completed",
                message="Generated surface acknowledgement completed",
                data={"candidate_id": candidate_id, "candidate": _published_lifecycle_candidate(record)},
            )
        except Exception as exc:
            return _roll_back_failed_action(checkpoint, exc)


class SaveSessionSnapshotHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            session_id = request.payload.get("session_id", _DEFAULT_SESSION_ID)
            project_item = self.service._save_session_snapshot_internal(
                session_id=session_id, request_id=request.request_id,
                opening=_registered_project_opening(self.service, self._opening_ref),
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Save session snapshot completed successfully",
                data={"project_item": project_item}
            )
        except Exception as e:
            return _failed_action_result(e)


class SaveToProjectHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            card_id = request.payload["card_id"]
            category = request.payload.get("category")
            title = request.payload.get("title")
            relative_path = request.payload.get("relative_path")
            metadata = _document_caller_metadata(
                request.payload.get("metadata"),
                operation="save to project",
                fields=_SAVE_TO_PROJECT_CALLER_METADATA_TYPES,
            )
            opening = _registered_project_opening(self.service, self._opening_ref)
            if metadata and "a2ui_candidate_id" in metadata:
                # The public wrapper also binds the card before dispatch for
                # post-commit lifecycle recording. Direct dispatch must verify
                # the binding before the ID enters document metadata.
                self.service._prevalidate_generated_a2ui_action(
                    "save_to_project", {"card_id": card_id, "metadata": metadata}
                )
            project_item = self.service._save_to_project_internal(
                card_id=card_id,
                request_id=request.request_id,
                category=category,
                title=title,
                relative_path=relative_path,
                metadata=metadata,
                opening=opening,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Save to project completed successfully",
                data={"project_item": project_item}
            )
        except Exception as e:
            return _failed_action_result(e)


@dataclass(frozen=True)
class _ReviewedNotebookArchiveRequest(AppActionRequest):
    """A Create request for the host's assembled, reviewed Notebook archive."""

    notebook_action_id: str = field(kw_only=True)
    replacement: tuple[str, str, str] | None = field(kw_only=True, default=None)
    archive_authority: object = field(kw_only=True, repr=False, compare=False)


@dataclass(frozen=True)
class _ClientTemplateCreateRequest(AppActionRequest):
    """A Create request whose only text is the heading template the client wrote for a requested name.

    Only the service builds this request, from its private client-template
    channel. No payload value or caller metadata can state it.
    """

    template_content: str = field(kw_only=True)
    template_authority: object = field(kw_only=True, repr=False, compare=False)


class CreateDocumentHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def _accepts_reviewed_notebook_publication(self, request: AppActionRequest, db: Any) -> bool:
        return (
            type(request) is _ReviewedNotebookArchiveRequest
            and request.action_id == "create_document"
            and request.archive_authority is self.service._notebook_archive_authority
            and request.notebook_action_id in ("compact_chat", "save_transcript")
            and (is_model_or_provider_source(request.source)
                 or (request.replacement is not None and request.source in {"button", "shortcut", "palette", "user_ui"}))
            and request.confirmed is True
            and request.payload.get("confirmation_source") == "user_ui"
            and db is not None and db is self.service._open_trust_db()
        )

    def _is_client_name_template(self, request: AppActionRequest, target_path: str) -> bool:
        """Whether this content is exactly the heading template the client wrote for the document's name.

        A model's create tool call can ask only for a name; the client then
        writes a fixed level-one heading of that name and a blank line, and
        marks that text through the service's private channel. Only that
        marked text, unchanged and naming this document, is not the model's.
        Content from a payload, however it looks, is still relayed as the
        model's text.
        """
        if type(request) is not _ClientTemplateCreateRequest:
            return False
        if request.template_authority is not self.service._client_template_authority:
            return False
        template, payload = request.template_content, request.payload
        if not isinstance(template, str) or payload.get("content") != template or payload.get("model_run_id") is not None:
            return False
        if not (template.startswith("# ") and template.endswith("\n\n")):
            return False
        heading = template[2:-2]
        if not heading.strip() or any(mark in heading for mark in ("\n", "\r")):
            return False
        title, document_type = payload.get("title"), payload.get("document_type")
        names = {Path(target_path).stem}
        if isinstance(title, str):
            names.add(Path(title).stem)
        if isinstance(document_type, str):
            names.add(document_type.title())
        return heading in names

    def execute(self, request: AppActionRequest) -> AppActionResult:
        checkpoint: _CreateDocumentCheckpoint | None = None
        deferred_archive = False
        try:
            opening = _registered_project_opening(self.service, self._opening_ref)
            archive = request if isinstance(request, _ReviewedNotebookArchiveRequest) else None
            if archive is not None:
                db = self.service._open_trust_db() if opening is None else opening.db
                if not self._accepts_reviewed_notebook_publication(archive, db):
                    raise PermissionError("The Notebook archive requires a reviewed confirmation.")
                if not _owns_reviewed_notebook_publication(archive, db):
                    raise RuntimeError("Reviewed Notebook archives require an independent project write.")
                deferred_archive = True
            metadata = _document_caller_metadata(request.payload.get("metadata"), operation="create")
            # Bind the signed write to this request before storage publication.
            # The executor can still recover it if its terminal audit fails.
            relative_path = request.payload.get("relative_path")
            if relative_path is not None and not isinstance(relative_path, str):
                raise TypeError("relative_path must be a string")
            target_path = relative_path or self.service._deduped_category_document_path(
                request.payload["category"], request.payload["title"], opening=opening,
            )
            checkpoint = _CreateDocumentCheckpoint(
                self.service, doc_id=target_path, request_id=request.request_id, opening=opening,
            )
            model_run_id = request.payload.get("model_run_id")
            if (
                archive is None and model_run_id is None and is_model_or_provider_source(request.source)
                and not self._is_client_name_template(request, target_path)
            ):
                model_run_id = self.service._record_relayed_model_text_run(
                    action="create_document", content=request.payload["content"]
                )
            item = self.service._create_document_internal(
                category=request.payload["category"],
                title=request.payload["title"],
                content=request.payload["content"],
                document_type=request.payload["document_type"],
                relative_path=target_path,
                trusted_metadata=metadata,
                model_run_id=model_run_id,
                document_event_id=checkpoint.create_event_id,
                reviewed_notebook_archive=archive,
                opening=opening,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Create document completed successfully",
                data={"item": item, "mutated": True},
            )
        except Exception as exc:
            if deferred_archive:
                # The executor discards its unpublished image before rolling
                # back request-scoped audit mirror rows.
                return _failed_action_result(exc)
            return _roll_back_failed_action(checkpoint, exc)


class ImportMarkdownDocumentHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        checkpoint: _MutationCheckpoint | None = None
        try:
            # An import reads whatever Markdown file the payload names, inside
            # the project or not, and makes it project content. Only a person
            # or the application asks for that; a model's request does not.
            if is_model_or_provider_source(request.source):
                raise PermissionError("Importing a file requires a request from a trusted source.")
            replacing = request.payload.get("replace_existing", False)
            if not isinstance(replacing, bool):
                raise TypeError("replace_existing must be a boolean")
            if replacing and (request.confirmed is not True or not is_trusted_confirmation_source(request.source)
                    or not is_trusted_confirmation_source(request.payload.get("confirmation_source", request.source))):
                raise PermissionError("Replacing an imported document requires trusted confirmation.")
            relative_path = request.payload.get("relative_path")
            if relative_path is not None and not isinstance(relative_path, str):
                raise TypeError("relative_path must be a string")
            opening = _registered_project_opening(self.service, self._opening_ref)
            target_path = relative_path or self.service._deduped_category_document_path(
                request.payload["category"], Path(request.payload["source_path"]).expanduser().name, opening=opening,
            )
            manual_event_id = None
            replacement_binding = None
            if replacing:
                checkpoint = _ReplaceImportCheckpoint.for_import(self.service, target_path, request, opening=opening)
                replacement_binding = checkpoint.replacement
            else:
                db = self.service._require_trust_db() if opening is None else opening.db
                if db.current_transaction_mode() is not None:
                    raise ValueError("Cannot import a document during another document transaction.")
                checkpoint = _ImportDocumentCheckpoint(
                    self.service, doc_id=target_path, request_id=request.request_id, opening=opening,
                )
                manual_event_id = checkpoint.create_event_id
            item = self.service._import_markdown_document_internal(
                source_path=request.payload["source_path"],
                category=request.payload["category"],
                relative_path=target_path,
                replace_existing=replacing,
                replacement_confirmed=replacing,
                _manual_markdown_event_id=manual_event_id,
                _replacement_binding=replacement_binding,
                opening=opening,
            )
            return _make_action_result(self.service, status="completed", message="Import markdown document completed successfully", data={"item": item, "mutated": True})
        except Exception as exc:
            return _roll_back_failed_action(checkpoint, exc)


# Payload keys by which a basket item names the document its text came from:
# the ids the basket resolves its source by, and the names it displays.
_EXCERPT_SOURCE_ID_KEYS = ("source_document_id", "document_id", "doc_id")
_EXCERPT_SOURCE_NAME_KEYS = ("source_document_slug", "source_document_title", "source_title")
_EXCERPT_SOURCE_KEYS = (*_EXCERPT_SOURCE_ID_KEYS, *_EXCERPT_SOURCE_NAME_KEYS)
# Payload keys the basket, its card, retained captures or model context read as
# an item's text (``durable_basket``, ``revise_service._REMOTE_BASKET_TEXT_KEYS``,
# the client's basket card and excerpt resolver).
_BASKET_TEXT_KEYS = (
    "selected_text", "content", "text", "excerpt_text", "snippet", "excerpt", "quote", "passage", "selection",
    "source_excerpt",
)
MODEL_EXCERPT_NOT_IN_SOURCE = (
    "A model-requested excerpt must quote its source document exactly. "
    "This text does not occur at the named place in the saved source, so it was not added."
)
MODEL_EXCERPT_SOURCE_NOT_ACTIVE = (
    "A model-requested excerpt must come from an active project document. "
    "Its source document is not active in this project, so it was not added."
)
MODEL_EXCERPT_NAMES_ANOTHER_DOCUMENT = (
    "A model-requested excerpt must name only the document it quotes. "
    "It names another document as its source, so it was not added."
)
MODEL_ITEM_NAMES_UNVERIFIED_SOURCE = (
    "A model-requested basket item may name a project document only as the verified source of its text. "
    "This item names a document without naming it as its source, so it was not added."
)


def _document_names(*values: object) -> set[str]:
    """The names a document is known by: each value and its last path part, compared without case."""
    names: set[str] = set()
    for value in values:
        if isinstance(value, str) and value.strip():
            clean = value.strip().casefold()
            names.update((clean, PurePosixPath(clean).name))
    names.discard("")
    return names


def _distinctive(name: str) -> bool:
    """A name with an extension or a folder is matched inside text; a bare word only as the whole text."""
    return "." in name or "/" in name


# A name inside text is a whole path or file name, not part of a longer one.
_NAME_BOUNDARY = r"(?<![\w./\-]){}(?![\w/\-])"


def _names_a_document(text: str, names: set[str], *, except_names: frozenset[str] = frozenset()) -> bool:
    """Whether display text names one of ``names``, after removing the names in ``except_names``."""
    clean = text.strip().casefold()
    if not clean or clean in except_names:
        return False
    for name in sorted(filter(_distinctive, except_names), key=len, reverse=True):
        clean = re.sub(_NAME_BOUNDARY.format(re.escape(name)), "\x00", clean)
    if clean.strip() in names:
        return True
    return any(
        re.search(_NAME_BOUNDARY.format(re.escape(name)), clean) is not None
        for name in names if _distinctive(name)
    )


def _title_words(text: str) -> list[str]:
    """The words of a name or label, compared without case or punctuation."""
    return re.findall(r"[^\W_]+", text.casefold())


def _label_names_a_project_document(text: str, store: ProjectStore) -> bool:
    """Whether a label names any project document, as its path, its file name or a title made from it.

    A client shows a document under its file name or under a title made from
    it ("Data Memo 1" for ``data_memo_1.md``), so a label naming the document
    either way, in any case and inside longer text such as
    ``Excerpt from <name>``, names it. A file name with no letters is not
    matched as words.
    """
    named = set().union(*_project_document_names(store).values())
    if _names_a_document(text, named):
        return True
    words = _title_words(text)
    for name in named:
        stem = _title_words(PurePosixPath(name).stem or name)
        if not stem or not any(any(ch.isalpha() for ch in word) for word in stem):
            continue
        if any(words[index:index + len(stem)] == stem for index in range(len(words) - len(stem) + 1)):
            return True
    return False


def _project_document_names(store: ProjectStore) -> dict[str, set[str]]:
    """Each listed project document's name (as compared) and the names it is known by."""
    return {item.id.strip().casefold(): _document_names(item.id, item.label) for item in store.list_documents()}


def require_model_excerpt_in_source(
    service: ExegesisAppService,
    *,
    source: str | None,
    item_id: str,
    item_type: str,
    payload: dict[str, object] | None,
    opening: ProjectStore | None,
    label: str | None = None,
) -> tuple[str | None, dict[str, object] | None]:
    """The label and payload to admit, refusing a model item that would attribute text to a document that does not hold it.

    A basket excerpt names the document it came from. A person's own text may
    be kept without a range, but text a model supplies is admitted only when it
    is the saved source's own text, and only when everything the item names as
    its source is that one document:

    - every source id present (``source_document_id``, ``document_id``,
      ``doc_id``) resolves to the same active document, which is the one
      checked; an excerpt names it by ``source_document_id`` and a
      whole-document item (type ``"document"``, compared without case or
      surrounding space, which never carries ``selected_text``) by
      ``document_id``;
    - an excerpt's ``selected_text`` is that document's text at ``start:end``
      (ignoring only leading and trailing whitespace), and a whole-document
      item's ``content``, when given, is exactly its saved text;
    - every other text field the basket or model context reads
      (``_BASKET_TEXT_KEYS``) is identical to that verified text;
    - no name the caller gives (``source_title``, ``source_document_title``,
      ``source_document_slug`` or the label) names a different project
      document by its stored path or file name.

    A display name that names no project document (a client's display title,
    or free text) cannot be checked, so the names the basket shows as the
    item's source are then the engine's, not the caller's: ``source_title``
    (and ``source_document_title`` when given) become the verified document's
    stored file name, and the label ``Excerpt from <name>`` (``<name>`` for a
    whole document). ``source_document_slug`` is a client display alias the
    basket resolves only when no source id is present, so it is kept.

    Any item that carries ``selected_text``, names a source, or is a
    whole-document item is checked, whatever its declared type. An item that
    does none of these is refused when its label names a project document (by
    path, file name or a title made from the file name; see
    ``_label_names_a_project_document``), because the basket card would show
    it as coming from that document; otherwise (a neutral label or a note) it
    attributes nothing and is returned unchanged, as is a person's own item. A retrieval promotion is skipped: its excerpt is
    authenticated against the source whenever it is used. Every refusal is a
    fixed message with no source or model text.
    """
    if not is_model_or_provider_source(source):
        return label, payload
    fields = payload if isinstance(payload, dict) else {}
    if payload is not None and service._is_retrieval_promotion_item(item_id, payload):
        return label, payload
    store = service._project_store if opening is None else opening
    whole_document = isinstance(item_type, str) and item_type.strip().casefold() == "document"
    carried_text = [key for key in _BASKET_TEXT_KEYS if key in fields]
    claims_source = (
        whole_document
        or fields.get("selected_text") not in (None, "")
        or any(key in fields for key in _EXCERPT_SOURCE_KEYS)
    )
    if not claims_source:
        # An item that names no source may not show as coming from a document either.
        if store is not None and _label_names_a_project_document(label or item_id, store):
            raise PermissionError(MODEL_ITEM_NAMES_UNVERIFIED_SOURCE)
        return label, payload
    primary_key = "document_id" if whole_document else "source_document_id"
    claimed_ids = {key: fields[key] for key in _EXCERPT_SOURCE_ID_KEYS if key in fields}
    if (
        store is None or primary_key not in claimed_ids or (whole_document and "selected_text" in fields)
        or any(not isinstance(value, str) or not value.strip() for value in claimed_ids.values())
    ):
        raise PermissionError(MODEL_EXCERPT_NOT_IN_SOURCE)
    resolved: set[str | None] = set()
    for value in claimed_ids.values():
        try:
            resolved.add(store.resolve_active_document_id(value))
        except (TypeError, ValueError):
            resolved.add(None)
    if None in resolved:
        raise PermissionError(MODEL_EXCERPT_SOURCE_NOT_ACTIVE)
    if len(resolved) != 1:
        raise PermissionError(MODEL_EXCERPT_NAMES_ANOTHER_DOCUMENT)
    try:
        content = store.read_document(claimed_ids[primary_key])[1]
    except (FileNotFoundError, ValueError) as exc:
        raise PermissionError(MODEL_EXCERPT_SOURCE_NOT_ACTIVE) from exc
    if whole_document:
        verified = content
    else:
        text = fields.get("selected_text")
        start, end = fields.get("start"), fields.get("end")
        if (
            not isinstance(text, str) or not text.strip()
            or type(start) is not int or type(end) is not int or not 0 <= start < end
            or end > len(content) or content[start:end].strip() != text.strip()
        ):
            raise PermissionError(MODEL_EXCERPT_NOT_IN_SOURCE)
        verified = text
    if any(fields[key] != verified for key in carried_text):
        raise PermissionError(MODEL_EXCERPT_NOT_IN_SOURCE)
    document_id = next(iter(resolved))
    classification = store.db.get_document_classification(document_id)
    stored_label = classification[1] if isinstance(classification, tuple) and len(classification) == 2 else None
    own_names = frozenset(_document_names(document_id, stored_label, *claimed_ids.values()))
    other_names = set().union(*(
        names for listed, names in _project_document_names(store).items() if listed not in own_names
    )) - own_names
    displayed = [fields[key] for key in _EXCERPT_SOURCE_NAME_KEYS if key in fields]
    if any(not isinstance(value, str) for value in displayed) or any(
        _names_a_document(value, other_names, except_names=own_names) for value in (*displayed, label or item_id)
    ):
        raise PermissionError(MODEL_EXCERPT_NAMES_ANOTHER_DOCUMENT)
    name = PurePosixPath(
        stored_label.strip() if isinstance(stored_label, str) and stored_label.strip() else claimed_ids[primary_key].strip()
    ).name
    admitted = {**fields, "source_title": name}
    if "source_document_title" in fields:
        admitted["source_document_title"] = name
    return (name if whole_document else f"Excerpt from {name}"), admitted


class AddBasketItemHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        checkpoint: _MutationCheckpoint | None = None
        try:
            opening = _registered_project_opening(self.service, self._opening_ref)
            requested_label, requested_payload = request.payload.get("label"), request.payload.get("payload")
            label, payload = require_model_excerpt_in_source(
                self.service, source=request.source, item_id=request.payload["item_id"],
                item_type=request.payload.get("item_type", "excerpt"), payload=requested_payload,
                opening=opening, label=requested_label,
            )
            changed = payload is not requested_payload or label != requested_label
            checkpoint = _BasketCheckpoint(self.service, request_id=request.request_id, opening=opening)
            basket = self.service._add_basket_item_internal(
                request.payload["item_id"], item_type=request.payload.get("item_type", "excerpt"),
                label=label, payload=payload, opening=opening,
                requested=(requested_label, requested_payload) if changed else None,
            )
            return _make_action_result(self.service, status="completed", message="Add basket item completed successfully", data={"basket": basket, "mutated": True})
        except Exception as exc:
            return _roll_back_failed_action(checkpoint, exc)


class RemoveBasketItemHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        checkpoint: _MutationCheckpoint | None = None
        try:
            opening = _registered_project_opening(self.service, self._opening_ref)
            checkpoint = _BasketCheckpoint(self.service, request_id=request.request_id, opening=opening)
            basket = self.service._remove_basket_item_internal(
                request.payload["item_id"],
                require_current_basis=request.source.strip().lower() in {"button", "palette", "shortcut"},
                opening=opening,
            )
            return _make_action_result(self.service, status="completed", message="Remove basket item completed successfully", data={"basket": basket, "mutated": True})
        except Exception as exc:
            return _roll_back_failed_action(checkpoint, exc)


class ClearBasketHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        checkpoint: _MutationCheckpoint | None = None
        try:
            opening = _registered_project_opening(self.service, self._opening_ref)
            checkpoint = _BasketCheckpoint(self.service, request_id=request.request_id, opening=opening)
            basket = self.service._clear_basket_internal(opening=opening)
            return _make_action_result(self.service, status="completed", message="Clear basket completed successfully", data={"basket": basket, "mutated": True})
        except Exception as exc:
            return _roll_back_failed_action(checkpoint, exc)


class DeleteDocumentHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            metadata = _document_caller_metadata(request.payload.get("metadata"), operation="delete")
            selector = _cli_document_selection(request)
            opening = _registered_project_opening(self.service, self._opening_ref)
            if selector is not None:
                store = self.service._project_store if opening is None else opening
                with store._project_store_lock():
                    with store._document_lookup() as lookup:
                        document_id, label = lookup.resolve_active_selection(selector)
                    self.service._delete_document_internal(
                        document_id=label, request_id=request.request_id, opening=opening,
                    )
                return _make_action_result(
                    self.service, status="completed", message="Delete document completed successfully",
                    data={"document_id": document_id},
                )
            document_id = request.payload["document_id"]
            display_label = request.payload.get("display_label")
            item = self.service._delete_document_internal(
                document_id=document_id,
                request_id=request.request_id,
                display_label=display_label,
                metadata=metadata,
                opening=opening,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Delete document completed successfully",
                data={"item": item}
            )
        except Exception as e:
            return _failed_action_result(e)


class RegisterDraftProposalHandler:
    """Registers a draft proposal produced outside the engine, under the action's lock and record."""

    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            payload = request.payload
            generated_revision = isinstance(request, _GeneratedRevisionRegistrationRequest)
            annotations = _draft_registration_metadata(
                payload.get("metadata"), generated_revision=generated_revision,
            )
            opening = _registered_project_opening(self.service, self._opening_ref)
            proposal = self.service._register_draft_proposal_locked(
                request_id=request.request_id,
                patch_id=payload["patch_id"],
                document_id=payload["document_id"],
                target_range=payload["target_range"],
                original_text=payload["original_text"],
                proposed_text=payload["proposed_text"],
                instruction=payload.get("instruction"),
                metadata=annotations,
                generation=payload.get("generation"),
                initiator=request.principal,
                source=request.source,
                generated_revision=generated_revision,
                opening=opening,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Draft proposal registered",
                data={"proposal": proposal},
            )
        except Exception as e:
            return _failed_action_result(e)


class RelabelDocumentHandler:
    """Runs a registered rename or move: one store relabel, under the action's lock and checkpoint."""

    def __init__(
        self,
        service: ExegesisAppService,
        observation_event: str,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self.observation_event = observation_event
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            metadata = _document_caller_metadata(request.payload.get("metadata"), operation="relabel")
            item = self.service._relabel_document_internal(
                document_id=request.payload["document_id"],
                new_relative_path=request.payload["new_relative_path"],
                observation_event=self.observation_event,
                request_id=request.request_id,
                metadata=metadata,
                opening=_registered_project_opening(self.service, self._opening_ref),
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Document relabel completed successfully",
                data={"item": item},
            )
        except Exception as e:
            return _failed_action_result(e)


def _restore_project_opening(
    service: ExegesisAppService,
    opening_ref: ReferenceType[ProjectStore] | None,
) -> ProjectStore:
    opening = _registered_project_opening(service, opening_ref)
    if opening is None:
        opening = service._project_store
    if opening is None:
        raise RuntimeError("Project store is required before restoring trash")
    return opening


class RestoreTrashDocumentHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            metadata = _document_caller_metadata(request.payload.get("metadata"), operation="restore")
            selector = _cli_document_selection(request)
            if selector is not None:
                opening = _restore_project_opening(self.service, self._opening_ref)
                with opening._project_store_lock():
                    document_id, trash_id = opening._resolve_trash_selection(selector)
                    self.service._restore_trash_document_internal(
                        trash_id=trash_id, opening=opening, request_id=request.request_id,
                    )
                return _make_action_result(
                    self.service, status="completed", message="Trash document action completed successfully",
                    data={"document_id": document_id},
                )
            trash_id = request.payload["trash_id"]
            item = self.service._restore_trash_document_internal(
                trash_id=trash_id,
                opening=_restore_project_opening(self.service, self._opening_ref),
                request_id=request.request_id,
                metadata=metadata,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Restore trash document completed successfully",
                data={"item": item}
            )
        except Exception as e:
            return _failed_action_result(e)


class RestoreTrashDocumentAsHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            metadata = _document_caller_metadata(request.payload.get("metadata"), operation="restore as")
            trash_id = request.payload["trash_id"]
            new_title = request.payload["new_title"]
            item = self.service._restore_trash_document_as_internal(
                trash_id=trash_id,
                new_title=new_title,
                opening=_restore_project_opening(self.service, self._opening_ref),
                request_id=request.request_id,
                metadata=metadata,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Restore trash document as completed successfully",
                data={"item": item}
            )
        except Exception as e:
            return _failed_action_result(e)


class PermanentlyDeleteTrashDocumentHandler:
    def __init__(
        self,
        service: ExegesisAppService,
        *,
        opening_ref: ReferenceType[ProjectStore] | None = None,
    ) -> None:
        self.service = service
        self._opening_ref = opening_ref

    def execute(self, request: AppActionRequest) -> AppActionResult:
        try:
            metadata = _document_caller_metadata(request.payload.get("metadata"), operation="permanent deletion")
            selector = _cli_document_selection(request)
            opening = _registered_project_opening(self.service, self._opening_ref)
            if selector is not None:
                store = self.service._project_store if opening is None else opening
                with store._project_store_lock():
                    document_id, trash_id = store._resolve_trash_selection(selector)
                    self.service._permanently_delete_trash_document_internal(
                        trash_id=trash_id, request_id=request.request_id, opening=opening,
                    )
                return _make_action_result(
                    self.service, status="completed", message="Trash document action completed successfully",
                    data={"document_id": document_id},
                )
            trash_id = request.payload["trash_id"]
            item = self.service._permanently_delete_trash_document_internal(
                trash_id=trash_id,
                request_id=request.request_id,
                metadata=metadata,
                opening=opening,
            )
            return _make_action_result(
                self.service,
                status="completed",
                message="Permanently delete trash document completed successfully",
                data={"item": item}
            )
        except Exception as e:
            return _failed_action_result(e)
