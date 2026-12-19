from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Callable, Iterable, Literal, NamedTuple
import uuid

from exegesis_engine.audit.secret_shapes import AUDIT_SECRET_VALUE_RE as _SECRET_VALUE_RE

__all__ = [
    "sanitize_audit_payload",
    "audit_field_redaction_marker",
    "normalize_audit_key",
    "sanitize_audit_event_name",
    "sanitize_audit_event_id",
    "sanitize_audit_timestamp",
    "parse_audit_timestamp",
    "is_registered_action_id",
    "is_registered_action_outcome",
    "is_registered_audit_event_name",
    "is_valid_redaction_envelope",
    "is_canonical_digest_or_fingerprint",
    "is_safe_audit_usage_outcome",
    "is_audit_provenance_type_key",
    "is_terminal_audit_outcome_key",
    "is_terminal_audit_status",
    "is_terminal_audit_status_key",
    "is_opaque_structural_identifier",
    "is_trusted_error_value",
    "is_allowlisted_reason_code",
    "sanitize_audit_reason",
    "TRANSCRIPT_OR_UNVERIFIED_SOURCE_REASON",
    "GENERATED_SURFACE_LIFECYCLE_ACTION_IDS",
    "MODEL_REQUEST_OBSERVATION_PHASES",
    "NOTEBOOK_MODEL_REQUEST_MODES",
    "PROVENANCE_RECORD_ACTION_IDS",
    "PROMOTION_REVIEW_SOURCES",
    "SIGNED_PROMOTION_REVIEW_EVENT",
    "PROJECT_REMOVAL_REQUEST_EVENT",
    "PROJECT_REMOVAL_FAILED_EVENT",
    "PROJECT_REMOVAL_COMPLETED_EVENT",
    "PROJECT_REMOVAL_EVENT_TYPES",
    # Policy pieces other packages share; bound at the end of this module.
    "SENSITIVE_IDENTIFIER_TOKENS",
    "CONTENT_IDENTIFIER_TOKENS",
    "PRODUCTION_EXECUTABLE_ACTION_IDS",
    "KNOWN_CANONICAL_ACTION_IDS",
    "ALLOWLISTED_PROVENANCE_TYPES",
    "STRICT_PRINCIPAL_RE",
    "TRUSTED_ERROR_TYPES",
    "TRUSTED_STRUCTURAL_ERROR_CODES",
    "FINGERPRINT_PREFIX_LENGTH",
    "SUPPORT_BUNDLE_SOURCE_KINDS",
    "SUPPORT_SOURCE_REF_PREFIX",
    "audit_fingerprint",
    "text_fingerprint",
    "mapping_key_fingerprint",
    "event_name_fingerprint",
    "event_id_fingerprint",
    "identifier_fingerprint",
    "error_fingerprint",
    "identifier_reference_candidates",
    "is_credential_key",
    "is_event_id_key",
    "is_event_ids_key",
    "is_path_like",
    "is_safe_action_syntax",
    "is_safe_canonical_event_action_id",
    "tokenize_identifier",
]

_CANONICAL_EVENT_FINGERPRINT_RE = re.compile(
    r"^(?:(?:evt|event)[-_]fingerprint[-_][0-9a-fA-F]{16,64}|(?:event_fp|evt_fp)[_-][0-9a-fA-F]{16,64}|\[IDENTITY_SHA256\][0-9a-fA-F]{16,64})$"
)

_SAFE_DEVICE_SIGNATURE_RE = re.compile(
    r"^(?:(?:ed25519|ecdsa|rsa|sig|secp256k1|signature):[A-Za-z0-9+/=_-]{8,512}|sig_[0-9a-fA-F]{16,256}|[0-9a-fA-F]{32,256})$"
)
_STRICT_PRINCIPAL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ALLOWED_PRINCIPAL_ROLE_TOKENS = frozenset(
    {
        "system",
        "user",
        "user_ui",
        "ui",
        "cli",
        "local",
        "reviewer",
        "integrator",
        "planner",
        "assistant",
        "model",
        "worker",
        "operator",
        "admin",
        "researcher",
        "human",
        "human_pi",
        "authoritative",
        "app",
        "trusted",
        "lead",
        "author",
        "auditor",
        "supervisor",
        "qual",
        "coder",
        "analyst",
        "proposer",
        "editor",
        "valid",
        "hand",
        "initiator",
        "decision",
        "maker",
        "evaluator",
        "principal",
        "save",
        "content",
    }
)
_EXACT_FIXED_SENTINELS = frozenset(
    {
        "[REDACTED]",
        "[REDACTED_SECRET]",
        "[TRUNCATED]",
        "[UNTRACKED]",
        "[EXCLUDED]",
        "[REDACTED_ACTION_LABEL]",
        "[REDACTED_CONFIRMATION]",
    }
)
_VALID_DIGEST_MARKER_RE = re.compile(
    r"^\[(IDENTITY_SHA256|ACTION_SHA256|USAGE_OUTCOME_SHA256)\][0-9a-fA-F]{16,64}$"
)
_ACTION_ID_FINGERPRINT_RE = re.compile(r"(?:action_fp[_-]|action-fingerprint-)[0-9a-fA-F]{16,64}")
_FTS_ONLY_QUERY_PREFIXES = frozenset(
    {
        "force-exact-only:",
        "literal-phrase-only:",
        "exact-phrase-only:",
        "force-literal-only:",
        "force-fts-only:",
        "exact-phrase:",
        "literal-phrase:",
        "force-literal:",
        "literal-first:",
        "force-exact:",
        "exact-first:",
        "exact-only:",
        "fts-first:",
        "force-fts:",
        "fts-only:",
        "literal-only:",
        "literal:",
        "keyword:",
        "exact:",
        "fts:",
    }
)
_SENSITIVE_IDENTIFIER_TOKENS = frozenset(
    {
        "patient",
        "subject",
        "client",
        "interview",
        "interviewee",
        "transcript",
        "transcription",
        "trauma",
        "hiv",
        "aids",
        "positive",
        "negative",
        "diagnosis",
        "clinical",
        "disclosed",
        "disclosure",
        "confidential",
        "secret",
        "private",
        "ssn",
        "jane",
        "john",
        "doe",
        "amy",
        "smith",
        "robert",
        "syphilis",
        "medical",
        "study",
        "therapy",
        "therapist",
        "consent",
        "identifiable",
        "identifying",
        "pii",
        "phi",
        "p42",
        "story",
        "diabetes",
        "genomic",
        "variant",
        "oncology",
        "biopsy",
        "cardiology",
        "viral",
        "metrics",
        "psychiatric",
        "evaluation",
        "pediatric",
        "intake",
        "neurology",
        "eeg",
        "waveform",
    }
)

_CONTENT_IDENTIFIER_TOKENS = frozenset(
    {
        "alice",
        "bob",
        "charlie",
        "research",
        "note",
        "notes",
        "record",
        "records",
        "trial",
        "trials",
        "encounter",
        "encounters",
        "observation",
        "observations",
        "participant",
        "participants",
        "interview",
        "interviews",
        "patient",
        "patients",
        "clinical",
        "diagnostic",
        "diagnostics",
        "therapy",
        "therapies",
        "subject",
        "subjects",
        "medical",
        "study",
        "studies",
        "corpus",
        "literature",
        "protocol",
        "protocols",
        "researchprotocol",
        "researchprotocols",
    }
)
_SENSITIVE_KEY_TERMS = frozenset(
    {
        "access_token",
        "api_key",
        "auth",
        "authorization",
        "client_secret",
        "credential",
        "database_key",
        "deepseek_r6_key",
        "hashicorp_token",
        "private_key",
        "project_key",
        "provider_key",
        "recovery_key",
        "recovery_secret",
        "secret_key",
        "session_token",
        "token",
        "vault_key",
    }
)
_CONTENT_KEY_TERMS = frozenset(
    {
        "actor_description",
        "body",
        "comment",
        "completion",
        "confidential_title",
        "content",
        "context",
        "custom_notes",
        "decision_reason",
        "description",
        "document_content",
        "error",
        "error_detail",
        "error_message",
        "error_trace",
        "excerpt",
        "file_path",
        "input",
        "instruction",
        "label",
        "message",
        "name",
        "new_path",
        "new_title",
        "newtitle",
        "note",
        "old_path",
        "original_text",
        "original_title",
        "query_text",
        "participant",
        "participant_alias",
        "participant_description",
        "participant_notes",
        "path",
        "preview_text",
        "project_path",
        "prompt",
        "proposed_text",
        "query",
        "raw_text",
        "relative_path",
        "response",
        "result_document_content",
        "snippet",
        "source_name",
        "source_path",
        "summary",
        "system_prompt",
        "target_extra",
        "target_name",
        "targetextra",
        "text",
        "title",
        "title_hint",
        "titlehint",
        "transcript",
        "transcripts",
        "trash_path",
        "untrusted_body",
        "untrusted_instruction",
        "untrusted_prompt",
        "untrusted_quote",
        "untrusted_text",
        "user_instruction",
        "user_text",
    }
)
_TRUSTED_SOURCE_ENUMS = frozenset(
    {
        "a2ui",
        # Entry points of the user interface, named as a request's source.
        "autosave",
        "button",
        "notebook",
        "palette",
        "shortcut",
        "fts_excerpt_lookup",
        "fts_retrieval_result",
        "fts_shortlist",
        "hybrid_shortlist",
        "vector_shortlist",
        "cache",
        "cli",
        "coordinator",
        "desktop",
        "fallback",
        "file",
        "fts",
        "hybrid",
        "import",
        "local",
        "manual",
        "model",
        "model_tool",
        "remote",
        "revise_from_basket",
        "revise_selection",
        "runtime",
        "sqlite",
        "system",
        "user",
        "user_ui",
        "validated",
        "vector",
    }
)

# Support-bundle source kinds are a closed diagnostic taxonomy.  Audit
# projections may retain these labels because they describe the provenance
# shape, not research content; every other caller-provided source kind is
# reduced to ``unknown``.
SUPPORT_BUNDLE_SOURCE_KINDS = frozenset(
    {
        "audit_event",
        "basket",
        "basket_lifecycle",
        "device_authorization",
        "diagnostic",
        "document",
        "document_block",
        "document_version",
        "indexing_queue",
        "notebook",
        "notebook_compaction",
        "project_metadata",
        "provider",
        "segment_anchor",
        "unknown",
    }
)
_SUPPORT_BUNDLE_SOURCE_KINDS = SUPPORT_BUNDLE_SOURCE_KINDS
SUPPORT_SOURCE_REF_PREFIX = "support-source:"
_SUPPORT_SOURCE_REF = re.compile(rf"{re.escape(SUPPORT_SOURCE_REF_PREFIX)}(?:[0-9]+|unknown)")
_TRUSTED_SCALAR_KEYS = frozenset(
    {
        "action",
        "action_id",
        "action_name",
        "action_run_id",
        "action_target",
        "active",
        "actor",
        "actor_kind",
        "approver",
        "artifact_kinds",
        "artifact_sequence",
        "author",
        "author_id",
        "author_principal_id",
        "authoritative_principal",
        "base_url",
        "base_version",
        "base_version_id",
        "basket_item_id",
        "basket_item_refs",
        "basket_promotion_ready",
        "block_ids",
        "caller_run_id",
        "candidate_id",
        "candidate_resolution",
        "captured_version_is_latest",
        "card",
        "card_schema_id",
        "card_schema_layouts",
        "card_type",
        "card_usage_outcome",
        "category",
        "clean_id",
        "committed_by",
        "confirm",
        "confirmed",
        "confidentiality_profile",
        "content_origin_actor",
        "content_origin_actor_kind",
        "context_ref",
        "created_at",
        "decision",
        "decision_action",
        "decision_actor",
        "decision_maker",
        "decision_timestamp",
        "deduplicated",
        "deferred",
        "degraded_audit_retention",
        "deleted_event_ids",
        "device_instance_id",
        "device_sequence",
        # The storage layer's canonical mutation attribution keys
        # (_CANONICAL_MUTATION_ATTRIBUTION_KEYS); values keep their own policy.
        "device_sequence_number",
        "device_signature",
        "doc_id",
        "doc_type",
        "doc_version",
        "document_id",
        "document_source_id",
        "document_type",
        "document_version_id",
        "enabled",
        "engine_run",
        "error_name",
        "error_type",
        "event_name",
        "event_names",
        "event_sequence",
        "event_type",
        "exception_type",
        "execution_mode",
        "execution_outcome",
        "export_final",
        "export_final_attached",
        "export_preview",
        "export_preview_attached",
        "failure_type",
        "format",
        "fts_only_request_prefix",
        "generation_mode",
        "has_error",
        "hit_count",
        "id",
        "identity_scope",
        "initiated_by",
        "initiator",
        "initiator_principal_id",
        "instruction_hash",
        "instruction_message_id",
        "intended_target",
        "intent",
        "item_id",
        "item_type",
        "items_processed",
        "key_name",
        "kind",
        "lifecycle_filter",
        "lifecycle_scope",
        "lifecycle_status",
        "lifecycle_suppression",
        "llm_base_url",
        "locality",
        "lookup_entrypoint",
        "lookup_resolution",
        "latest_artifact_id",
        "latest_event_id",
        "latest_failure_artifact_id",
        "max_results",
        "merge_policy",
        "merge_policy_version",
        "mode",
        "model",
        "model_base_url",
        "model_id",
        "model_outcome",
        "model_run_id",
        "mutation_actor",
        "mutation_kind",
        "needs_review",
        "new_needs_review",
        "new_profile",
        "old_needs_review",
        "old_profile",
        "operation",
        "operation_id",
        "operation_name",
        "origin",
        "origin_actor_kind",
        "outcome",
        "parent_version_ids",
        "patch_applied",
        "patch_decision",
        "patch_id",
        "patch_proposal",
        "patch_proposed",
        "patch_rejected",
        "pending_patch_proposals",
        "policy_sensitive",
        "prefer_exact_matches",
        "preserved_usage_outcome",
        "preview_status",
        "principal",
        "priority",
        "producing_model_id",
        "producing_provider",
        "producing_runtime",
        "profile",
        "project_id",
        "proposal_id",
        "proposal_status",
        "provenance_type",
        "provider",
        "provider_kind",
        "provider_lock",
        "provider_metadata",
        "query_intent",
        "raw_workflow_card_type",
        "redacted_failed_result",
        "redaction_policy",
        "rendered_surface_id",
        "requested_by",
        "requires_confirmation",
        "request_args",
        "request_event_name",
        "request_id",
        "resolution",
        "resolution_actor",
        "response_event_name",
        "restore_mode",
        "resulting_version",
        "resulting_version_id",
        "retained_event_ids",
        "retrieval_attached",
        "retrieval_backend",
        "retrieval_constraints",
        "retrieval_evidence",
        "retrieval_resolution",
        "retrieval_result",
        "role",
        "rollback_db_event_ids",
        "rollback_error",
        "rollback_log_event_ids",
        "run_aborted",
        "run_cancelled",
        "run_completed",
        "run_expired",
        "run_failed",
        "run_flow_manifest",
        "run_lifecycle",
        "run_plan",
        "run_planned",
        "run_provenance",
        "run_provenance_captured",
        "run_started",
        "runtime",
        "schema_version",
        "scope",
        "section_hint",
        "sequence_id",
        "session_id",
        "source_id",
        "source_index",
        "source_kind",
        "source_ref",
        "source_run_id",
        "source_status",
        "source_strategy",
        "source_version",
        "stage",
        "status",
        "strategies",
        "strategies_used",
        "active_strategy_ids",
        "success",
        "summary_error_message",
        "summary_error_type",
        "summary_source",
        "superseded_usage_outcome",
        "surface_id",
        "target",
        "target_document_id",
        "target_id",
        "target_type",
        "target_version",
        "terminal_artifact_refs",
        "terminal_artifact_sequence",
        "terminal_event_refs",
        "terminal_event_sequence",
        "terminal_outcome",
        "timestamp",
        "trash_id",
        "type",
        "updated_at",
        "urgency",
        "usage_outcome",
        "user_role",
        "valid",
        "validation_status",
        "vector_candidate_filter",
        "version",
        "version_id",
        "visible",
        "event_signature",
        "signature",
        "signature_valid",
    }
)

TRANSCRIPT_OR_UNVERIFIED_SOURCE_REASON = "transcript_or_unverified_source"

_ALLOWLISTED_REASON_CODES = frozenset(
    {
        "action_payload_invalid",
        "active",
        "already_exists",
        "ambiguous_source_hash",
        "canonicalized_document_source",
        "combination",
        "confirmation_invalid",
        "confirmation_pending",
        "degraded_initial_load",
        "deletion_state_read_failed",
        "direct_mutation",
        "dirty_on_reconcile",
        "document_already_deleted",
        "document_not_found",
        "document_not_in_trash",
        "document_source_not_active",
        "document_version_changed",
        "duplicate_version_suppressed",
        "empty_label",
        "excerpt_unresolved",
        "excluded_lifecycle_status",
        "expired",
        "hash_mismatch",
        "improvement",
        "promo_cleared",
        "std_cleared",
        "inactive",
        "invalid_model_endpoint",
        "invalid_proposal",
        "invalid_retrieval_promotion",
        "invalid_target_range",
        "lifecycle_read_failed",
        "lifecycle_suppression_passthrough",
        "locality_policy_violation",
        "manual_basket_read_failed",
        "manual_capture_read_failed",
        "manual_promotion_identity_collision",
        "missing_doc_metadata",
        "missing_source_document",
        "missing_text_hash",
        "mutation_rollback_failed",
        "not_found",
        "outside_candidate_set",
        "pending_anchor_unresolved",
        "policy_refusal",
        "policy_refusal_fingerprinted",
        "prefer_exact_fts_overlap",
        "preview_applied",
        "preview_rejected",
        "principal_mismatch",
        "promotion removal",
        "promotion_capture_read_failed",
        "promotion_membership_read_failed",
        "remote_adapter_refused",
        "removed_from_basket",
        "reopen_restoration",
        "retain_ranked_hybrid_overlap",
        "retrieval_service_unavailable",
        "rollback_failed",
        "session_resume",
        "session_snapshot",
        "source_hash_mismatch",
        "source_not_retrievable",
        "source_unreadable",
        "span_out_of_range",
        "stacked range",
        "stale_anchor_position",
        "stale_base_version",
        "stale_source_hash",
        "stale_state",
        "standard removal",
        "standard_profile_source_withheld",
        "suppressed_non_retrievable_hit",
        "text_mismatch",
        TRANSCRIPT_OR_UNVERIFIED_SOURCE_REASON,
        "trash_projection_retirement_failed",
        "unregistered_mutation_rejected",
        "unsupported_action",
        "user_applied",
        "user_rejected",
        "user_removed",
        "validated",
        "version_belongs_to_other_document",
    }
)


_ALLOWLISTED_ERROR_MESSAGES = frozenset(
    {
        "missing document source",
        "corrupt payload",
        "conflicting source provenance",
        "lease expired",
        "unhandled exception",
        "worker timeout",
        "corrupt payload with metadata",
        "indexing job claim is no longer active; worker result was not applied",
        "cannot enqueue indexing job for quarantined document",
        "document already deleted",
        "document not found",
        "document not in trash",
        "document source not active",
        "document version changed",
    }
)

_ALLOWLISTED_STATUS_CODES = frozenset(
    {
        "active",
        "aborted",
        "accepted",
        "acted_on",
        "applied",
        "approved",
        "archived",
        "attribution_unavailable",
        "audit_reserved",
        "canceled",
        "cancelled",
        "changed",
        "complete",
        "completed",
        "completed_empty",
        "current",
        "deleted",
        "discarded",
        "dismissed",
        "error",
        "excluded",
        "failed",
        "held",
        "inactive",
        "interrupted",
        "invalid",
        "logically_deleted",
        "needs_review",
        "not_active",
        "not_requested",
        "ok",
        "orphaned",
        "partial",
        "passed",
        "pending",
        "pending_confirmation",
        "preview",
        "previewed",
        "proposed",
        "purged",
        "quarantined",
        "rate_limited",
        "ready_to_apply",
        "recovered",
        "refused",
        "rejected",
        "removed",
        "rendered",
        "resolved",
        "restored",
        "retrieval_promotion",
        "running",
        "saved_target_preview",
        "skipped",
        "source_deleted",
        "staged",
        "stale",
        "stale_target",
        "standard",
        "success",
        "superseded",
        "suppressed",
        "timeout",
        "tombstoned",
        "trashed",
        "unavailable",
        "unconfirmed",
        "under_review",
        "untracked",
        "valid",
        "validated",
    }
)

_ALLOWLISTED_CATEGORY_CODES = frozenset(
    {
        "a2ui",
        "decision",
        "diagnostic",
        "error",
        "general",
        "governance",
        "indexing",
        "lifecycle",
        "mutation",
        "policy",
        "query",
        "retrieval",
        "status",
        "storage",
        "system",
        "test",
        "workflow",
    }
)

_ALLOWLISTED_CARD_TYPES = frozenset(
    {
        "action",
        "analysis",
        "basket",
        "card",
        "draft",
        "evidence",
        "generic",
        "note",
        "patch",
        "plan",
        "preview",
        "review",
        "rewrite",
        "session",
        "summary",
    }
)

_ALLOWLISTED_PROVENANCE_TYPES = frozenset(
    {
        "decision_record",
        "patch_preview",
        "restore_record",
        "delete_record",
        "save_record",
        "output_generation",
        "a2ui_surface_lifecycle",
        "input_assembly",
        "validation_failure",
        "policy_refusal",
        "pending_confirmation",
        "a2ui_captured_provenance_v1",
        "unrecognized_action",
    }
)


_PATH_LIKE_TARGET_KEYS = frozenset(
    {
        "action_target",
        "intended_target",
        "target_doc_id",
        "target_document",
        "target_document_id",
        "target_path",
    }
)


def _is_path_like(val: str) -> bool:
    if not isinstance(val, str):
        return False
    if "/" in val or "\\" in val or ".." in val or val.startswith("/") or "~" in val:
        return True
    if len(val) >= 2 and val[1] == ":" and val[0].isalpha():
        return True
    return False


_TRUSTED_ERROR_TYPES = frozenset({
    "ArithmeticError",
    "AssertionError",
    "AttributeError",
    "BaseException",
    "BlockingIOError",
    "BrokenPipeError",
    "BufferError",
    "ChildProcessError",
    "ConnectionAbortedError",
    "ConnectionError",
    "ConnectionRefusedError",
    "ConnectionResetError",
    "EOFError",
    "EnvironmentError",
    "Exception",
    "FileExistsError",
    "FileNotFoundError",
    "FloatingPointError",
    "GeneratorExit",
    "IOError",
    "ImportError",
    "IndentationError",
    "IndexError",
    "InterruptedError",
    "IsADirectoryError",
    "KeyError",
    "KeyboardInterrupt",
    "LookupError",
    "MemoryError",
    "ModuleNotFoundError",
    "NameError",
    "NotADirectoryError",
    "NotImplementedError",
    "OSError",
    "OverflowError",
    "PermissionError",
    "ProcessLookupError",
    "RecursionError",
    "ReferenceError",
    "RuntimeError",
    "StandardError",
    "StopAsyncIteration",
    "StopIteration",
    "SyntaxError",
    "SystemError",
    "SystemExit",
    "TabError",
    "TimeoutError",
    "TypeError",
    "UnboundLocalError",
    "UnicodeDecodeError",
    "UnicodeEncodeError",
    "UnicodeError",
    "UnicodeTranslateError",
    "ValueError",
    "ZeroDivisionError",
    # Standard DB / SQLite exceptions
    "DatabaseError",
    "DataError",
    "OperationalError",
    "IntegrityError",
    "InternalError",
    "ProgrammingError",
    "NotSupportedError",
    # Engine custom exception / failure types
    "RollbackError",
    "MutationRollbackError",
    "PolicyViolationError",
    "ValidationError",
    "DraftingError",
    "RevisionError",
    "RetrievalError",
    "ModelDownloadError",
    "UncacheableQueryError",
    "ProjectStoreReconciliationError",
    "TrustStoreOpenError",
    "EnvelopeAuthenticationError",
    "ProjectIdMismatchError",
    "TrustStoreReadOnlyError",
    "UnhandledException",
    "AuditError",
})

_TRUSTED_STRUCTURAL_ERROR_CODES = frozenset({
    "store_open_failed",
    "store_diagnostic_failed",
    "fallback_attempt_failed",
    "malformed_segment_lineage",
    "deletion_state_read_failed",
    "lifecycle_read_failed",
    "promotion_membership_read_failed",
    "mutation_rollback_failed",
    "rollback_failed",
    "trash_projection_retirement_failed",
    "reconciliation_failed",
    "connection_failed",
    "timeout",
    "not_found",
    "permission_denied",
    "unauthorized",
    "conflict",
    "bad_request",
    "internal_error",
    "service_unavailable",
    "unknown_error",
    # HTTP status strings
    "400", "401", "402", "403", "404", "405", "408", "409", "410", "422", "429",
    "500", "501", "502", "503", "504",
})

_FINGERPRINTED_ERROR_RE = re.compile(
    r"^(?:(?P<type>[A-Za-z_][A-Za-z0-9_]*): )?\[fingerprint:(?P<fp>[0-9a-fA-F]{16,64})\]$"
)
_SAFE_HEX_FP_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")


def is_trusted_error_value(val: Any) -> bool:
    """Return True if and only if val is an explicit trusted error code, trusted exception type, or valid fingerprinted error."""
    if not isinstance(val, str):
        return False
    clean = val.strip()
    if not clean or len(clean) > 256:
        return False
    if any(c in clean for c in "\r\n\t\x00"):
        return False
    if _SECRET_VALUE_RE.search(clean) or _is_path_like(clean):
        return False
    # Preserve bounded process exit/signal codes, never arbitrary numeric text.
    if re.fullmatch(r"-?(?:0|[1-9][0-9]{0,2})", clean) and -64 <= int(clean) <= 255:
        return True
    if clean in _EXACT_FIXED_SENTINELS:
        return True
    if clean in _ALLOWLISTED_ERROR_MESSAGES:
        return True
    if clean in _TRUSTED_STRUCTURAL_ERROR_CODES:
        return True
    if clean in _TRUSTED_ERROR_TYPES:
        return True
    m = _FINGERPRINTED_ERROR_RE.fullmatch(clean)
    if m:
        err_type = m.group("type")
        fp = m.group("fp")
        if not _SAFE_HEX_FP_RE.fullmatch(fp):
            return False
        return err_type is None or err_type in _TRUSTED_ERROR_TYPES
    return False


def _tokenize_identifier(text: Any) -> set[str]:
    raw_parts = re.split(r"[^a-zA-Z0-9]+", str(text))
    tokens: set[str] = set()
    for part in raw_parts:
        if not part:
            continue
        # Preserve opaque hexadecimal hash/uuid segments (length >= 6) without word boundary fragmentation
        if (
            len(part) >= 6
            and all(c in "0123456789abcdefABCDEF" for c in part)
            and any(c in "0123456789" for c in part)
            and any(c in "abcdefABCDEF" for c in part)
        ):
            tokens.add(part.lower())
            continue
        s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", part)
        s = re.sub(r"([A-Z]+)([A-Z][a-z0-9])", r"\1_\2", s)
        s = re.sub(r"([a-zA-Z])([0-9])", r"\1_\2", s)
        s = re.sub(r"([0-9])([a-zA-Z])", r"\1_\2", s)
        for t in re.split(r"[^a-zA-Z0-9]+", s.lower()):
            if t:
                tokens.add(t)
    return tokens


_STRUCTURAL_FIELD_PATH_RE = re.compile(r"^[A-Za-z0-9_.\[\]+-]{1,128}$")


def _is_structural_field_path(val: Any) -> bool:
    if not isinstance(val, str) or not val or len(val) > 128:
        return False
    if "/" in val or "\\" in val or _is_path_like(val):
        return False
    if _SECRET_VALUE_RE.search(val):
        return False
    if not _STRUCTURAL_FIELD_PATH_RE.fullmatch(val):
        return False
    clean_val = val.strip(".")
    segments = re.split(r"[.\[\]]+", clean_val)
    for seg in segments:
        if not seg or seg.isdigit():
            continue
        norm_seg = _normalized_key(seg)
        if norm_seg in _FINITE_SCHEMA_KEY_ALLOWLIST or _is_trusted_schema_key(seg):
            continue
        return False
    tokens = _tokenize_identifier(clean_val)
    # If any token is sensitive, only allow if every segment is in schema allowlist
    if tokens & _SENSITIVE_IDENTIFIER_TOKENS:
        for seg in segments:
            if not seg or seg.isdigit():
                continue
            if _normalized_key(seg) not in _FINITE_SCHEMA_KEY_ALLOWLIST:
                return False
    return True


# Redacted identity forms.  A value the audit copy cannot keep readable is
# stored in one of the forms below, and each form has exactly one producer in
# this module, so a consumer that correlates a raw value with stored records
# can name the form it expects instead of re-deriving the hash:
#
#   envelope "value_fingerprint"   _fingerprint(value)             SHA-256 of the JSON-encoded value, 64 hex
#   key_fp_<16 hex>                _mapping_key_fingerprint(key)    JSON-encoded value, 16-character prefix
#   event_fp_<16 hex>              _event_name_fingerprint(name)    UTF-8 text, 16-character prefix
#   evt-fingerprint-<16 hex>       _event_id_fingerprint(event_id)  UTF-8 text, 16-character prefix
#   <key>_fingerprint fallback     _digest_fallback_fingerprint     JSON value or UTF-8 text/bytes, by key
#   canonical UUID event ids       sanitize_audit_event_id          str(uuid.UUID(value))
#   <prefix>-fingerprint-<16 hex>  _identifier_fingerprint(p, d)    16-character prefix of a digest the
#                                                                   caller names: the payload sanitizer's
#                                                                   identifier keys pass the JSON-value
#                                                                   digest, its untrusted-identifier path
#                                                                   the UTF-8 text digest
#   <Type>: [fingerprint:<16 hex>] _error_fingerprint(label, text)  UTF-8 text, 16-character prefix
#
# A consumer that must find a stored identifier from its raw value asks
# _identifier_reference_candidates for every digest and reference form the
# sanitizers may have stored, instead of rebuilding that set itself.
#
# A2UI identity references use a further, compact-JSON form
# (services.a2ui_surface_lifecycle.identity_reference_fingerprint).  The forms
# differ because stored records, rollback correlation and the provenance
# closeout check already depend on each of them; converging on one form needs
# a compatibility plan for existing records, so these producers keep every
# form byte-for-byte.
_FINGERPRINT_PREFIX_LENGTH = 16


def json_sha256(value: Any, *, errors: str, ensure_ascii: bool = False) -> str:
    """Hash an audit JSON value, with ASCII escaping for the alternate stored form."""
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=ensure_ascii, default=str)
    return hashlib.sha256(encoded.encode("utf-8", errors)).hexdigest()


def _fingerprint(value: Any) -> str:
    return json_sha256(value, errors="strict")


def _text_fingerprint(text: str) -> str:
    """SHA-256 of the UTF-8 text itself (not its JSON encoding), 64 hex."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _mapping_key_fingerprint(key: str) -> str:
    return f"key_fp_{_fingerprint(key)[:_FINGERPRINT_PREFIX_LENGTH]}"


def _event_name_fingerprint(name: str) -> str:
    return f"event_fp_{_text_fingerprint(name)[:_FINGERPRINT_PREFIX_LENGTH]}"


def _event_id_fingerprint(event_id: str) -> str:
    return f"evt-fingerprint-{_text_fingerprint(event_id)[:_FINGERPRINT_PREFIX_LENGTH]}"


def _digest_fallback_fingerprint(key: str, value: Any) -> str:
    """Prefix stored under ``<key>_fingerprint`` when a digest field's value is dropped.

    Existing ``*_fingerprint`` fields keep their JSON-encoded identity; other
    digest fields match the executor's raw-value SHA-256 of text or bytes.
    """
    if key.endswith("_fingerprint"):
        digest = _fingerprint(value)
    elif isinstance(value, str):
        digest = _text_fingerprint(value)
    elif isinstance(value, (bytes, bytearray, memoryview)):
        digest = hashlib.sha256(bytes(value)).hexdigest()
    else:
        digest = _fingerprint(value)
    return digest[:_FINGERPRINT_PREFIX_LENGTH]


def _identifier_fingerprint(prefix: str, digest: str) -> str:
    """``<prefix>-fingerprint-<16 hex>`` from a digest the caller already chose.

    The digest is a parameter, not derived here, because both stored variants
    exist: identifier keys carry the JSON-value digest, untrusted identifiers
    the UTF-8 text digest.
    """
    return f"{prefix}-fingerprint-{digest[:_FINGERPRINT_PREFIX_LENGTH]}"


def _error_fingerprint(label: str, text: str) -> str:
    """``<label>: [fingerprint:<16 hex>]`` for an error message withheld from the audit copy."""
    return f"{label}: [fingerprint:{_text_fingerprint(text)[:_FINGERPRINT_PREFIX_LENGTH]}]"


def _identifier_reference_candidates(prefix: str, raw: str) -> tuple[frozenset[str], frozenset[str]]:
    """Every form a raw identifier may have been stored in, for exact matching.

    Returns ``(digests, references)``: the full JSON-value and UTF-8 text
    digests, which envelopes carry as ``value_fingerprint``, and the
    ``<prefix>-fingerprint-`` references built from either digest at the
    16-character prefix or at full length (older rows).  Callers match a stored
    value against these complete forms only, never by prefix.
    """
    digests = frozenset((_fingerprint(raw), _text_fingerprint(raw)))
    references = frozenset(
        f"{prefix}-fingerprint-{digest[:length]}"
        for digest in digests
        for length in (_FINGERPRINT_PREFIX_LENGTH, len(digest))
    )
    return digests, references


def _normalized_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


# A password word anywhere in a key name (db_password_temp, password_hint)
# marks a credential.  "secret" is deliberately not on this list: it stays a
# suffix rule so names such as probe_secret_key keep fingerprint envelopes.
_CREDENTIAL_NAME_WORDS = frozenset({"password", "passwd", "passphrase", "pwd"})
_CREDENTIAL_NAME_SUFFIXES = (
    "apikey",
    "apitoken",
    "accesstoken",
    "authtoken",
    "bearer",
    "bearertoken",
    "cookie",
    "cookies",
    "credential",
    "credentials",
    "idtoken",
    "jwt",
    "passphrase",
    "passwd",
    "password",
    "privatekey",
    "pwd",
    "refreshtoken",
    "secret",
)


def _is_credential_key(key: str) -> bool:
    normalized = _normalized_key(key)
    compact = normalized.replace("_", "")
    if normalized in _SENSITIVE_KEY_TERMS:
        return True
    if compact.endswith(_CREDENTIAL_NAME_SUFFIXES):
        return True
    return bool(_tokenize_identifier(key) & _CREDENTIAL_NAME_WORDS)


_GENERIC_KEY_HOLDER_KEYS = frozenset({"key", "keys", "tokens"})
_KEY_SHAPED_HEX_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_KEY_SHAPED_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _holds_key_shaped_value(value: Any) -> bool:
    """Whether a value, or any item of a list of values, is hex- or UUID-shaped."""
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_holds_key_shaped_value(item) for item in value)
    if not isinstance(value, str):
        return False
    clean = value.strip()
    return bool(_KEY_SHAPED_HEX_RE.fullmatch(clean) or _KEY_SHAPED_UUID_RE.fullmatch(clean))


def _is_sensitive_key(key: str) -> bool:
    tokens = _tokenize_identifier(key)
    if tokens & _SENSITIVE_IDENTIFIER_TOKENS:
        return True
    return _is_credential_key(key)


def _is_content_key(key: str) -> bool:
    normalized = _normalized_key(key)
    if (
        normalized in {"event_name", "error_name", "key_name", "rollback_error"}
        or normalized in _TRUSTED_SCALAR_KEYS
        or normalized in _PATH_LIKE_TARGET_KEYS
        or normalized.startswith(("is_", "has_", "can_"))
    ):
        return False
    compact = normalized.replace("_", "")
    if normalized in _CONTENT_KEY_TERMS:
        return True
    return compact.endswith(
        (
            "body",
            "bodies",
            "comment",
            "comments",
            "content",
            "contents",
            "description",
            "descriptions",
            "error",
            "errors",
            "excerpt",
            "excerpts",
            "instruction",
            "instructions",
            "label",
            "labels",
            "message",
            "messages",
            "name",
            "names",
            "note",
            "notes",
            "path",
            "paths",
            "prompt",
            "prompts",
            "query",
            "queries",
            "quote",
            "quotes",
            "snippet",
            "snippets",
            "text",
            "texts",
            "title",
            "titles",
            "titlehint",
            "titlehints",
            "trace",
            "traces",
            "traceback",
            "tracebacks",
            "transcript",
            "transcripts",
        )
    ) and not normalized.endswith(
        (
            "_id",
            "_ids",
            "_version",
            "_type",
            "_kind",
            "_mode",
            "_status",
            "_policy",
            "_count",
            "_counts",
            "_size",
            "_sizes",
            "_length",
            "_lengths",
            "_delta",
            "_deltas",
            "_fingerprint",
            "_fingerprints",
            "_hash",
            "_hashes",
            "_sha256",
            "_summary",
            "_summaries",
            "_filter",
            "_filters",
            "_sequence",
            "_sequences",
            "_target",
            "_intent",
            "_intents",
        )
    )


def _is_digest_key(key: str) -> bool:
    normalized = _normalized_key(key)
    return normalized in {"digest", "fingerprint", "hash", "sha256"} or normalized.endswith(
        ("_digest", "_fingerprint", "_hash", "_sha256", "_digests", "_fingerprints", "_hashes")
    )


_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_ALGO_PREFIX_RE = re.compile(r"^(sha256|sha512|blake2b|blake2s)[:_]([0-9a-fA-F]+)$", re.IGNORECASE)
_WEAK_ALGO_PREFIX_RE = re.compile(r"^(md5|sha1|crc32|ripemd|ripemd160|whirlpool)[:_]", re.IGNORECASE)
_TAGGED_DIGEST_RE = re.compile(
    r"^(?:"
    r"\[IDENTITY_SHA256\][0-9a-fA-F]{16,64}|"
    r"\[ACTION_SHA256\][0-9a-fA-F]{16,64}|"
    r"fts_[0-9a-fA-F]{16,64}|"
    r"doc:[0-9a-fA-F]{10,64}|"
    r"nomic-[0-9a-fA-F]{16,64}|"
    r"(?:fp|event_fp|evt_fp|key_fp|action_fp)[_-][0-9a-fA-F]{16,64}|"
    r"(?:evt|event)[-_]fingerprint[-_][0-9a-fA-F]{16,64}"
    r")$"
)


def is_canonical_digest_or_fingerprint(val: Any, key_context: str = "") -> bool:
    if not isinstance(val, str):
        return False
    val_clean = val.strip()
    if not val_clean:
        return False
    if _SECRET_VALUE_RE.search(val_clean) or _is_path_like(val_clean):
        return False
    if _WEAK_ALGO_PREFIX_RE.match(val_clean):
        return False
    tokens = _tokenize_identifier(val_clean)
    if (tokens & _SENSITIVE_IDENTIFIER_TOKENS) or (tokens & _CONTENT_IDENTIFIER_TOKENS):
        return False

    norm_key = _normalized_key(key_context) if key_context else ""
    is_sha256_field = bool(
        norm_key and (norm_key.endswith(("_sha256", "_sha256s")) or norm_key in ("sha256", "sha256s"))
    )

    algo_match = _ALGO_PREFIX_RE.match(val_clean)
    if algo_match:
        algo, hex_part = algo_match.group(1).lower(), algo_match.group(2)
        if algo in ("sha256", "blake2s"):
            if len(hex_part) != 64:
                return False
            if norm_key and norm_key.endswith(("_sha512", "_sha512s")):
                return False
            return True
        elif algo == "sha512":
            if len(hex_part) != 128:
                return False
            if is_sha256_field:
                return False
            return True
        elif algo == "blake2b":
            if len(hex_part) not in (64, 128):
                return False
            if is_sha256_field:
                return False
            return True

    if _TAGGED_DIGEST_RE.fullmatch(val_clean):
        if is_sha256_field:
            if val_clean.startswith(("[IDENTITY_SHA256]", "[ACTION_SHA256]")):
                tag_len = 17 if val_clean.startswith("[IDENTITY_SHA256]") else 15
                return len(val_clean[tag_len:]) in (16, 32, 64)
            return False
        return True

    if _HEX_RE.fullmatch(val_clean):
        hex_len = len(val_clean)
        if is_sha256_field:
            return hex_len == 64
        if norm_key and (
            norm_key.endswith(("_fingerprint", "_fingerprints")) or norm_key in ("fingerprint", "fingerprints")
        ):
            return hex_len in (16, 32, 64)
        if norm_key and (
            norm_key.endswith(("_hash", "_hashes", "_digest", "_digests"))
            or norm_key in ("hash", "hashes", "digest", "digests")
        ):
            return hex_len in (16, 32, 64, 128)
        return hex_len in (16, 32, 64, 128)

    return False


_SAFE_DIGEST_PLACEHOLDER_RE = re.compile(
    r"^(?:[a-zA-Z0-9]+[-_])*(?:fp|hash|digest|fingerprint)(?:[-_][a-zA-Z0-9]+)*$"
)


def _is_safe_digest_placeholder(val: Any) -> bool:
    if not isinstance(val, str) or not val or len(val) > 128:
        return False
    if _SECRET_VALUE_RE.search(val) or _is_path_like(val):
        return False
    if any(c in " \t\r\n\x00/\\~" for c in val):
        return False
    if not _SAFE_DIGEST_PLACEHOLDER_RE.fullmatch(val):
        return False
    tokens = _tokenize_identifier(val)
    if tokens & _SENSITIVE_IDENTIFIER_TOKENS:
        return False
    if tokens & (_CONTENT_IDENTIFIER_TOKENS - {"record", "records"}):
        return False
    # A digest label is not proof of opacity. Only finite structural words and
    # short fixture ordinals may accompany these legacy placeholders.
    allowed = _STRUCTURAL_VOCABULARY_TOKENS | {
        "hash",
        "digest",
        "fingerprint",
        "terminated",
        "identity",
        "record",
        "records",
        "text",
        "snippet",
        "query",
        "match",
    }
    return all(
        token in allowed or (token.isascii() and token.isdigit() and len(token) <= 4)
        for token in tokens
    )


_EventReferenceField = Literal["event_id", "event_ids"]
_TERMINAL_REFERENCE_CHILD_CONTEXTS = {
    "terminal_artifact_refs": "artifact_id",
    "terminal_event_refs": "event_id",
}


def _event_reference_field(normalized: str) -> _EventReferenceField | None:
    if normalized == "event_id" or normalized.endswith("_event_id"):
        return "event_id"
    if normalized == "event_ids" or normalized.endswith("_event_ids"):
        return "event_ids"
    return None


def _is_event_id_key(key: str) -> bool:
    return isinstance(key, str) and bool(key) and _event_reference_field(_normalized_key(key)) == "event_id"


def _is_event_ids_key(key: str) -> bool:
    return isinstance(key, str) and bool(key) and _event_reference_field(_normalized_key(key)) == "event_ids"


_SAFE_KEY_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")

# Additional schema keys are owned by this family. The other families cover
# scalar, content, sensitive and path-like target keys.
_ADDITIONAL_TRUSTED_SCHEMA_KEYS = frozenset(
    {
        "__exegesis_basket_item_v2__", "_lifecycle_integrity_sig", "a2ui_lifecycle_degraded", "a2ui_lifecycle_status", "a2ui_reconciliation_failure_type",
        "a2ui_surface_action_reconciliation_failed", "a2ui_surface_captured", "a2ui_version", "accepted_doc_ids", "accepted_hit_count", "accepted_model_run_id",
        "action_fingerprint", "action_id_sha256",
        "action_provenance", "action_records", "action_ref_sha256", "action_refs",
        "actions", "active_patch_id",
        "authorization_id", "bundle_id", "canonical_mutation_event_type", "compaction_id", "detail",
        "device_authorization_id", "indexing_queue", "resolution_source", "source_row_id",
        "check_id", "target_filename", "quarantined_filename",
        "actual_terminal_status", "adapter_trace",
        "admission_status", "affected_segments", "allowed_remote_cidrs", "anchor", "anchor_id",
        "anchors", "app_action",
        "arbitrary_sha256_fingerprint", "args", "arguments", "artifact", "artifact_count",
        "artifact_id", "artifact_refs", "artifacts",
        "assembly_mode", "attribution_status", "attributes", "audit_cycle", "audit_event_id", "audit_ref", "auditor_id",
        "authorship_claim",
        "backend", "basket",
        "basket_context", "basket_id", "basket_item_count", "basket_item_fingerprint", "basket_item_fingerprints",
        "basket_item_ids", "basket_items", "basket_promotion_count",
        "basket_promotion_doc_fingerprints", "basket_promotion_doc_identity_fingerprints", "basket_promotion_doc_ids", "basket_promotion_doc_ranks", "basket_promotion_doc_source_record_fingerprints",
        "basket_promotion_excerpt_ids", "basket_promotion_excerpt_text_hashes", "basket_promotion_fts_ranks", "basket_promotion_item", "basket_promotion_item_fingerprints",
        "basket_promotion_items", "basket_promotion_lifecycle_statuses", "basket_promotion_links", "basket_promotion_match_counts", "basket_promotion_match_provenance_items",
        "basket_promotion_matched_terms", "basket_promotion_provenance", "basket_promotion_provenance_fingerprint", "basket_promotion_ranks",
        "basket_promotion_rejection_count", "basket_promotion_rejection_fingerprint", "basket_promotion_rejection_fingerprints", "basket_promotion_rejection_item", "basket_promotion_rejection_items",
        "basket_promotion_rejection_reason", "basket_promotion_rejection_reason_counts", "basket_promotion_rejection_reasons", "basket_promotion_snippet_text_hashes", "basket_promotion_source",
        "basket_promotion_source_hashes", "basket_promotion_source_types", "basket_promotion_spans", "basket_size", "basket_state",
        "block_id", "body_char_count",
        "body_line_count", "body_sha256", "body_word_count", "byte_delta", "cached",
        "cache_used", "caches_used", "caller", "caller_digest_fingerprint", "caller_sha256_fingerprint",
        "caller_id",
        "can_apply", "candidate_doc_count", "candidate_doc_ids", "candidate_ref_sha256",
        "canonical_demo_path_steps", "canonical_mutation_event_id", "capability_set", "captured_source_version_id",
        "card_char_count", "card_id", "card_line_count", "card_schema_count",
        "card_schema_ref_sha256", "card_sha256",
        "card_word_count", "cards", "carried_from_note", "carried_paths",
        "causal_event_id", "causal_head_event_id", "causal_parent_event_ids", "char_count", "char_delta", "char_range", "chunk_id", "citation_status",
        "cited_basket_item_count", "cleared_item_count", "cloud_model_pools_active", "command",
        "command_history", "compacted_action_count", "compacted_action_records",
        "compacted_context_summary", "compacted_count", "compensated_event_id", "compensated_version_id", "completed",
        "completed_at", "config",
        "confirmation", "confirmation_source", "content_hash", "content_length", "content_sha256",
        "context_assembly", "context_digest", "context_digest_fingerprint", "context_fingerprint", "context_policy", "context_provenance",
        "context_references", "context_set_id", "context_sets", "continuation_document",
        "continuation_document_content_char_count", "continuation_document_content_line_count", "continuation_document_content_sha256", "continuation_document_content_word_count", "continuation_document_id",
        "continuation_document_sha256", "continued_from_patch_decision", "continued_from_patch_id", "contract_version", "conversation_id", "conversation_turn",
        "count", "counts", "created", "current_document_content",
        "current_document_id", "current_phase", "current_project_id_or_path", "current_selection", "cursor",
        "daemon_running", "data", "data_fingerprint", "database_size_bytes", "date_range",
        "decision_artifact_id", "decision_count", "decision_event_id", "decision_metadata", "decisions",
        "decision_fingerprint", "decision_reason_char_count", "decision_reason_line_count",
        "decision_reason_sha256", "decision_reason_word_count", "decision_record",
        "dedupe_identity", "dedupe_key", "deferred_strategy_ids", "degraded_post_commit_integrity", "delete_document",
        "deleted", "dependency_held", "destination_path",
        "details", "diff",
        "digest", "dirty", "dirty_author", "dirty_hand_authors", "disabled", "display_label",
        "doc", "doc_citations", "doc_fingerprint", "doc_hits", "doc_hits_fingerprint",
        "doc_ids_count", "doc_identity_fingerprint", "doc_rank", "doc_source_mismatch_fields", "doc_source_record",
        "doc_source_record_fingerprint", "doc_types", "docs", "document",
        "document_content_char_count", "document_content_line_count", "document_content_sha256", "document_content_word_count",
        "document_path", "document_source", "document_state",
        "documents", "draft_tag", "edit",
        "edits", "elapsed_ms", "elapsed_ms_by_strategy", "end", "end_char", "entries",
        "entry", "error_fingerprint",
        "error_redaction", "errors",
        "event", "event_count", "event_id", "event_ids",
        "event_refs", "event_scan_skipped",
        "events", "exception", "excluded_docs", "excerpt_fingerprint",
        "excerpt_hits", "excerpt_hits_fingerprint", "excerpt_id", "excerpt_lookup_fingerprint", "excerpt_text",
        "excerpt_text_hash", "execution_fingerprint", "expected_fts_match_query_fingerprint",
        "expected_match_count", "expected_matched_terms", "expected_query_fingerprint", "expires_at", "export_approved",
        "export_final_artifacts", "export_preview_artifacts",
        "export_requested", "extra", "extra_field", "extra_unexpected_key",
        "failed_outcome", "failed_phase", "failed_result", "failed_result_redaction", "failure_context",
        "failure_reason", "fallback_attempts", "fallback_attempts_count", "fallback_reason", "feedback",
        "feedback_char_count", "feedback_sha256", "feedbacks", "field", "field_path", "final_doc_ids", "final_hit_count", "final_rank", "final_ranks", "final_strategy_ids",
        "field_redactions", "fields", "file", "fingerprint",
        "flags", "flow_digest", "flow_steps", "focused_card_id",
        "fts", "fts_match_query_fingerprint", "fts_output_rank", "fts_rank", "fts_shortlist_doc_ids", "fts_shortlist_query_fingerprint",
        "fts_strategy_score", "full_source_item_withheld", "full_source_items_withheld", "generic_preview_blueprint",
        "has_feedback", "hash", "hashes", "hits_count",
        "host", "hybrid_dedupe_identity", "hybrid_dedupe_key", "hybrid_dedupe_reason", "hybrid_dedupe_summary",
        "hybrid_rank", "hybrid_retained_strategy", "hybrid_suppressed_doc_id", "hybrid_suppressed_excerpt_id", "hybrid_suppressed_score",
        "hybrid_suppressed_source_evidence", "hybrid_suppressed_source_rank", "hybrid_suppressed_strategy",
        "imported_document", "included_basket_items", "included_snippets", "index", "index_hash",
        "info", "input_fingerprint",
        "input_provenance", "input_tokens",
        "integrator_batch", "is_empty", "is_hand_edit",
        "is_locked", "is_restore", "item_count", "item_ids", "item_label",
        "item_metadata", "items", "job_id",
        "keepalive", "key", "keys",
        "labels", "lane", "lanes", "last_action_status",
        "last_patch_preview", "last_patch_resolution", "last_plan_card_id", "last_previewed_patch_id", "last_resolved_patch_id",
        "last_saved_version_id",
        "launcher", "length", "lifecycle_excluded_doc_count", "lifecycle_excluded_doc_ids", "lifecycle_failure_type",
        "lifecycle_filter_fingerprint", "lifecycle_passthrough_doc_ids", "lifecycle_passthrough_hit_count", "lifecycle_passthrough_hits", "lifecycle_previous_status", "lifecycle_suppressed_hit_count",
        "lifecycle_suppressed_hit_doc_ids", "lifecycle_suppression_fingerprint", "lifecycle_transition_fingerprint", "lifecycle_transition_source_hash",
        "line_count", "line_delta", "line_numbers", "lines",
        "local_full_transcript_permitted", "manifest",
        "mark", "match_count", "match_mismatch_fields", "matched_terms",
        "max_tokens", "message_fingerprint",
        "message_hash", "message_version", "meta_version", "metadata", "metadata_anomaly",
        "metrics", "milestones",
        "model_context", "model_context_sha256", "model_details", "model_dispatched", "model_duration_ms",
        "model_error", "model_name", "model_provenance",
        "model_provider", "model_request", "model_request_instruction_message_id", "model_tokens_in",
        "model_tokens_out", "modules", "mutation_event_id", "mutation_provenance",
        "nested", "nested_info", "new_doc_id", "new_end_char", "new_id",
        "new_start_char", "new_version_id", "non_authoring",
        "normalized_action_refs", "note_text",
        "notes", "number", "offset", "offsets", "old_doc_id", "old_end_char", "old_id",
        "old_start_char", "open_document_id",
        "operator", "options", "options_fingerprint",
        "original", "original_card_type", "original_card_type_fingerprint",
        "original_id", "original_output_char_count", "original_output_sha256", "original_text_char_count",
        "original_text_line_count", "original_text_sha256", "original_text_word_count", "original_title_fingerprint", "other",
        "output", "output_card_id", "output_card_type", "output_digest_fingerprint",
        "output_fingerprint", "output_provenance", "output_redaction", "output_sha256_fingerprint", "output_title_fingerprint",
        "output_tokens", "page_numbers", "pages", "params", "parent_command",
        "participant_alias_fingerprint",
        "participant_digest_fingerprint", "password", "patch",
        "patch_char_delta", "patch_decisions", "patch_hash",
        "patch_line_delta", "patch_proposals", "patch_provenance",
        "patch_requested", "patch_word_delta", "patches",
        "paths", "payload", "payload_anomaly", "payload_redaction",
        # Basket provenance's engine-stored item beside the requested one (label_sha256, payload).
        "stored_label", "stored_payload",
        "persisted", "pid", "plan_card_id", "plan_digest", "plan_tag",
        "planned_terminal_status", "planner", "policy", "position",
        "post_char_count", "post_commit_degraded", "post_commit_integrity", "post_document", "post_document_hash",
        "post_line_count", "post_selection", "post_state", "post_version_id", "post_word_count",
        "pre_char_count", "pre_document", "pre_document_hash", "pre_line_count", "pre_selection",
        "pre_state", "pre_word_count", "presentation_rank", "preserved_action_id_sha256",
        "preview", "preview_can_apply", "preview_patch",
        "preview_text_char_count", "preview_text_line_count", "preview_text_sha256", "preview_text_word_count",
        "previewed_before_resolution", "previews", "previous_lifecycle_status", "previous_revision", "primary_basket_item_id", "primary_excerpt_id",
        "primary_excerpt_lookup_fingerprint", "prior_status",
        "programarguments",
        "project_id_or_path", "project_id_or_path_fingerprint", "project_items", "project_name", "project_state",
        "promotion_bundle_fingerprint", "promotion_item_count", "promotion_item_fingerprint", "promotion_item_fingerprints", "promotion_target",
        "properties", "proposal", "proposal_artifact_id",
        "proposal_is_empty", "proposal_line_count", "proposal_metadata_keys", "proposal_patch_hash",
        "proposals", "proposed", "proposed_content_hash", "proposed_text_char_count",
        "proposed_text_line_count", "proposed_text_sha256", "proposed_text_word_count", "protocol_version", "provenance",
        "provenance_score", "provenance_sha256",
        "provider_payload", "provider_source",
        "query_constraints", "query_constraints_fingerprint", "query_date_range", "query_fingerprint",
        "query_hash", "query_mismatch_fields", "query_scope", "query_text_sha256", "range",
        "ranges", "rank", "raw_fts_shortlist_count", "raw_fts_shortlist_doc_ids", "raw_hit_count", "raw_references",
        "raw_tool_call", "rawtoolcall", "ready_for_reemit",
        "reason", "reason_code", "reconciliation_failure_type", "recovered_from", "redacted_data",
        "redacted_field", "redacted_field_count", "redacted_fields",
        "redaction_summary", "ref", "refs", "rejected_doc_ids", "rejected_hit_count", "rejected_hits", "rejection_reason",
        "repair_workers", "report", "request",
        "request_digest", "request_digest_fingerprint", "request_fingerprint",
        "request_identity_digest", "requires_ocr", "reservation_event_id",
        "restored_from_version_id", "retained_doc_id", "retained_excerpt_id", "retained_score", "retained_source_evidence", "retained_source_rank", "retained_strategy", "retained_strategy_ids",
        "result", "result_fingerprint", "result_redaction",
        "resulting_event_id", "results", "results_count", "retired_promotion_item_ids", "retirement_reason",
        "retrieval_basket_promotion_bundle", "retrieval_citation_bundle",
        "retrieval_context", "retrieval_diagnostics", "retrieval_doc_bundle", "retrieval_evidence_fingerprint",
        "retrieval_excerpt_bundle", "retrieval_manifest", "retrieval_mode", "retrieval_policy", "retrieval_provenance",
        "retrieval_query_hash", "retrieval_source_bundle", "retrieval_source_strategy",
        "retrieval_summary", "retrieved_lifecycle_transitions", "review_comment", "revision", "revision_tag",
        "rollback_error_fingerprint", "router",
        "router_post_planner", "router_pre_planner",
        "run_failure_artifacts", "run_id",
        "run_lifecycle_digest", "run_plan_digest",
        "run_provenance_artifact_id", "run_provenance_event_id",
        "runatload", "safe_references", "save_to_project", "saved_chunks",
        "saved_document", "schema", "score",
        "secret", "segment", "segments",
        "selected_text", "selection", "selection_tag", "selections", "self",
        "sequence", "service",
        "sessions", "sha256", "shards",
        "size", "size_bytes", "skip_reason", "snapshot_kind",
        "snapshot_updated_at", "snippet_char_count", "snippet_count", "snippet_hashes", "snippet_set_digest",
        "snippet_text_hash", "snippets", "source", "source_basket_item_ids", "source_bundle",
        "source_bundle_fingerprint", "source_doc_id", "source_document_id", "source_event_id", "source_hash", "source_lifecycle",
        "source_links", "source_rank", "source_ref_scope",
        "source_type",
        "source_version_id", "sources", "span", "spans",
        "standarderrorpath", "standardoutpath", "start", "start_char", "started_at", "startinterval",
        "state", "stats", "step_id", "storage_ref",
        "strategy", "strategy_id", "strategy_run_summary",
        "strategy_score", "summary_data",
        "superseded_action_id_sha256", "suppressed_doc_id", "suppressed_doc_ids", "suppressed_docs", "suppressed_excerpt_id", "suppressed_hit_count", "suppressed_score", "suppressed_source_evidence", "suppressed_source_rank", "suppressed_strategy", "suppressed_strategy_ids", "system_exit_code", "tags",
        "target_range", "target_ranges",
        "target_tokens", "target_version_id", "temp",
        "temperature", "terminal_artifact_count", "terminal_event_count",
        "tokens", "top_basket_item_id",
        "top_basket_item_ids", "top_excerpt_fingerprint", "top_excerpt_id", "top_excerpt_lookup_fingerprint", "top_excerpt_rank",
        "top_excerpt_text_hash", "top_fts_match_query_fingerprint", "top_p", "top_source_strategy", "top_strategy_score",
        "total", "total_tokens", "train_state",
        "trash_path_fingerprint", "trashed", "turn", "turns",
        "unique_pages",
        "unusable_entry_count", "updated",
        "user", "user_custom_note_fingerprint", "user_custom_tag_fingerprint",
        "user_id",
        "value", "value_fingerprint", "vector",
        "vector_candidate_filter_fingerprint", "vector_rank", "vector_strategy_score", "vector_strategy_status", "ver_id",
        "version_link", "waiting_feature_update", "warnings",
        "withheld_basket_items", "withheld_payload_digest", "withheld_payload_digest_fingerprint", "withheld_payload_digests", "withheld_payload_digests_fingerprint", "withheld_snippets", "withheld_source_item_count", "word_count", "word_delta",
        "workflow_card_id", "workflow_card_type_ref_sha256", "workflow_id", "workflow_state", "workingdirectory", "write_event_id",
        "current_jobs", "current_sources", "failed_jobs", "failed_sources", "fts_only_jobs", "fts_only_sources",
        "has_indexing_work", "indexing_jobs", "indexing_sources", "indexing_work_sources", "is_degraded_to_fts_only",
        "is_index_current", "pending_jobs", "pending_sources", "restartable_jobs", "stale_jobs", "stale_sources",
        "total_jobs", "warning",
    }
)

_FINITE_SCHEMA_KEY_ALLOWLIST = frozenset(
    _TRUSTED_SCALAR_KEYS
    | _CONTENT_KEY_TERMS
    | _SENSITIVE_KEY_TERMS
    | _PATH_LIKE_TARGET_KEYS
    | _ADDITIONAL_TRUSTED_SCHEMA_KEYS
)
_KEY_FP_RE = re.compile(r"^key_fp_[0-9a-fA-F]{16,64}$")
_OPAQUE_FIELD_KEY_RE = re.compile(r"^opaque_field_[0-9]{1,8}$")


def _is_trusted_schema_key(key: str) -> bool:
    if not isinstance(key, str) or not key or len(key) > 64:
        return False
    if not _SAFE_KEY_IDENTIFIER_RE.fullmatch(key):
        return False
    if _SECRET_VALUE_RE.search(key) or _is_path_like(key):
        return False
    if _KEY_FP_RE.fullmatch(key):
        return True
    if _OPAQUE_FIELD_KEY_RE.fullmatch(key):
        return True
    normalized = _normalized_key(key)
    if normalized in _FINITE_SCHEMA_KEY_ALLOWLIST:
        return True
    tokens = _tokenize_identifier(key)
    if tokens & _SENSITIVE_IDENTIFIER_TOKENS:
        return False
    for sfx in (
        "_fingerprint",
        "_sha256",
        "_char_count",
        "_word_count",
        "_line_count",
        "_hash",
        "_digest",
        "_count",
        "_signature",
        "_sig",
        "_hashes",
        "_fingerprints",
        "_digests",
    ):
        if normalized.endswith(sfx):
            base = normalized[:-len(sfx)]
            if base in _FINITE_SCHEMA_KEY_ALLOWLIST or _is_trusted_schema_key(base):
                return True
    return False


_CANONICAL_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_SAFE_DOC_ID_RE = re.compile(r"^doc:[0-9a-fA-F]{8,64}$")
_SAFE_SYSTEM_ID_RE = re.compile(r"^[a-zA-Z0-9._:+-]{1,128}$")
_SAFE_ISO_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$")
_SAFE_DEVICE_INSTANCE_ID_RE = re.compile(r"^(?:dev|device)[-_][0-9a-fA-F]{8,64}$")
_SAFE_AUTHORIZATION_ID_RE = re.compile(
    r"^auth[-_](?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{8,64})$"
)
_ALLOWED_DOCUMENT_FILENAME_TOKENS = frozenset({"notes"})
_KNOWN_LOOKUP_ENTRYPOINTS = frozenset(
    {
        "fetch_excerpt", "fetch_fts_excerpt", "retrieve_auto", "retrieve_excerpt",
        "retrieve_fts_excerpt", "retrieve_hybrid", "retrieve_pageindex", "retrieve_vector",
    }
)
_KNOWN_RETRIEVAL_RESOLUTIONS = frozenset(
    {
        "exact", "fts", "fts_first", "fts_only", "fts_shortlist", "hybrid",
        "hybrid_first", "none", "pageindex", "unresolved", "vector", "vector_only",
    }
)
_KNOWN_RETRIEVAL_BACKENDS = frozenset(
    {"hybrid", "none", "pageindex", "sqlite_fts", "sqlite_lembed", "sqlite_vec", "unknown"}
)
_KNOWN_CANONICAL_RECOVERY_STRATEGIES = frozenset(
    {
        "rebuild_from_supplied_content", "rebuild_from_stored_content", "reindex",
        "restore_from_projection", "restore_from_trash", "replay_from_audit",
    }
)
_KNOWN_CANONICAL_STRATEGIES = (
    frozenset({"fts", "vector", "hybrid", "pageindex", "embeddings", "all"})
    | _KNOWN_CANONICAL_RECOVERY_STRATEGIES
)
_KNOWN_DIAGNOSTIC_DETAIL_LEVELS = frozenset(
    {"debug", "error", "info", "none", "ok", "trace", "warning"}
)
_KNOWN_CANONICAL_DEMO_PATH_STEPS = frozenset(
    {"promote_context_to_basket", "retrieve_relevant_material"}
)
_KNOWN_CANONICAL_SOURCE_TYPES = frozenset(
    {"analysis", "basket", "case", "document", "draft", "excerpt", "memo", "note", "promotion", "retrieval", "source"}
)

# Structural vocabulary: the words generated identifiers and fixture document
# names are built from.  Classification splits a value on ``-`` and ``_`` and
# checks each whole segment, so no word can match part of another segment and
# the matchers stay linear in the number of segments.
_STRUCTURAL_ID_LITERALS = frozenset(
    {
        "a", "a2ui", "accept", "accessor", "across", "action", "active", "actors", "actual",
        "adapter", "adv", "alias", "all", "alpha", "ambiguous", "analysis", "anchor", "anchors",
        "app", "apply", "artifact", "audit", "author", "authoritative", "auto", "b", "backend",
        "bad", "basket", "beta", "bound", "budget", "bundle", "c", "cache", "caller", "cand",
        "candidate", "canon", "canonical", "cap", "card", "chapter", "chat", "checkpoint", "chunk",
        "colliding", "collision", "comp", "compaction", "compensate", "concurrent", "conflict",
        "conn", "context", "continuous", "cp", "custom", "d", "dedupe", "degraded", "del",
        "delete", "deleted", "depth", "detail", "details", "diff", "direct", "dispatch", "doc",
        "document", "draft", "drafts", "dual", "dup", "duplicate", "durable", "durably", "editor",
        "eid", "entrypoint", "err", "evidence", "exact", "exc", "excerpt", "exec", "executor",
        "expected", "explicit", "ext", "fail", "failure", "fake", "fallback", "feedback", "final",
        "findings", "first", "fixed", "fp", "fts", "gamma", "gemma", "hand", "history", "hybrid",
        "id", "ids", "inferred", "info", "initial", "inner", "inst", "instruction", "invalid",
        "item", "job", "label", "labelled", "ladder", "leg", "legacy", "lifecycle", "lineage",
        "link", "llm", "local", "lookup", "loop", "loud", "m5a", "matrix", "md", "membership",
        "memo", "memos", "meta", "mistral", "mix", "model", "msg", "mutation", "nb", "neighbor",
        "nested", "no", "non", "note", "notebook", "notes", "object", "offtopic", "only", "op",
        "open", "ordering", "ordinary", "orig", "other", "outcome", "outer", "output", "outside",
        "overlap", "overlapping", "oversize", "patch", "path", "pdf", "plain", "plan", "post",
        "pre", "probe", "promo", "promoted", "promotion", "prop", "prov", "provenance", "provider",
        "publish", "quarantine", "quarantined", "qwen", "raise", "reader", "real",
        "reconstruction", "recovered", "reindexed", "reject", "rename", "rep", "repro", "req",
        "request", "res", "resolution", "restore", "retrieval", "retrieve", "retry", "rev",
        "revise", "revision", "rewrite", "rollback", "sample", "san", "scope", "scoped", "second",
        "sel", "selection", "sep", "seq", "session", "shared", "shortlist", "sink", "smoke",
        "snap", "source", "spec", "sqlite", "state", "std", "step", "store", "strategies",
        "strategy", "sub", "succ", "success", "survey", "sync", "synth", "tag", "target", "test",
        "theme", "themes", "thm", "thread", "threads", "thresh", "threshold", "trans",
        "transition", "trash", "trashed", "unknown", "unrelated", "usage", "valid", "vault", "vec",
        "vector", "version", "versions", "with", "worker", "workflow", "writer", "xyz",
    }
)
# The numbered segment families (``p``, ``p12``, ``step3``, ``m5``, ``m5a``).
_STRUCTURAL_ID_NUMBERED_SEGMENT_RE = re.compile(r"(?:p|step)[0-9]*|m[0-9]+[a-zA-Z]?")

# Token checks that look a word up directly accept the literal words only; the
# numbered families above are segment shapes, not tokens.
_STRUCTURAL_VOCABULARY_TOKENS = _STRUCTURAL_ID_LITERALS

_STRUCTURAL_SEGMENT_DELIMITER_RE = re.compile(r"[-_]")
_ASCII_NUMBER_SEGMENT_RE = re.compile(r"[0-9]+")
_ASCII_LETTER_SEGMENT_RE = re.compile(r"[a-zA-Z]")
_DOCUMENT_FILENAME_COUNTER_RE = re.compile(r"[0-9]{1,4}")
_STRUCTURAL_DOCUMENT_FILENAME_EXTENSIONS = frozenset({"md", "markdown", "txt"})


def _is_structural_segment(segment: str) -> bool:
    return segment in _STRUCTURAL_ID_LITERALS or _STRUCTURAL_ID_NUMBERED_SEGMENT_RE.fullmatch(segment) is not None


def _is_structural_tail(tail: str) -> bool:
    """Return True for ``word-or-number[-_]...`` ending in a word, number or single letter."""
    *body, last = _STRUCTURAL_SEGMENT_DELIMITER_RE.split(tail)
    if not all(_is_structural_segment(segment) or _ASCII_NUMBER_SEGMENT_RE.fullmatch(segment) for segment in body):
        return False
    return (
        _is_structural_segment(last)
        or _ASCII_NUMBER_SEGMENT_RE.fullmatch(last) is not None
        or _ASCII_LETTER_SEGMENT_RE.fullmatch(last) is not None
    )


def _is_structural_document_filename(value: str) -> bool:
    """Return True for a ``.md``, ``.markdown`` or ``.txt`` name built from structural words.

    The stem is one word, one word directly followed by a counter of up to four
    digits (``notes7``), or two or more ``-``/``_`` separated words whose last
    segment may instead be such a counter (``draft-notes-2``).
    """
    stem, dot, extension = value.rpartition(".")
    if not dot or extension not in _STRUCTURAL_DOCUMENT_FILENAME_EXTENSIONS:
        return False
    if _is_structural_segment(stem):
        return True
    for width in range(1, 5):
        if _DOCUMENT_FILENAME_COUNTER_RE.fullmatch(stem[-width:]) and _is_structural_segment(stem[:-width]):
            return True
    *body, last = _STRUCTURAL_SEGMENT_DELIMITER_RE.split(stem)
    return (
        bool(body)
        and all(_is_structural_segment(segment) for segment in body)
        and (_is_structural_segment(last) or _DOCUMENT_FILENAME_COUNTER_RE.fullmatch(last) is not None)
    )


# Prefixed identifiers whose shape does not involve the structural vocabulary.
_SAFE_OPAQUE_FIXED_ID_RE = re.compile(
    r"^(?:"
    r"(?:dummy[-_]patch(?:[-_]id)?)|"
    r"(?:card|anchor|prop|proposal|exec|executor|patch|draft|plan|auth|req|request|session|sess|conv|nb|action-session|item|cand|candidate|artifact|compaction|basket|basket[-_]item|doc|document|rev|revision|sel|selection|tag|job|src|exc|excerpt|vec|fts|memo)[-_](?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{8,64})|"
    r"(?:(?:custom|adapter|provider|provider[-_]llm)[-_])?run-(?:(?:plan|draft|rewrite|fallback|action|executor)-)?(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{8,64})|"
    r"(?:app-action-instruction|inst-app-action|inst-notebook|inst-workflow|inst-action)[-_][0-9a-fA-F]{8,64}|"
    r"retrieval:(?:fts|vector|hybrid|pageindex):[a-zA-Z0-9_.:-]+|"
    r"(?:proj|tx)_[0-9a-fA-F]{16,64}|"
    r"p[-_]?(?:[0-9]+|[a-zA-Z])|"
    r"(?:inst_link|act_inst|lineage|restore|rename|compensate)_[0-9a-fA-F]{8,32}|"
    r"(?:inst_link|act_inst|lineage|restore|rename|compensate)-(?:[0-9a-fA-F]{8,32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})|"
    r"(?:(?:id|event|evt|document|doc|source-doc|source-document|target-document|target-doc|target|doc-target|document-target|patch|run|model|producing-model|source-run|workflow-run|engine-run|model-run|card|basket-item|item|plan|draft|revision|selection|author|principal|actor|user|initiator|req|request|session|candidate|valid-custom|custom)-fingerprint-[0-9a-fA-F]{16,64})|"
    r"(?:(?:id|event|evt|key|action|document|doc|source_doc|source-doc|source-document|target_doc|target-doc|target_document|target-document|patch|run|model|card|item|plan|draft|author|principal|actor|user|req|request|session|candidate|valid_custom|valid-custom|custom)_fp_[0-9a-fA-F]{16,64})"
    r")$"
)
# Prefixes that may be followed by a structural tail (see _is_structural_tail).
# Each prefix ends with its delimiter.
_STRUCTURAL_TAIL_PREFIX_RE = re.compile(
    r"(?:"
    r"(?:(?:custom|adapter|provider|provider[-_]llm)[-_])?run-|"
    r"(?:adapter|provider|provider[-_]llm)[-_](?:(?:plan|draft|revise|rewrite|fallback|action|executor|run)[-_])*|"
    r"(?:conv|conversation|session|sess|nb|action-session)[-_]|"
    r"(?:(?:ext[-_])?(?:req|request|exec|executor)|ext)[-_]|"
    r"(?:card|anchor|prop|proposal|doc|document|basket[-_]item|basket|item|plan|draft|patch|rev|revision|sel|selection|test|tag|valid|custom|adapter|provider|job|src|exc|excerpt|vec|fts|memo|non[-_]promo|promo|probe|no[-_]store)[-_]|"
    r"inst-(?:draft|plan|rewrite|fallback|action|p[0-9]*|msg|sep|dual|retry|matrix|nb|fixed|canon|conflict|path|apply|link)[-_]"
    r")"
)


def _is_safe_opaque_prefixed_id(value: str) -> bool:
    """Return True for a system prefixed identifier with an opaque or structural tail."""
    if _SAFE_OPAQUE_FIXED_ID_RE.fullmatch(value):
        return True
    for delimiter in _STRUCTURAL_SEGMENT_DELIMITER_RE.finditer(value):
        split_at = delimiter.end()
        if _STRUCTURAL_TAIL_PREFIX_RE.fullmatch(value[:split_at]) and _is_structural_tail(value[split_at:]):
            return True
    return False


_OPAQUE_ID_COMPONENT_RE = re.compile(r"^[0-9a-fA-F]{8,}$")
_COUNTER_ID_COMPONENT_RE = re.compile(r"^[A-Za-z]*[0-9]+[A-Za-z0-9]*$")


def _is_generated_id_segment(segment: str) -> bool:
    # ``run`` is a structural segment of generated run identifiers (``draft-run-<hex>``)
    # without being a document vocabulary term.
    return segment == "run" or _is_structural_segment(segment)


def _is_generated_identifier_shape(value: str) -> bool:
    """Return True unless a free-form label rides along with an opaque component.

    Generated run and card identifiers pair structural vocabulary with an opaque
    digest (``run-plan-<uuid>``, ``draft-run-<hex>``).  A word the structural
    vocabulary does not own next to that digest -- ``run-syphilis-<hex>`` -- is
    caller-supplied content, so it is fingerprinted like any other unseen human
    identifier.  Identifiers without an opaque component are left to the caller
    key rules above.
    """
    segments = [segment for segment in re.split(r"[-_.:+]", value) if segment]
    if not any(_OPAQUE_ID_COMPONENT_RE.fullmatch(segment) and not segment.isdigit() for segment in segments):
        return True
    return all(
        _OPAQUE_ID_COMPONENT_RE.fullmatch(segment)
        or _COUNTER_ID_COMPONENT_RE.fullmatch(segment)
        or _is_generated_id_segment(segment)
        for segment in segments
    )


_SAFE_VERSION_VALUE_RE = re.compile(
    r"^(?:"
    r"v[0-9]+(?:\.[0-9]+)*|"
    r"[0-9]+|"
    r"[0-9a-fA-F]{16,64}|"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|"
    r"ver[-_](?:[0-9]+|[0-9a-fA-F]{8,64}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|fp[-_][0-9a-fA-F]{8,64}|fingerprint[-_][0-9a-fA-F]{16,64})"
    r")$"
)

_PIPELINE_RUN_ARTIFACT_EVENT_RE = re.compile(
    r"^(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{8,64}):[0-9]{1,6}:[a-zA-Z0-9_-]+$"
)

_KNOWN_CANONICAL_KINDS = frozenset({
    "run_started",
    "run_plan",
    "retrieval_result",
    "patch_proposal",
    "patch_decision",
    "run_failure",
    "export_preview",
    "export_final",
    "run_provenance",
    "run_completed",
    "app_state",
    "workflow_card",
    "draft",
    "plan",
    "document",
    "session",
    "excerpt",
    "note",
})

_KNOWN_CANONICAL_RUN_EVENT_NAMES = frozenset({
    "run_started",
    "run_planned",
    "retrieval_attached",
    "patch_proposed",
    "patch_applied",
    "patch_rejected",
    "run_failed",
    "export_preview_attached",
    "export_final_attached",
    "run_provenance_captured",
    "run_completed",
})

_KNOWN_CANONICAL_PHASES = frozenset({
    "plan_run",
    "retrieve",
    "generation",
    "patch",
    "export_preview",
    "export_final",
    "complete_run",
    "plan",
    "draft",
    "revise",
    "export",
    "init",
    "start",
    "finalize",
    "indexing",
    "retrieval",
    "compaction",
    "reconciliation",
    "unknown",
})

_KNOWN_CANONICAL_INTENTS = frozenset({
    "lookup",
    "compare",
    "summarize",
    "quote_find",
    "outline_support",
    "outline",
    "draft",
    "plan",
    "review",
    "test",
})


# Finite value vocabularies for single-valued structural keys.  Each one is
# defined once here; is_opaque_structural_identifier and _sanitize both read it.
_CANONICAL_DECISION_VALUES = frozenset(
    {"accepted", "rejected", "applied", "authoritative_mutation_decision_restored"}
)
_CANONICAL_RESTORE_MODES = frozenset({"rename", "original", "overwrite", "in_place"})
_CANONICAL_CARD_LAYOUTS = frozenset({"GenericCard", "UnknownCard"})
_CANONICAL_GENERATION_MODES = frozenset(
    {"deterministic_fallback", "manual_fallback", "model", "local_model", "preview", "unrecorded"}
)
_CANONICAL_PROVIDER_LABELS = frozenset(
    {
        "local", "mock", "stub", "test", "system", "embedded", "direct",
        "anthropic", "openai", "google", "mlx", "llama.cpp", "subprocess",
        "mistral", "ollama", "custom", "unknown",
    }
)
_PROVIDER_RUNTIME_KEYS = frozenset({"provider", "runtime", "producing_provider", "producing_runtime"})
_CANONICAL_PROVIDER_RUNTIME_LABELS = _CANONICAL_PROVIDER_LABELS | {
    "claude", "local_openai", "openai-compatible-loopback", "provider-api",
}
_PROVIDER_RUNTIME_FINGERPRINT_RE = re.compile(
    rf"(?:id|run|provider|runtime)-fingerprint-[0-9a-f]{{{_FINGERPRINT_PREFIX_LENGTH}}}"
)


def _is_readable_provider_runtime(value: str) -> bool:
    return (
        value in _CANONICAL_PROVIDER_RUNTIME_LABELS
        or value in _EXACT_FIXED_SENTINELS
        or bool(_PROVIDER_RUNTIME_FINGERPRINT_RE.fullmatch(value))
        or bool(_VALID_DIGEST_MARKER_RE.fullmatch(value))
    )


_CANONICAL_DOC_TYPES = frozenset(
    {"memo", "note", "document", "source", "draft", "analysis", "transcript", "fieldwork", "protocol", "case"}
)
_CANONICAL_LOCALITIES = frozenset({"local", "remote", "localhost", "unknown"})
_NORMALIZED_SCOPE_WORDS = frozenset({"vault", "project", "global", "document", "session", "workspace", "local", "all"})
# Basket identity scopes have exact values in storage and audit records.
_CANONICAL_SCOPES = _NORMALIZED_SCOPE_WORDS | frozenset({"standard", "retrieval_promotion"})
_CANONICAL_MUTATION_KINDS = frozenset(
    {"unchanged", "hand_edit", "patch", "patch_persist", "patch_and_hand_edit", "model", "auto"}
)
_CANONICAL_PRIORITIES = frozenset({"low", "normal", "medium", "high", "urgent", "critical", "default"})
_CANONICAL_INDEX_STATUS_LABELS = frozenset({"Index Current", "Indexing"})
_CANONICAL_VISIBILITY_VALUES = frozenset({"yes", "no", "true", "false"})
_CANONICAL_REDACTION_POLICY = "hashes-and-counts-only"
_SAFE_TAG_VALUE_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")
_LEGACY_COUNTER_DOCUMENT_ID_RE = re.compile(r"doc[0-9]{1,4}")

_DOCUMENT_ID_KEYS = frozenset({"document_id", "doc_id", "source_document_id", "target_document_id"})
_DOCUMENT_ID_KEY_SUFFIXES = ("_document_id", "_doc_id", "_document_ids", "_doc_ids")
_DOCUMENT_ID_LIST_KEYS = frozenset({"doc_ids", "document_ids", "candidate_doc_ids", "final_doc_ids"})
_STRUCTURAL_DOCUMENT_VALUE_PREFIXES = (
    "doc-", "document-", "doc_", "document_", "target-", "target_", "source-", "source_",
)
_MODEL_ID_KEYS = frozenset({"model_id", "model", "llm_model", "producing_model_id"})
_PRINCIPAL_KEYS = frozenset(
    {
        "actor", "actor_kind", "author", "author_id", "author_principal_id",
        "authoritative_principal", "committed_by", "content_origin_actor",
        "content_origin_actor_kind", "decision_actor", "decision_maker",
        "initiated_by", "initiator", "initiator_principal_id", "mutation_actor",
        "origin_actor_kind", "principal", "requested_by", "resolution_actor",
        "role", "user_role", "user_id",
    }
)


def _has_no_flagged_tokens(value: str, *, allowed_content: frozenset[str] = frozenset()) -> bool:
    """True when no identifier token is sensitive or (unless allowed) content-bearing."""
    tokens = _tokenize_identifier(value)
    return not (tokens & _SENSITIVE_IDENTIFIER_TOKENS) and not (
        tokens & (_CONTENT_IDENTIFIER_TOKENS - allowed_content)
    )


def _is_document_id_key(norm_key: str) -> bool:
    return norm_key in _DOCUMENT_ID_KEYS or norm_key.endswith(_DOCUMENT_ID_KEY_SUFFIXES)


def _is_structural_document_path(value: str, norm_key: str) -> bool:
    """A short relative path of structural folders ending in a structural filename, under a document key."""
    if not (
        "/" in value
        and "\\" not in value
        and not value.startswith("/")
        and ".." not in value
        and _is_document_id_key(norm_key)
    ):
        return False
    segments = value.split("/")
    return (
        1 < len(segments) <= 4
        and all(seg.lower() in _STRUCTURAL_VOCABULARY_TOKENS for seg in segments[:-1])
        and _is_structural_document_filename(segments[-1])
        and _has_no_flagged_tokens(value, allowed_content=_ALLOWED_DOCUMENT_FILENAME_TOKENS)
    )


def _fails_identifier_character_gate(value: str) -> bool:
    """Whitespace, separators, secret shapes and paths are never identifiers.

    This holds under every key: a ``vendor/model`` model id is path-like and is
    rejected like any other value with a slash.
    """
    if any(c in " \t\r\n\x00/\\~" for c in value):
        return True
    return bool(_SECRET_VALUE_RE.search(value) or _is_path_like(value))


# Key-independent shape recognizers.  Each one only ever accepts, so their
# order does not change the result.
def _is_canonical_uuid_shape(value: str, norm_key: str) -> bool:
    return bool(_CANONICAL_UUID_RE.fullmatch(value))


def _is_canonical_digest_shape(value: str, norm_key: str) -> bool:
    return is_canonical_digest_or_fingerprint(value, key_context=norm_key)


def _is_canonical_event_fingerprint_shape(value: str, norm_key: str) -> bool:
    return bool(_CANONICAL_EVENT_FINGERPRINT_RE.fullmatch(value))


def _is_hex_document_id_shape(value: str, norm_key: str) -> bool:
    return bool(_SAFE_DOC_ID_RE.fullmatch(value))


def _is_prefixed_document_id_shape(value: str, norm_key: str) -> bool:
    if not value.startswith("doc:"):
        return False
    doc_part = value[4:]
    return ":" not in doc_part and is_opaque_structural_identifier(doc_part, key_context="doc_id")


def _is_structural_document_filename_shape(value: str, norm_key: str) -> bool:
    """Only finite structural document/source/target filenames are retained."""
    return (
        (
            norm_key in _DOCUMENT_ID_KEYS
            or norm_key in _PATH_LIKE_TARGET_KEYS
            or norm_key in _DOCUMENT_ID_LIST_KEYS
            or norm_key.endswith(_DOCUMENT_ID_KEY_SUFFIXES)
            or value.startswith(_STRUCTURAL_DOCUMENT_VALUE_PREFIXES)
        )
        and _is_structural_document_filename(value)
        and _has_no_flagged_tokens(value, allowed_content=_ALLOWED_DOCUMENT_FILENAME_TOKENS)
    )


def _is_system_prefixed_id_shape(value: str, norm_key: str) -> bool:
    return _is_safe_opaque_prefixed_id(value) and _has_no_flagged_tokens(value)


_STRUCTURAL_SHAPE_RULES = (
    _is_canonical_uuid_shape,
    _is_canonical_digest_shape,
    _is_canonical_event_fingerprint_shape,
    _is_hex_document_id_shape,
    _is_prefixed_document_id_shape,
    _is_structural_document_filename_shape,
    _is_system_prefixed_id_shape,
)


class _KeyFamily(NamedTuple):
    """One key family: which normalized keys it governs and its verdict for a value.

    ``decide`` returns True (retain), False (fingerprint, search ends) or None
    (no verdict: the search falls through to the next family).
    """

    name: str
    match: Callable[[str], bool]
    decide: Callable[[str], bool | None]


def _keys(
    names: Iterable[str] = (), suffixes: tuple[str, ...] = (), prefixes: tuple[str, ...] = ()
) -> Callable[[str], bool]:
    exact = frozenset(names)

    def match(norm_key: str) -> bool:
        return (
            norm_key in exact
            or (bool(suffixes) and norm_key.endswith(suffixes))
            or (bool(prefixes) and norm_key.startswith(prefixes))
        )

    return match


_SCOPE_KEY_MATCH = _keys(
    {"scope", "search_scope", "query_scope", "identity_scope", "lifecycle_scope"}, ("_scope",)
)


def is_audit_scope_key(key: str) -> bool:
    """Identify schema fields governed by the audit scope vocabulary."""
    return _SCOPE_KEY_MATCH(_normalized_key(key)) and _is_trusted_schema_key(key)


def _accept_only(condition: bool) -> bool | None:
    return True if condition else None


def _decide_structural_event_id(value: str) -> bool | None:
    if not _SAFE_SYSTEM_ID_RE.fullmatch(value):
        return None
    tokens = _tokenize_identifier(value)
    return _accept_only(
        not (tokens & _SENSITIVE_IDENTIFIER_TOKENS)
        and all(_is_structural_event_id_token(tok) for tok in tokens)
    )


def _decide_structural_vocabulary_item_id(value: str) -> bool | None:
    if not _SAFE_SYSTEM_ID_RE.fullmatch(value):
        return None
    tokens = _tokenize_identifier(value)
    return _accept_only(
        _has_no_flagged_tokens(value)
        and all(tok in _STRUCTURAL_VOCABULARY_TOKENS or tok.isdigit() for tok in tokens)
    )


def _decide_clean_tokens_then(pattern: re.Pattern[str]) -> Callable[[str], bool | None]:
    """Syntax rule for clean values; values with flagged tokens fall through."""

    def decide(value: str) -> bool | None:
        if not _has_no_flagged_tokens(value):
            return None
        return bool(pattern.fullmatch(value))

    return decide


def _decide_clean_tokens_and(pattern: re.Pattern[str]) -> Callable[[str], bool | None]:
    """Syntax rule for clean values; values with flagged tokens are fingerprinted."""

    def decide(value: str) -> bool | None:
        return _has_no_flagged_tokens(value) and bool(pattern.fullmatch(value))

    return decide


def _principal_tokens(value: str) -> set[str]:
    """Lower-cased alphanumeric runs of a principal value."""
    return set(re.split(r"[^a-zA-Z0-9]+", value.lower()))


def _decide_principal(value: str) -> bool | None:
    """Principal syntax and token check, shared by both sanitizer copies."""
    if not _STRICT_PRINCIPAL_RE.fullmatch(value):
        return False
    tokens = _principal_tokens(value)
    return not (tokens & _SENSITIVE_IDENTIFIER_TOKENS) and not (
        tokens & (_CONTENT_IDENTIFIER_TOKENS - _ALLOWED_PRINCIPAL_ROLE_TOKENS)
    )


def _is_role_or_counter_principal(value: str) -> bool:
    """True when every token of value is a known role word or a number."""
    return all(tok in _ALLOWED_PRINCIPAL_ROLE_TOKENS or tok.isdigit() for tok in _principal_tokens(value))


# The key families, in evaluation order.  Families whose ``decide`` never
# returns False come first; their relative order does not matter.  From the
# device family on, a family can end the search, so its position decides which
# rule governs a key that several matchers cover.
_KEY_FAMILIES: tuple[_KeyFamily, ...] = (
    # Accept-only families.
    _KeyFamily("event_id", _is_event_id_key, _decide_structural_event_id),
    _KeyFamily(
        "legacy_counter_document_id",
        _keys(_DOCUMENT_ID_KEYS),
        lambda v: _accept_only(bool(_LEGACY_COUNTER_DOCUMENT_ID_RE.fullmatch(v))),
    ),
    _KeyFamily(
        "pipeline_artifact_or_event_id",
        _keys(
            {"artifact_id", "decision_artifact_id", "proposal_artifact_id", "latest_artifact_id", "event_id", "decision_event_id"},
            ("_artifact_id", "_event_id"),
        ),
        lambda v: _accept_only(bool(_PIPELINE_RUN_ARTIFACT_EVENT_RE.fullmatch(v)) and _has_no_flagged_tokens(v)),
    ),
    _KeyFamily(
        "artifact_kind",
        _keys(
            {
                "kind", "artifact_kind", "snapshot_kind", "card_kind", "item_kind", "item_type",
                "artifact_sequence", "terminal_artifact_sequence", "artifact_kinds",
            },
            ("_kind", "_kinds", "_artifact_sequence"),
        ),
        lambda v: _accept_only(v in _KNOWN_CANONICAL_KINDS),
    ),
    _KeyFamily(
        "run_event_sequence",
        _keys({"event_sequence", "terminal_event_sequence", "event_names"}, ("_event_sequence", "_event_names")),
        lambda v: _accept_only(
            v in _KNOWN_CANONICAL_RUN_EVENT_NAMES or v in _KNOWN_CANONICAL_KINDS or is_registered_audit_event_name(v)
        ),
    ),
    _KeyFamily(
        "phase",
        _keys({"failed_phase", "current_phase", "phase"}, ("_phase", "_phases")),
        lambda v: _accept_only(v in _KNOWN_CANONICAL_PHASES),
    ),
    _KeyFamily(
        "intent",
        _keys({"intent", "query_intent"}, ("_intent", "_intents")),
        lambda v: _accept_only(v in _KNOWN_CANONICAL_INTENTS),
    ),
    _KeyFamily(
        "structural_vocabulary_item_id",
        _keys(
            {
                "basket_item_id", "item_id", "source_item_id", "promotion_item_id",
                "top_basket_item_id", "primary_basket_item_id",
                "bundle_id", "compaction_id", "source_row_id", "row_id",
            },
            ("_item_id", "_item_ids", "_bundle_id", "_compaction_id", "_row_id"),
        ),
        _decide_structural_vocabulary_item_id,
    ),
    # Families from here on can end the search.  Device instance and device
    # authorization identifiers are digests issued by the trust substrate.
    _KeyFamily(
        "device_instance_id",
        _keys({"device_instance_id", "device_id"}, ("_device_instance_id", "_device_id")),
        lambda v: bool(_SAFE_DEVICE_INSTANCE_ID_RE.fullmatch(v)),
    ),
    _KeyFamily(
        "device_authorization_id",
        _keys({"authorization_id", "device_authorization_id"}, ("_authorization_id",)),
        lambda v: bool(_SAFE_AUTHORIZATION_ID_RE.fullmatch(v)),
    ),
    # Retrieval lookup vocabulary names engine entrypoints and backends, so
    # support and recovery lookups stay readable.
    _KeyFamily("lookup_entrypoint", _keys({"lookup_entrypoint"}, ("_entrypoint",)), lambda v: v in _KNOWN_LOOKUP_ENTRYPOINTS),
    _KeyFamily(
        "retrieval_resolution",
        _keys({"lookup_resolution", "retrieval_resolution"}, ("_lookup_resolution", "_retrieval_resolution")),
        lambda v: v in _KNOWN_RETRIEVAL_RESOLUTIONS,
    ),
    _KeyFamily("retrieval_backend", _keys({"retrieval_backend", "backend"}, ("_backend",)), lambda v: v in _KNOWN_RETRIEVAL_BACKENDS),
    _KeyFamily("source_type", _keys({"source_type"}, ("_source_type",)), lambda v: v in _KNOWN_CANONICAL_SOURCE_TYPES),
    _KeyFamily(
        "strategy",
        _keys({"strategy"}, ("_strategy",)),
        lambda v: v in _KNOWN_CANONICAL_STRATEGIES,
    ),
    _KeyFamily("diagnostic_detail", _keys({"detail"}, ("_detail",)), lambda v: v in _KNOWN_DIAGNOSTIC_DETAIL_LEVELS),
    _KeyFamily(
        "canonical_demo_path_step",
        _keys({"canonical_demo_path_steps", "demo_path_steps"}, ("_demo_path_steps",)),
        lambda v: v in _KNOWN_CANONICAL_DEMO_PATH_STEPS,
    ),
    _KeyFamily("event_type", _keys({"event_type"}, ("_event_type",)), lambda v: _is_kept_canonical_event_name(v)),
    _KeyFamily("model_id", _keys(_MODEL_ID_KEYS), _decide_clean_tokens_then(_SAFE_MODEL_ID_RE)),
    _KeyFamily(
        "generated_run_card_anchor_id",
        _keys(
            {
                "run_id", "source_run_id", "action_run_id", "model_run_id", "workflow_run_id",
                "engine_run_id", "caller_run_id", "producing_run_id", "accepted_model_run_id",
                "card_id", "output_card_id", "workflow_card_id", "plan_card_id", "draft_card_id",
                "focused_card_id", "last_plan_card_id", "clean_id",
                "anchor_id", "source_anchor_id", "target_anchor_id",
            },
            ("_run_id", "_run", "_card_id", "_anchor_id"),
        ),
        lambda v: _accept_only(
            bool(_SAFE_SYSTEM_ID_RE.fullmatch(v)) and _is_generated_identifier_shape(v) and _has_no_flagged_tokens(v)
        ),
    ),
    _KeyFamily(
        "version",
        _keys(
            {"version_id", "doc_version", "base_version", "base_version_id", "last_saved_version_id", "resulting_version_id"},
            ("_version_id", "_version"),
        ),
        _decide_clean_tokens_and(_SAFE_VERSION_VALUE_RE),
    ),
    _KeyFamily(
        "timestamp",
        _keys(
            {
                "timestamp", "decision_timestamp", "created_at", "updated_at", "started_at",
                "completed_at", "recorded_at", "linked_at", "tombstoned_at",
            },
            ("_at", "_timestamp"),
        ),
        lambda v: bool(_SAFE_ISO_TIMESTAMP_RE.fullmatch(v)),
    ),
    _KeyFamily(
        "action_id",
        _keys({"action", "id"}),
        lambda v: _accept_only(v in _KNOWN_CANONICAL_ACTION_IDS),
    ),
    _KeyFamily(
        "engine_run_operation",
        _keys({"operation"}),
        lambda v: _accept_only(v in {"plan", "draft", "revise"}),
    ),
    _KeyFamily(
        "decision",
        _keys({"decision", "patch_decision", "resolution", "candidate_resolution", "last_patch_resolution"}),
        lambda v: v in _CANONICAL_DECISION_VALUES or v in _KNOWN_RETRIEVAL_RESOLUTIONS,
    ),
    _KeyFamily(
        "error",
        _keys(
            {
                "error", "errors", "rollback_error", "model_error", "failure_type",
                "a2ui_reconciliation_failure_type", "lifecycle_failure_type",
                "reconciliation_failure_type", "error_type", "summary_error_type",
                "exception_type", "error_name",
            },
            ("_failure_type", "_error_type", "_exception_type", "_error"),
        ),
        is_trusted_error_value,
    ),
    _KeyFamily(
        "restore_mode",
        _keys({"restore_mode", "trash_restore_mode"}, ("_restore_mode",)),
        lambda v: v in _CANONICAL_RESTORE_MODES,
    ),
    _KeyFamily(
        "card_layout",
        _keys({"card_schema_layouts", "card_layout", "card_layouts"}, ("_layouts", "_layout")),
        lambda v: v in _CANONICAL_CARD_LAYOUTS,
    ),
    _KeyFamily("redaction_policy", _keys({"redaction_policy"}), lambda v: v == _CANONICAL_REDACTION_POLICY),
    _KeyFamily(
        "generation_mode",
        _keys({"generation_mode", "execution_mode"}, ("_generation_mode", "_execution_mode")),
        lambda v: v in _CANONICAL_GENERATION_MODES,
    ),
    _KeyFamily(
        "outcome",
        _keys({"outcome", "action_outcome", "model_outcome"}, ("_outcome", "_action_outcome", "_model_outcome")),
        lambda v: v in _KNOWN_CANONICAL_TERMINAL_OUTCOMES,
    ),
    _KeyFamily(
        "terminal_outcome",
        _keys({"terminal_outcome"}, ("_terminal_outcome",)),
        lambda v: v in _KNOWN_CANONICAL_TERMINAL_OUTCOMES,
    ),
    _KeyFamily(
        "provider_label",
        _keys(
            {
                "provider_id", "provider_name", "provider_kind", "producing_provider_kind",
            },
            ("_provider", "_provider_kind", "_runtime"),
        ),
        lambda v: v in _CANONICAL_PROVIDER_LABELS,
    ),
    _KeyFamily("doc_type", _keys({"doc_type", "doc_types"}), lambda v: v in _CANONICAL_DOC_TYPES),
    _KeyFamily("locality", _keys({"locality", "endpoint_locality"}, ("_locality",)), lambda v: v in _CANONICAL_LOCALITIES),
    _KeyFamily(
        "scope",
        _SCOPE_KEY_MATCH,
        lambda v: v in _CANONICAL_SCOPES,
    ),
    _KeyFamily("mutation_kind", _keys({"mutation_kind"}, ("_mutation_kind",)), lambda v: v in _CANONICAL_MUTATION_KINDS),
    _KeyFamily("principal", _keys(_PRINCIPAL_KEYS), _decide_principal),
    _KeyFamily(
        "tag",
        _keys({"plan_tag", "draft_tag", "revision_tag", "selection_tag"}, ("_tag",)),
        _decide_clean_tokens_and(_SAFE_TAG_VALUE_RE),
    ),
    _KeyFamily("priority", _keys({"priority", "task_priority"}), lambda v: v.lower() in _CANONICAL_PRIORITIES),
    _KeyFamily("index_status_label", _keys({"label", "status_label"}), lambda v: v in _CANONICAL_INDEX_STATUS_LABELS),
    _KeyFamily(
        "fts_only_request_prefix",
        _keys({"fts_only_request_prefix"}),
        lambda v: v.strip().lower() in _FTS_ONLY_QUERY_PREFIXES,
    ),
    _KeyFamily("visible", _keys({"visible"}), lambda v: v.lower() in _CANONICAL_VISIBILITY_VALUES),
)


# These are the terminal states emitted by workflow run records.
_TERMINAL_AUDIT_STATUS_VALUES = frozenset({"completed", "failed", "cancelled"})
is_terminal_audit_status_key = _keys({"terminal_status"}, ("_terminal_status",))


def is_terminal_audit_status(value: str) -> bool:
    """Admit a canonical run terminal status or an existing redaction marker."""
    return (
        value in _TERMINAL_AUDIT_STATUS_VALUES
        or value in _EXACT_FIXED_SENTINELS
        or bool(_VALID_DIGEST_MARKER_RE.fullmatch(value))
    )


def is_opaque_structural_identifier(value: Any, key_context: str = "") -> bool:
    """Return True when value may be stored readable under key_context.

    Despite the name, True does not mean the value is opaque.  Besides UUIDs,
    digests, fingerprints and structural document ids and paths, the key
    families accept closed vocabularies (decisions, outcomes, provider labels,
    scopes and similar), ISO timestamps, principals, and syntax-checked labels
    such as model ids, tags and system ids.  Values longer than 128 characters
    are rejected, and so, apart from short structural document paths under
    document-id keys, are values with whitespace, path characters or secret
    shapes.

    The character gate and exact provider/runtime policy precede the generic
    shape recognizers. The remaining values use the ordered key families.
    """
    if not isinstance(value, str) or not value or len(value) > 128:
        return False
    norm_key = _normalized_key(key_context) if key_context else ""
    if _is_structural_document_path(value, norm_key):
        return True
    if _fails_identifier_character_gate(value):
        return False
    if norm_key in _PROVIDER_RUNTIME_KEYS:
        return _is_readable_provider_runtime(value)
    if is_terminal_audit_status_key(norm_key):
        return is_terminal_audit_status(value)
    if norm_key == "action_id":
        return (
            value in _KNOWN_CANONICAL_ACTION_IDS
            or bool(_ACTION_ID_FINGERPRINT_RE.fullmatch(value))
            or bool(_VALID_DIGEST_MARKER_RE.fullmatch(value))
        )
    if any(rule(value, norm_key) for rule in _STRUCTURAL_SHAPE_RULES):
        return True
    for family in _KEY_FAMILIES:
        if family.match(norm_key):
            verdict = family.decide(value)
            if verdict is not None:
                return verdict
    return False


_SAFE_EVENT_NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")
_SAFE_ACTION_NAME_PART_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")
MODEL_REQUEST_OBSERVATION_PHASES = frozenset({"started", "completed", "tool_requested", "failed", "interrupted"})
NOTEBOOK_MODEL_REQUEST_MODES = frozenset({"chat", "draft", "rewrite", "summary", "view"})
_NOTEBOOK_MODEL_REQUEST_EVENTS = frozenset(f"model.request.{phase}" for phase in MODEL_REQUEST_OBSERVATION_PHASES)
PROVENANCE_RECORD_ACTION_IDS = frozenset({
    "record_instruction_message", "record_model_request_event", "record_model_run", "record_proposal",
    "record_proposal_decision",
})
GENERATED_SURFACE_LIFECYCLE_ACTION_IDS = frozenset({
    "acknowledge_generated_a2ui_surface_rendered",
    "acknowledge_generated_a2ui_surface_action",
    "dismiss_generated_a2ui_surface",
    "acknowledge_generated_a2ui_surface_feedback",
    "review_generated_a2ui_promotion",
})
PROMOTION_REVIEW_SOURCES = frozenset({"button", "cli"})
SIGNED_PROMOTION_REVIEW_EVENT = "a2ui_promotion_review_signed"
PROJECT_REMOVAL_REQUEST_EVENT = "action.request.delete_project"
PROJECT_REMOVAL_FAILED_EVENT = "action.failed.delete_project"
PROJECT_REMOVAL_COMPLETED_EVENT = "project.removed"
PROJECT_REMOVAL_EVENT_TYPES = frozenset({
    PROJECT_REMOVAL_REQUEST_EVENT, PROJECT_REMOVAL_FAILED_EVENT, PROJECT_REMOVAL_COMPLETED_EVENT,
})
PROJECT_RENAME_REQUEST_EVENT = "action.request.rename_project"
PROJECT_RENAME_OBSERVATION_EVENT = "project.renamed"
PROJECT_RENAME_RESPONSE_EVENT = "action.response.rename_project"
PROJECT_RENAME_FAILURE_EVENT = "action.failed.rename_project"
PROJECT_RENAME_ACTION_EVENTS = frozenset({
    PROJECT_RENAME_REQUEST_EVENT, PROJECT_RENAME_RESPONSE_EVENT, PROJECT_RENAME_FAILURE_EVENT,
})
PROJECT_RENAME_EVENT_TYPES = PROJECT_RENAME_ACTION_EVENTS | {PROJECT_RENAME_OBSERVATION_EVENT}
_KNOWN_CANONICAL_AUDIT_EVENT_NAMES = frozenset(
    {
        "a2ui_promotion_saved", "a2ui_promotion_rejected", SIGNED_PROMOTION_REVIEW_EVENT,
        "a2ui_surface_action_lifecycle_failed",
        "a2ui_surface_action_reconciled",
        "a2ui_surface_action_reconciliation_conflict",
        "a2ui_surface_action_reconciliation_failed",
        "a2ui_surface_action_reconciliation_pending",
        "a2ui_surface_action_reconciliation_preserved_outcome",
        "a2ui_surface_action_reconciliation_retry_failed",
        "a2ui_surface_acted_on", "a2ui_surface_captured",
        "a2ui_surface_dismissed", "a2ui_surface_feedback_recorded",
        "a2ui_surface_rendered", "action_instruction.created",
        "audit.rollback_audit_snapshot_degraded", "basket.cleared", "basket.context_eligibility_unavailable",
        "basket.item_added", "basket.item_removed", "basket.promotion_identity_mismatch",
        "basket.source_state_unavailable",
        "basket_lifecycle.promoted",
        "basket_lifecycle.removed", "basket_lifecycle.updated", "card_published",
        "device.authorized", "device.revoked", "device.superseded",
        "entitlement.snapshot_recorded",
        "document.created", "document.deleted", "document.divergent_stale_projection_quarantined",
        "document.hand_edited", "document.imported", "document.merged", "document.moved", "document.opened",
        "document.permanently_deleted", "document.rename_compensated", "document.renamed",
        "document.restored", "document.reused_stray_projection_quarantined", "document.saved",
        "document.trashed", "document.trash_recovered", "document.update", "document.written",
        "document_blocks.rebuilt_after_duplicate_position",
        "docindex_build_completed", "docindex_build_failed",
        "docindex_build_started", "docindex_query_executed",
        "engine_export_final_attached",
        "engine_export_preview_attached",
        "engine_patch_applied",
        "engine_patch_proposed",
        "engine_patch_rejected",
        "engine_retrieval_attached",
        "excerpt_lookup_completed", "excerpt_lookup_rejected",
        "engine_run",
        "engine_run_artifact_attached",
        "engine_run_completed",
        "engine_run_completed_summary",
        "engine_run_failed",
        "engine_run_failed_summary",
        "engine_run_flow_completed_summary",
        "engine_run_flow_failed_summary",
        "engine_run_flow_failure_recording_failed",
        "engine_run_flow_finalize_failed",
        "engine_run_planned",
        "engine_run_provenance_captured",
        "engine_run_provenance_captured_summary",
        "engine_run_started",
        "final_export_completed",
        "final_export_denied_by_policy",
        "final_export_requested", "folder.created",
        "indexing_queue.canonicalized_document_source",
        "indexing_queue.claim_renewed", "indexing_queue.interrupted", "indexing_queue.quarantined",
        "indexing_queue.pending", "indexing_queue.resume_claimed", "indexing_queue.stale",
        "indexing_queue.stale_after_claim_renewal",
        "indexing_queue.stale_after_document_delete", "indexing_queue.stale_after_document_trash",
        "indexing_queue.stale_after_document_write", "indexing.failed", "indexing_queue.stale_after_restart",
        "indexing_queue.updated", "instruction_message.linked",
        "instruction_message.tombstoned", "metrics_exported", "model_run.finalized", "model_run.recorded",
        "model_run_completed", "mutation_applied", "notebook.action.budget", "notebook.action.compact",
        "notebook.action.compactions", "notebook.action.expand-compaction",
        "notebook.action.pin", "notebook.action.restore-raw", "notebook.action.unpin", "notebook.compacted",
        "patch.applied", "patch.apply_failed", "patch.created", "patch.reject_failed",
        "patch.rejected", "patch.validate_proposal", "patch.version_linked",
        "preview_render_completed", "preview_render_requested",
        "model.dispatch_recorded",
        "project.metadata_updated", "project.opened",
        "proposal.accepted", "proposal.created", "proposal.draft_created", "proposal.rejected",
        "proposal.rewrite_created", "proposal.superseded", "search.query",
        "retrieval.basket_context_failed", "retrieval.basket_item_skipped",
        "retrieval.durable_basket_item_invalid", "retrieval.durable_basket_membership_unusable_entries",
        "retrieval.durable_basket_membership_write_suppressed", "retrieval.promotion_captured_version_rejected",
        "retrieval.promotion_excerpt_resolved_from_captured_version", "retrieval.promotion_excerpt_resolved_from_index",
        "retrieval.promotion_excerpt_unresolved", "retrieval.promotion_source_version_reopened",
        "retrieval.promotion_withheld_from_context", "retrieval_document_lifecycle_updated",
        "retrieval.excerpt_lookup_completed",
        "retrieval_executed", "retrieval_query",
        "document_lineage.projected", "segment_anchor.created", "segment_anchor.document_reviews_resolved",
        "segment_anchor.migrated", "segment_anchor.review_resolved",
        "session.history_compacted", "session.snapshot_saved",
        "support_bundle.sources_stored", "support_bundle.stored", "system.model_adapter.refused",
        "system.project_open.refused", "system.audit_buffer.overflow", "system.confidentiality_profile.changed",
        # record_instruction_message accepts exactly these two origins.
        "instruction.app_action.recorded",
        "instruction.notebook.recorded",
        "workflow.action.draft_from_basket",
        "workflow.action.plan_from_basket",
        "workflow.action.preview_patch",
        "workflow.action.resolve_patch",
        "workflow.action.resolve_patch_and_save_session",
        "workflow.action.revise_from_basket",
        "workflow.action.revise_selection",
        "workflow.action.save_session_snapshot",
        "workflow.action.save_to_project",
        "workflow.apply_patch",
        "workflow.apply_patch.failed",
        "workflow.apply_patch.rollback_failed",
        "workflow.reject_patch",
        "workflow.reject_patch.failed",
        "workflow.reject_patch.rollback_failed",
        "workflow.context_assembly_policy_enforced",
        "workflow.draft_from_basket",
        "workflow.draft_from_basket.failed",
        "workflow.draft_from_basket.rollback_failed",
        "workflow.model_fallback_attempt",
        "workflow.plan_from_basket",
        "workflow.plan_from_basket.failed",
        "workflow.preview_patch",
        "workflow.preview_patch.failed",
        "workflow.preview_patch.rollback_failed",
        "workflow.provenance_captured",
        "workflow.resolve_patch",
        "workflow.resolve_patch.failed",
        "workflow.resolve_patch.rollback_failed",
        "workflow.resolve_patch_and_save_session",
        "workflow.resolve_patch_and_save_session.failed",
        "workflow.resolve_patch_and_save_session.rollback_failed",
        "workflow.revise",
        "workflow.revise_from_basket",
        "workflow.revise_from_basket.failed",
        "workflow.revise_selection",
        "workflow.revise_selection.failed",
        "workflow.delete_document.failed",
        "workflow.delete_document.rollback_failed",
        "workflow.move_document.failed",
        "workflow.move_document.rollback_failed",
        "workflow.rename_document.failed",
        "workflow.rename_document.rollback_failed",
        "workflow.register_draft_proposal.failed",
        "workflow.register_draft_proposal.rollback_failed",
        "workflow.capture_generated_a2ui_surface.failed",
        "workflow.capture_generated_a2ui_surface.rollback_failed",
        "workflow.draft.failed",
        "workflow.draft.rollback_failed",
        "workflow.notebook.failed",
        "workflow.notebook.rollback_failed",
        "workflow.permanently_delete_trash_document.failed",
        "workflow.permanently_delete_trash_document.rollback_failed",
        "workflow.plan.failed",
        "workflow.plan.rollback_failed",
        "workflow.plan_from_basket.rollback_failed",
        "workflow.restore_trash_document.failed",
        "workflow.restore_trash_document.rollback_failed",
        "workflow.restore_trash_document_as.failed",
        "workflow.restore_trash_document_as.rollback_failed",
        "workflow.revise.failed",
        "workflow.revise.rollback_failed",
        "workflow.revise_from_basket.rollback_failed",
        "workflow.revise_selection.rollback_failed",
        "workflow.save_document.failed",
        "workflow.save_document.rollback_failed",
        "workflow.save_session_snapshot.failed",
        "workflow.save_session_snapshot.rollback_failed",
        "workflow.save_to_project",
        "workflow.save_to_project.failed",
        "workflow.save_to_project.rollback_failed",
        "workflow.import_markdown_document.failed",
        "workflow.import_markdown_document.rollback_failed",
        "workflow.clear_basket.failed",
        "workflow.clear_basket.rollback_failed",
        "workflow.remove_basket_item.failed",
        "workflow.remove_basket_item.rollback_failed",
        "workflow.add_basket_item.failed",
        "workflow.add_basket_item.rollback_failed",
        "workflow.create_document.failed",
        "workflow.create_document.rollback_failed",
        "workflow.merge_document.failed",
        "workflow.merge_document.rollback_failed",
        "workflow.retrieve_context.failed",
        "workflow.retrieve_context.rollback_failed",
        "workflow.gather_basket.failed",
        "workflow.gather_basket.rollback_failed",
        "workflow.validate_a2ui_candidates.failed",
        "workflow.validate_a2ui_candidates.rollback_failed",
        "vision_read_pages_executed",
        "workflow_run_started",
    }
    | PROJECT_REMOVAL_EVENT_TYPES
    | PROJECT_RENAME_EVENT_TYPES
    | _NOTEBOOK_MODEL_REQUEST_EVENTS
    | {
        f"workflow.{action_id}.{outcome}"
        for action_id in GENERATED_SURFACE_LIFECYCLE_ACTION_IDS | PROVENANCE_RECORD_ACTION_IDS
        for outcome in ("failed", "rollback_failed")
    }
)


def is_registered_audit_event_name(name: str) -> bool:
    """Check if an audit event name is in the fail-closed canonical allowlist.

    The allowlist is a fixed, reviewed vocabulary with no registration hook,
    so arbitrary research, clinical or patient identifiers cannot be added to
    it at run time.
    """
    if not isinstance(name, str):
        return False
    clean = name.strip()
    return clean in _KNOWN_CANONICAL_AUDIT_EVENT_NAMES
_PRODUCTION_EXECUTABLE_ACTION_IDS = frozenset(
    {
        "plan",
        "plan_from_basket",
        "draft",
        "draft_from_basket",
        "revise",
        "revise_selection",
        "revise_from_basket",
        "apply_patch",
        "reject_patch",
        "resolve_patch",
        "resolve_patch_and_save_session",
        "preview_patch",
        "save_document",
        "save_session_snapshot",
        "save_to_project",
        "create_document",
        "delete_document",
        "move_document",
        "rename_document",
        "register_draft_proposal",
        "capture_generated_a2ui_surface",
        "validate_a2ui_candidates",
        "restore_trash_document",
        "restore_trash_document_as",
        "permanently_delete_trash_document",
        "notebook",
        "retrieve_context",
        "gather_basket",
        "import_markdown_document",
        "merge_document",
        "clear_basket",
        "remove_basket_item",
        "add_basket_item",
    }
    | GENERATED_SURFACE_LIFECYCLE_ACTION_IDS
    | PROVENANCE_RECORD_ACTION_IDS
)

_AUDIT_WORKFLOW_ACTION_VOCABULARY = frozenset(
    {
        # Application-owned workflow operations that can be recorded outside the
        # executor. Audit payloads must not accept arbitrary caller strings as
        # an action merely because they look identifier-shaped.
        "anchor_added",
        "compact",
        "create_document",
        "create_folder",
        "gather_context",
        "logical_delete",
        "open_corpus_item",
        "open_section",
        "pin_to_context_set",
        "promote_to_basket",
        "propose_edit",
        "revise_document",
        "search_literature",
        "search_memos",
        "search_project",
        "thematic_synthesis",
        "validate",
    }
)

_AUDIT_ACTION_VOCABULARY = frozenset(
    _PRODUCTION_EXECUTABLE_ACTION_IDS | _AUDIT_WORKFLOW_ACTION_VOCABULARY
)

_KNOWN_CANONICAL_ACTION_IDS: frozenset[str] = _AUDIT_ACTION_VOCABULARY


def is_registered_action_id(action_id: str) -> bool:
    """Check if an action_id is in the fail-closed canonical allowlist.

    The allowlist is fixed and has no registration hook, so an arbitrary
    identifier cannot be registered or persisted in plaintext.
    """
    if not isinstance(action_id, str):
        return False
    clean = action_id.strip()
    return clean in _KNOWN_CANONICAL_ACTION_IDS


_AUDIT_STRUCTURAL_IDENTIFIER_KEYS = frozenset(
    {
        "action", "event_name", "request_event_name", "response_event_name",
    }
)


def _sanitize_structural_identifier(key_context: str, value: str) -> str | dict[str, int | str] | None:
    """Preserve only canonical structural values; callers otherwise get a fingerprint."""
    key = _normalized_key(key_context)
    if key not in _AUDIT_STRUCTURAL_IDENTIFIER_KEYS:
        return None
    if key == "action":
        return value if is_registered_action_id(value) else _redacted_value(value)
    if key.endswith("event_name"):
        # Generic event labels have no caller-extensible vocabulary. Keep only
        # canonical action event names or registered canonical audit events; otherwise retain a non-reversible token.
        if _is_kept_canonical_event_name(value):
            return value
        return _redacted_value(value)
    if value in _EXACT_FIXED_SENTINELS:
        return value
    return _redacted_value(value)


def _is_safe_action_syntax(action_part: str) -> bool:
    if not isinstance(action_part, str) or not action_part or len(action_part) > 64:
        return False
    if any(c in " \t\r\n\x00/\\~" for c in action_part):
        return False
    if _SECRET_VALUE_RE.search(action_part) or _is_path_like(action_part):
        return False
    if not _SAFE_ACTION_NAME_PART_RE.fullmatch(action_part):
        return False
    tokens = _tokenize_identifier(action_part)
    if tokens & _SENSITIVE_IDENTIFIER_TOKENS:
        return False
    if tokens & _CONTENT_IDENTIFIER_TOKENS and action_part not in PROVENANCE_RECORD_ACTION_IDS:
        return False
    if action_part.lower().startswith(("unknown", "action_unknown", "unrecognized")):
        return False
    return True


def _is_safe_canonical_event_action_id(action_part: str) -> bool:
    if not _is_safe_action_syntax(action_part):
        return False
    clean = action_part.strip()
    return clean in _KNOWN_CANONICAL_ACTION_IDS


_KNOWN_CANONICAL_ACTION_OUTCOMES = frozenset(
    {
        "request",
        "response",
        "unconfirmed",
        "audit_reserved",
        "refused",
        "failed",
        "accepted",
        "rejected",
        "applied",
        "completed",
        "success",
        "error",
    }
)

_KNOWN_CANONICAL_TERMINAL_OUTCOMES = frozenset(
    _KNOWN_CANONICAL_ACTION_OUTCOMES
    | {
        "not_applied",
        "applied",
        "accepted",
        "rejected",
        "completed",
        "success",
        "rollback_failed",
        "dismissed",
        "not_dispatched",
        "manual_fallback",
        "empty",
        "empty_response",
        "malformed",
        "malformed_response",
        "preserved",
        "needs_review",
    }
)


def is_registered_action_outcome(outcome: str) -> bool:
    """Check if an outcome is in the fixed, fail-closed canonical allowlist."""
    return isinstance(outcome, str) and outcome.strip() in _KNOWN_CANONICAL_ACTION_OUTCOMES


def _is_safe_canonical_action_outcome(outcome: str) -> bool:
    if not _is_safe_action_syntax(outcome):
        return False
    return outcome.strip() in _KNOWN_CANONICAL_ACTION_OUTCOMES


def is_safe_audit_usage_outcome(value: Any) -> bool:
    """Validate usage outcome against canonical outcomes, digest markers, and canonical action registry."""
    if not isinstance(value, str):
        return False
    clean = value.strip()
    if not clean or clean != value or len(clean) > 128:
        return False
    if _is_path_like(clean) or "/" in clean or "\\" in clean or ".." in clean or "~" in clean:
        return False
    if _SECRET_VALUE_RE.search(clean):
        return False
    tokens = _tokenize_identifier(clean)
    if (tokens & _SENSITIVE_IDENTIFIER_TOKENS) or (tokens & _CONTENT_IDENTIFIER_TOKENS):
        return False

    # 1. Canonical non-action outcomes and bare acted_on sentinel
    if clean in {"rendered", "dismissed", "acted_on"}:
        return True

    # 2. Supported direct digest markers
    if re.fullmatch(r"\[(USAGE_OUTCOME_SHA256|ACTION_SHA256)\][0-9a-fA-F]{16,64}", clean):
        return True

    # 3. Action outcome: acted_on:<action_suffix>
    if clean.startswith("acted_on:"):
        action_suffix = clean[len("acted_on:"):]
        # Supported action digest marker
        if re.fullmatch(r"\[ACTION_SHA256\][0-9a-fA-F]{16,64}", action_suffix):
            return True
        # Canonical action from canonical action registry
        if _is_safe_canonical_event_action_id(action_suffix):
            return True
        return False

    return False


def _is_canonical_action_event_name(value: str) -> bool:
    """An ``action.`` event name that the event-name sanitizer keeps unchanged."""
    return isinstance(value, str) and value.startswith("action.") and sanitize_audit_event_name(value) == value


def _is_kept_canonical_event_name(value: str) -> bool:
    """The one rule for event discriminators kept readable in audit payloads.

    Both the ``event_type`` key family of is_opaque_structural_identifier and
    the ``*event_name`` keys of _sanitize_structural_identifier read it.  A
    value is kept only when it is a canonical ``action.`` event name or a
    registered audit event name, and the event-name sanitizer leaves it
    unchanged.  The second condition is what rejects a registered name with
    surrounding whitespace (registration lookup strips the value); every other
    registered name already passes it.
    """
    if not isinstance(value, str):
        return False
    if _is_canonical_action_event_name(value):
        return True
    return is_registered_audit_event_name(value) and sanitize_audit_event_name(value) == value


def sanitize_audit_event_name(name: str) -> str:
    if not isinstance(name, str):
        return "event.unknown"
    name_clean = name.strip()
    if not name_clean:
        return "event.unknown"
    # Storage sanitizes event names at each public and persistence boundary.
    # Preserve the fixed opaque form emitted below so repeated sanitization does
    # not change the lookup key for an unregistered event.
    if re.fullmatch(r"event_fp_[0-9a-f]{16}", name_clean):
        return name_clean
    if name_clean in PROJECT_REMOVAL_EVENT_TYPES or name_clean in PROJECT_RENAME_EVENT_TYPES:
        return name_clean
    if name_clean.startswith("action."):
        suffix = name_clean[len("action."):]
        if "." in suffix:
            outcome, action_part = suffix.split(".", 1)
            if _is_safe_canonical_action_outcome(outcome):
                if action_part == "unknown":
                    return f"action.{outcome}.unknown"
                if _is_safe_canonical_event_action_id(action_part):
                    return f"action.{outcome}.{action_part}"
                return f"action.{outcome}.unknown"
            return _event_name_fingerprint(name_clean)
        else:
            if suffix == "unknown":
                return "action.unknown"
            if _is_safe_canonical_event_action_id(suffix):
                return f"action.{suffix}"
            return _event_name_fingerprint(name_clean)
    if any(c in " \t\r\n\x00/\\~" for c in name_clean) or _SECRET_VALUE_RE.search(name_clean) or _is_path_like(name_clean):
        return _event_name_fingerprint(name_clean)
    if not _SAFE_EVENT_NAME_RE.fullmatch(name_clean):
        return _event_name_fingerprint(name_clean)
    # Registered names are a fixed, reviewed vocabulary, kept readable even
    # when they carry content-like tokens (``document_lineage.projected``).
    # Every unregistered name is opaque.
    if is_registered_audit_event_name(name_clean):
        return name_clean
    return _event_name_fingerprint(name_clean)


def _sanitize_mapping_key(key: Any) -> str:
    raw_key = str(key).strip()
    if _SECRET_VALUE_RE.search(raw_key) or _is_path_like(raw_key):
        return _mapping_key_fingerprint(raw_key)
    if not _is_trusted_schema_key(raw_key):
        return _mapping_key_fingerprint(raw_key)
    return raw_key


def is_valid_redaction_envelope(val: Any) -> bool:
    """Validate whether val conforms strictly to a redaction envelope schema."""
    if not isinstance(val, dict) or type(val) is not dict:
        return False
    if set(val.keys()) != {"value_fingerprint", "char_count"}:
        return False
    fp = val.get("value_fingerprint")
    cc = val.get("char_count")
    if not isinstance(fp, str) or not is_canonical_digest_or_fingerprint(fp, key_context="value_fingerprint"):
        return False
    if type(cc) is not int or isinstance(cc, bool) or cc < 0:
        return False
    return True


def _redacted_value(value: Any) -> dict[str, int | str]:
    if isinstance(value, (bytes, bytearray, memoryview)):
        char_count = len(value)
    elif isinstance(value, str):
        char_count = len(value)
    else:
        char_count = len(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str))
    return {"value_fingerprint": _fingerprint(value), "char_count": char_count}


def _copy_redaction_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    return {"value_fingerprint": envelope["value_fingerprint"], "char_count": envelope["char_count"]}


# Key predicates shared by the mapping-child copy (``_sanitize_mapping``) and the
# scalar-string copy (``_sanitize_string``) of the key-family policy. Matching is
# on the raw key, case-sensitive, exactly as both copies did before.
_ERROR_KEY_NAMES = frozenset(
    {
        "rollback_error", "error", "errors", "error_message", "summary_error_message", "summary_error_type",
        "exception", "exc", "error_detail", "model_error",
        "failure_type", "a2ui_reconciliation_failure_type", "lifecycle_failure_type", "reconciliation_failure_type",
        "error_type", "exception_type", "error_name",
    }
)
_ERROR_KEY_SUFFIXES = (
    "_error", "_errors", "_failure_type", "_error_type", "_exception_type", "_error_message", "_error_detail",
)


def _is_error_key(key: str) -> bool:
    return key in _ERROR_KEY_NAMES or (key.endswith(_ERROR_KEY_SUFFIXES) and key not in _TRUSTED_SCALAR_KEYS)


_REASON_KEY_NAMES = frozenset({"reason", "reason_code", "skip_reason", "failure_reason", "retirement_reason"})


def _is_reason_key(key: str) -> bool:
    return key in _REASON_KEY_NAMES or (key.endswith("_reason") and key != "decision_reason")


def _is_kept_reason_code(clean: str) -> bool:
    return (
        (clean in _ALLOWLISTED_REASON_CODES or clean in _EXACT_FIXED_SENTINELS)
        and not _SECRET_VALUE_RE.search(clean)
        and not _is_path_like(clean)
    )


def _validated_audit_redaction_marker(value: str) -> str | None:
    if value in _EXACT_FIXED_SENTINELS:
        return value
    if _VALID_DIGEST_MARKER_RE.fullmatch(value):
        tokens = _tokenize_identifier(value)
        if not (tokens & (_SENSITIVE_IDENTIFIER_TOKENS | _CONTENT_IDENTIFIER_TOKENS)) and not _is_path_like(value):
            return value
    return None


def sanitize_audit_reason(value: str) -> str | dict[str, int | str]:
    """Keep a reviewed reason code or return its content-free audit envelope."""
    if type(value) is str and (marker := _validated_audit_redaction_marker(value)) is not None:
        return marker
    kept = _vocabulary_verdict(_REASON_VALUE_RULE, value, "reason")
    return kept if kept is not None else _redacted_value(value)


def _sanitize_card_type_string(value: str) -> Any:
    if type(value) is str and (marker := _validated_audit_redaction_marker(value)) is not None:
        return marker
    clean = value.strip()
    return clean if clean in _ALLOWLISTED_CARD_TYPES else _redacted_value(value)


_is_artifact_sequence_key = _keys(
    {"artifact_sequence", "terminal_artifact_sequence", "artifact_kinds"}, ("_artifact_sequence", "_artifact_kinds")
)
_is_event_sequence_key = _keys(
    {"event_sequence", "terminal_event_sequence", "event_names"}, ("_event_sequence", "_event_names")
)
_is_card_layout_key = _keys({"card_schema_layouts", "card_layout", "card_layouts"}, ("_layouts", "_layout"))
_is_card_type_key = _keys(
    {"card_type", "original_card_type", "output_card_type", "raw_workflow_card_type"}, ("_card_type",)
)
_is_card_key = _keys({"card"}, ("_card",))


def _is_path_target_key(key: str) -> bool:
    return key in _PATH_LIKE_TARGET_KEYS or key.endswith(("_target", "_target_id", "target_id"))


def _sanitize_path_target_string(value: str, key: str) -> str | dict[str, int | str]:
    return value if is_opaque_structural_identifier(value, key_context=key) else _redacted_value(value)


def _admits_digest_string(
    value: Any, key: str, *, parent_key: str = "", allow_redacted: bool = False,
) -> bool:
    """Check a digest string within its field and optional evidence mapping."""
    if not isinstance(value, str):
        return False
    return (
        (allow_redacted and value == "[REDACTED]")
        or is_canonical_digest_or_fingerprint(value, key_context=key)
        or (
            parent_key in {"retained_source_evidence", "suppressed_source_evidence"}
            and _is_safe_digest_placeholder(value)
        )
    )


def _is_sequence_event_name(value: str) -> bool:
    return (
        value in _KNOWN_CANONICAL_RUN_EVENT_NAMES
        or value in _KNOWN_CANONICAL_KINDS
        or is_registered_audit_event_name(value)
    )


_is_outcome_family_key = _keys(
    {"terminal_outcome", "outcome", "action_outcome", "model_outcome"},
    ("_terminal_outcome", "_outcome", "_model_outcome"),
)


def is_terminal_audit_outcome_key(key: str) -> bool:
    """Decide whether an audit key uses the declared terminal outcomes."""
    return _is_outcome_family_key(key) and key != "usage_outcome" and not key.endswith("_usage_outcome")


_PROVENANCE_TYPE_KEY_MATCH = _keys({"provenance_type"}, ("_provenance_type",))


def is_audit_provenance_type_key(key: str) -> bool:
    """Identify declared mapping fields governed by the provenance-type vocabulary."""
    return _PROVENANCE_TYPE_KEY_MATCH(key) and _is_trusted_schema_key(key)


_CANONICAL_CONFIDENTIALITY_PROFILES = frozenset({"standard", "confidential"})
_CANONICAL_PROVIDER_LOCKS = frozenset({"local_only", "none", "cloud_allowed", "cloud_forbidden", "local", "unknown"})


class _ValueVocabularyRule(NamedTuple):
    """One key family whose string values are kept only from a fixed vocabulary.

    ``_sanitize_mapping`` (dictionary children) and ``_sanitize_string`` (scalar
    strings) read the same rule, so the key predicate and the vocabulary have one
    definition. The ``mapping_*`` fields record where the two
    copies still treat a value differently.

    ``accept`` sees the value after any configured whitespace and case
    normalization. ``opaque_identifiers`` also keeps the raw value when it is
    an opaque structural identifier for the key.
    """

    name: str
    match: Callable[[str], bool]
    accept: Callable[[str], bool]
    lowercase: bool = False
    opaque_identifiers: bool = False
    # The mapping-child copy sanitizes list and tuple values item by item
    # (other families redact the whole sequence).
    mapping_item_lists: bool = False
    # The mapping-child copy sanitizes a non-envelope dictionary recursively
    # (other families redact it).
    mapping_recurse_dicts: bool = False
    # Reuse scalar string admission for canonical redaction markers.
    mapping_uses_scalar_string: bool = False
    # False for a family only the scalar copy has: the mapping-child copy skips
    # the rule and a dictionary child under its keys goes on to the later
    # mapping families.
    mapping_applies: bool = True
    strip_whitespace: bool = True


_ERROR_VALUE_RULE = _ValueVocabularyRule(
    "error", _is_error_key, is_trusted_error_value, mapping_item_lists=True
)
_REASON_VALUE_RULE = _ValueVocabularyRule("reason", _is_reason_key, _is_kept_reason_code)
_NOTEBOOK_MODE_RULE = _ValueVocabularyRule(
    "notebook_mode", _keys({"mode"}), NOTEBOOK_MODEL_REQUEST_MODES.__contains__, strip_whitespace=False
)

_CONFIDENTIALITY_PROFILE_RULE = _ValueVocabularyRule(
    "confidentiality_profile",
    _keys({"confidentiality_profile", "new_profile", "old_profile", "profile"}, ("_profile",)),
    lambda v: v in _CANONICAL_CONFIDENTIALITY_PROFILES,
    lowercase=True,
)

# Words the scalar copy keeps under generic mode keys.
_SCALAR_MODE_VALUES = frozenset(
    {
        "fts_first", "hybrid", "fts_only", "vector_only", "mock", "auto", "default",
        "candidate_constrained_vector_hits", "suppress_non_retrievable_hits",
        "retrieval_strategy_runs", "hybrid_overlap_dedupe", "exclude_deleted_lifecycle",
        "rename", "original", "overwrite", "in_place", "direct", "subprocess", "plan",
        "draft", "rewrite", "fallback", "deterministic_fallback", "manual_fallback",
        "model", "local_model", "preview", "unrecorded",
    }
)

# Checked in this order by both copies;
# the mapping-child copy skips the rules with ``mapping_applies=False``.
# Terminal status fields use the declared terminal states before generic status.
# Restore modes use their own vocabulary before the more general mode family.
# A family with ``opaque_identifiers=True`` also admits a generic opaque
# identifier next to its finite vocabulary; the others keep only their words.
_VALUE_VOCABULARY_RULES: tuple[_ValueVocabularyRule, ...] = (
    _ValueVocabularyRule(
        "provider_runtime",
        _PROVIDER_RUNTIME_KEYS.__contains__,
        _is_readable_provider_runtime,
        mapping_uses_scalar_string=True,
        strip_whitespace=False,
    ),
    _ERROR_VALUE_RULE,
    _REASON_VALUE_RULE,
    _ValueVocabularyRule(
        "strategy",
        _keys(
            {
                "strategies_used", "active_strategy_ids", "deferred_strategy_ids", "final_strategy_ids",
                "retained_strategy_ids", "suppressed_strategy_ids", "strategy_ids", "strategy_id",
                "source_strategy", "retrieval_source_strategy", "retained_strategy", "suppressed_strategy",
                "hybrid_retained_strategy", "hybrid_suppressed_strategy", "strategy", "preferred_strategy",
                "retrieval_strategy",
            },
            ("_strategy", "_strategy_id", "_strategy_ids", "_strategies"),
        ),
        lambda v: v in _KNOWN_CANONICAL_STRATEGIES,
        lowercase=True,
        mapping_item_lists=True,
        mapping_uses_scalar_string=True,
    ),
    _ValueVocabularyRule(
        "restore_mode",
        _keys({"restore_mode", "trash_restore_mode"}, ("_restore_mode",)),
        lambda v: v in _CANONICAL_RESTORE_MODES,
        lowercase=True,
        mapping_uses_scalar_string=True,
    ),
    _ValueVocabularyRule(
        "mode",
        _keys(
            {
                "mode", "retrieval_mode", "execution_mode", "generation_mode", "filter_mode",
                "dedupe_mode", "assembly_mode", "lookup_mode",
            },
            ("_mode", "_modes"),
        ),
        lambda v: v in _SCALAR_MODE_VALUES,
        lowercase=True,
        opaque_identifiers=True,
        mapping_applies=False,
    ),
    _ValueVocabularyRule(
        "lifecycle_status",
        _keys({"lifecycle_status"}),
        lambda v: v in _ALLOWLISTED_STATUS_CODES or v in {"missing", "permanently_deleted"},
        mapping_item_lists=True,
    ),
    _ValueVocabularyRule(
        "candidate_resolution_source",
        _keys({"resolution_source"}),
        lambda v: v in {"doc_scope", "document_authority", "fts_shortlist"},
    ),
    _ValueVocabularyRule(
        "terminal_status",
        is_terminal_audit_status_key,
        is_terminal_audit_status,
        mapping_item_lists=True,
        mapping_uses_scalar_string=True,
    ),
    _ValueVocabularyRule(
        "status",
        _keys(
            {
                "status", "source_status", "source_lifecycle", "proposal_status",
                "preview_status", "validation_status",
            },
            ("_status",),
        ),
        lambda v: v in _ALLOWLISTED_STATUS_CODES or v in _EXACT_FIXED_SENTINELS,
        mapping_item_lists=True,
    ),
    _ValueVocabularyRule(
        "category", _keys({"category"}, ("_category",)), lambda v: v in _ALLOWLISTED_CATEGORY_CODES
    ),
    _CONFIDENTIALITY_PROFILE_RULE,
    _ValueVocabularyRule(
        "provenance_type",
        _PROVENANCE_TYPE_KEY_MATCH,
        lambda v: v in _ALLOWLISTED_PROVENANCE_TYPES,
        mapping_uses_scalar_string=True,
    ),
    _ValueVocabularyRule(
        "decision",
        _keys(
            {"decision", "patch_decision", "resolution", "candidate_resolution", "last_patch_resolution"},
            ("_decision", "_resolution"),
        ),
        lambda v: v in _CANONICAL_DECISION_VALUES or v in _KNOWN_RETRIEVAL_RESOLUTIONS,
        mapping_recurse_dicts=True,
    ),
    _ValueVocabularyRule(
        "terminal_outcome",
        is_terminal_audit_outcome_key,
        lambda v: v in _KNOWN_CANONICAL_TERMINAL_OUTCOMES or v in _EXACT_FIXED_SENTINELS,
        mapping_uses_scalar_string=True,
    ),
    _ValueVocabularyRule(
        "provider_lock",
        _keys({"provider_lock", "provider_locks"}, ("_provider_lock",)),
        lambda v: v in _CANONICAL_PROVIDER_LOCKS,
        lowercase=True,
    ),
    _ValueVocabularyRule(
        "locality",
        _keys({"locality", "endpoint_locality"}, ("_locality",)),
        lambda v: v in _CANONICAL_LOCALITIES,
        lowercase=True,
    ),
    _ValueVocabularyRule(
        "provider_kind",
        _keys({"provider_kind", "producing_provider_kind"}, ("_provider_kind",)),
        lambda v: v in _CANONICAL_PROVIDER_LABELS,
        lowercase=True,
    ),
    _ValueVocabularyRule(
        "scope",
        _SCOPE_KEY_MATCH,
        lambda v: v in _NORMALIZED_SCOPE_WORDS,
        lowercase=True,
        opaque_identifiers=True,
        mapping_uses_scalar_string=True,
    ),
    _ValueVocabularyRule(
        "phase",
        _keys({"failed_phase", "current_phase", "phase"}, ("_phase", "_phases")),
        lambda v: v in _KNOWN_CANONICAL_PHASES or v in _EXACT_FIXED_SENTINELS,
        lowercase=True,
        opaque_identifiers=True,
    ),
    _ValueVocabularyRule(
        "intent",
        _keys({"intent", "query_intent"}, ("_intent", "_intents")),
        lambda v: v in _KNOWN_CANONICAL_INTENTS or v in _EXACT_FIXED_SENTINELS,
        lowercase=True,
        opaque_identifiers=True,
    ),
    _ValueVocabularyRule(
        "mutation_kind",
        _keys({"mutation_kind"}, ("_mutation_kind",)),
        lambda v: v in _CANONICAL_MUTATION_KINDS,
        lowercase=True,
    ),
)


def _matching_value_vocabulary_rule(key: str, *, mapping: bool = True) -> _ValueVocabularyRule | None:
    for rule in _VALUE_VOCABULARY_RULES:
        if (not mapping or rule.mapping_applies) and rule.match(key):
            return rule
    return None


_MARKER_VOCABULARIES = frozenset({
    "category", "status", "lifecycle_status", "decision", "locality",
    "provider_kind", "provider_lock", "mutation_kind", "error", "reason",
})


def audit_field_redaction_marker(key: str, value: object) -> str | None:
    """Preserve exact, validated markers for the declared audit field families."""
    if type(value) is not str or (marker := _validated_audit_redaction_marker(value)) is None:
        return None
    rule = _matching_value_vocabulary_rule(key)
    if rule is not None and rule.name in _MARKER_VOCABULARIES:
        return marker
    return None


class _NameSequenceRule(NamedTuple):
    """One key family whose values are names from a fixed vocabulary, often listed.

    String items keep exact names and canonical redaction markers. Mapping
    fields also accept redaction envelopes and sanitize sequences item by item.
    """

    name: str
    match: Callable[[str], bool]
    accept: Callable[[str], bool]


# The three key predicates do not overlap each other, so the
# position of these rules relative to that key does not change any outcome.
_NAME_SEQUENCE_RULES: tuple[_NameSequenceRule, ...] = (
    _NameSequenceRule("artifact_sequence", _is_artifact_sequence_key, lambda v: v in _KNOWN_CANONICAL_KINDS),
    _NameSequenceRule("event_sequence", _is_event_sequence_key, _is_sequence_event_name),
    _NameSequenceRule("card_layout", _is_card_layout_key, lambda v: v in _CANONICAL_CARD_LAYOUTS),
)


def _matching_name_sequence_rule(key: str) -> _NameSequenceRule | None:
    for rule in _NAME_SEQUENCE_RULES:
        if rule.match(key):
            return rule
    return None


def _sanitize_name_sequence_item(item: Any, key: str) -> Any:
    if type(item) is str:
        return _sanitize_string(item, key)
    if isinstance(item, dict) and is_valid_redaction_envelope(item):
        return _copy_redaction_envelope(item)
    return _redacted_value(item)


def _sanitize_name_sequence_child(child: Any, key: str) -> Any:
    if isinstance(child, (list, tuple)):
        return [_sanitize_name_sequence_item(item, key) for item in child]
    return _sanitize_name_sequence_item(child, key)


def _vocabulary_verdict(rule: _ValueVocabularyRule, value: str, key: str) -> str | None:
    clean = value
    if rule.strip_whitespace:
        # Reasons use the string's actual text even for a string subclass.
        clean = str.strip(value) if rule is _REASON_VALUE_RULE else value.strip()
    if rule.lowercase:
        clean = clean.lower()
    if rule.accept(clean):
        return clean
    if rule.opaque_identifiers and is_opaque_structural_identifier(value, key):
        return value
    return None


def normalize_audit_confidentiality_profile(key: str, value: str) -> str | None:
    """Return the canonical audit profile token when this key and value use the profile vocabulary."""
    if not _CONFIDENTIALITY_PROFILE_RULE.match(key):
        return None
    return _vocabulary_verdict(_CONFIDENTIALITY_PROFILE_RULE, value, key)


_FINGERPRINT_PROJECTION_SUFFIXES = ("_fingerprint", "_sha256")
_CONTENT_PROJECTION_SUFFIXES = ("_sha256", "_char_count", "_word_count", "_line_count", "_fingerprint", "_hash")


def _declares_fingerprint_projection(value: dict[Any, Any], suffixes: tuple[str, ...]) -> bool:
    """Recognize a mapping that should go through recursive sanitization."""
    return "value_fingerprint" in value or any(str(key).endswith(suffixes) for key in value)


def _is_index_status_label(key: str, value: str) -> bool:
    return key in {"label", "status_label"} and value in _CANONICAL_INDEX_STATUS_LABELS


def _sanitize_vocabulary_child(rule: _ValueVocabularyRule, child: Any, key: str, *, lists: bool = True) -> Any:
    """Mapping-child copy of a vocabulary family."""
    if isinstance(child, dict):
        if rule is _REASON_VALUE_RULE:
            # Reasons can carry an existing fingerprint projection.
            if _declares_fingerprint_projection(child, _FINGERPRINT_PROJECTION_SUFFIXES):
                return _sanitize(child, key_context=key)
            return _redacted_value(child)
        if is_valid_redaction_envelope(child):
            return _copy_redaction_envelope(child)
        if rule.mapping_recurse_dicts:
            return _sanitize(child, key_context=key)
        return _redacted_value(child)
    if isinstance(child, str):
        if rule.mapping_uses_scalar_string:
            return _sanitize_string(child, key)
        if rule.name in _MARKER_VOCABULARIES and type(child) is str:
            marker = _validated_audit_redaction_marker(child)
            if marker is not None:
                return marker
        return _sanitize_vocabulary_string(rule, child, key)
    if rule is not _REASON_VALUE_RULE and (child is None or type(child) in (bool, int, float)):
        return child
    if lists and rule.mapping_item_lists and isinstance(child, (list, tuple)):
        return [_sanitize_vocabulary_child(rule, item, key, lists=False) for item in child]
    return _redacted_value(child)


def _sanitize_vocabulary_string(rule: _ValueVocabularyRule, value: str, key: str) -> Any:
    """Apply a finite vocabulary to an unredacted scalar string."""
    kept = _vocabulary_verdict(rule, value, key)
    return kept if kept is not None else _redacted_value(value)


def _sanitize_event_reference_child(field: _EventReferenceField, child: Any) -> Any:
    if child is None:
        return None
    if field == "event_ids":
        if isinstance(child, (list, tuple, set, frozenset)):
            return [
                sanitize_audit_event_id(item) if isinstance(item, str) else _sanitize(item, key_context="event_id")
                for item in child
            ]
        return _sanitize(child, key_context="event_id")
    if isinstance(child, str):
        return sanitize_audit_event_id(child)
    if isinstance(child, dict) and is_valid_redaction_envelope(child):
        return child
    return sanitize_audit_event_id(str(child))


def _sanitize(value: Any, *, key_context: str = "") -> Any:
    if type(value) is dict:
        return _sanitize_mapping(value, key_context)
    if type(value) in (list, tuple):
        if key_context == "key_fp" or key_context.startswith("key_fp_"):
            return _redacted_value(value)
        return [_sanitize(item, key_context=key_context) for item in value]
    if type(value) in (set, frozenset):
        if key_context == "key_fp" or key_context.startswith("key_fp_"):
            return _redacted_value(value)
        return [_sanitize(item, key_context=key_context) for item in sorted(value, key=str)]
    if value is None or type(value) in (bool, int, float):
        if key_context == "key_fp" or key_context.startswith("key_fp_"):
            return _redacted_value(value)
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _redacted_value(value)
    if type(value) is not str:
        return _redacted_value(value)
    return _sanitize_string(value, key_context)


def _sanitize_protected_content(value: Any, key: str) -> Any:
    if isinstance(value, dict) and _declares_fingerprint_projection(value, _CONTENT_PROJECTION_SUFFIXES):
        return _sanitize(value, key_context=key)
    if isinstance(value, str):
        if value in _EXACT_FIXED_SENTINELS and not _SECRET_VALUE_RE.search(value):
            return value
        if _is_index_status_label(key, value):
            return value
    return _redacted_value(value)


def _sanitize_mapping(value: dict[Any, Any], key_context: str, *, notebook_observation: bool = False) -> Any:
    """Project named fields after adjudicating aliases and output collisions."""
    if "value_fingerprint" in value and set(value.keys()) <= {"value_fingerprint", "char_count"}:
        if is_valid_redaction_envelope(value):
            return _copy_redaction_envelope(value)
        return _redacted_value(value)
    if key_context == "key_fp" or key_context.startswith("key_fp_"):
        return _redacted_value(value)
    fields = []
    for key, child in value.items():
        safe_key = str(key)
        out_key = _sanitize_mapping_key(key)
        fields.append((safe_key, out_key, _normalized_key(safe_key), child))
    normalized_keys = Counter(normalized for _, _, normalized, _ in fields)
    output_keys = Counter(out_key for _, out_key, _, _ in fields)
    sanitized: dict[str, Any] = {}
    digest_collisions: set[str] = set()
    for safe_key, out_key, normalized, child in fields:
        if normalized_keys[normalized] > 1 or output_keys[out_key] > 1:
            # Keep the safe field names, but give neither ambiguous value authority.
            sanitized[out_key] = "[REDACTED]"
            continue
        if out_key.startswith("key_fp_"):
            if _is_credential_key(safe_key):
                # A credential-named key outside the schema vocabulary keeps no
                # derivative of its value: a fingerprint and a length would let
                # a weak secret be confirmed offline.
                sanitized[out_key] = "[REDACTED]"
            elif isinstance(child, dict) and is_valid_redaction_envelope(child):
                sanitized[out_key] = _copy_redaction_envelope(child)
            elif isinstance(child, str) and (
                child in _EXACT_FIXED_SENTINELS
                or (_VALID_DIGEST_MARKER_RE.fullmatch(child) and not _is_path_like(child))
            ):
                tokens = _tokenize_identifier(child)
                if not (tokens & _SENSITIVE_IDENTIFIER_TOKENS) and not (tokens & _CONTENT_IDENTIFIER_TOKENS):
                    sanitized[out_key] = child
                else:
                    sanitized[out_key] = _redacted_value(child)
            else:
                sanitized[out_key] = _redacted_value(child)
            continue
        # This policy indicator carries no source content, despite its
        # descriptive key containing the sensitive ``transcript`` token.
        if type(child) is bool and safe_key == "local_full_transcript_permitted":
            sanitized[out_key] = child
            continue
        if _is_sensitive_key(safe_key) or _is_sensitive_key(out_key):
            sanitized[out_key] = "[REDACTED]"
            continue
        if notebook_observation and _NOTEBOOK_MODE_RULE.match(safe_key) and type(child) is str:
            sanitized[out_key] = (
                _vocabulary_verdict(_NOTEBOOK_MODE_RULE, child, safe_key)
                or _validated_audit_redaction_marker(child)
                or _redacted_value(child)
            )
            continue
        if normalized in _GENERIC_KEY_HOLDER_KEYS and _holds_key_shaped_value(child):
            # "key", "keys" and "tokens" are schema words, but a digest- or
            # UUID-shaped value under them is treated as the credential it
            # may be; counts and structural words are kept as before.
            sanitized[out_key] = "[REDACTED]"
            continue
        event_field = _event_reference_field(normalized)
        if event_field is not None:
            sanitized[out_key] = _sanitize_event_reference_child(event_field, child)
            continue
        if key_context in {"redacted_fields", "redacted_field", "field_redactions"} and safe_key in {"path", "field", "field_path"}:
            if isinstance(child, dict) and is_valid_redaction_envelope(child):
                sanitized[out_key] = _copy_redaction_envelope(child)
                continue
            sanitized[out_key] = (
                str(child)
                if isinstance(child, str) and _is_structural_field_path(child)
                else _redacted_value(child)
            )
            continue
        if key_context.endswith(("_ref", "_refs")):
            context_for_child = _TERMINAL_REFERENCE_CHILD_CONTEXTS.get(key_context)
            if context_for_child is None:
                context_for_child = safe_key if safe_key.endswith(("_ref", "_refs", "_id", "_ids")) else f"{safe_key}_ref"
            sanitized[out_key] = _sanitize(child, key_context=context_for_child)
            continue
        vocabulary_rule = _matching_value_vocabulary_rule(safe_key)
        if vocabulary_rule is not None:
            sanitized[out_key] = _sanitize_vocabulary_child(vocabulary_rule, child, safe_key)
            continue
        if _matching_name_sequence_rule(safe_key) is not None:
            sanitized[out_key] = _sanitize_name_sequence_child(child, safe_key)
            continue
        if _is_card_type_key(safe_key):
            if isinstance(child, dict) and is_valid_redaction_envelope(child):
                sanitized[out_key] = _copy_redaction_envelope(child)
                continue
            if isinstance(child, dict) and _declares_fingerprint_projection(child, _FINGERPRINT_PROJECTION_SUFFIXES):
                sanitized[out_key] = _sanitize(child, key_context=safe_key)
                continue
            if isinstance(child, str):
                sanitized[out_key] = _sanitize_card_type_string(child)
            elif child is None or type(child) in (bool, int, float):
                sanitized[out_key] = child
            else:
                sanitized[out_key] = _redacted_value(child)
            continue
        if _is_card_key(safe_key):
            if isinstance(child, dict):
                sanitized[out_key] = _sanitize(child, key_context=safe_key)
            elif isinstance(child, str):
                sanitized[out_key] = _sanitize_card_type_string(child)
            elif child is None or type(child) in (bool, int, float):
                sanitized[out_key] = child
            elif isinstance(child, (list, tuple, set, frozenset)):
                sanitized[out_key] = _sanitize(child, key_context=safe_key)
            else:
                sanitized[out_key] = _redacted_value(child)
            continue
        if safe_key == "content_sha256" and child == "fingerprint":
            # Historical anchor diagnostics use this fixed content-free sentinel.
            sanitized[out_key] = child
            continue
        if _is_digest_key(safe_key):
            if _admits_digest_string(child, safe_key, parent_key=key_context, allow_redacted=True):
                sanitized[out_key] = child
            elif isinstance(child, (list, tuple)) and all(
                _admits_digest_string(item, safe_key, parent_key=key_context) for item in child
            ):
                sanitized[out_key] = list(child)
            elif child is None:
                sanitized[out_key] = None
            elif isinstance(child, dict) and _declares_fingerprint_projection(child, _CONTENT_PROJECTION_SUFFIXES):
                sanitized[out_key] = _sanitize(child, key_context=safe_key)
            else:
                target_k = f"{out_key}_fingerprint" if not out_key.endswith("_fingerprint") else out_key
                if target_k != out_key and target_k in output_keys:
                    digest_collisions.add(target_k)
                else:
                    sanitized[target_k] = _digest_fallback_fingerprint(out_key, child)
            continue
        if safe_key.startswith("custom_"):
            if isinstance(child, str):
                sanitized[out_key] = _redacted_value(child)
            elif child is None or type(child) in (bool, int, float):
                sanitized[out_key] = child
            elif isinstance(child, dict):
                sanitized[out_key] = _sanitize(child, key_context=safe_key)
            elif isinstance(child, (list, tuple, set, frozenset)):
                sanitized[out_key] = _sanitize(child, key_context=safe_key)
            else:
                sanitized[out_key] = _redacted_value(child)
            continue
        if _is_path_target_key(safe_key):
            if isinstance(child, dict) and is_valid_redaction_envelope(child):
                sanitized[out_key] = _copy_redaction_envelope(child)
            elif isinstance(child, str):
                sanitized[out_key] = _sanitize_path_target_string(child, safe_key)
            elif child is None or type(child) in (bool, int, float):
                sanitized[out_key] = child
            elif isinstance(child, (list, tuple)):
                item_sanitized = []
                for item in child:
                    if isinstance(item, dict) and is_valid_redaction_envelope(item):
                        item_sanitized.append(_copy_redaction_envelope(item))
                    elif isinstance(item, str) and item.startswith(("doc-", "document-")):
                        item_sanitized.append(_sanitize_path_target_string(item, safe_key))
                    elif item is None or type(item) in (bool, int, float):
                        item_sanitized.append(item)
                    else:
                        item_sanitized.append(_redacted_value(item))
                sanitized[out_key] = item_sanitized
            else:
                sanitized[out_key] = _redacted_value(child)
            continue
        if _is_content_key(safe_key):
            sanitized[out_key] = _sanitize_protected_content(child, safe_key)
            continue
        sanitized[out_key] = _sanitize(child, key_context=safe_key if out_key == safe_key else "key_fp")
    for key in digest_collisions:
        sanitized[key] = "[REDACTED]"
    return sanitized


def _admit_scalar_before_key_families(value: str, key_context: str) -> Any:
    """Generic admission that runs before any key family of the scalar copy.

    Secret-shaped values are redacted, and exact sentinels and clean digest
    markers are kept, under every key, so a finite vocabulary family can neither
    refuse nor rewrite them. Key-fingerprint contexts are redacted, and event-id
    and structural-identifier keys get their own sanitizers. None means no
    verdict: the key families decide.
    """
    if _SECRET_VALUE_RE.search(value):
        if _event_reference_field(_normalized_key(key_context)) is not None:
            return sanitize_audit_event_id(value)
        return _redacted_value(value)

    if key_context == "key" and value == "version":
        return value

    marker = _validated_audit_redaction_marker(value)
    if marker is not None:
        return marker
    # A recognized but disallowed marker must not reach a later key rule.
    if _VALID_DIGEST_MARKER_RE.fullmatch(value):
        return _redacted_value(value)

    if key_context == "key_fp" or key_context.startswith("key_fp_"):
        return _redacted_value(value)

    if _event_reference_field(_normalized_key(key_context)) is not None:
        return sanitize_audit_event_id(value)

    return _sanitize_structural_identifier(key_context, value)


def _sanitize_string(value: str, key_context: str) -> Any:
    """Project scalar strings in an already selected field context."""
    admitted = _admit_scalar_before_key_families(value, key_context)
    if admitted is not None:
        return admitted

    if key_context == "source_kind":
        return value if value in SUPPORT_BUNDLE_SOURCE_KINDS else "unknown"

    if key_context == "source_ref":
        return value if _SUPPORT_SOURCE_REF.fullmatch(value) else _redacted_value(value)

    vocabulary_rule = _matching_value_vocabulary_rule(key_context, mapping=False)
    if vocabulary_rule is not None:
        return _sanitize_vocabulary_string(vocabulary_rule, value, key_context)
    sequence_rule = _matching_name_sequence_rule(key_context)
    if sequence_rule is not None:
        return value if sequence_rule.accept(value) else _redacted_value(value)
    if _is_card_key(key_context) or _is_card_type_key(key_context):
        return _sanitize_card_type_string(value)
    if _is_digest_key(key_context):
        return value if _admits_digest_string(value, key_context) else _redacted_value(value)
    if key_context.startswith("custom_"):
        return _redacted_value(value)
    if key_context in {"device_signature", "event_signature", "signature"} or key_context.endswith(("_signature", "_sig")):
        if (
            isinstance(value, str)
            and _SAFE_DEVICE_SIGNATURE_RE.fullmatch(value)
            and not _SECRET_VALUE_RE.search(value)
            and not _is_path_like(value)
        ):
            return value
        return _redacted_value(value)
    if key_context == "source" or key_context.endswith("_source"):
        if _is_path_like(value) or _SECRET_VALUE_RE.search(value):
            return _redacted_value(value)
        if value in _TRUSTED_SOURCE_ENUMS:
            return value
        return _redacted_value(value)
    if key_context in _PRINCIPAL_KEYS:
        # Require the principal vocabulary and the appropriate role or opaque
        # identifier shape after the generic scalar admission checks.
        if _decide_principal(value) and (
            _is_role_or_counter_principal(value)
            or is_opaque_structural_identifier(value, key_context=key_context)
        ):
            return value
        return _redacted_value(value)
    if key_context == "usage_outcome" or key_context.endswith("_usage_outcome"):
        if is_safe_audit_usage_outcome(value):
            return value
        return _redacted_value(value)
    if _is_path_target_key(key_context):
        return _sanitize_path_target_string(value, key_context)
    if _is_index_status_label(key_context, value):
        return value
    if key_context == "fts_only_request_prefix" and value.strip().lower() in _FTS_ONLY_QUERY_PREFIXES:
        return value
    if key_context == "visible" and value.lower() in _CANONICAL_VISIBILITY_VALUES:
        return value
    if is_opaque_structural_identifier(value, key_context=key_context):
        return value
    # Explicit content-free allowlist boundary: any string under an unknown or unapproved key is redacted
    return _redacted_value(value)


def is_allowlisted_reason_code(value: Any) -> bool:
    """Return True for the finite, reviewed vocabulary of audit reason codes."""
    return isinstance(value, str) and _is_kept_reason_code(str.strip(value))


def sanitize_audit_payload(payload: dict[str, Any], *, event_type: str | None = None) -> dict[str, Any]:
    """Return a content-free, JSON-safe audit payload at the storage boundary."""
    if type(payload) is not dict:
        raise TypeError("audit payload must be a dictionary")
    notebook_observation = type(event_type) is str and event_type in _NOTEBOOK_MODEL_REQUEST_EVENTS
    return _sanitize_mapping(payload, "", notebook_observation=notebook_observation)


_STRUCTURAL_EVENT_ID_TOKENS = frozenset(
    {
        "evt", "event", "events", "ev", "e", "audit", "test", "adv", "req", "run", "doc", "item", "seq", "obs",
        "anchor", "anchors", "created", "migrated", "resolved", "deleted", "trashed", "restored", "written", "renamed",
        "updated", "removed", "cleared", "std", "promo", "inferred",
        "pre", "cp", "pub", "res", "basket", "key", "keys", "e2e", "m3",
        "bad", "null", "malformed", "nonobject", "blocked", "failed", "ok", "tampered", "fake",
        "marker", "forgery", "reg", "numeric", "digest", "fp", "forged", "envelope", "legit",
        "sentinel", "sentinels", "paths", "bypass", "enums", "enum", "dotted", "protocol",
        "peid", "t", "pg", "uo", "tricky", "redacted", "support", "sources", "started", "planned",
        "attached", "captured", "completed", "export", "preview", "retrieval", "pipeline", "flow",
        "inst", "link", "instruction", "message", "durable", "p",
        "ext", "bound", "analysis",
        "caller", "expected", "alias", "custom", "revise", "sel", "md", "rollback",
        "checkpoint", "nested", "conn", "inner", "outer", "orig", "loud", "accessor", "depth", "publish", "scoped", "thread", "threads", "actors", "outcome", "object", "raise", "direct", "mutation", "other", "across", "only", "concurrent", "label",
        "metadata", "status", "state", "trans", "transition", "job", "src", "quarantine", "quarantined",
        "id", "ids", "type", "types", "name", "names", "order", "entry", "entries", "val", "value", "values", "row", "rows"
    }
)


def _is_structural_event_id_token(tok: str) -> bool:
    if tok in _STRUCTURAL_EVENT_ID_TOKENS or tok.isdigit():
        return True
    if len(tok) >= 4 and all(c in "0123456789abcdefABCDEF" for c in tok):
        return True
    m = re.match(r"^([a-zA-Z]+)([0-9]+)$", tok)
    if m and m.group(1).lower() in _STRUCTURAL_EVENT_ID_TOKENS:
        return True
    return False


def sanitize_audit_event_id(event_id: Any) -> str:
    """Return the event id to store for a caller-supplied audit event id.

    Missing or blank input gets a fresh random UUID4, so that case is not
    deterministic.  Any form ``uuid.UUID`` accepts (32 hex digits, braces, a
    ``urn:uuid:`` prefix, upper case) is rewritten as the canonical lower-case
    hyphenated UUID, so it is not preserved verbatim.  Existing event
    fingerprints, canonical pipeline run artifact ids and system ids made only
    of structural tokens are kept unchanged.  Every other value, including one
    with sensitive tokens, secret shapes, path, whitespace, control or
    non-ASCII characters, or more than 128 characters, is replaced by its
    deterministic ``evt-fingerprint-`` form, so no caller plaintext reaches the
    audit JSONL or SQLite sinks.
    """
    if event_id is None:
        return str(uuid.uuid4())
    if not isinstance(event_id, str):
        clean = str(event_id).strip()
    else:
        clean = event_id.strip()
    if not clean:
        return str(uuid.uuid4())
    # 1. Preserved canonical formats: standard UUIDs
    try:
        parsed_uuid = uuid.UUID(clean)
        return str(parsed_uuid)
    except (ValueError, AttributeError):
        pass
    # 2. Preserved canonical fingerprints and digests
    if _CANONICAL_EVENT_FINGERPRINT_RE.fullmatch(clean):
        return clean
    # 2b. Canonical pipeline run artifact and event IDs
    if (
        _PIPELINE_RUN_ARTIFACT_EVENT_RE.fullmatch(clean)
        and clean.rsplit(":", 1)[-1] in _KNOWN_CANONICAL_KINDS | _KNOWN_CANONICAL_RUN_EVENT_NAMES
    ):
        tokens = _tokenize_identifier(clean)
        if not (tokens & _SENSITIVE_IDENTIFIER_TOKENS) and not (tokens & _CONTENT_IDENTIFIER_TOKENS):
            return clean
    # 3. Reject any value with null bytes, control chars, whitespace, path characters, or secrets
    if (
        any(ord(c) < 32 or ord(c) >= 127 for c in clean)
        or any(c in " \t\r\n\x00/\\~" for c in clean)
        or _SECRET_VALUE_RE.search(clean)
        or len(clean) > 128
    ):
        return _event_id_fingerprint(clean)
    # 4. Check safe system structural test identifiers
    if _SAFE_SYSTEM_ID_RE.fullmatch(clean):
        tokens = _tokenize_identifier(clean)
        if not (tokens & _SENSITIVE_IDENTIFIER_TOKENS):
            if all(_is_structural_event_id_token(tok) for tok in tokens):
                return clean
    return _event_id_fingerprint(clean)


def parse_audit_timestamp(val: Any) -> str | None:
    """Return val as a normalized ISO 8601 UTC string, or None if it is not one.

    Datetimes and ISO 8601 strings that parse are normalized to UTC (naive
    values are taken as UTC, and a string ending in ``Z`` keeps the ``Z``).
    Missing, malformed or unparseable input gives None. This includes
    impossible dates and times outside the supported range after conversion.
    """
    try:
        if isinstance(val, datetime):
            dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        if isinstance(val, str):
            clean = val.strip()
            if clean and _SAFE_ISO_TIMESTAMP_RE.fullmatch(clean):
                parse_target = clean[:-1] + "+00:00" if clean.endswith("Z") else clean
                dt = datetime.fromisoformat(parse_target)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                res = dt.astimezone(timezone.utc).isoformat()
                if clean.endswith("Z") and res.endswith("+00:00"):
                    return res[:-6] + "Z"
                return res
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def sanitize_audit_timestamp(val: Any) -> str:
    """Normalize a supplied audit timestamp or use current UTC when omitted."""
    if val is None:
        return datetime.now(timezone.utc).isoformat()
    parsed = parse_audit_timestamp(val)
    if parsed is None:
        raise ValueError("Invalid audit timestamp")
    return parsed


# Public names for the policy pieces the executor, the application service and
# the storage layer share with this module.  They are the same objects as the
# module-private names above, so every caller applies one policy; importers
# outside this package use these names, never the underscore ones.
SENSITIVE_IDENTIFIER_TOKENS = _SENSITIVE_IDENTIFIER_TOKENS
CONTENT_IDENTIFIER_TOKENS = _CONTENT_IDENTIFIER_TOKENS
PRODUCTION_EXECUTABLE_ACTION_IDS = _PRODUCTION_EXECUTABLE_ACTION_IDS
KNOWN_CANONICAL_ACTION_IDS = _KNOWN_CANONICAL_ACTION_IDS
ALLOWLISTED_PROVENANCE_TYPES = _ALLOWLISTED_PROVENANCE_TYPES
STRICT_PRINCIPAL_RE = _STRICT_PRINCIPAL_RE
TRUSTED_ERROR_TYPES = _TRUSTED_ERROR_TYPES
TRUSTED_STRUCTURAL_ERROR_CODES = _TRUSTED_STRUCTURAL_ERROR_CODES
FINGERPRINT_PREFIX_LENGTH = _FINGERPRINT_PREFIX_LENGTH
normalize_audit_key = _normalized_key
audit_fingerprint = _fingerprint
text_fingerprint = _text_fingerprint
mapping_key_fingerprint = _mapping_key_fingerprint
event_name_fingerprint = _event_name_fingerprint
event_id_fingerprint = _event_id_fingerprint
identifier_fingerprint = _identifier_fingerprint
error_fingerprint = _error_fingerprint
identifier_reference_candidates = _identifier_reference_candidates
is_credential_key = _is_credential_key
is_event_id_key = _is_event_id_key
is_event_ids_key = _is_event_ids_key
is_path_like = _is_path_like
is_safe_action_syntax = _is_safe_action_syntax
is_safe_canonical_event_action_id = _is_safe_canonical_event_action_id
tokenize_identifier = _tokenize_identifier
