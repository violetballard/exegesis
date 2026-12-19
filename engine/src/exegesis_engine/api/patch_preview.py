"""Build a patch preview and its publication records from a resolved target."""
from __future__ import annotations

from dataclasses import dataclass

from exegesis_engine.api import state_manifests
from exegesis_engine.api.audit_metadata import sha256_text
from exegesis_engine.api.patch_results import PatchPreview
from exegesis_engine.patches.patch_model import PatchProposal


@dataclass(frozen=True)
class PatchPreviewProjection:
    preview: PatchPreview
    review_manifest: dict[str, object]
    audit_manifest: dict[str, object]


def build_patch_preview(
    patch: PatchProposal,
    *,
    target_document_id: str,
    preview_document_id: str | None,
    preview_document_version_id: str | None,
    pre_content: str,
    result_document_content: str | None,
    preview_text: str,
    can_apply: bool,
    status: str,
    statistics: dict[str, int],
) -> PatchPreviewProjection:
    """Prepare all preview projections before the service publishes any of them."""
    preview = PatchPreview(
        patch_id=patch.patch_id,
        target_document_id=target_document_id,
        target_range=patch.target_range,
        original_text=patch.original_text,
        proposed_text=patch.proposed_text,
        preview_text=preview_text,
        metadata={**patch.metadata, **statistics},
        result_document_content=result_document_content,
        can_apply=can_apply,
        status=status,
    )
    manifest = state_manifests.patch_preview_manifest(preview)
    manifest["preview_document_id"] = preview_document_id
    manifest["preview_document_content_sha256"] = sha256_text(pre_content)
    manifest["preview_document_version_id"] = preview_document_version_id
    return PatchPreviewProjection(preview, manifest, {**manifest, **statistics})
