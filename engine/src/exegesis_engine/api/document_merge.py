"""Document merge of the application service.

``ExegesisAppService._merge_document_internal`` resolves the open project's
session (the admitted opening when one is passed, otherwise the service's
project store) and delegates here, so callers, the merge handler and tests
reach the merge on the service as before. Every helper the merge needs is
still called through the service object.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from exegesis_engine.api.app_service import ExegesisAppService
    from exegesis_engine.storage.project_store import ProjectStore


def merge_document(
    service: ExegesisAppService,
    session: ProjectStore | None,
    document_id: str,
    content: str,
    *,
    parent_version_ids: list[str],
    causal_parent_event_ids: list[str] | None = None,
    merge_policy: str = "three_way_merge",
    merge_policy_version: str = "1.0",
    decision_maker: str | None = None,
    decisions: dict[str, Any] | list[Any] | None = None,
    model_run_id: str | None = None,
    producing_model_id: str | None = None,
    producing_provider: str | None = None,
    producing_runtime: str | None = None,
    instruction_message_id: str | None = None,
    confirm: bool = False,
    metadata: dict[str, Any] | None = None,
    initiator: str | None = None,
    opening: ProjectStore | None = None,
) -> dict[str, Any]:
    """Merge concurrent versions of a document into a durable unified head in ``session``."""
    if not confirm:
        raise ValueError("Confirmation required to commit document merge")
    if not isinstance(document_id, str) or not document_id.strip():
        raise ValueError("document_id must be a non-empty string")
    if not isinstance(content, str):
        raise TypeError("merged content must be a string")
    if not isinstance(parent_version_ids, (list, tuple)) or len(parent_version_ids) < 2:
        raise ValueError("Merge requires at least two parent version IDs")
    p_vers = [str(v).strip() for v in parent_version_ids if str(v).strip()]
    if len(set(p_vers)) < 2:
        raise ValueError("Merge requires at least two distinct parent versions")
    store = session
    db = service._require_trust_db("merge") if opening is None else opening.db

    canonical_merge_target = service._canonical_document_id(document_id, opening=opening)
    current_active_doc = service.state.document.current_document_id

    pending_mutation = service._pending_document_mutation_metadata
    has_pending_mutation = (
        pending_mutation is not None
        and (
            pending_mutation.document_id is None
            or service._document_identities_match(
                pending_mutation.document_id, canonical_merge_target, opening=opening,
            )
        )
    )
    has_unpersisted_patch = any(
        service._document_identities_match(
            getattr(patch, "target_document_id", None) or current_active_doc or document_id,
            canonical_merge_target,
            opening=opening,
        )
        for patch, _resolution in service._unpersisted_applied_patches
    )
    has_dirty_doc = (
        service._document_identities_match(current_active_doc, canonical_merge_target, opening=opening)
        and service.state.document.dirty
    )
    if has_pending_mutation or has_unpersisted_patch or has_dirty_doc:
        raise RuntimeError(
            "Cannot merge document with unresolved deferred mutations; save or discard them first"
        )

    resolution_actor = service.resolve_execution_principal(decision_maker or service.execution_principal)
    # Who asked for the merge, kept apart from who decided it: the named
    # initiator, else the decision maker (an accepted proposal with no
    # initiator of its own is recorded the same way).
    initiated_by = service.resolve_execution_principal(initiator) if initiator else resolution_actor
    is_model_assisted = bool(producing_model_id or model_run_id)

    meta_merge: dict[str, Any] = {
        "operation": "merge",
        "merge_policy": str(merge_policy).strip(),
        "merge_policy_version": str(merge_policy_version).strip(),
        "parent_version_ids": p_vers,
        "decision_maker": resolution_actor,
        "decision_actor": resolution_actor,
        "initiated_by": initiated_by,
    }
    if causal_parent_event_ids:
        meta_merge["causal_parent_event_ids"] = [str(e).strip() for e in causal_parent_event_ids if str(e).strip()]
    else:
        resolved_parent_events: list[str] = []
        for pv in p_vers:
            ev = service.get_mutation_authorship_evidence(pv, opening=opening)
            if ev and ev.get("event_id"):
                resolved_parent_events.append(str(ev["event_id"]).strip())
        if resolved_parent_events:
            meta_merge["causal_parent_event_ids"] = resolved_parent_events
    if decisions is not None:
        meta_merge["decisions"] = decisions

    # Who produced the merged text. These keys are set once, after the
    # commit identity (which names a human origin of its own) and before
    # the caller's metadata, which can add keys but never replace them.
    origin: dict[str, Any]
    if is_model_assisted:
        if not model_run_id:
            raise ValueError("model-assisted merge requires model_run_id")
        clean_run_id, run, evidence = service._merge_producing_run(model_run_id, opening=opening)

        trusted_model_id = str(run.get("model_id") or "").strip()
        if not trusted_model_id:
            raise ValueError(f"producing model run {clean_run_id!r} is missing model identity")
        if producing_model_id is not None:
            clean_prod_model = str(producing_model_id).strip()
            if clean_prod_model and clean_prod_model != trusted_model_id:
                raise ValueError(
                    f"producing_model_id {producing_model_id!r} conflicts with producing run model_id {trusted_model_id!r}"
                )

        trusted_inst_id = run.get("instruction_message_id")
        if instruction_message_id is not None:
            can_inst = service._canonical_model_instruction_id(str(instruction_message_id))
            if trusted_inst_id and can_inst != service._canonical_model_instruction_id(str(trusted_inst_id)):
                raise ValueError(
                    f"instruction_message_id {instruction_message_id!r} conflicts with producing run instruction_message_id {trusted_inst_id!r}"
                )

        for field, claimed in (("provider", producing_provider), ("runtime", producing_runtime)):
            if claimed is not None:
                service._check_merge_producer_claim(f"producing_{field}", claimed, field, evidence[field])
        service._validate_merge_metadata_attribution(metadata, clean_run_id, opening=opening)

        origin = {
            "origin_actor_kind": "model",
            "content_origin_actor": "model",
            "model_run_id": clean_run_id,
            "producing_model_id": trusted_model_id,
            "model_id": trusted_model_id,
        }
        if trusted_inst_id:
            origin["instruction_message_id"] = service._canonical_model_instruction_id(str(trusted_inst_id))
        for field in ("provider", "runtime"):
            if evidence[field]:
                origin[f"producing_{field}"] = evidence[field]
    else:
        if producing_provider or producing_runtime:
            raise ValueError("producing_provider and producing_runtime require a model-assisted merge")
        service._validate_merge_metadata_attribution(metadata, None, opening=opening)
        origin = {"origin_actor_kind": "human", "content_origin_actor": "human"}

    human_commit = db.local_human_mutation_metadata()
    meta_merge.update(human_commit)
    meta_merge["committed_by"] = human_commit["author_principal_id"]
    meta_merge.update(origin)
    meta_merge["actor_kind"] = "human"
    if isinstance(metadata, dict):
        for k, v in metadata.items():
            meta_merge.setdefault(k, v)
    if not is_model_assisted:
        for key in ("producing_provider", "producing_runtime", "producing_model_id", "model_run_id"):
            meta_merge.pop(key, None)

    with service._capture_document_mutation(
        "document.written", project_db=opening.db if opening is not None else None,
    ) as receipt:
        store.write_document(document_id, content, metadata=meta_merge)
    event_id = receipt.get("event_id")
    if not event_id:
        raise RuntimeError("Merge did not return a canonical mutation receipt")
    stored_receipt = db.get_audit_event_payload(event_id)
    if stored_receipt is None:
        raise RuntimeError("Merge mutation receipt is missing from the trust store")
    _receipt_event_id, merge_payload = stored_receipt
    resulting_version_id = merge_payload["resulting_version_id"]
    service._register_document_version_with_active_checkpoints(resulting_version_id)

    if service._document_identities_match(
        service.state.document.current_document_id, canonical_merge_target, opening=opening,
    ):
        service.state.document.current_document_content = content
        service.state.document.dirty = False
        service.state.document.last_saved_version_id = resulting_version_id
        service.state.document.current_selection = None
    # As a save does, so a search finds the merged text and not the text
    # the merge replaced. The id is the one the merge wrote under, which
    # is also the one the merge's checkpoint captured the index state of,
    # so a rolled-back merge restores the index too.
    service._index_written_document_text(document_id, content)

    service._record_document_observation_event(
        "document.merged",
        {
            "document_id": document_id,
            "resulting_version_id": resulting_version_id,
            "parent_version_ids": p_vers,
            "merge_policy": merge_policy,
            "decision_maker": resolution_actor,
        },
        canonical_event_type="document.written",
        canonical_mutation=receipt,
    )

    return {
        "document_id": document_id,
        "version_id": resulting_version_id,
        "resulting_version_id": resulting_version_id,
        "event_id": event_id,
        "parent_version_ids": p_vers,
        "causal_parent_event_ids": merge_payload.get("causal_parent_event_ids", []),
        "merge_policy": merge_policy,
        "merge_policy_version": merge_policy_version,
        "decision_maker": resolution_actor,
        "decisions": decisions,
        "author_principal_id": meta_merge.get("author_principal_id"),
        "device_instance_id": meta_merge.get("device_instance_id"),
        "device_signature": merge_payload.get("device_signature"),
        "model_run_id": meta_merge.get("model_run_id"),
        "producing_model_id": meta_merge.get("producing_model_id"),
        "producing_provider": merge_payload.get("producing_provider") or meta_merge.get("producing_provider"),
        "producing_runtime": merge_payload.get("producing_runtime") or meta_merge.get("producing_runtime"),
    }
