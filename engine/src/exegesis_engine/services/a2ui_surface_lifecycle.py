"""Durable, content-safe lifecycle tracking for generated A2UI surfaces."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
from typing import Any

from exegesis_engine.audit.event_log import AuditEvent, AuditLog
from exegesis_engine.audit.payload_sanitizer import payload_fingerprint  # tests import it from here
from exegesis_shared.contracts.actions import ALLOWED_ACTION_IDS, _ACTION_SCHEMAS, is_policy_sensitive_action
from exegesis_shared.models.a2ui_candidate import A2UICandidateRecord
from exegesis_shared.models.a2ui_candidate_store import A2UICandidateStore

# Fingerprint and signature primitives and the preview blueprint grammar
# live in their own modules.
from exegesis_engine.services.a2ui_surface_identity import (
    _UNFINGERPRINTABLE_ERRORS,
    _compute_lifecycle_integrity_sig,
    _error_reference_fingerprint,
    _is_sha256_digest,
    _is_verified_lifecycle_capture,
    _provenance_fingerprint,
    identity_reference_fingerprint,
)
from exegesis_engine.services.a2ui_surface_preview import (
    REVIEW_EXPORT_GENERIC_CARD_TYPE,
    REVIEW_EXPORT_UNKNOWN_CARD_TYPE,
    _GENERIC_CARD_SCHEMA_IDS,
    _canonicalize_generic_preview_blueprint,
    _clean_provenance_ref_value,
    _normalize_placeholder_blocks,
    derive_generic_preview_blueprint,
)
from exegesis_engine.services.a2ui_surface_usage import (
    USAGE_DISMISSED,
    USAGE_RENDERED,
    LifecycleEvent,
    REJECTION_MESSAGES,
    Step,
    USAGE_TRANSITIONS,
    UsageKind,
    UsageOutcome,
    audit_safe_usage_outcome as _audit_safe_usage_outcome,
    is_conflicting_patch_decision as _is_conflicting_patch_decision,
)
from exegesis_engine.services.a2ui_surface_references import (
    _allowlisted_reference_items,
    _has_safe_references,
    _normalize_action_refs,
    _select_provenance_references,
    _top_level_reference_items,
)

_IDENTITY_MARKER_PREFIX = "[IDENTITY_SHA256]"
_NON_TERMINAL_ACTIONS = frozenset({"preview_patch"})
# The only card actions a client may acknowledge itself: each one opens,
# copies or previews without changing engine state. Every other action
# outcome, including any action added to the shared contract later, must be
# recorded by the AppAction executor after it has run the action.
_CLIENT_ACKNOWLEDGEABLE_A2UI_ACTIONS = frozenset(
    {"preview_patch", "open_section", "open_corpus_item", "copy_to_clipboard"}
)
# Product policy, not yet in a spec: a view suggestion is offered only after
# this many completed generated surfaces share the same preview shape.
_PROMOTION_OFFER_MIN_MATCHING_SURFACES = 3


class A2UISurfaceLifecycle:
    """Capture generated surfaces, derive generic preview blueprints, and record local usage without provider payloads for M5A trust-substrate lifecycle tracking."""

    def __init__(
        self,
        *,
        candidate_store: A2UICandidateStore,
        lifecycle_hmac_key: bytes,
        audit_log: AuditLog | None = None,
        audit_sink: Callable[[str, dict[str, object]], None] | None = None,
        sign_promotion_review: Callable[[A2UICandidateRecord, str], tuple[str, str]] | None = None,
    ) -> None:
        if not isinstance(lifecycle_hmac_key, (bytes, bytearray)) or not lifecycle_hmac_key:
            raise ValueError("A2UI surface lifecycle requires a non-empty signing key")
        if audit_log is None and audit_sink is None:
            raise ValueError("A2UI surface lifecycle requires an audit log or audit sink")
        self._candidate_store = candidate_store
        self._audit_log = audit_log
        self._audit_sink = audit_sink
        self._sign_promotion_review = sign_promotion_review
        self._lifecycle_hmac_key = bytes(lifecycle_hmac_key)

    @property
    def lifecycle_hmac_key(self) -> bytes:
        return self._lifecycle_hmac_key

    def capture(self, record: A2UICandidateRecord, *, surface_origin: str = "generated") -> A2UICandidateRecord:
        """Persist one validated surface before it is rendered to a client."""
        if type(surface_origin) is not str or surface_origin not in {"builtin", "generated"}:
            raise ValueError("Surface origin must be supplied by the trusted capture path")
        self._require_valid(record)
        if self._candidate_store.has_candidate(record.candidate_id):
            raise ValueError(
                "A2UI candidate already captured "
                f"{_error_refs(record.candidate_id)}"
            )
        # Persist only redacted action refs whoever the caller is: labels and
        # non-identity payload values become fixed placeholders and identity
        # values become digests, so no generated text reaches the candidate
        # or its review export.
        record = replace(
            record,
            action_refs=redact_candidate_action_refs(record.action_refs, keep_identity_markers=True),
        )
        blueprint = derive_generic_preview_blueprint(record)
        prov = dict(record.provenance) if isinstance(record.provenance, dict) else {}

        raw_refs = _select_provenance_references(
            prov,
            precedence=("raw_references", "safe_references"),
            top_level_only_without_safe_references=True,
        )
        safe_refs_clean: dict[str, Any] = {}
        for k, v in raw_refs.items():
            cleaned_val = _clean_provenance_ref_value(v)
            if cleaned_val is not None:
                safe_refs_clean[k] = cleaned_val

        norm_actions = _normalize_action_refs(getattr(record, "action_refs", ()))

        canonical_prov: dict[str, Any] = {
            "version": 1,
            "provenance_type": "a2ui_captured_provenance_v1",
            "surface_origin": surface_origin,
            "generic_preview_blueprint": blueprint,
            "safe_references": safe_refs_clean,
            "normalized_action_refs": norm_actions,
        }
        raw_blocks = prov.get("blocks")
        if isinstance(raw_blocks, list):
            canonical_prov["blocks"] = _normalize_placeholder_blocks(raw_blocks)

        card_id_prov = prov.get("workflow_card_id")
        if isinstance(card_id_prov, str) and card_id_prov.strip():
            canonical_prov["workflow_card_id"] = identity_reference_fingerprint(card_id_prov.strip())
        else:
            canonical_prov["workflow_card_id"] = identity_reference_fingerprint(record.candidate_id)

        # Treat a caller-supplied type reference as input to the fingerprint.
        raw_card_type = prov.get("raw_workflow_card_type")
        if isinstance(raw_card_type, str) and raw_card_type.strip():
            canonical_prov["workflow_card_type_ref_sha256"] = identity_reference_fingerprint(raw_card_type.strip())
        elif "workflow_card_type_ref_sha256" in prov:
            card_type_fp = prov["workflow_card_type_ref_sha256"]
            if isinstance(card_type_fp, str) and card_type_fp.strip():
                canonical_prov["workflow_card_type_ref_sha256"] = identity_reference_fingerprint(card_type_fp.strip())
        elif getattr(record, "card_schema_ids", None):
            canonical_prov["workflow_card_type_ref_sha256"] = identity_reference_fingerprint(record.card_schema_ids[0])

        if getattr(record, "card_schema_ids", None):
            canonical_prov["card_schema_ref_sha256"] = identity_reference_fingerprint(record.card_schema_ids[0])
        elif "card_schema_ref_sha256" in prov:
            cs_fp = prov["card_schema_ref_sha256"]
            if isinstance(cs_fp, str) and cs_fp.strip():
                canonical_prov["card_schema_ref_sha256"] = identity_reference_fingerprint(cs_fp.strip())

        canonical_prov["_lifecycle_integrity_sig"] = _compute_lifecycle_integrity_sig(
            record.candidate_id, canonical_prov, self._lifecycle_hmac_key
        )

        record = replace(record, provenance=canonical_prov)

        self._candidate_store.save_candidate(record)
        try:
            self._record("a2ui_surface_captured", record)
        except Exception as audit_exc:
            try:
                self._candidate_store.delete_candidate(record.candidate_id)
            except Exception as rollback_exc:
                # Name the failures by type only: exception text (for example
                # a local audit-file path) must not travel in this message.
                # Both exceptions stay attached as __cause__ / __context__.
                raise RuntimeError(
                    f"Capture audit event failed ({type(audit_exc).__name__}) and compensating delete of candidate "
                    f"{_error_refs(record.candidate_id)} "
                    f"failed ({type(rollback_exc).__name__})"
                ) from audit_exc
            raise
        return record

    def has_candidate(self, candidate_id: str) -> bool:
        """Return whether a surface candidate exists in durable storage.

        An id the store would reject (not a string, blank, unnormalized or
        with disallowed characters) cannot name a stored candidate.
        """
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            return False
        try:
            return self._candidate_store.has_candidate(candidate_id)
        except (TypeError, ValueError):
            return False

    def generic_preview_blueprint(self, candidate_id: str) -> dict[str, Any]:
        """Derive a content-free review preview from one durable candidate.

        Preview derivation is deliberately read-only: rendering or exporting a
        generic representation must not alter the captured candidate's usage
        lifecycle.  Looking the candidate up through the lifecycle keeps the
        same validation boundary that protects render, action, and feedback
        operations, including after a project restart.
        """
        record = self._require_usable(candidate_id)
        return derive_generic_preview_blueprint(record)

    def promotion_offer(self, candidate_id: str) -> dict[str, Any] | None:
        record = self._require_usable(candidate_id)
        blueprint = self._promotion_preview(record, candidate_id=candidate_id)
        if blueprint is None:
            return None
        # The store decodes only valid, completed rows with the same cards.
        # One reviewed peer withholds the offer whatever the drafts say, so
        # every reviewed row is checked first; drafts are then checked only
        # until enough of them match.
        candidates = self._candidate_store.list_completed_valid_candidates(list(record.card_schema_ids))
        if any(item.promotion_status != "draft" and self._is_promotion_peer(item, record, blueprint)
               for item in candidates):
            return None
        matching = 0
        for item in candidates:
            if item.promotion_status == "draft" and self._is_promotion_peer(item, record, blueprint):
                matching += 1
                if matching >= _PROMOTION_OFFER_MIN_MATCHING_SURFACES:
                    return blueprint
        return None

    def _is_promotion_peer(
        self, item: A2UICandidateRecord, record: A2UICandidateRecord, blueprint: dict[str, Any]
    ) -> bool:
        """Return whether a stored surface has the same shape as the requested one.

        Every condition is checked cheapest first, so the capture signature
        and the blueprint are computed only for rows that pass the rest.
        """
        return (item.card_schema_ids == record.card_schema_ids
                and [action["id"] for action in item.action_refs] == [action["id"] for action in record.action_refs]
                and self._promotion_interaction_completed(item)
                and self._is_generated_promotion_surface(item)
                and derive_generic_preview_blueprint(item) == blueprint)

    def promotion_preview(self, candidate_id: str) -> dict[str, Any] | None:
        return self._promotion_preview(self._require_usable(candidate_id), candidate_id=candidate_id)

    def _promotion_preview(self, record: A2UICandidateRecord, *, candidate_id: str) -> dict[str, Any] | None:
        self._require_declared_terminal_outcome(record, candidate_id=candidate_id)
        if not self._is_generated_promotion_surface(record) or not self._promotion_interaction_completed(record):
            return None
        return derive_generic_preview_blueprint(record)

    def _is_generated_promotion_surface(self, record: A2UICandidateRecord) -> bool:
        provenance = record.provenance
        if (record.validation_status != "valid" or not isinstance(provenance, dict)
                or provenance.get("surface_origin") != "generated"):
            return False
        return _is_verified_lifecycle_capture(record.candidate_id, provenance, self._lifecycle_hmac_key)

    @staticmethod
    def _promotion_interaction_completed(record: A2UICandidateRecord) -> bool:
        """Return whether the record's stored outcome completes its interaction.

        An action outcome counts only for an action the candidate declares,
        the same rule the requested candidate is held to, so a stored outcome
        for an undeclared or empty action never counts toward an offer.
        """
        declared = {action["id"] for action in record.action_refs}
        return UsageOutcome.parse(record.usage_outcome).completes_interaction(declared)

    def review_promotion(
        self, candidate_id: str, *, decision: str, reviewer_label: str | None = None
    ) -> A2UICandidateRecord:
        if type(decision) is not str or decision not in {"save", "reject"}:
            raise ValueError("Choose save or reject for a view suggestion")
        record = self._require_usable(candidate_id)
        if self._promotion_preview(record, candidate_id=candidate_id) is None:
            raise ValueError("Complete the operation before reviewing its view suggestion")
        status = "under_review" if decision == "save" else "rejected"
        if self._sign_promotion_review is None and record.promotion_status == status:
            return record
        if record.promotion_status != "draft":
            raise ValueError("This view suggestion has already been reviewed")
        if self._sign_promotion_review is not None:
            actor, changed_at = self._sign_promotion_review(record, status)
        else:
            actor, changed_at = "researcher", datetime.now(timezone.utc).isoformat()
        updated = self._candidate_store.record_promotion_status(
            candidate_id, status=status, changed_at=changed_at, actor=actor, reviewer_label=reviewer_label
        )
        return self._audit_update(
            record, updated, "a2ui_promotion_saved" if decision == "save" else "a2ui_promotion_rejected"
        )

    def candidate_provenance(self, candidate_id: str) -> dict[str, Any]:
        """Return the review-safe provenance metadata for one durable candidate.

        The returned provenance dictionary contains safe references (model_run_id,
        context_ref, basket_item_refs), fingerprint hashes, normalized action metadata,
        and generic preview blueprint references without revealing raw research
        content, prompts, credentials, or provider payloads.
        """
        record = self._require_usable(candidate_id)
        raw_prov = getattr(record, "provenance", {})
        prov_dict = raw_prov if isinstance(raw_prov, dict) else {}

        reconstructed: dict[str, Any] = {}

        card_id = record.candidate_id
        reconstructed["workflow_card_id"] = identity_reference_fingerprint(card_id)
        is_verified_capture = _is_verified_lifecycle_capture(card_id, prov_dict, self._lifecycle_hmac_key)

        card_schema_ids = getattr(record, "card_schema_ids", ())
        if "workflow_card_type_ref_sha256" in prov_dict:
            card_type_fp = prov_dict["workflow_card_type_ref_sha256"]
            if is_verified_capture and isinstance(card_type_fp, str) and _is_sha256_digest(card_type_fp.strip(), accept_uppercase=True):
                reconstructed["workflow_card_type_ref_sha256"] = card_type_fp.strip().lower()
            else:
                cleaned_card_type_fp = _clean_provenance_ref_value(card_type_fp)
                if cleaned_card_type_fp is not None and isinstance(cleaned_card_type_fp, str):
                    reconstructed["workflow_card_type_ref_sha256"] = cleaned_card_type_fp
        elif (
            isinstance(card_schema_ids, Sequence)
            and not isinstance(card_schema_ids, (str, bytes))
            and len(card_schema_ids) > 0
        ):
            reconstructed["workflow_card_type_ref_sha256"] = identity_reference_fingerprint(card_schema_ids[0])

        if (
            isinstance(card_schema_ids, Sequence)
            and not isinstance(card_schema_ids, (str, bytes))
            and len(card_schema_ids) > 0
        ):
            reconstructed["card_schema_ref_sha256"] = identity_reference_fingerprint(card_schema_ids[0])
        elif "card_schema_ref_sha256" in prov_dict:
            cleaned_cs_fp = _clean_provenance_ref_value(prov_dict["card_schema_ref_sha256"])
            if cleaned_cs_fp is not None and isinstance(cleaned_cs_fp, str):
                reconstructed["card_schema_ref_sha256"] = cleaned_cs_fp

        safe_refs: dict[str, Any] = {}

        # Capture writes references to safe_references. An unsigned draft
        # can also supply references at the top level for local inspection.
        if _has_safe_references(prov_dict):
            for k_clean, v in _allowlisted_reference_items(prov_dict["safe_references"]):
                # A signed capture already carries fingerprints.
                if is_verified_capture and isinstance(v, str) and _is_sha256_digest(v.strip(), accept_uppercase=True):
                    safe_refs[k_clean] = v.strip().lower()
                elif is_verified_capture and isinstance(v, (list, tuple, set)) and all(
                    isinstance(item, str) and _is_sha256_digest(item.strip(), accept_uppercase=True)
                    for item in v
                ):
                    safe_refs[k_clean] = [item.strip().lower() for item in v]
                else:
                    cleaned_val = _clean_provenance_ref_value(v)
                    if cleaned_val is not None:
                        safe_refs[k_clean] = cleaned_val
        elif not is_verified_capture:
            for k_clean, v in _top_level_reference_items(prov_dict):
                cleaned_val = _clean_provenance_ref_value(v)
                if cleaned_val is not None:
                    safe_refs[k_clean] = cleaned_val

        reconstructed["safe_references"] = safe_refs

        norm_actions = _normalize_action_refs(getattr(record, "action_refs", ()))

        reconstructed["normalized_action_refs"] = norm_actions
        reconstructed["generic_preview_blueprint"] = derive_generic_preview_blueprint(record)

        return reconstructed

    def record_rendered(self, candidate_id: str) -> A2UICandidateRecord:
        record = self._require_capture_for_usage(candidate_id)
        outcome = self._require_declared_terminal_outcome(record, candidate_id=candidate_id)
        if _require_step(LifecycleEvent.RENDER, outcome, candidate_id) is Step.KEEP:
            # Client acknowledgements can be retried after a reconnect or
            # restart.  The first durable render event remains authoritative;
            # a duplicate acknowledgement must not turn a successful render
            # into a lifecycle error or add misleading duplicate audit data.
            return record
        return self._record_usage(record, candidate_id, usage_outcome=USAGE_RENDERED, event_name="a2ui_surface_rendered")

    def record_dismissed(self, candidate_id: str) -> A2UICandidateRecord:
        record = self._require_capture_for_usage(candidate_id)
        outcome = self._require_declared_terminal_outcome(record, candidate_id=candidate_id)
        if _require_step(LifecycleEvent.DISMISS, outcome, candidate_id) is Step.KEEP:
            # Dismiss notifications may be delivered more than once while a
            # client tears down, and a client can send its dismissal after a
            # successful action while it tears the card down.  Neither is a
            # new terminal outcome: preserve the initial audit event and the
            # durable action evidence needed to reconcile a later mutation.
            return record
        return self._record_usage(record, candidate_id, usage_outcome=USAGE_DISMISSED, event_name="a2ui_surface_dismissed")

    def record_action(self, candidate_id: str, *, action_id: str) -> A2UICandidateRecord:
        return self._record_action(self._require_capture_for_usage(candidate_id), candidate_id, action_id=action_id)

    def _record_action(self, record: A2UICandidateRecord, candidate_id: str, *, action_id: str) -> A2UICandidateRecord:
        """Record an action on a record the caller has looked up and checked valid."""
        allowed_action_ids = {str(action["id"]) for action in record.action_refs}
        if action_id not in allowed_action_ids:
            raise ValueError(
                "A2UI action is not declared by candidate "
                f"{_error_refs(candidate_id, action_id=action_id)}"
            )
        outcome = _require_declared_outcome(record, candidate_id=candidate_id, allowed_action_ids=allowed_action_ids)
        step = USAGE_TRANSITIONS[LifecycleEvent.ACT][outcome.kind]
        if step is Step.BY_ACTION and outcome.action_id == action_id:
            # Terminal action acknowledgements can be replayed after the
            # workflow mutation succeeds but the client loses its response.
            # The encrypted candidate already holds the authoritative outcome;
            # preserve its single audit event instead of treating a safe retry
            # as a failed action or duplicating usage evidence.
            return record
        if step is not Step.PROCEED:
            raise _rejection(LifecycleEvent.ACT, candidate_id)
        if action_id in _NON_TERMINAL_ACTIONS:
            # Preview and other non-terminal actions must leave the card rendered:
            # an Apply/Reject decision still has to validate its exact declared target
            # before it can mutate workflow state.
            self._record("a2ui_surface_acted_on", record, action_id=action_id)
            return record
        return self._record_usage(record, candidate_id, usage_outcome=UsageOutcome.acted_on(action_id),
                                  event_name="a2ui_surface_acted_on", action_id=action_id)

    def record_non_mutating_action(self, candidate_id: str, *, action_id: str) -> A2UICandidateRecord:
        """Record a client acknowledgement that cannot claim engine-authoritative execution.

        The executor calls ``record_action`` after a validated mutation or
        policy-sensitive AppAction completes. This separate client path accepts
        only the allowlisted actions that change no engine state, so a rendered
        card cannot record a mutating or policy-sensitive outcome without
        AppAction policy revalidation, confirmation, and exact target binding.
        """
        record = self._require_candidate(candidate_id)
        if (
            not isinstance(action_id, str)
            or action_id not in _CLIENT_ACKNOWLEDGEABLE_A2UI_ACTIONS
            or is_policy_sensitive_action(action_id)
        ):
            raise ValueError(
                "A2UI mutation outcomes must be recorded by the AppAction executor "
                f"{_error_refs(action_id=action_id)}"
            )
        self._require_valid(record)
        self._require_usage_signature(record)
        return self._record_action(record, candidate_id, action_id=action_id)

    def reconcile_action(self, candidate_id: str, *, action_id: str) -> A2UICandidateRecord:
        """Record a completed action whose immediate lifecycle write failed.

        A mutation may complete even when its immediate lifecycle write fails.
        A still-rendered surface records the action normally. If the user
        subsequently dismisses the surface (or another lifecycle update
        advances it), reconciliation retains that later outcome and records an
        audit event that the action was reconciled.

        One case replaces the later outcome: when the stored outcome is a
        conflicting patch decision (apply after reject, or reject after
        apply), the reconciled patch decision overwrites it, because the
        completed mutation is authoritative. Both action events stay in audit.
        """
        record = self._require_capture_for_usage(candidate_id)
        outcome = self._require_declared_terminal_outcome(record, candidate_id=candidate_id)
        step = _require_step(LifecycleEvent.RECONCILE, outcome, candidate_id)
        allowed_action_ids = {str(action["id"]) for action in record.action_refs}
        if action_id not in allowed_action_ids:
            raise ValueError(
                "A2UI action is not declared by candidate "
                f"{_error_refs(candidate_id, action_id=action_id)}"
            )
        if step is Step.PROCEED:
            return self._record_action(record, candidate_id, action_id=action_id)
        completed_action = outcome.action_id
        if step is Step.BY_ACTION and _is_conflicting_patch_decision(completed_action, action_id):
            # The patch mutation completed before its lifecycle write failed.
            # A later UI action cannot revise that completed mutation: restore
            # its durable decision while retaining both action events in audit.
            return self._record_usage(
                record,
                candidate_id,
                usage_outcome=UsageOutcome.acted_on(action_id),
                event_name="a2ui_surface_action_reconciliation_conflict",
                action_id=action_id,
                superseded_action_id=completed_action,
                superseded_usage_outcome=record.usage_outcome,
                resolution="authoritative_mutation_decision_restored",
            )
        if step is Step.BY_ACTION and completed_action != action_id:
            self._record(
                "a2ui_surface_action_reconciliation_conflict",
                record,
                action_id=action_id,
                preserved_usage_outcome=record.usage_outcome,
                preserved_action_id=completed_action,
            )
            return record
        self._record(
            "a2ui_surface_action_reconciliation_preserved_outcome",
            record,
            action_id=action_id,
            preserved_usage_outcome=record.usage_outcome,
        )
        return record

    def validate_action_binding(
        self,
        candidate_id: str,
        *,
        action_id: str,
        target: dict[str, object],
    ) -> A2UICandidateRecord:
        """Verify that a rendered candidate declared this exact action target.

        This is deliberately separate from ``record_action`` so callers can
        fail closed before a user-visible mutation begins.  Candidate IDs are
        still caller supplied, but they are only accepted when their persisted
        action reference owns the requested target.
        """
        record = self._require_capture_for_usage(candidate_id)
        # Binding reads only whether the surface is rendered, so any other
        # stored value, recognized or not, is rejected here.
        _require_step(LifecycleEvent.BIND, UsageOutcome.parse(record.usage_outcome), candidate_id)
        if not any(
            isinstance(action, dict)
            and action.get("id") == action_id
            and self._declares_target(action.get("payload"), target)
            for action in record.action_refs
        ):
            raise ValueError(
                "A2UI candidate does not declare the requested action for the requested target "
                f"{_error_refs(candidate_id, action_id=action_id)}"
            )
        return record

    @staticmethod
    def _declares_target(payload: object, target: dict[str, object]) -> bool:
        # ``all`` would accept an empty target, allowing a caller to attribute
        # any rendered action to a candidate without proving the mutation's
        # durable target.  It would also accept a target containing only one
        # of several declared identity references.  Binding checks are a
        # policy boundary, so fail closed unless the caller supplies every
        # durable identity reference declared by the action.
        if not isinstance(target, dict) or not target or not isinstance(payload, dict):
            return False
        identity_keys = {
            key
            for key in payload
            if isinstance(key, str) and key.endswith(("_id", "_ref", "_hash"))
        }
        if not identity_keys.issubset(target):
            return False
        # A caller must not be able to attach arbitrary extra fields simply
        # because their values happen to be ``None`` in the declared payload.
        # This remains an exact binding check, rather than a partial identity
        # check, at the policy boundary before a workflow mutation runs.
        if not set(target).issubset(payload):
            return False
        return all(_declared_target_value_matches(payload.get(key), value) for key, value in target.items())

    def record_feedback(self, candidate_id: str, *, feedback: str) -> A2UICandidateRecord:
        if not isinstance(feedback, str) or not feedback.strip():
            raise ValueError("feedback must be a non-empty string")
        if "\x00" in feedback:
            raise ValueError("feedback must not contain null characters")
        if len(feedback) > 4096:
            raise ValueError("feedback length must not exceed 4096 characters")
        record = self._require_capture_for_usage(candidate_id)
        outcome = self._require_declared_terminal_outcome(record, candidate_id=candidate_id)
        _require_step(LifecycleEvent.FEEDBACK, outcome, candidate_id)
        if record.feedback == feedback:
            # Explicit feedback acknowledgements may be retried after a client
            # reconnect or restart.  The encrypted candidate already contains
            # the authoritative value, so avoid creating a duplicate audit
            # event for the same user decision.
            return record
        updated = self._candidate_store.record_usage_feedback(candidate_id, feedback=feedback)
        # Keep feedback inside encrypted candidate storage. The audit trail
        # carries a stable digest and length so trust review can link the
        # explicit feedback outcome without copying research content.
        return self._audit_update(
            record,
            updated,
            "a2ui_surface_feedback_recorded",
            has_feedback=True,
            feedback_sha256=hashlib.sha256(feedback.encode("utf-8")).hexdigest(),
            feedback_char_count=len(feedback),
        )

    def _record_usage(
        self,
        record: A2UICandidateRecord,
        candidate_id: str,
        *,
        usage_outcome: UsageOutcome,
        event_name: str,
        **extra: object,
    ) -> A2UICandidateRecord:
        """Store a usage outcome for a record the caller has already validated."""
        updated = self._candidate_store.record_usage_feedback(candidate_id, usage_outcome=usage_outcome.stored)
        return self._audit_update(record, updated, event_name, **extra)

    def _audit_update(
        self,
        prior: A2UICandidateRecord,
        updated: A2UICandidateRecord,
        name: str,
        **extra: object,
    ) -> A2UICandidateRecord:
        """Audit a stored update, restoring the prior row if the audit write fails.

        Under the app service the surrounding project transaction rolls the
        update back anyway; an autocommitting store needs this compensation
        so that no lifecycle outcome survives without its audit event.
        """
        try:
            self._record(name, updated, **extra)
        except Exception as audit_exc:
            try:
                self._candidate_store.save_candidate(prior)
            except Exception as rollback_exc:
                raise RuntimeError(
                    f"A2UI lifecycle audit event failed ({type(audit_exc).__name__}) and restoring candidate "
                    f"{_error_refs(prior.candidate_id)} "
                    f"failed ({type(rollback_exc).__name__})"
                ) from audit_exc
            raise
        return updated

    def _require_candidate(self, candidate_id: str) -> A2UICandidateRecord:
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            raise ValueError(
                "A2UI candidate_id must be a non-empty string "
                f"{_error_refs(candidate_id)}"
            )
        record = self._candidate_store.get_candidate(candidate_id)
        if record is None:
            raise KeyError(
                "A2UI candidate not found "
                f"{_error_refs(candidate_id)}"
            )
        return record

    def _require_capture_for_usage(self, candidate_id: str) -> A2UICandidateRecord:
        record = self._require_usable(candidate_id)
        self._require_usage_signature(record)
        return record

    def _require_usage_signature(self, record: A2UICandidateRecord) -> None:
        if not _is_verified_lifecycle_capture(record.candidate_id, record.provenance, self._lifecycle_hmac_key):
            raise ValueError("A2UI action requires a verified project capture")

    def _require_usable(self, candidate_id: str) -> A2UICandidateRecord:
        """Look up a stored candidate once and require it to be valid or fallback."""
        record = self._require_candidate(candidate_id)
        self._require_valid(record)
        return record

    @staticmethod
    def _require_valid(record: A2UICandidateRecord) -> None:
        if not record.is_valid:
            raise ValueError(
                "A2UI candidate must be valid or fallback before surface lifecycle use "
                f"{_error_refs(record.candidate_id)}"
            )

    @staticmethod
    def _require_declared_terminal_outcome(record: A2UICandidateRecord, *, candidate_id: str) -> UsageOutcome:
        """Keep unrelated lifecycle updates from concealing a corrupt action outcome."""
        return _require_declared_outcome(
            record,
            candidate_id=candidate_id,
            allowed_action_ids={str(action["id"]) for action in record.action_refs},
        )

    def _record(
        self,
        name: str,
        record: A2UICandidateRecord,
        **extra: object,
    ) -> AuditEvent | None:
        metadata: dict[str, object] = {
            # Candidate IDs originate with generated workflow cards.  They are
            # durable storage keys, but are not necessarily safe audit text:
            # a provider or a caller could have embedded research-derived text
            # in one.  Keep the audit trail correlatable without copying that
            # value outside encrypted candidate storage.
            "candidate_ref_sha256": identity_reference_fingerprint(record.candidate_id),
            "a2ui_version": record.a2ui_version,
            "validation_status": record.validation_status,
            # Card schema IDs arrive with the generated surface and can carry
            # provider-derived text.  Retain only safe topology and stable
            # correlation values outside encrypted candidate storage.
            "card_schema_count": len(record.card_schema_ids),
            "card_schema_layouts": [
                REVIEW_EXPORT_GENERIC_CARD_TYPE
                if card_schema_id in _GENERIC_CARD_SCHEMA_IDS
                else REVIEW_EXPORT_UNKNOWN_CARD_TYPE
                for card_schema_id in record.card_schema_ids
            ],
            "card_schema_ref_sha256": [
                identity_reference_fingerprint(card_schema_id)
                for card_schema_id in record.card_schema_ids
            ],
            # Action identifiers are generated-surface input too.  Preserve
            # correlation for trust review without treating a malicious or
            # provider-derived identifier as audit-safe text.
            "action_ref_sha256": [
                identity_reference_fingerprint(str(action["id"]))
                for action in record.action_refs
            ],
            "usage_outcome": _audit_safe_usage_outcome(record.usage_outcome),
            **_audit_safe_extra(extra),
            # The candidate retains its encrypted provenance record, while
            # every lifecycle event keeps a stable link to that exact snapshot.
            # Never copy model/context/provider values into audit metadata.
            "provenance_sha256": _provenance_fingerprint(record.provenance),
        }
        if self._audit_sink is not None:
            self._audit_sink(name, metadata)
            return None
        assert self._audit_log is not None
        return self._audit_log.record(name=name, metadata=metadata)


def _a2ui_reference_fingerprint(value: object) -> str | None:
    """Return a stable, content-free reference suitable for candidate provenance."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    return identity_reference_fingerprint(value)


def _a2ui_redacted_value(value: object) -> object:
    """Return a fixed, contract-shaped replacement for generated action data."""
    if isinstance(value, str):
        return "[REDACTED]"
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 0
    if isinstance(value, float):
        return 0.0
    if isinstance(value, list):
        return []
    if isinstance(value, dict):
        return {}
    return None


def _is_identity_marker(value: object) -> bool:
    """Return whether value is already a redacted identity reference."""
    if not isinstance(value, str) or not value.startswith(_IDENTITY_MARKER_PREFIX):
        return False
    digest = value.removeprefix(_IDENTITY_MARKER_PREFIX)
    return digest == "None" or _is_sha256_digest(digest)


def redact_candidate_action_refs(
    actions: Sequence[dict[str, Any]],
    *,
    keep_identity_markers: bool = False,
) -> list[dict[str, Any]]:
    """Build contract-valid candidate action refs without generated values.

    Identity fields are deliberately retained as digests: the lifecycle policy
    uses them to prove that an apply/reject request targets the exact persisted
    candidate.  Every other generated value is replaced with a fixed value of
    the same contract type before encrypted candidate persistence.

    With ``keep_identity_markers`` an identity value that is already a digest
    marker is kept, which makes the redaction idempotent for capture.
    """
    safe_actions: list[dict[str, Any]] = []
    for action in actions:
        if not isinstance(action, dict):
            raise ValueError("Workflow card actions must be objects")
        action_id = action.get("id")
        if not isinstance(action_id, str) or not action_id or action_id not in ALLOWED_ACTION_IDS:
            raise ValueError(f"Unsupported A2UI action ID: {action_id}")
        payload = action.get("payload")
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            raise ValueError("Workflow card action payload must be an object")
        schema_fields = _ACTION_SCHEMAS.get(action_id, {})
        safe_payload: dict[str, Any] = {}
        for key, value in payload.items():
            if key.endswith(("_id", "_ref", "_hash")):
                if keep_identity_markers and _is_identity_marker(value):
                    safe_payload[key] = value
                else:
                    safe_payload[key] = f"{_IDENTITY_MARKER_PREFIX}{_a2ui_reference_fingerprint(value)}"
            elif key in schema_fields:
                expected_type = schema_fields[key]
                if expected_type is str:
                    safe_payload[key] = "[REDACTED]"
                elif expected_type is int:
                    safe_payload[key] = 0
                elif expected_type is float:
                    safe_payload[key] = 0.0
                elif expected_type is bool:
                    safe_payload[key] = False
                elif expected_type is list:
                    safe_payload[key] = []
                elif expected_type is dict:
                    safe_payload[key] = {}
                else:
                    safe_payload[key] = _a2ui_redacted_value(value)
            else:
                safe_payload[key] = _a2ui_redacted_value(value)
        safe_action: dict[str, Any] = {
            "id": action.get("id"),
            "label": "[REDACTED_ACTION_LABEL]",
            "payload": safe_payload,
        }
        if action.get("confirm") is not None:
            safe_action["confirm"] = {"title": "[REDACTED_CONFIRMATION]"}
        if action.get("policy_sensitive") is True or is_policy_sensitive_action(action_id):
            safe_action["policy_sensitive"] = True
        safe_actions.append(safe_action)
    return safe_actions


_NO_REF = object()


def _error_refs(candidate_id: object = _NO_REF, *, action_id: object = _NO_REF) -> str:
    """Return the "(candidate_ref_sha256=..., action_ref_sha256=...)" suffix for error text.

    Errors name a candidate or an action only by fingerprint. A value that
    cannot be fingerprinted is named "unavailable", so building the message
    never replaces the error being reported.
    """
    refs: list[str] = []
    if candidate_id is not _NO_REF:
        refs.append(f"candidate_ref_sha256={_error_reference_fingerprint(candidate_id)}")
    if action_id is not _NO_REF:
        refs.append(f"action_ref_sha256={_error_reference_fingerprint(action_id)}")
    return f"({', '.join(refs)})"


def _rejection(event: LifecycleEvent, candidate_id: str) -> ValueError:
    return ValueError(f"{REJECTION_MESSAGES[event]} {_error_refs(candidate_id)}")


def _require_step(event: LifecycleEvent, outcome: UsageOutcome, candidate_id: str) -> Step:
    """Return what the event does from this outcome, raising where it is rejected."""
    step = USAGE_TRANSITIONS[event][outcome.kind]
    if step is Step.REJECT:
        raise _rejection(event, candidate_id)
    return step


def _require_declared_outcome(
    record: A2UICandidateRecord,
    *,
    candidate_id: str,
    allowed_action_ids: set[str],
) -> UsageOutcome:
    """Reject persisted lifecycle outcomes that cannot belong to this candidate."""
    outcome = UsageOutcome.parse(record.usage_outcome)
    if outcome.kind is UsageKind.UNRECOGNIZED:
        # Candidate rows can outlive the client that created them.  A restart
        # must not turn arbitrary restored text into a recognized lifecycle
        # state by overwriting it with a later dismissal or action outcome.
        raise ValueError(
            "Persisted A2UI usage outcome is not recognized "
            f"{_error_refs(candidate_id)}"
        )
    if outcome.kind is UsageKind.ACTED_ON and outcome.action_id not in allowed_action_ids:
        # A restart may expose a persisted terminal outcome before the client
        # receives its acknowledgement.  It must never be reconciled into new
        # audit evidence or influence a later mutation decision.
        raise ValueError(
            "Persisted A2UI action outcome is not declared by candidate "
            f"{_error_refs(candidate_id, action_id=outcome.action_id)}"
        )
    return outcome


# Event-level action identifiers and the audit keys that carry their digests.
# audit/redaction.py keeps these exact key names, so they are spelled out here
# rather than built by concatenation; a test pins both sides. Two other action
# digest spellings are distinct on purpose: ``action_ref_sha256`` lists the
# candidate's declared actions, and ``[ACTION_SHA256]`` marks the action inside
# an audit-safe usage outcome.
_AUDIT_ACTION_ID_KEYS = {
    "action_id": "action_id_sha256",
    "superseded_action_id": "superseded_action_id_sha256",
    "preserved_action_id": "preserved_action_id_sha256",
}


def _audit_safe_extra(extra: dict[str, object]) -> dict[str, object]:
    """Project caller-supplied lifecycle metadata into an audit-safe shape.

    Lifecycle events are trust-review evidence, but their callers can hold
    generated model/context data.  Keep the small set of deliberate scalar
    fields readable and fingerprint every other value rather than relying on
    each future call site to remember the provider-payload boundary.
    """
    safe: dict[str, object] = {}
    for key, value in extra.items():
        if key in _AUDIT_ACTION_ID_KEYS:
            safe[_AUDIT_ACTION_ID_KEYS[key]] = identity_reference_fingerprint(value)
        elif key.endswith("usage_outcome") and isinstance(value, str):
            safe[key] = _audit_safe_usage_outcome(value)
        elif key == "has_feedback" and isinstance(value, bool):
            safe[key] = value
        elif key == "feedback_sha256" and _is_sha256_digest(value):
            safe[key] = value
        elif key == "feedback_char_count" and isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            safe[key] = value
        elif key == "resolution" and value == "authoritative_mutation_decision_restored":
            safe[key] = value
        else:
            safe[f"{key}_sha256"] = identity_reference_fingerprint(value)
    return safe


def _declared_target_value_matches(declared: object, requested: object) -> bool:
    """Compare a persisted action target without retaining raw identity values."""
    if isinstance(declared, str) and declared.startswith("[IDENTITY_SHA256]"):
        expected_fp = declared.removeprefix("[IDENTITY_SHA256]")
        try:
            return identity_reference_fingerprint(requested) == expected_fp
        except _UNFINGERPRINTABLE_ERRORS:
            return False
    return declared == requested


__all__ = [
    "REVIEW_EXPORT_GENERIC_CARD_TYPE",
    "REVIEW_EXPORT_UNKNOWN_CARD_TYPE",
    "A2UISurfaceLifecycle",
    "derive_generic_preview_blueprint",
    "identity_reference_fingerprint",
    "redact_candidate_action_refs",
]
