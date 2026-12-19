"""Publish patch versions and decisions within the application's transaction."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from exegesis_engine.api.patch_results import PatchDecision
    from exegesis_engine.api.patch_targets import SavedPatchTarget
    from exegesis_engine.patches.patch_model import PatchProposal
    from exegesis_engine.state.models import DocumentState
    from exegesis_engine.storage.project_store import ProjectStore
    from exegesis_engine.storage.sqlite_store import TrustStoreDB


class SavedPatchPublication(NamedTuple):
    document_id: str
    version_id: str
    receipt: dict[str, Any]


class AcceptedEditorSave(NamedTuple):
    patch: PatchProposal
    version_id: str | None
    rebased_proposal_id: str | None


def _version_holds_editor_text(opening: ProjectStore | None, version_id: str, editor_content: str) -> bool:
    if opening is None:
        return True
    result = opening.db.get_document_version(str(version_id))
    return bool(result and result.get("content") == editor_content)


class _ConfirmedEditorSave(Protocol):
    def __call__(
        self, *, confirm: bool, confirmation_source: str, document_id: str | None,
    ) -> object: ...


def save_accepted_editor_patch(
    opening: ProjectStore | None,
    patch: PatchProposal,
    *,
    document_id: str | None,
    confirmation_source: str,
    save_document: _ConfirmedEditorSave,
    read_editor: Callable[[], DocumentState],
    read_pending_patch: Callable[[], PatchProposal],
) -> AcceptedEditorSave:
    """Run the confirmed registered Save and bind its result inside the caller's write transaction."""
    save_document(confirm=True, confirmation_source=confirmation_source, document_id=document_id)
    editor = read_editor()
    editor_version_id = editor.last_saved_version_id
    if not editor_version_id or not _version_holds_editor_text(
        opening, editor_version_id, editor.current_document_content or "",
    ):
        return AcceptedEditorSave(patch, None, None)
    proposal_id = read_pending_patch().metadata.get("proposal_id")
    if proposal_id and proposal_id != patch.metadata.get("proposal_id"):
        patch = replace(patch, metadata={**patch.metadata, "proposal_id": proposal_id})
        return AcceptedEditorSave(patch, str(editor_version_id), proposal_id)
    return AcceptedEditorSave(patch, str(editor_version_id), None)


def read_rejected_editor_version(
    opening: ProjectStore | None,
    patch: PatchProposal,
    *,
    editor_version_id: str | None,
    editor_content: str,
    editor_dirty: bool,
    verify_version_owner: Callable[[str, PatchProposal], str | None],
) -> str | None:
    """Read a clean editor version only when it holds the exact rejected target's saved text."""
    label = patch.target_document_id
    if opening is not None and getattr(opening, "db", None) is not None:
        with opening._document_lookup() as lookup:
            owner = lookup.exact_document_id_first(patch.target_document_id)
            active_label = lookup.active_label(owner)
            if active_label is None or lookup.current_document_id(active_label) != owner:
                raise FileNotFoundError("The patch target is no longer active.")
            label = active_label
    if editor_dirty:
        return None
    if editor_version_id is None and opening is not None and label:
        history = opening.db.get_document_history(label, limit=1)
        editor_version_id = str(history[0]["version_id"]) if history else None
    if editor_version_id and _version_holds_editor_text(opening, editor_version_id, editor_content):
        return verify_version_owner(editor_version_id, patch)
    return None


def bind_patch_result_version(patch: PatchProposal, version_id: str | None) -> PatchProposal:
    """Replace any preexisting claim with the version admitted by this transaction."""
    metadata = dict(patch.metadata)
    if version_id is None:
        metadata.pop("resulting_version_id", None)
    else:
        metadata["resulting_version_id"] = version_id
    return replace(patch, metadata=metadata)


class _ProposalDecisionWriter(Protocol):
    def __call__(
        self,
        *,
        proposal_id: str,
        decision: PatchDecision,
        decision_actor: str,
        decision_reason: str | None,
        resulting_version_id: str | None,
        metadata: dict[str, Any] | None,
    ) -> dict[str, Any]: ...


def model_storage_metadata(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Model-origin text is committed by a person: the store's actor is human."""
    if isinstance(metadata, dict) and (
        metadata.get("content_origin_actor") == "model" or metadata.get("origin_actor_kind") == "model"
    ):
        metadata = dict(metadata)
        metadata["origin_actor_kind"] = "human"
        metadata["actor_kind"] = "human"
        metadata["content_origin_actor"] = "model"
    return metadata


def write_saved_patch_version(
    db: TrustStoreDB,
    target: SavedPatchTarget,
    mutation_metadata: dict[str, Any],
    *,
    capture_write: AbstractContextManager[dict[str, Any]],
) -> SavedPatchPublication:
    """Write and verify the exact owner and signed version inside the caller's transaction."""
    with capture_write as receipt:
        owner, version = db.write_document_with_identity(
            target.document_id,
            target.result_content,
            label=target.label,
            metadata=model_storage_metadata(mutation_metadata),
        )
    event_id = receipt.get("event_id")
    written = db.get_audit_event_payload(event_id) if isinstance(event_id, str) else None
    if (
        owner != target.document_id or version == target.version_id
        or receipt.get("document_id") != owner or receipt.get("event_type") != "document.written"
        or written is None or written[1].get("resulting_version_id") != version
    ):
        raise RuntimeError("Patch write did not publish its verified target.")
    return SavedPatchPublication(owner, version, receipt)


def publish_pending_patch_decision(
    db: TrustStoreDB,
    proposal_id: str,
    *,
    decision: PatchDecision,
    decision_actor: str,
    reason: str | None,
    resulting_version_id: str | None,
    metadata: dict[str, Any] | None,
    write_decision: _ProposalDecisionWriter,
) -> bool:
    """Write only a pending proposal, using the caller's audit and checkpoint writer."""
    proposal = db.get_proposal(proposal_id)
    if proposal is None or proposal.get("status") != "pending":
        return False
    write_decision(
        proposal_id=proposal_id,
        decision=decision,
        decision_actor=decision_actor,
        decision_reason=reason,
        resulting_version_id=resulting_version_id,
        metadata=metadata,
    )
    return True


def publish_patch_resolution_decision(
    db: TrustStoreDB,
    patch: PatchProposal,
    *,
    decision: PatchDecision,
    resolution_actor: str,
    reason: str | None,
    metadata: dict[str, Any],
    write_decision: _ProposalDecisionWriter,
) -> bool | None:
    """Close a durable resolution, or return None when there is no decision to write."""
    proposal_id = str(patch.metadata.get("proposal_id") or patch.patch_id)
    version_id = None
    if decision == "accepted":
        # An in-memory acceptance remains pending until its linked version is written.
        candidate = patch.metadata.get("resulting_version_id")
        if isinstance(candidate, str) and candidate.strip():
            version_id = candidate
    if not proposal_id or (decision != "rejected" and version_id is None):
        return None
    return publish_pending_patch_decision(
        db,
        proposal_id,
        decision=decision,
        decision_actor=resolution_actor or "human",
        reason=reason,
        resulting_version_id=version_id,
        metadata=metadata or None,
        write_decision=write_decision,
    )
