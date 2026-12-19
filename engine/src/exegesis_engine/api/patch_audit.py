"""Redacted audit projection for an admitted patch resolution."""

from __future__ import annotations

from typing import TYPE_CHECKING

from exegesis_engine.api.audit_metadata import (
    _PATCH_RESOLUTION_PROTECTED_METADATA_KEYS,
    patch_resolution_untrusted_metadata,
    redact_audit_metadata,
    text_provenance,
)

if TYPE_CHECKING:
    from exegesis_engine.api.patch_results import PatchResolution
    from exegesis_engine.patches.patch_model import PatchProposal


def build_patch_resolution_audit(
    *,
    action: str,
    patch: PatchProposal,
    resolution: PatchResolution,
    resolution_manifest: dict[str, object],
    resolution_actor: str,
    doc_id: str | None,
    stats_metadata: dict[str, object],
    request_id: str | None,
) -> dict[str, object]:
    """Project an admitted decision and request into the redacted audit payload."""
    decision = resolution.decision
    trusted_resolution_meta = dict(resolution.metadata)
    untrusted_res_meta = patch_resolution_untrusted_metadata(trusted_resolution_meta)
    decision_identity: dict[str, object] = {
        "action": action,
        "patch_id": patch.patch_id,
        "decision": decision,
        "outcome": decision,
        "resolution_actor": resolution_actor,
        "actor": resolution_actor,
        "document_id": doc_id,
        "target_document_id": patch.target_document_id,
    }
    resolve_audit: dict[str, object] = {
        **untrusted_res_meta,
        **dict(resolution_manifest),
        **decision_identity,
    }
    # The resolution metadata was constructed above only after caller- and
    # proposal-supplied values passed through the protected-key filter. Put
    # those canonical fields back at the audit boundary; filtering the whole
    # mapping here would also discard our own ranges, fingerprints, reason,
    # and decision record. The decision's own identity is set last so no
    # restored field can replace it.
    for key in _PATCH_RESOLUTION_PROTECTED_METADATA_KEYS:
        if key in trusted_resolution_meta:
            resolve_audit[key] = trusted_resolution_meta[key]
    resolve_audit.update(decision_identity)
    if "resulting_version_id" in resolution.metadata:
        resolve_audit["resulting_version_id"] = resolution.metadata["resulting_version_id"]
    if request_id:
        resolve_audit["request_id"] = request_id
    else:
        resolve_audit.pop("request_id", None)
    resolve_audit.update(stats_metadata)
    reason_value = resolve_audit.pop("reason", None)
    if isinstance(reason_value, str):
        resolve_audit.update(text_provenance(reason_value, prefix="decision_reason"))
    manifest_metadata = resolve_audit.get("metadata")
    if isinstance(manifest_metadata, dict):
        manifest_metadata = patch_resolution_untrusted_metadata(manifest_metadata)
        resolve_audit["metadata"] = manifest_metadata
        manifest_reason = manifest_metadata.pop("reason", None)
        if isinstance(manifest_reason, str):
            manifest_metadata.update(text_provenance(manifest_reason, prefix="decision_reason"))
    return redact_audit_metadata(resolve_audit)
