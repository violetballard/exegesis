"""Resolve editor Save and patch targets within one authenticated project opening."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, NamedTuple

from exegesis_engine.api.app_service_support import _is_revision_target_range
from exegesis_engine.api.audit_metadata import sha256_text
from exegesis_engine.api.mutation_checkpoint import _read_connection
from exegesis_engine.api.patch_results import StalePatchPreviewError
from exegesis_engine.state.models import DocumentSelection
from exegesis_engine.storage._document_lookup import DocumentSelector
from exegesis_engine.workflow.executor.executor import (
    _PrerequisiteSavePending,
    _is_confirmed_interactive_patch_apply,
    _owns_background_patch_publication,
    is_trusted_confirmation_source,
)

if TYPE_CHECKING:
    from exegesis_engine.patches.patch_model import PatchProposal
    from exegesis_engine.state.models import DocumentSnapshot
    from exegesis_engine.storage.project_store import ProjectStore
    from exegesis_engine.storage.sqlite_store import TrustStoreDB
    from exegesis_engine.workflow.executor.executor import AppActionRequest


class SavedPatchTarget(NamedTuple):
    document_id: str
    label: str
    version_id: str
    content: str
    result_content: str


class RevisionTarget(NamedTuple):
    document_id: str
    label: str | None
    version_id: str | None
    selection: DocumentSelection
    uses_editor: bool


def named_save_target_matches(
    opening: ProjectStore,
    *,
    requested_id: str,
    editor_document_id: str | None,
    editor_version_id: str | None,
) -> bool:
    """Bind a named Save to its exact write destination and editor version in one image."""
    if editor_document_id is None or editor_version_id is None:
        return False
    with opening._document_lookup() as lookup:
        target_id = lookup.current_document_id(requested_id)
        if lookup.active_label(target_id) is None:
            return False
        label = opening._get_canonical_label(editor_document_id, conn=lookup.conn)
        write_id, _, _ = lookup.resolve_write_target(editor_document_id, label=label, metadata={})
        return write_id == target_id and opening.db.document_version_exists(
            editor_version_id, document_id=target_id, exact=True,
        )


def read_active_editor_owner(
    opening: ProjectStore | None, document_id: str | None, version_id: str | None,
) -> str | None:
    """Return the active label's canonical owner if it still owns the editor's version."""
    db = getattr(opening, "db", None)
    if document_id is None or version_id is None or opening is None or db is None:
        return document_id
    with opening._document_lookup() as lookup:
        owner = lookup.current_document_id(document_id)
        if lookup.active_label(owner) is not None and db.document_version_exists(
            version_id, document_id=owner, exact=True,
        ):
            return owner
    return None


def patch_targets_editor(
    opening: ProjectStore | None,
    *,
    patch_document_id: str,
    editor_document_id: str | None,
    editor_version_id: str | None,
    resolve_document_id: Callable[[str], str | None],
) -> bool:
    """Match the editor and proposal using their ownership in the same opening."""
    db = getattr(opening, "db", None)
    if db is None or editor_version_id is None:
        return editor_document_id == patch_document_id
    with _read_connection(db):
        active_id = read_active_editor_owner(opening, editor_document_id, editor_version_id)
        return active_id is not None and active_id == resolve_document_id(patch_document_id)


def admit_foreground_patch_target(
    opening: ProjectStore | None,
    patch: PatchProposal,
    *,
    proposal_target_id: str | None,
    editor_document_id: str | None,
    editor_version_id: str | None,
    resolve_document_id: Callable[[str], str | None],
) -> None:
    """Refuse a different editor or changed stored target before inspecting the preview."""
    if not patch_targets_editor(
        opening,
        patch_document_id=patch.target_document_id,
        editor_document_id=editor_document_id,
        editor_version_id=editor_version_id,
        resolve_document_id=resolve_document_id,
    ):
        raise ValueError("patch target document is not the current document")
    if proposal_target_id != patch.target_document_id and proposal_target_id != resolve_document_id(
        patch.target_document_id,
    ):
        raise ValueError("The stored proposal target has changed.")


def require_fresh_foreground_patch_preview(
    patch_id: str,
    preview: Mapping[str, object],
    *,
    editor_document_id: str | None,
    editor_content: str,
    editor_version_id: str | None,
    record_stale_attempt: Callable[[str], object] | None,
) -> None:
    """Check the reviewed foreground snapshot at the route's freshness boundary."""
    content_sha256 = sha256_text(editor_content)
    if (
        preview.get("preview_document_id") == editor_document_id
        and preview.get("preview_document_content_sha256") == content_sha256
        and preview.get("preview_document_version_id") == editor_version_id
    ):
        return
    if record_stale_attempt is not None:
        # Resolve records a real text mismatch before the stale-preview refusal.
        record_stale_attempt(editor_content)
    raise StalePatchPreviewError(
        f"Accepted patch decision requires a fresh preview of the current document state: patch {patch_id!r}"
    )


def read_pending_stored_patch(db: TrustStoreDB | None, patch: PatchProposal) -> dict[str, Any] | None:
    """Return the proposal if its stored status and range still match."""
    proposal_id = patch.metadata.get("proposal_id")
    if db is None or not proposal_id:
        return None
    stored = db.get_proposal(proposal_id)
    if stored is None or stored["status"] != "pending":
        raise ValueError("The stored proposal is no longer pending.")
    if (stored["affected_start_char"], stored["affected_end_char"]) != patch.target_range:
        raise ValueError("The stored proposal range has changed.")
    return stored


def read_saved_document_head(opening: ProjectStore | None, document_id: str) -> tuple[str, str, str]:
    """Read the exact live document's label, saved head and content in one snapshot."""
    db = getattr(opening, "db", None)
    if opening is None or db is None:
        raise RuntimeError("An open encrypted project store is required for reading an exact saved document")
    with opening._document_lookup() as lookup:
        _, label = lookup.resolve_active_selection(DocumentSelector(document_id, exact_id=True))
        history = db.get_exact_document_history(document_id, limit=1, include_content=False)
        if history and (version := db.get_document_version(history[0]["version_id"])):
            return label, version["version_id"], version["content"]
    raise ValueError("The document has no saved version.")


def read_revision_target(
    opening: ProjectStore | None, editor: DocumentSnapshot, *,
    document_id: str | None, target_range: tuple[int, int] | list[int] | None,
) -> RevisionTarget:
    """Resolve the revision's editor ownership and explicit saved head from one opening."""
    db = getattr(opening, "db", None)
    # An explicit target needs both ownership checks to agree on one saved image.
    with _read_connection(db) if document_id is not None and db is not None else nullcontext():
        editor_id = read_active_editor_owner(opening, editor.current_document_id, editor.last_saved_version_id)
        if document_id is None:
            if editor_id is None:
                raise ValueError("The revision target is no longer the active saved document.")
            if editor.current_selection is None:
                raise RuntimeError("Document selection is required before revising")
            return RevisionTarget(
                editor_id, editor.current_document_id, editor.last_saved_version_id, editor.current_selection, True,
            )
        label, version_id, content = read_saved_document_head(opening, document_id)
    if not _is_revision_target_range(target_range):
        raise TypeError("target_range must contain two integers")
    start, end = target_range
    uses_editor = editor_id == document_id
    if uses_editor:
        if editor.last_saved_version_id != version_id:
            raise ValueError("The editor's saved revision target has changed.")
        content = editor.current_document_content
    if not 0 <= start <= end <= len(content):
        raise ValueError("Invalid document selection range")
    selection = DocumentSelection(start=start, end=end, selected_text=content[start:end])
    return RevisionTarget(document_id, label, version_id, selection, uses_editor)


def read_saved_patch_target(
    opening: ProjectStore | None,
    patch: PatchProposal,
    *,
    resolve_document_id: Callable[[str], str | None],
    preview_content: Callable[[str, PatchProposal], str | None],
) -> SavedPatchTarget | None:
    """Bind the pending proposal and current saved head before computing its preview."""
    db = getattr(opening, "db", None)
    if db is None:
        return None
    with _read_connection(db):
        try:
            stored = read_pending_stored_patch(db, patch)
            if (
                stored is None
                or stored.get("proposed_content") != patch.proposed_text
                or stored["document_id"] != resolve_document_id(patch.target_document_id)
            ):
                return None
            owner = stored["document_id"]
            label, version, content = read_saved_document_head(opening, owner)
        except (ValueError, FileNotFoundError):
            return None
        if version != stored["base_version_id"]:
            return None
        result = preview_content(content, patch)
        return SavedPatchTarget(owner, label, version, content, result) if result is not None else None


def patch_save_confirmation_channel(
    request: AppActionRequest | None, *, trace: Mapping[str, object], action: str, patch_id: str,
) -> str:
    """Require Save consent from the matching confirmed patch action."""
    if (
        request is None
        or request.confirmed is not True
        or request.action_id != action
        or request.payload.get("patch_id") != patch_id
        or request.payload.get("persist") is not True
        or trace.get("action_id") != action
        or trace.get("request_id") != request.request_id
        or trace.get("source") != request.source
    ):
        raise _PrerequisiteSavePending()
    channel = request.payload.get("confirmation_source")
    if channel is None:
        channel = request.source
    if not isinstance(channel, str) or not is_trusted_confirmation_source(channel):
        raise _PrerequisiteSavePending()
    return channel


def admit_saved_patch_decision(
    opening: ProjectStore | None,
    patch: PatchProposal,
    *,
    action: str,
    patch_id: str,
    request: AppActionRequest | None,
    trace: Mapping[str, object],
    read_reviewed_preview: Callable[[str, bool], Mapping[str, Any]],
    resolve_document_id: Callable[[str | None], str | None],
    preview_content: Callable[[str, PatchProposal], str | None],
) -> SavedPatchTarget | None:
    """Bind a registered decision in its authenticated write scope to the reviewed saved head."""
    if not _owns_background_patch_publication(request, getattr(opening, "db", None), action=action, patch_id=patch_id):
        return None
    patch_save_confirmation_channel(request, trace=trace, action=action, patch_id=patch_id)
    preview = read_reviewed_preview(patch.patch_id, _is_confirmed_interactive_patch_apply(request))
    target = read_saved_patch_target(
        opening, patch, resolve_document_id=resolve_document_id, preview_content=preview_content,
    )
    reviewed_owner = preview.get("preview_document_id")
    if preview.get("status") == "ready_to_apply":
        reviewed_owner = resolve_document_id(reviewed_owner)
    if (
        target is None or target.result_content == target.content
        or reviewed_owner != target.document_id
        or preview.get("preview_document_version_id") != target.version_id
        or preview.get("preview_document_content_sha256") != sha256_text(target.content)
    ):
        raise StalePatchPreviewError("Accepted patch decision requires a fresh preview of its saved target.")
    return target
