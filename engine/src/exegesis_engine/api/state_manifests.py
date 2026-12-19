"""The plain-data manifests the application service's state snapshot holds.

``ExegesisAppService.describe_state`` writes the project, document, basket,
workflow and patch state as dictionaries, and the patch actions hand the same
dictionaries back with a preview or a resolution. Each manifest copies the
fields of one record and reads nothing else, so it needs nothing from the
service.
"""
from __future__ import annotations

from exegesis_engine.api.patch_results import PatchPreview, PatchResolution
from exegesis_engine.patches.patch_model import PatchProposal
from exegesis_engine.state.models import (
    BasketItem,
    DocumentSelection,
    ProjectItem,
    WorkflowActionRecord,
)


def patch_proposal_manifest(
    patch: PatchProposal,
    *,
    preview_text: str,
    result_document_content: str | None,
) -> dict[str, object]:
    """A pending proposal, with the preview and result the service computed for it."""
    return {
        "patch_id": patch.patch_id,
        "target_document_id": patch.target_document_id,
        "target_range": list(patch.target_range),
        "original_text": patch.original_text,
        "proposed_text": patch.proposed_text,
        "preview_text": preview_text,
        "result_document_content": result_document_content,
        "can_apply": result_document_content is not None,
        "status": "ready_to_apply" if result_document_content is not None else "stale_target",
        "metadata": dict(patch.metadata),
    }


def patch_preview_manifest(preview: PatchPreview) -> dict[str, object]:
    return {
        "patch_id": preview.patch_id,
        "target_document_id": preview.target_document_id,
        "target_range": list(preview.target_range),
        "original_text": preview.original_text,
        "proposed_text": preview.proposed_text,
        "preview_text": preview.preview_text,
        "metadata": dict(preview.metadata),
        "result_document_content": preview.result_document_content,
        "can_apply": preview.can_apply,
        "status": preview.status,
    }


def patch_resolution_manifest(resolution: PatchResolution) -> dict[str, object]:
    return {
        "patch_id": resolution.patch_id,
        "decision": resolution.decision,
        "target_document_id": resolution.target_document_id,
        "document_content": resolution.document_content,
        "dirty": resolution.dirty,
        "persisted": resolution.persisted,
        "metadata": dict(resolution.metadata),
        "continuation_document_id": resolution.continuation_document_id,
        "continuation_document_content": resolution.continuation_document_content,
    }


def project_item_manifest(item: ProjectItem) -> dict[str, object]:
    return {
        "id": item.id,
        "label": item.label,
        "item_type": item.item_type,
        "path": item.path,
        "metadata": dict(item.metadata),
    }


def basket_item_manifest(item: BasketItem) -> dict[str, object]:
    return {
        "id": item.id,
        "item_type": item.item_type,
        "label": item.label,
        "payload": dict(item.payload),
    }


def workflow_action_record_manifest(record: WorkflowActionRecord) -> dict[str, object]:
    return {
        "sequence": record.sequence,
        "action": record.action,
        "request": dict(record.request),
        "result": dict(record.result),
    }


def document_selection_manifest(selection: DocumentSelection | None) -> dict[str, object] | None:
    if selection is None:
        return None
    return {
        "start": selection.start,
        "end": selection.end,
        "selected_text": selection.selected_text,
    }
