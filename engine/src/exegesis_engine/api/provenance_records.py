"""The provenance records and checks the application service offers.

Model runs, proposals and their decisions are recorded in the project's trust
store, and the store verifies their links, the signatures of committed
mutations and each document's causal history. The service builds the
provenance record of each plan, draft, revision, preview and patch decision
from the action's request, its output and the bound model request.
``ExegesisAppService`` takes these methods from ``ProvenanceRecordsMixin``
and ``WorkflowProvenanceMixin`` under their existing names, so its callers
and tests reach them on the service as before.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, TypedDict, Unpack

from exegesis_engine.api import audit_metadata as _audit_metadata
from exegesis_engine.api.app_service_support import (
    _CALLER_INSTRUCTION_TEXT_KEYS,
    _VERSION_LINK_COPIED_KEYS,
    _VERSION_LINK_TARGET_KEYS,
)
from exegesis_engine.api.audit_metadata import (
    _HASHES_AND_COUNTS_ONLY,
    _KNOWN_CARD_TYPES_SET,
    short_text_fingerprint as _short_text_fingerprint,
)
from exegesis_engine.api.mutation_checkpoint import _current_request_id_var
from exegesis_engine.api.mutation_lock import holding_mutation_lock as _holding_mutation_lock
from exegesis_engine.api.patch_results import PatchDecision, PatchResolution
from exegesis_engine.audit.payload_sanitizer import (
    is_safe_canonical_identifier,
    is_sensitive_key,
    payload_fingerprint,
    sanitize_untrusted_identifier,
)
from exegesis_engine.patches.patch_model import PatchProposal
from exegesis_engine.services.policy_gate import declared_adapter_url
from exegesis_engine.state.models import BasketItem, ReadOnlyMetadata, WorkflowCard
from exegesis_engine.storage.sqlite_store import TrustStoreDB

if TYPE_CHECKING:
    from exegesis_engine.api.app_service_support import _BasketCardRequest
    from exegesis_engine.storage.project_store import ProjectStore


class ProvenanceRecordsMixin:
    """Record and verify a project's model runs, proposals and mutation evidence.

    The three writers take the host's mutation lock and register what they
    write with the active checkpoints. With no project store open a read
    answers the empty value of its return type, which never reads as
    verified, and a write is refused (``_open_trust_db`` and
    ``_require_trust_db``).

    The host class supplies what these methods read: ``_open_trust_db``,
    ``_require_trust_db``, ``_canonical_model_instruction_id``,
    ``_canonical_document_id``, ``_patch_service``, the checkpoint relays
    ``_register_model_run_with_active_checkpoints``,
    ``_register_proposal_with_active_checkpoints`` and
    ``_register_proposal_mutation_with_active_checkpoints``, and
    ``_mutation_lock``.
    """

    @_holding_mutation_lock
    def record_model_run(
        self,
        model_run_id: str,
        model_id: str,
        *,
        instruction_message_id: str | None = None,
        session_id: str | None = None,
        instruction_hash: str | None = None,
        output_text: str | None = None,
        output_hash: str | None = None,
        metadata: dict[str, Any] | None = None,
        source: str | None = None,
        opening: ProjectStore | None = None,
    ) -> dict[str, Any]:
        """Record a producing run within the action that called the model.

        A registered action passes its opening, and the run is written there.
        """
        fields = {
            "model_run_id": model_run_id,
            "model_id": model_id,
            "instruction_message_id": instruction_message_id,
            "session_id": session_id,
            "instruction_hash": instruction_hash,
            "output_text": output_text,
            "output_hash": output_hash,
            "metadata": metadata,
        }
        if opening is not None:
            return self._persist_model_run(**fields, opening=opening)
        if self._action_trace_stack_var.get() or self._operation_active_checkpoints():
            return self._persist_model_run(**fields)
        self._require_trust_db()
        return self._execute_action("record_model_run", fields, "record", source=source)

    def _persist_model_run(
        self,
        model_run_id: str,
        model_id: str,
        *,
        instruction_message_id: str | None = None,
        session_id: str | None = None,
        instruction_hash: str | None = None,
        output_text: str | None = None,
        output_hash: str | None = None,
        metadata: dict[str, Any] | None = None,
        opening: ProjectStore | None = None,
    ) -> dict[str, Any]:
        """Record an immutable model producing run identity backed by instruction provenance."""
        db = opening.db if opening is not None else self._require_trust_db()
        if instruction_message_id is not None:
            instruction_message_id = self._canonical_model_instruction_id(instruction_message_id)
        checkpoints = self._operation_active_checkpoints()
        normalized_id = model_run_id.strip() if isinstance(model_run_id, str) else ""
        before = db.get_model_run(normalized_id) if checkpoints and normalized_id else None

        res = db.record_model_run(
            model_run_id=model_run_id,
            model_id=model_id,
            instruction_message_id=instruction_message_id,
            session_id=session_id,
            instruction_hash=instruction_hash,
            output_text=output_text,
            output_hash=output_hash,
            metadata=metadata,
            request_id=_current_request_id_var.get(),
            capture_audit_event_id=self._capture_provenance_audit_event_id,
        )
        self._register_model_run_with_active_checkpoints(res["model_run_id"])
        if before is not None:
            for checkpoint in checkpoints:
                checkpoint.register_model_run_output(before, res)
        return res

    def get_model_run(self, model_run_id: str) -> dict[str, Any] | None:
        """Fetch a model producing run record by ID."""
        db = self._open_trust_db()
        if db is None:
            return None
        return db.get_model_run(model_run_id)

    def verify_model_run_link(self, model_run_id: str) -> bool:
        """Verify that a model producing run exists and links to a valid active instruction message."""
        db = self._open_trust_db()
        if db is None:
            return False
        return db.verify_model_run_link(model_run_id)

    @_holding_mutation_lock
    def record_proposal(
        self,
        proposal_id: str,
        document_id: str,
        *,
        base_version_id: str | None = None,
        instruction_message_id: str | None = None,
        model_run_id: str | None = None,
        status: str = "pending",
        proposal_type: str = "patch",
        diff_text: str | None = None,
        proposed_content: str | None = None,
        affected_start_char: int | None = None,
        affected_end_char: int | None = None,
        metadata: dict[str, Any] | None = None,
        source: str | None = None,
        opening: ProjectStore | None = None,
    ) -> dict[str, Any]:
        """Record a producing action's proposal or dispatch a standalone write.

        A registered action passes its opening, and the proposal is written there.
        """
        fields = {
            "proposal_id": proposal_id,
            "document_id": document_id,
            "base_version_id": base_version_id,
            "instruction_message_id": instruction_message_id,
            "model_run_id": model_run_id,
            "status": status,
            "proposal_type": proposal_type,
            "diff_text": diff_text,
            "proposed_content": proposed_content,
            "affected_start_char": affected_start_char,
            "affected_end_char": affected_end_char,
            "metadata": metadata,
        }
        if opening is not None:
            return self._persist_proposal(**fields, opening=opening)
        if self._action_trace_stack_var.get() or self._operation_active_checkpoints():
            return self._persist_proposal(**fields)
        self._require_trust_db()
        return self._execute_action("record_proposal", fields, "record", source=source)

    def _persist_proposal(
        self,
        proposal_id: str,
        document_id: str,
        *,
        base_version_id: str | None = None,
        instruction_message_id: str | None = None,
        model_run_id: str | None = None,
        status: str = "pending",
        proposal_type: str = "patch",
        diff_text: str | None = None,
        proposed_content: str | None = None,
        affected_start_char: int | None = None,
        affected_end_char: int | None = None,
        metadata: dict[str, Any] | None = None,
        opening: ProjectStore | None = None,
    ) -> dict[str, Any]:
        """Record an immutable proposal identity linked to instruction, producing run, and document."""
        db = opening.db if opening is not None else self._require_trust_db()
        if instruction_message_id is not None:
            instruction_message_id = self._canonical_model_instruction_id(instruction_message_id)
        res = db.record_proposal(
            proposal_id=proposal_id,
            document_id=document_id,
            base_version_id=base_version_id,
            instruction_message_id=instruction_message_id,
            model_run_id=model_run_id,
            status=status,
            proposal_type=proposal_type,
            diff_text=diff_text,
            proposed_content=proposed_content,
            affected_start_char=affected_start_char,
            affected_end_char=affected_end_char,
            metadata=metadata,
            request_id=_current_request_id_var.get(),
            capture_audit_event_id=self._capture_provenance_audit_event_id,
        )
        self._register_proposal_with_active_checkpoints(res["proposal_id"])
        return res

    @_holding_mutation_lock
    def record_proposal_decision(
        self,
        proposal_id: str,
        decision: str,
        *,
        decision_actor: str | None = "human",
        decision_reason: str | None = None,
        resulting_version_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Record a pending proposal's decision through the owning action."""
        fields = {
            "proposal_id": proposal_id,
            "decision": decision,
            "decision_actor": decision_actor,
            "decision_reason": decision_reason,
            "resulting_version_id": resulting_version_id,
            "metadata": metadata,
        }
        if self._action_trace_stack_var.get() or self._operation_active_checkpoints():
            return self._persist_proposal_decision(**fields)
        self._require_trust_db()
        return self._execute_action("record_proposal_decision", fields, "record", source=source)

    def _persist_proposal_decision(
        self,
        proposal_id: str,
        decision: str,
        *,
        decision_actor: str | None = "human",
        decision_reason: str | None = None,
        resulting_version_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        opening: ProjectStore | None = None,
    ) -> dict[str, Any]:
        """Record a human or system decision on a pending proposal."""
        db = opening.db if opening is not None else self._require_trust_db()
        decided_proposal = db.record_proposal_decision(
            proposal_id=proposal_id,
            decision=decision,
            decision_actor=decision_actor,
            decision_reason=decision_reason,
            resulting_version_id=resulting_version_id,
            metadata=metadata,
            request_id=_current_request_id_var.get(),
            capture_audit_event_id=self._capture_provenance_audit_event_id,
        )
        self._register_proposal_mutation_with_active_checkpoints(
            decided_proposal["proposal_id"],
            decided_proposal,
        )
        return decided_proposal

    def _capture_provenance_audit_event_id(self, event_id: str) -> None:
        for checkpoint in self._operation_active_checkpoints():
            checkpoint.captured_audit_event_ids.add(event_id)

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        """Fetch a durable proposal record by ID."""
        db = self._open_trust_db()
        if db is None:
            return None
        return db.get_proposal(proposal_id)

    def verify_proposal_link(self, proposal_id: str) -> bool:
        """Verify that a proposal links to an active producing run, instruction, and valid resulting version when accepted."""
        db = self._open_trust_db()
        if db is None:
            return False
        return db.verify_proposal_link(proposal_id)

    def verify_document_mutation_signature(self, event_id: str) -> bool:
        """Verify the tamper-evident cryptographic signature for a committed mutation event."""
        db = self._open_trust_db()
        if db is None:
            return False
        return db.verify_document_mutation_signature(event_id)

    def verify_causal_envelope(self, event_id: str) -> bool:
        """Verify the complete self-describing causal envelope for a mutation event."""
        db = self._open_trust_db()
        if db is None:
            return False
        return db.verify_causal_envelope(event_id)

    def get_document_causal_dag(self, document_id: str) -> dict[str, Any]:
        """Return the complete validated causal DAG for a document."""
        db = self._open_trust_db()
        if db is None:
            return {"is_valid": False, "heads": [], "anomalies": ["No active trust store"]}
        return db.get_document_causal_dag(document_id)

    def verify_document_causal_dag(self, document_id: str) -> bool:
        """Return whether the complete document mutation DAG is valid and cycle-free."""
        db = self._open_trust_db()
        if db is None:
            return False
        return db.verify_document_causal_dag(document_id)

    def get_mutation_authorship_evidence(
        self, event_id_or_version_id: str, *, opening: ProjectStore | None = None,
    ) -> dict[str, Any] | None:
        """Return verifiable authorship evidence for a mutation or version from one SQLite snapshot."""
        db = self._open_trust_db() if opening is None else opening.db
        if db is None:
            return None
        clean_id = str(event_id_or_version_id).strip()
        # Existing History and write transactions already pin the image.
        if isinstance(db, TrustStoreDB) and db.current_transaction_mode() is None:
            with db.store_transaction(readonly=True):
                return self._read_mutation_authorship_evidence(db, clean_id)
        return self._read_mutation_authorship_evidence(db, clean_id)

    @staticmethod
    def _read_mutation_authorship_evidence(db: Any, clean_id: str) -> dict[str, Any] | None:
        target_event_id: str | None = None
        target_payload: dict[str, Any] = {}
        requested_version: dict[str, Any] | None = None

        # 1. The id may name an audit event.
        found = db.get_audit_event_payload(clean_id)

        # 2. Otherwise it may name a version: its own recorded event first,
        # then the latest signed mutation that names it. Only the store's own
        # signed mutation can answer for a version; the application's
        # observations of the same write (document.saved, document.hand_edited,
        # patch.version_linked) name the version too, and come after it.
        if found is None:
            ver = db.get_document_version(clean_id)
            if ver:
                requested_version = ver
                ver_meta = ver.get("metadata") or {}
                cand_eid = ver_meta.get("event_id")
                if cand_eid:
                    found = db.get_audit_event_payload(str(cand_eid))
                if found is None:
                    found = db.get_latest_document_mutation_event_for_version(clean_id)
        if found is not None:
            target_event_id, target_payload = found

        if target_event_id is None:
            return None

        # A version's metadata is untrusted lookup material.  Do not let it
        # redirect a version query to an otherwise valid mutation for a
        # different version or document.
        if requested_version is not None:
            expected_document_id = requested_version.get("document_id")
            resulting_version_id = (
                target_payload.get("resulting_version_id")
                or target_payload.get("version_id")
            )
            if (
                resulting_version_id != clean_id
                or target_payload.get("document_id") != expected_document_id
            ):
                return None

        sig_valid = db.verify_document_mutation_signature(target_event_id)
        envelope_valid = db.verify_causal_envelope(target_event_id)

        ev_model_run_id = target_payload.get("model_run_id")

        # Signed attribution fields come directly and solely from the signed event payload.
        # Missing values remain None (unknown) so that signature validity is never asserted
        # over unsigned or later-altered records.
        raw_p = target_payload.get("producing_provider")
        signed_provider = str(raw_p).strip() if isinstance(raw_p, str) and raw_p.strip() else None
        raw_r = target_payload.get("producing_runtime")
        signed_runtime = str(raw_r).strip() if isinstance(raw_r, str) and raw_r.strip() else None
        raw_m = target_payload.get("producing_model_id") or target_payload.get("model_id")
        signed_model_id = str(raw_m).strip() if isinstance(raw_m, str) and raw_m.strip() else None

        reconstructed_attribution: dict[str, Any] | None = None
        if ev_model_run_id:
            m_run = db.get_model_run(str(ev_model_run_id))
            if m_run:
                m_meta = m_run.get("metadata") if isinstance(m_run.get("metadata"), dict) else {}
                trusted_p = m_meta.get("producing_provider") or m_meta.get("provider")
                trusted_r = m_meta.get("producing_runtime") or m_meta.get("runtime")
                raw_run_model = m_run.get("model_id")
                rec_prov = str(trusted_p).strip() if isinstance(trusted_p, str) and trusted_p.strip() else None
                rec_rt = str(trusted_r).strip() if isinstance(trusted_r, str) and trusted_r.strip() else None
                rec_model = str(raw_run_model).strip() if isinstance(raw_run_model, str) and raw_run_model.strip() else None

                provider_matches = (
                    (signed_provider is not None and signed_provider == rec_prov)
                    if rec_prov is not None
                    else (signed_provider is None)
                )
                runtime_matches = (
                    (signed_runtime is not None and signed_runtime == rec_rt)
                    if rec_rt is not None
                    else (signed_runtime is None)
                )
                model_matches = (
                    (signed_model_id is not None and signed_model_id == rec_model)
                    if rec_model is not None
                    else (signed_model_id is None)
                )
                is_signed_in_event = bool(provider_matches and runtime_matches and model_matches)

                reconstructed_attribution = {
                    "model_run_id": str(ev_model_run_id),
                    "producing_provider": rec_prov,
                    "producing_runtime": rec_rt,
                    "producing_model_id": rec_model,
                    "signed_in_event": is_signed_in_event,
                    "verified": bool(sig_valid and is_signed_in_event),
                }

        lifecycle: dict[str, Any] = {}
        # Display labels belong to the verified historical event, not today's document.
        if envelope_valid and target_payload.get("operation") == "rename":
            lifecycle = {"operation": "rename"}
            for key in ("original_label", "new_label"):
                value = target_payload.get(key)
                lifecycle[key] = value if isinstance(value, str) and value.strip() else None

        return {
            "event_id": target_event_id,
            **({"lifecycle": lifecycle} if lifecycle else {}),
            "version_id": target_payload.get("resulting_version_id") or target_payload.get("version_id"),
            "resulting_version_id": target_payload.get("resulting_version_id") or target_payload.get("version_id"),
            "document_id": target_payload.get("document_id"),
            "author_principal_id": target_payload.get("author_principal_id"),
            "device_instance_id": target_payload.get("device_instance_id"),
            "device_signature": target_payload.get("device_signature"),
            "device_signature_schema": target_payload.get("device_signature_schema"),
            "public_key_fingerprint": target_payload.get("public_key_fingerprint"),
            "signature_valid": sig_valid,
            "envelope_valid": envelope_valid,
            "system_authentication_valid": (
                envelope_valid and target_payload.get("actor_kind") == "system"
                and target_payload.get("origin_actor_kind") == "system"
            ),
            "initiator": target_payload.get("initiator") or target_payload.get("initiated_by"),
            "decision_maker": target_payload.get("decision_maker") or target_payload.get("decision_actor"),
            "model_run_id": ev_model_run_id,
            "producing_model_id": signed_model_id,
            "producing_provider": signed_provider,
            "producing_runtime": signed_runtime,
            "reconstructed_attribution": reconstructed_attribution,
            "instruction_message_id": target_payload.get("instruction_message_id"),
            "operation": target_payload.get("operation"),
            "parent_version_ids": target_payload.get("parent_version_ids", []),
            "causal_parent_event_ids": target_payload.get("causal_parent_event_ids", []),
            "merge_policy": target_payload.get("merge_policy"),
            "decisions": target_payload.get("decisions"),
        }


class _WorkflowRecordFields(TypedDict):
    metadata: dict[str, object] | None
    instruction_fields: dict[str, object]
    caller_run_id: str | None
    intended_target: object
    action_run_id: object
    source_run_id: object
    include_document_id: bool


class WorkflowProvenanceMixin:
    """Build the provenance record of a plan, draft, revision, preview or decision.

    A record keeps hashes, counts, sanitized identifiers and the bound
    instruction reference, never the text itself. ``_record_workflow_provenance``
    keeps the last record and the version link it implies and writes the record
    to the audit log.

    The host class supplies what these methods read: ``state``,
    ``_model_adapter``, ``_revise_service``, ``_last_context_assembly_policy``,
    ``_last_workflow_provenance``, ``_last_version_link``,
    ``_current_action_trace``, ``_record_audit_event``,
    ``_model_request_instruction_reference``, ``_patch_preview_text``,
    ``_stored_version_id``, and the audit-metadata helpers ``_text_provenance``,
    ``_stable_mapping_digest``, ``_sha256_text``, ``_redact_model_base_url``,
    ``_extract_canonical_source_run_id``, ``_resolve_intended_target`` and
    ``_patch_resolution_untrusted_metadata``. Workflow observations also use
    ``_last_patch_continuation_metadata``, ``_workflow_untrusted_metadata``,
    ``_record_workflow_action`` and ``_redact_audit_metadata``.
    """

    def _active_model_provenance(self) -> dict[str, object] | None:
        adapter = self._model_adapter or (
            getattr(self._revise_service, "model_adapter", None)
            if self._revise_service is not None
            else None
        )
        if adapter is not None:
            prov: dict[str, object] = {}
            if hasattr(adapter, "model_id") and adapter.model_id:
                sanitized_model = sanitize_untrusted_identifier(adapter.model_id, prefix="model")
                if sanitized_model is not None:
                    prov["model_id"] = sanitized_model
            if hasattr(adapter, "run_id") and adapter.run_id:
                sanitized_run = sanitize_untrusted_identifier(adapter.run_id, prefix="run")
                if sanitized_run is not None:
                    prov["run_id"] = sanitized_run
            adapter_url = declared_adapter_url(adapter)
            if adapter_url is not None:
                prov["model_base_url"] = self._redact_model_base_url(adapter_url)

            raw_provider = getattr(adapter, "provider", None) or getattr(adapter, "provider_kind", None) or getattr(adapter, "provider_id", None)
            if raw_provider:
                prov["provider"] = sanitize_untrusted_identifier(raw_provider, prefix="provider") or str(raw_provider)
            elif "model_base_url" in prov and isinstance(prov["model_base_url"], dict) and prov["model_base_url"].get("provider_kind") not in (None, "unknown"):
                prov["provider"] = prov["model_base_url"]["provider_kind"]
            elif getattr(adapter, "is_local", False):
                prov["provider"] = "local"
            else:
                prov["provider"] = "unknown"

            raw_runtime = getattr(adapter, "runtime", None) or getattr(adapter, "runtime_kind", None) or getattr(adapter, "runtime_id", None)
            if raw_runtime:
                prov["runtime"] = sanitize_untrusted_identifier(raw_runtime, prefix="runtime") or str(raw_runtime)
            elif getattr(adapter, "is_local", False):
                prov["runtime"] = "local_runtime"
            elif "model_base_url" in prov and isinstance(prov["model_base_url"], dict) and prov["model_base_url"].get("locality") not in (None, "unknown"):
                prov["runtime"] = prov["model_base_url"]["locality"]
            else:
                prov["runtime"] = "unknown"

            if prov:
                return prov

        # The page-index client the retrieval service may hold is not the model
        # that served a request, so no model details are inferred from it.
        return None

    def _build_model_request_envelope(
        self,
        *,
        action: str,
        source_run_id: str,
        model_details: dict[str, object],
        context_snippets: dict[str, list[str]] | None = None,
        context_items: list[BasketItem] | None = None,
        context_item_fields: dict[str, dict[str, object]] | None = None,
        request: dict[str, object] | None = None,
        intended_target: str | None = None,
        outcome: str | None = None,
        dispatched_model_request: tuple[str, dict[str, str]] | None = None,
    ) -> dict[str, object]:
        # The instruction fields all come from one bound reference, so the id
        # the record names is the message its event, session and hash
        # describe; neither a card's nor a proposal's own metadata replaces it.
        if dispatched_model_request is not None:
            # The action bound this request to its instruction before it
            # called the model. The record names that binding; binding again
            # here would write after the work is done, and under another
            # request id inside a nested action.
            req_id, instruction_reference = dispatched_model_request
        else:
            req_id = None
            if request and isinstance(request, dict):
                req_id = request.get("request_id")
            if not req_id:
                req_id = _current_request_id_var.get()
            if not req_id:
                req_id = str(uuid.uuid4())

            instruction_reference, _ = self._model_request_instruction_reference(
                action=action,
                request_id=str(req_id),
                request=request,
            )

        if context_item_fields is None:
            context_item_fields = self._context_reference_fields_by_item(
                context_items, context_snippets
            )
        context_refs: list[dict[str, object]] = []
        if context_items:
            for it in context_items:
                ref: dict[str, object] = {
                    "basket_item_id": it.id,
                    **context_item_fields[it.id],
                }
                if context_snippets and it.id in context_snippets:
                    ref.update(self._context_snippet_reference_fields(context_snippets[it.id]))
                context_refs.append(ref)
        elif context_snippets:
            for k, v in sorted(context_snippets.items()):
                ref = {
                    "basket_item_id": k,
                    **self._context_snippet_reference_fields(v),
                }
                ref.update(context_item_fields.get(k, {}))
                context_refs.append(ref)

        sanitized_source_run_id = sanitize_untrusted_identifier(source_run_id, prefix="run") or source_run_id
        raw_model_id = model_details.get("model_id")
        model_id_val = sanitize_untrusted_identifier(raw_model_id, prefix="model") if raw_model_id and raw_model_id != "unknown" else "unknown"
        raw_provider = model_details.get("provider")
        provider_val = sanitize_untrusted_identifier(raw_provider, prefix="provider") or str(raw_provider or "unknown")
        raw_runtime = model_details.get("runtime")
        runtime_val = sanitize_untrusted_identifier(raw_runtime, prefix="runtime") or str(raw_runtime or "unknown")

        raw_producing_model = model_details.get("producing_model_id")
        producing_model_id_val = sanitize_untrusted_identifier(raw_producing_model, prefix="model") if raw_producing_model and raw_producing_model != "unknown" else "unknown"
        raw_producing_provider = model_details.get("producing_provider")
        producing_provider_val = sanitize_untrusted_identifier(raw_producing_provider, prefix="provider") or str(raw_producing_provider or "unknown")
        raw_producing_runtime = model_details.get("producing_runtime")
        producing_runtime_val = sanitize_untrusted_identifier(raw_producing_runtime, prefix="runtime") or str(raw_producing_runtime or "unknown")

        canonical_summary: dict[str, object] = {
            "action": action,
            "run_id": sanitized_source_run_id,
            "request_id": str(req_id),
            "model_request_record_id": instruction_reference[
                "model_request_record_id"
            ],
            "model_id": model_id_val,
            "model_base_url": model_details.get("model_base_url", {}),
            "producing_model_id": producing_model_id_val,
            "producing_provider": producing_provider_val,
            "producing_runtime": producing_runtime_val,
            "provider": provider_val,
            "runtime": runtime_val,
            "context_reference_count": len(context_refs),
            "intended_target": intended_target or "",
            "instruction_message_id": instruction_reference[
                "instruction_message_id"
            ],
            "instruction_session_id": instruction_reference["instruction_session_id"],
            "instruction_message_version": instruction_reference[
                "instruction_message_version"
            ],
            "instruction_message_hash": instruction_reference[
                "instruction_message_hash"
            ],
        }
        if outcome is not None:
            canonical_summary["outcome"] = outcome
        if request and isinstance(request, dict):
            canonical_summary["request_digest"] = self._stable_mapping_digest(request)

        norm_json = json.dumps(canonical_summary, sort_keys=True, separators=(",", ":"))
        request_fingerprint = hashlib.sha256(norm_json.encode("utf-8")).hexdigest()

        sanitized_model_details = dict(model_details)
        sanitized_model_details["model_id"] = model_id_val
        sanitized_model_details["producing_model_id"] = producing_model_id_val
        sanitized_model_details["producing_provider"] = producing_provider_val
        sanitized_model_details["producing_runtime"] = producing_runtime_val
        sanitized_model_details["provider"] = provider_val
        sanitized_model_details["runtime"] = runtime_val

        env: dict[str, object] = {
            "run_id": sanitized_source_run_id,
            "request_id": str(req_id),
            "action": action,
            "provider_model": sanitized_model_details,
            "model_id": model_id_val,
            "model_base_url": model_details.get("model_base_url"),
            "producing_model_id": producing_model_id_val,
            "producing_provider": producing_provider_val,
            "producing_runtime": producing_runtime_val,
            "provider": provider_val,
            "runtime": runtime_val,
            "context_references": context_refs,
            "request_fingerprint": request_fingerprint,
            "redaction_policy": _HASHES_AND_COUNTS_ONLY,
            **instruction_reference,
        }
        if outcome is not None:
            env["outcome"] = outcome
        return env

    @staticmethod
    def _basket_payload_source_field(payload: dict[str, Any], key: str) -> object:
        """The payload's own value for ``key``, or else its source record's."""
        source_record = payload.get("doc_source_record")
        return payload.get(key) or (
            source_record.get(key) if isinstance(source_record, dict) else None
        )

    def _context_reference_fields_by_item(
        self,
        items: list[BasketItem] | None,
        snippets: dict[str, list[str]] | None,
        *,
        opening: ProjectStore | None = None,
    ) -> dict[str, dict[str, object]]:
        if items is None:
            items = [
                item for item in self.state.basket.items
                if snippets and item.id in snippets
                and not self._is_retrieval_promotion_item(item.id, item.payload)
            ]
        return {item.id: self._context_item_reference_fields(item, opening=opening) for item in items}

    def _context_source_reference(
        self, item: BasketItem, *, opening: ProjectStore | None = None,
    ) -> tuple[str | None, str | None]:
        """Identify the selected basket source from the open project's records.

        ``opening`` is the project opening a registered action admitted, read
        in place of the service's store.
        """
        db = self._open_trust_db() if opening is None else opening.db
        if db is None:
            return None, None
        payload = item.payload
        if self._is_retrieval_promotion_item(item.id, payload):
            # Context assembly supplied the authenticated capture. In particular,
            # a later document may now use the label stored with that capture.
            binding = self._promotion_source_version_binding(payload)
            if binding is not None:
                _, source_id, version_id = binding
                return source_id, version_id
            return None, None

        source_record = payload.get("doc_source_record")
        source = source_record if isinstance(source_record, dict) else {}
        claims = (
            payload.get("doc_id"), payload.get("source_document_id"),
            payload.get("document_id"), source.get("doc_id"),
        )
        document_ids = {
            self._canonical_document_id(claim, opening=opening)
            for claim in claims
            if isinstance(claim, str) and claim.strip()
        }
        if len(document_ids) != 1:
            return None, None
        document_id = document_ids.pop()
        if document_id is None:
            return None, None
        version_ids = {
            version.strip()
            for version in (payload.get("doc_version"), source.get("doc_version"))
            if isinstance(version, str) and version.strip()
        }
        if len(version_ids) > 1:
            return None, None
        if version_ids:
            version_id = version_ids.pop()
            if db.document_version_exists(version_id, document_id=document_id, exact=True):
                return document_id, version_id
        elif db.get_document_deletion_state(document_id) is not None:
            return document_id, None
        return None, None

    def _context_item_reference_fields(
        self, item: BasketItem, *, opening: ProjectStore | None = None,
    ) -> dict[str, object]:
        """What a model-request context reference says about one basket item."""
        fields: dict[str, object] = {"item_type": item.item_type}
        if isinstance(item.payload, dict):
            doc_id, doc_ver = self._context_source_reference(item, opening=opening)
            if doc_ver is not None:
                fields["doc_version"] = str(doc_ver)
            if doc_id is not None:
                fields["doc_id"] = doc_id
            title_hint = self._basket_payload_source_field(item.payload, "title_hint") or (
                item.label if item.label != item.id else None
            )
            if title_hint is not None:
                fields["title_hint_fingerprint"] = _short_text_fingerprint(str(title_hint))
        return fields

    @staticmethod
    def _context_snippet_reference_fields(snippets: list[str]) -> dict[str, object]:
        """What a model-request context reference says about an item's snippets."""
        return {
            "snippet_count": len(snippets),
            "snippet_hashes": [
                _short_text_fingerprint(s)
                for s in snippets
                if isinstance(s, str)
            ],
        }

    def _provenance_context_items(
        self,
        context_items: list[BasketItem] | None,
        metadata: dict[str, Any],
    ) -> list[BasketItem] | None:
        """Return the context items a card or proposal was built from.

        Given items win; otherwise the ids in ``basket_item_ids`` are matched to
        the basket by id or by fingerprint, and an id the basket no longer
        holds stands for a context item of that id. Only the captured items
        can supply the source of a retrieval promotion.
        """
        if context_items is not None:
            return list(context_items)
        basket_item_ids = metadata.get("basket_item_ids")
        if not isinstance(basket_item_ids, list):
            return None
        basket_items_by_id = {item.id: item for item in self.state.basket.items}
        basket_items_by_fp = {payload_fingerprint(item.id): item for item in self.state.basket.items}
        resolved_items: list[BasketItem] = []
        for bid in basket_item_ids:
            if isinstance(bid, str) and bid in basket_items_by_id:
                resolved_items.append(basket_items_by_id[bid])
            elif isinstance(bid, str) and bid in basket_items_by_fp:
                resolved_items.append(basket_items_by_fp[bid])
            elif isinstance(bid, dict) and bid.get("value_fingerprint") in basket_items_by_fp:
                resolved_items.append(basket_items_by_fp[bid["value_fingerprint"]])
            else:
                item_id = bid if isinstance(bid, str) else str(bid.get("value_fingerprint") or "unknown") if isinstance(bid, dict) else str(bid)
                resolved_items.append(BasketItem(id=item_id, item_type="context", label=item_id))
        return [
            replace(item, payload={})
            if self._is_retrieval_promotion_item(item.id, item.payload)
            else item
            for item in resolved_items
        ]

    @staticmethod
    def _recorded_model_dispatch_state(metadata: dict[str, Any]) -> tuple[bool, str]:
        """Return (model_dispatched, model_outcome) as the metadata records them."""
        raw_dispatched = metadata.get("model_dispatched")
        raw_outcome = metadata.get("model_outcome")
        if raw_dispatched is None:
            return False, str(raw_outcome) if raw_outcome is not None else "unrecorded"
        model_dispatched = bool(raw_dispatched)
        if raw_outcome is not None:
            return model_dispatched, str(raw_outcome)
        return model_dispatched, "unrecorded" if model_dispatched else "not_dispatched"

    @staticmethod
    def _add_producing_model_details(model_prov: dict[str, Any], metadata: dict[str, Any]) -> None:
        """Add the producing model, provider, runtime and run id from metadata."""
        for key, prefix in (
            ("producing_model_id", "model"),
            ("producing_provider", "provider"),
            ("producing_runtime", "runtime"),
        ):
            raw_value = metadata.get(key)
            model_prov[key] = (
                sanitize_untrusted_identifier(raw_value, prefix=prefix)
                if raw_value and raw_value != "unknown"
                else "unknown"
            )
        if "source_run_id" in metadata:
            model_prov["run_id"] = metadata["source_run_id"]

    @staticmethod
    def _is_successful_model_generation(*metadata_sources: dict[str, Any]) -> bool:
        """Whether the first metadata naming each field records a successful model run."""
        generation_mode = next((m.get("generation_mode") for m in metadata_sources if m.get("generation_mode")), None)
        model_outcome = next((m.get("model_outcome") for m in metadata_sources if m.get("model_outcome")), None)
        return (
            str(generation_mode or "").strip().lower() == "model"
            and str(model_outcome or "").strip().lower() == "success"
        )

    @staticmethod
    def _patch_affected_segments(patch: PatchProposal) -> list[dict[str, int]]:
        return [{"start": patch.target_range[0], "end": patch.target_range[1]}]

    def _complete_workflow_record(
        self,
        record: dict[str, object],
        *,
        metadata: dict[str, object] | None,
        instruction_fields: dict[str, object],
        caller_run_id: str | None,
        intended_target: object,
        action_run_id: object,
        source_run_id: object,
        include_document_id: bool,
    ) -> dict[str, object]:
        """Add the fields every basket workflow record shares, in one order.

        Plan, draft and both revisions write a request record and an audit
        record from the same fields; ``record`` holds the fields particular
        to one of them. The caller's untrusted metadata is merged after the
        project, continuation and document fields, so it can replace them,
        and before the instruction id, caller run, target and run ids, so it
        cannot. ``instruction_fields`` is empty when no instruction id is
        set at this point.
        """
        if self.state.project.current_project_id_or_path is not None:
            record["project_id_or_path"] = str(self.state.project.current_project_id_or_path)
        record.update(self._last_patch_continuation_metadata())
        if include_document_id and self.state.document.current_document_id is not None:
            record["document_id"] = self.state.document.current_document_id
        if metadata is not None:
            record.update(self._workflow_untrusted_metadata(metadata))
        for key in _CALLER_INSTRUCTION_TEXT_KEYS:
            record.pop(key, None)
        record.update(instruction_fields)
        if caller_run_id is not None:
            record["caller_run_id"] = caller_run_id
        record["intended_target"] = intended_target
        record["action_run_id"] = action_run_id
        record["source_run_id"] = source_run_id
        return record

    def _record_workflow_completion(
        self,
        action: str,
        record: dict[str, object],
        provenance: dict[str, object],
        **fields: Unpack[_WorkflowRecordFields],
    ) -> None:
        """Observe live workflow fields, then publish completion and provenance.

        Call after recording the workflow action. Completion observes the
        project and continuation independently. Plan and Draft also observe
        the selected document, while Revise keeps its admitted target.
        """
        payload = self._redact_audit_metadata(self._complete_workflow_record(record, **fields))
        self._record_audit_event(f"workflow.{action}", payload)
        self._record_workflow_provenance(action, provenance)

    def _record_basket_card_action(
        self,
        *,
        action: str,
        card: WorkflowCard,
        request: _BasketCardRequest,
        metadata: dict[str, object] | None,
        source_run_id: object,
        instruction_reference: dict[str, str],
        reference_after_shared_fields: bool,
        dispatched_model_request: tuple[str, dict[str, str]] | None = None,
        opening: ProjectStore | None = None,
    ) -> None:
        """Record a plan or draft card: the action, its audit event and its provenance.

        Both records carry the basket item ids and count; the audit record
        adds the card id and snippet count. The audit record names only the
        instruction id, where every record names it. The request names the
        whole ``instruction_reference``: there too for a plan, and after the
        shared fields when ``reference_after_shared_fields``, as a draft
        binds it.
        """
        context_items = request.context_items
        context_snippets = request.context_snippets
        snippet_count = sum(len(v) for v in context_snippets.values())
        instruction_id_fields: dict[str, object] = (
            {"instruction_message_id": instruction_reference["instruction_message_id"]}
            if instruction_reference
            else {}
        )
        record_fields: _WorkflowRecordFields = {
            "instruction_fields": {} if reference_after_shared_fields else dict(instruction_reference),
            "metadata": metadata,
            "caller_run_id": request.caller_run_id,
            "intended_target": request.intended_target,
            "action_run_id": request.action_run_id,
            "source_run_id": source_run_id,
            "include_document_id": True,
        }
        request_data = self._complete_workflow_record(
            {
                "basket_item_ids": [item.id for item in context_items],
                "basket_item_count": len(context_items),
            },
            **record_fields,
        )
        if reference_after_shared_fields:
            request_data.update(instruction_reference)
        provenance = self._basket_workflow_provenance(
            action=action,
            card=card,
            context_snippets=context_snippets,
            request=request_data,
            context_items=context_items,
            dispatched_model_request=dispatched_model_request,
            opening=opening,
        )
        self._record_workflow_action(
            action=action,
            request=request_data,
            result={
                "card_id": card.id,
                "card_type": card.card_type,
                "title": card.title,
                "snippet_count": snippet_count,
                "provenance": provenance,
            },
        )
        record_fields["instruction_fields"] = instruction_id_fields
        self._record_workflow_completion(
            action,
            {
                "basket_item_ids": [item.id for item in context_items],
                "basket_item_count": len(context_items),
                "card_id": card.id,
                "snippet_count": snippet_count,
            },
            provenance,
            **record_fields,
        )

    def _basket_workflow_provenance(
        self,
        *,
        action: str,
        card: WorkflowCard,
        context_snippets: dict[str, list[str]],
        request: dict[str, object],
        context_items: list[BasketItem] | None = None,
        dispatched_model_request: tuple[str, dict[str, str]] | None = None,
        opening: ProjectStore | None = None,
    ) -> dict[str, object]:
        source_run_id = (
            (card.metadata.get("source_run_id") if isinstance(card.metadata, dict) and card.metadata.get("source_run_id") else None)
            or self._extract_canonical_source_run_id(
                default_prefix="draft" if action == "draft_from_basket" else "plan",
                fallback_id=f"run-{action}-{card.id}",
            )
        )

        context_items_list = self._provenance_context_items(context_items, card.metadata)
        context_item_fields = self._context_reference_fields_by_item(
            context_items_list, context_snippets, opening=opening,
        )

        if action == "plan_from_basket":
            generation_mode = "deterministic_fallback"
            model_dispatched = False
            model_outcome = "not_dispatched"
        else:
            generation_mode = str(card.metadata.get("generation_mode") or "unrecorded")
            model_dispatched, model_outcome = self._recorded_model_dispatch_state(card.metadata)

        if "original_output_provenance" in card.metadata and isinstance(card.metadata["original_output_provenance"], dict):
            output_prov = dict(card.metadata["original_output_provenance"])
        else:
            output_prov = self._text_provenance(card.body or "", prefix="card")

        raw_card_type = str(card.metadata.get("original_card_type") or card.card_type)
        if raw_card_type in _KNOWN_CARD_TYPES_SET:
            validated_output_card_type = raw_card_type
        else:
            validated_output_card_type = f"card_type_{_short_text_fingerprint(raw_card_type)}"

        raw_title = str(card.metadata.get("original_title") or (card.title if card.title is not None else ""))
        output_title_fp = _short_text_fingerprint(raw_title) if raw_title else ""

        caller_intended_target = (
            card.metadata.get("intended_target")
            or card.metadata.get("target_document_id")
            or card.metadata.get("target_doc_id")
            or card.metadata.get("target_document")
            or card.metadata.get("target_path")
        )
        resolved_intended_target = sanitize_untrusted_identifier(caller_intended_target, prefix="doc") if caller_intended_target is not None else None
        action_run_id = (
            (card.metadata.get("action_run_id") if isinstance(card.metadata, dict) and card.metadata.get("action_run_id") else None)
            or (request.get("action_run_id") if isinstance(request, dict) else None)
        )

        provenance: dict[str, object] = {
            "action": action,
            "redaction_policy": _HASHES_AND_COUNTS_ONLY,
            "request_digest": self._stable_mapping_digest(request),
            "source_run_id": source_run_id,
            "generation_mode": generation_mode,
            "model_dispatched": model_dispatched,
            "model_outcome": model_outcome,
            "context_assembly": self._context_snippets_provenance(context_snippets, context_item_fields),
            "context_policy": dict(self._last_context_assembly_policy),
            "output": output_prov,
            "output_card_id": card.id,
            "output_card_type": validated_output_card_type,
            "output_title_fingerprint": output_title_fp,
        }
        if action_run_id is not None:
            provenance["action_run_id"] = action_run_id
        if resolved_intended_target is not None:
            provenance["intended_target"] = resolved_intended_target

        if model_dispatched:
            model_prov = dict(self._active_model_provenance() or {})
            self._add_producing_model_details(model_prov, card.metadata)

            inst_id = (
                card.metadata.get("model_request_instruction_message_id")
                or card.metadata.get("instruction_message_id")
            )
            model_request_envelope = self._build_model_request_envelope(
                action=action,
                source_run_id=source_run_id,
                model_details=model_prov,
                context_snippets=context_snippets,
                context_items=context_items_list,
                context_item_fields=context_item_fields,
                request=request,
                intended_target=card.metadata.get("intended_target") or card.metadata.get("target_document_id"),
                outcome=model_outcome,
                dispatched_model_request=dispatched_model_request,
            )
            provenance["model_request"] = model_request_envelope
            if inst_id:
                provenance["instruction_message_id"] = inst_id
            if model_prov:
                provenance["model_details"] = model_prov
            if generation_mode != "model":
                provenance["execution_mode"] = generation_mode
        else:
            provenance["execution_mode"] = "deterministic_fallback"

        if self.state.workflow.compacted_context_summary is not None:
            provenance["prior_context_summary"] = self._text_provenance(
                self.state.workflow.compacted_context_summary,
                prefix="prior_context_summary",
            )
        return provenance

    def _patch_proposal_provenance(
        self,
        *,
        action: str,
        patch: PatchProposal,
        preview_text: str,
        request: dict[str, object],
        context_snippets: dict[str, list[str]],
        context_items: list[BasketItem] | None = None,
        dispatched_model_request: tuple[str, dict[str, str]] | None = None,
        opening: ProjectStore | None = None,
    ) -> dict[str, object]:
        source_run_id = (
            (patch.metadata.get("source_run_id") if isinstance(patch.metadata, dict) and patch.metadata.get("source_run_id") else None)
            or self._extract_canonical_source_run_id(
                default_prefix="patch",
                fallback_id=f"run-patch-{patch.patch_id}",
            )
        )

        context_items_list = self._provenance_context_items(context_items, patch.metadata)
        context_item_fields = self._context_reference_fields_by_item(
            context_items_list, context_snippets, opening=opening,
        )

        generation_mode = str(patch.metadata.get("generation_mode") or ("preview" if action == "preview_patch" else "unrecorded"))
        model_dispatched, model_outcome = self._recorded_model_dispatch_state(patch.metadata)

        caller_intended_target = (
            patch.metadata.get("intended_target")
            or patch.metadata.get("target_document_id")
            or patch.metadata.get("target_doc_id")
            or patch.metadata.get("target_document")
            or patch.metadata.get("target_path")
            or patch.target_document_id
        )
        resolved_intended_target = sanitize_untrusted_identifier(caller_intended_target, prefix="doc", fallback=patch.target_document_id) or patch.target_document_id
        prop_action_run_id = (
            (patch.metadata.get("action_run_id") if isinstance(patch.metadata, dict) and patch.metadata.get("action_run_id") else None)
            or (request.get("action_run_id") if isinstance(request, dict) else None)
        )

        provenance: dict[str, object] = {
            "action": action,
            "redaction_policy": _HASHES_AND_COUNTS_ONLY,
            "request_digest": self._stable_mapping_digest(request),
            "source_run_id": source_run_id,
            "intended_target": resolved_intended_target,
            "generation_mode": generation_mode,
            "model_dispatched": model_dispatched,
            "model_outcome": model_outcome,
            "patch_id": patch.patch_id,
            "target_document_id": patch.target_document_id,
            "target_range": list(patch.target_range),
            "original": self._text_provenance(patch.original_text, prefix="original_text"),
            "proposed": self._text_provenance(patch.proposed_text, prefix="proposed_text"),
            "preview": self._text_provenance(preview_text, prefix="preview_text"),
            "proposal_metadata_keys": sorted(patch.metadata.keys()),
        }
        if prop_action_run_id is not None:
            provenance["action_run_id"] = prop_action_run_id
        prop_caller_run_id = (
            (patch.metadata.get("caller_run_id") if isinstance(patch.metadata, dict) and patch.metadata.get("caller_run_id") else None)
        )
        if prop_caller_run_id is not None:
            provenance["caller_run_id"] = prop_caller_run_id

        if "initiator" in patch.metadata and patch.metadata["initiator"]:
            provenance["initiator"] = patch.metadata["initiator"]
        if "fallback_attempts" in patch.metadata and isinstance(patch.metadata["fallback_attempts"], (list, tuple)):
            sanitized_attempts = [
                _audit_metadata.sanitize_fallback_attempt(att)
                for att in patch.metadata["fallback_attempts"]
                if isinstance(att, dict)
            ]
            provenance["fallback_attempts"] = sanitized_attempts
            provenance["fallback_attempts_count"] = len(sanitized_attempts)
        provenance["affected_segments"] = self._patch_affected_segments(patch)

        if model_dispatched:
            # A preview calls no model. The adapter set when it runs need not
            # be the one that wrote the proposal, so its model details come
            # from the proposal's producing fields alone.
            model_prov = (
                {}
                if action == "preview_patch"
                else dict(self._active_model_provenance() or {})
            )
            self._add_producing_model_details(model_prov, patch.metadata)

            inst_id = (
                patch.metadata.get("model_request_instruction_message_id")
                or patch.metadata.get("instruction_message_id")
            )
            if action != "preview_patch":
                # Only the action that dispatched the model has a request to
                # record. A preview calls no model: it reports how the proposal
                # was made, by its producing model and its own instruction,
                # and writes no instruction or model-request record of its own.
                model_request_envelope = self._build_model_request_envelope(
                    action=action,
                    source_run_id=source_run_id,
                    model_details=model_prov,
                    context_snippets=context_snippets,
                    context_items=context_items_list,
                    context_item_fields=context_item_fields,
                    request=request,
                    intended_target=patch.target_document_id,
                    outcome=model_outcome,
                    dispatched_model_request=dispatched_model_request,
                )
                provenance["model_request"] = model_request_envelope
            if inst_id:
                provenance["instruction_message_id"] = inst_id
            if model_prov:
                provenance["model_details"] = model_prov
            if generation_mode != "model":
                provenance["execution_mode"] = generation_mode
        else:
            provenance["execution_mode"] = generation_mode

        if context_snippets:
            provenance["context_assembly"] = self._context_snippets_provenance(
                context_snippets, context_item_fields
            )
            provenance["context_policy"] = dict(self._last_context_assembly_policy)
        return provenance

    def _patch_resolution_provenance(
        self,
        *,
        action: str = "resolve_patch",
        patch: PatchProposal,
        resolution: PatchResolution,
        request: dict[str, object],
    ) -> dict[str, object]:
        caller_intended_target = (
            resolution.metadata.get("intended_target")
            or patch.metadata.get("intended_target")
            or resolution.metadata.get("target_document_id")
            or resolution.target_document_id
            or patch.target_document_id
        )
        resolved_intended_target = sanitize_untrusted_identifier(caller_intended_target, prefix="doc", fallback=resolution.target_document_id or patch.target_document_id) or (resolution.target_document_id or patch.target_document_id)

        provenance: dict[str, object] = {
            "action": action,
            "redaction_policy": _HASHES_AND_COUNTS_ONLY,
            "request_digest": self._stable_mapping_digest(request),
            "patch_id": patch.patch_id,
            "decision": resolution.decision,
            "outcome": resolution.decision,
            "intended_target": resolved_intended_target,
            "target_document_id": resolution.target_document_id,
            "persisted": resolution.persisted,
            "dirty": resolution.dirty,
            "target_range": list(patch.target_range),
            "affected_segments": self._patch_affected_segments(patch),
            "original": self._text_provenance(patch.original_text, prefix="original_text"),
            "proposed": self._text_provenance(patch.proposed_text, prefix="proposed_text"),
            "preview": self._text_provenance(self._patch_preview_text(patch), prefix="preview_text"),
            "resolved_document": self._text_provenance(
                resolution.document_content,
                prefix="document_content",
            ),
        }
        inst_id = (
            resolution.metadata.get("instruction_message_id")
            or patch.metadata.get("instruction_message_id")
            or (request.get("instruction_message_id") if isinstance(request, dict) else None)
        )
        if inst_id is not None and str(inst_id).strip():
            provenance["instruction_message_id"] = str(inst_id).strip()

        initiator = (
            patch.metadata.get("initiator")
            or resolution.metadata.get("initiator")
        )
        if initiator is not None and str(initiator).strip():
            provenance["initiator"] = sanitize_untrusted_identifier(str(initiator).strip(), prefix="principal") or "user"

        request_metadata = request.get("metadata") if isinstance(request, dict) else None
        decision_maker = (
            resolution.metadata.get("decision_maker")
            or resolution.metadata.get("actor")
            or (request_metadata.get("decision_maker") if isinstance(request_metadata, dict) else None)
            or (request.get("decision_maker") if isinstance(request, dict) else None)
        )
        clean_dm: str | None = None
        if decision_maker is not None and str(decision_maker).strip():
            clean_dm = sanitize_untrusted_identifier(str(decision_maker).strip(), prefix="principal") or "user"
            provenance["decision_maker"] = clean_dm
        # The resolution's own actor names who acted; the decision maker
        # stands in for it only when the resolution names none.
        actor = resolution.metadata.get("actor")
        if isinstance(actor, str) and actor.strip():
            provenance["actor"] = sanitize_untrusted_identifier(actor.strip(), prefix="principal") or actor.strip()
        elif clean_dm is not None:
            provenance["actor"] = clean_dm

        if self._is_successful_model_generation(resolution.metadata, patch.metadata):
            prod_model = patch.metadata.get("producing_model_id") or resolution.metadata.get("producing_model_id")
            if prod_model is not None and str(prod_model).strip() and str(prod_model).strip().lower() != "unknown":
                clean_model = sanitize_untrusted_identifier(str(prod_model).strip(), prefix="model") or str(prod_model)
                if clean_model:
                    provenance["producing_model_id"] = clean_model
            prod_prov = patch.metadata.get("producing_provider") or resolution.metadata.get("producing_provider")
            if prod_prov is not None and str(prod_prov).strip() and str(prod_prov).strip().lower() != "unknown":
                clean_prov = sanitize_untrusted_identifier(str(prod_prov).strip(), prefix="provider") or str(prod_prov)
                if clean_prov:
                    provenance["producing_provider"] = clean_prov
            prod_rt = patch.metadata.get("producing_runtime") or resolution.metadata.get("producing_runtime")
            if prod_rt is not None and str(prod_rt).strip() and str(prod_rt).strip().lower() != "unknown":
                clean_rt = sanitize_untrusted_identifier(str(prod_rt).strip(), prefix="runtime") or str(prod_rt)
                if clean_rt:
                    provenance["producing_runtime"] = clean_rt

        res_source_run_id = (
            (resolution.metadata.get("source_run_id") if isinstance(resolution.metadata, dict) and resolution.metadata.get("source_run_id") else None)
            or (patch.metadata.get("source_run_id") if isinstance(patch.metadata, dict) and patch.metadata.get("source_run_id") else None)
            or f"run-patch-{patch.patch_id}"
        )
        provenance["source_run_id"] = res_source_run_id
        res_action_run_id = (
            (resolution.metadata.get("action_run_id") if isinstance(resolution.metadata, dict) and resolution.metadata.get("action_run_id") else None)
            or (patch.metadata.get("action_run_id") if isinstance(patch.metadata, dict) and patch.metadata.get("action_run_id") else None)
            or (request.get("action_run_id") if isinstance(request, dict) else None)
        )
        if res_action_run_id is not None:
            provenance["action_run_id"] = res_action_run_id
        res_caller_run_id = (
            (resolution.metadata.get("caller_run_id") if isinstance(resolution.metadata, dict) and resolution.metadata.get("caller_run_id") else None)
            or (patch.metadata.get("caller_run_id") if isinstance(patch.metadata, dict) and patch.metadata.get("caller_run_id") else None)
        )
        if res_caller_run_id is not None:
            provenance["caller_run_id"] = res_caller_run_id

        if "pre_document_hash" in resolution.metadata:
            provenance["pre_document_hash"] = resolution.metadata["pre_document_hash"]
        if "post_document_hash" in resolution.metadata:
            provenance["post_document_hash"] = resolution.metadata["post_document_hash"]

        if resolution.decision in ("accepted", "rejected"):
            raw_version_id = resolution.metadata.get("resulting_version_id") or patch.metadata.get("resulting_version_id")
            if isinstance(raw_version_id, str) and raw_version_id.strip():
                verified_ver_id = self._stored_patch_version_id(raw_version_id, patch)
                if verified_ver_id is not None:
                    provenance["resulting_version_id"] = verified_ver_id

        if resolution.continuation_document_id is not None:
            provenance["continuation_document_id"] = resolution.continuation_document_id
        if resolution.continuation_document_content is not None:
            provenance["continuation_document"] = self._text_provenance(
                resolution.continuation_document_content,
                prefix="continuation_document_content",
            )
        decision_record = resolution.metadata.get("decision_record")
        if isinstance(decision_record, dict):
            provenance["decision_record"] = dict(decision_record)
        decision_fingerprint = resolution.metadata.get("decision_fingerprint")
        if isinstance(decision_fingerprint, str):
            provenance["decision_fingerprint"] = decision_fingerprint
        decision_timestamp = resolution.metadata.get("decision_timestamp")
        if isinstance(decision_timestamp, str):
            provenance["decision_timestamp"] = decision_timestamp
        reason = resolution.metadata.get("reason")
        if isinstance(reason, str):
            provenance["decision_reason"] = self._text_provenance(reason, prefix="decision_reason")
        return provenance

    @property
    def last_workflow_provenance(self) -> dict[str, Any]:
        return ReadOnlyMetadata(self._last_workflow_provenance)

    @property
    def last_version_link(self) -> dict[str, Any]:
        return ReadOnlyMetadata(self._last_version_link)

    @staticmethod
    def _version_link_from_provenance(provenance: dict[str, object]) -> dict[str, object]:
        """The version link an action reports, taken from its provenance record.

        Keys are copied by the table above. The link names a document or card
        only when the record does: an action that touched none (a search, a
        basket change) reports none, not the document that happened to be open.
        """
        version_link: dict[str, object] = {}
        for provenance_key, link_keys in _VERSION_LINK_COPIED_KEYS:
            if provenance_key in provenance:
                for link_key in link_keys:
                    version_link[link_key] = provenance[provenance_key]
        for provenance_key, link_key in _VERSION_LINK_TARGET_KEYS:
            if provenance_key in provenance:
                version_link[link_key] = provenance[provenance_key]
                break
        return version_link

    @staticmethod
    def _save_keeps_version_link(
        previous: dict[str, object] | None, saved: dict[str, object]
    ) -> bool:
        """Whether a save leaves the link already reported in place.

        A save that records the version a decision just produced keeps the
        decision's link. A save with no version of its own is not that save.
        """
        if not previous:
            return False
        previous_version = previous.get("resulting_version_id")
        return previous_version is not None and previous_version == saved.get(
            "resulting_version_id"
        )

    def _record_workflow_provenance(self, action: str, provenance: dict[str, object]) -> None:
        action_trace = self._current_action_trace
        if action_trace and "app_action" not in provenance:
            provenance = dict(provenance)
            provenance["app_action"] = dict(action_trace)
        self._last_workflow_provenance = provenance
        version_link = self._version_link_from_provenance(provenance)
        if action != "save_document" or not self._save_keeps_version_link(
            self._last_version_link, version_link
        ):
            self._last_version_link = version_link

        audit_provenance = dict(provenance)
        model_request = audit_provenance.get("model_request")
        if isinstance(model_request, dict):
            audit_model_request = dict(model_request)
            instruction_message_id = audit_model_request.get(
                "instruction_message_id"
            )
            if isinstance(instruction_message_id, str) and instruction_message_id:
                audit_model_request["instruction_message_id"] = {
                    "value_fingerprint": payload_fingerprint(
                        instruction_message_id
                    ),
                    "char_count": len(instruction_message_id),
                }
            audit_provenance["model_request"] = audit_model_request

        self._record_audit_event(
            "workflow.provenance_captured",
            {
                "action": action,
                "redaction_policy": provenance["redaction_policy"],
                "provenance": audit_provenance,
            },
        )

    def _context_snippets_provenance(
        self,
        context_snippets: dict[str, list[str]],
        context_item_fields: dict[str, dict[str, object]],
    ) -> dict[str, object]:
        entries: list[dict[str, object]] = []
        total_snippet_count = 0
        total_char_count = 0
        for basket_item_id in sorted(context_snippets):
            snippets = context_snippets[basket_item_id]
            snippet_count = len(snippets)
            char_count = sum(len(snippet) for snippet in snippets)
            total_snippet_count += snippet_count
            total_char_count += char_count
            entry: dict[str, object] = {
                "basket_item_id": basket_item_id,
                "snippet_count": snippet_count,
                "snippet_char_count": char_count,
                "snippet_set_digest": self._stable_mapping_digest({"snippets": snippets}),
            }
            fields = context_item_fields.get(basket_item_id, {})
            if "doc_id" in fields:
                entry["doc_id"] = fields["doc_id"]
            if "doc_version" in fields:
                entry["doc_version"] = fields["doc_version"]
                entry["source_version_id"] = fields["doc_version"]
            entries.append(entry)
        return {
            "basket_item_count": len(context_snippets),
            "snippet_count": total_snippet_count,
            "snippet_char_count": total_char_count,
            "entries": entries,
        }

    def _patch_resolution_metadata(
        self,
        *,
        patch: PatchProposal,
        decision: PatchDecision,
        persisted: bool,
        reason: str | None = None,
        extra_metadata: dict[str, object] | None = None,
        resolution_actor: str = "user",
    ) -> dict[str, object]:
        base_meta = self._patch_resolution_untrusted_metadata(patch.metadata)
        base_meta.pop("actor", None)
        base_meta.pop("resolution_actor", None)
        metadata = {
            **base_meta,
        }
        metadata.update(
            {
                "patch_id": patch.patch_id,
                "decision": decision,
                "outcome": decision,
                "document_id": patch.target_document_id,
                "target_range": list(patch.target_range),
                "original_text": patch.original_text,
                "proposed_text": patch.proposed_text,
                "preview_text": self._patch_preview_text(patch),
                "persisted": persisted,
                "continuation_document_id": self.state.document.current_document_id,
                "continuation_document_content": self.state.document.current_document_content,
                "decision_timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        metadata.pop("target_document_id", None)
        metadata.pop("doc_id", None)
        metadata.pop("source_document_id", None)
        metadata.pop("old_doc_id", None)
        metadata.pop("new_doc_id", None)
        metadata.update(self._patch_resolution_text_fingerprints(patch))
        if self.state.project.current_project_id_or_path is not None:
            metadata["project_id_or_path"] = str(self.state.project.current_project_id_or_path)
        metadata.update(self._patch_resolution_preview_metadata(patch))
        if extra_metadata is not None:
            metadata.update(self._patch_resolution_untrusted_metadata(extra_metadata))
        if reason is not None:
            metadata["reason"] = reason
        # A decision is about the patch's own target. The caller's extra
        # metadata has had its target keys filtered out above, and reading them
        # back here would let it name another document (or none) beside the
        # patch's own document id.
        metadata["intended_target"] = self._resolve_intended_target(
            patch.metadata,
            patch.target_document_id or self.state.document.current_document_id or "new_document",
        )
        resulting_ver = patch.metadata.get("resulting_version_id")
        if isinstance(resulting_ver, str) and resulting_ver.strip():
            verified_ver = self._stored_patch_version_id(resulting_ver, patch)
            if verified_ver is not None:
                metadata["resulting_version_id"] = verified_ver
            else:
                metadata.pop("resulting_version_id", None)
        bound_run_id = (
            (patch.metadata.get("source_run_id") if isinstance(patch.metadata, dict) and patch.metadata.get("source_run_id") else None)
            or f"run-patch-{patch.patch_id}"
        )
        metadata["source_run_id"] = bound_run_id
        metadata.pop("run_id", None)
        bound_action_run = (
            (patch.metadata.get("action_run_id") if isinstance(patch.metadata, dict) and patch.metadata.get("action_run_id") else None)
        )
        if bound_action_run is not None:
            metadata["action_run_id"] = bound_action_run
        bound_caller_run = (
            (patch.metadata.get("caller_run_id") if isinstance(patch.metadata, dict) and patch.metadata.get("caller_run_id") else None)
        )
        if bound_caller_run is not None:
            metadata["caller_run_id"] = bound_caller_run
        if "instruction_message_id" in patch.metadata and patch.metadata["instruction_message_id"]:
            metadata["instruction_message_id"] = patch.metadata["instruction_message_id"]
        if "initiator" in patch.metadata and patch.metadata["initiator"]:
            metadata["initiator"] = patch.metadata["initiator"]
        # The workflow that made the patch, which the engine wrote into the
        # patch's own metadata. The filters above drop "source", so a caller's
        # extra metadata cannot stand in for it.
        patch_source = patch.metadata.get("source")
        if (
            isinstance(patch_source, str)
            and is_safe_canonical_identifier(patch_source, max_len=128)
            and not is_sensitive_key(patch_source)
        ):
            metadata["source"] = patch_source
        if self._is_successful_model_generation(patch.metadata):
            if "producing_model_id" in patch.metadata and patch.metadata["producing_model_id"]:
                metadata["producing_model_id"] = patch.metadata["producing_model_id"]
            if "producing_provider" in patch.metadata and patch.metadata["producing_provider"]:
                metadata["producing_provider"] = patch.metadata["producing_provider"]
            if "producing_runtime" in patch.metadata and patch.metadata["producing_runtime"]:
                metadata["producing_runtime"] = patch.metadata["producing_runtime"]
        metadata["affected_segments"] = self._patch_affected_segments(patch)
        metadata["actor"] = resolution_actor
        metadata["decision_maker"] = resolution_actor
        metadata["resolution_actor"] = resolution_actor
        return metadata

    def _patch_resolution_text_fingerprints(self, patch: PatchProposal) -> dict[str, object]:
        preview_text = self._patch_preview_text(patch)
        return {
            "original_text_sha256": self._sha256_text(patch.original_text),
            "proposed_text_sha256": self._sha256_text(patch.proposed_text),
            "preview_text_sha256": self._sha256_text(preview_text),
            "original_text_char_count": len(patch.original_text),
            "proposed_text_char_count": len(patch.proposed_text),
            "preview_text_char_count": len(preview_text),
        }

    def _patch_decision_record(
        self,
        *,
        patch: PatchProposal,
        decision: PatchDecision,
        persisted: bool,
        dirty: bool,
        resolved_document_content: str,
        continuation_document_id: str | None,
        continuation_document_content: str | None,
    ) -> dict[str, object]:
        record: dict[str, object] = {
            "redaction_policy": _HASHES_AND_COUNTS_ONLY,
            "patch_id": patch.patch_id,
            "decision": decision,
            "target_document_id": patch.target_document_id,
            "target_range": list(patch.target_range),
            "persisted": persisted,
            "dirty": dirty,
            "original": self._text_provenance(patch.original_text, prefix="original_text"),
            "proposed": self._text_provenance(patch.proposed_text, prefix="proposed_text"),
            "preview": self._text_provenance(self._patch_preview_text(patch), prefix="preview_text"),
            "resolved_document": self._text_provenance(
                resolved_document_content,
                prefix="document_content",
            ),
        }
        if continuation_document_id is not None:
            record["continuation_document_id"] = continuation_document_id
        if continuation_document_content is not None:
            record["continuation_document"] = self._text_provenance(
                continuation_document_content,
                prefix="continuation_document_content",
            )
        if "instruction_message_id" in patch.metadata and patch.metadata["instruction_message_id"]:
            record["instruction_message_id"] = patch.metadata["instruction_message_id"]
        if "initiator" in patch.metadata and patch.metadata["initiator"]:
            record["initiator"] = patch.metadata["initiator"]
        if "source_run_id" in patch.metadata and patch.metadata["source_run_id"]:
            record["source_run_id"] = patch.metadata["source_run_id"]
        if self._is_successful_model_generation(patch.metadata) and "producing_model_id" in patch.metadata and patch.metadata["producing_model_id"]:
            record["producing_model_id"] = patch.metadata["producing_model_id"]
        record["affected_segments"] = self._patch_affected_segments(patch)
        record["decision_fingerprint"] = self._stable_mapping_digest(record)
        return record

    def _patch_resolution_preview_metadata(self, patch: PatchProposal) -> dict[str, object]:
        preview = self.state.workflow.last_patch_preview
        if preview is None or preview.get("patch_id") != patch.patch_id:
            return {"previewed_before_resolution": False}
        metadata: dict[str, object] = {
            "previewed_before_resolution": True,
        }
        status = preview.get("status")
        can_apply = preview.get("can_apply")
        if isinstance(status, str):
            metadata["preview_status"] = status
        if isinstance(can_apply, bool):
            metadata["preview_can_apply"] = can_apply
        return metadata
