"""Metadata key policies shared by the application service and the workflow services.

Each set here was kept as a copy in more than one module. A key added to one
copy and not the others let caller metadata through one path that another
path withholds, so every user imports the one definition.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Metadata keys a basket item may carry into a content-free record: ids,
# types, paths, lifecycle state and the digests of withheld values. No key
# here can hold document text.
ALLOWED_CONTENT_FREE_BASKET_PAYLOAD_KEYS = frozenset({
    "item_id",
    "basket_item_id",
    "document_id",
    "doc_id",
    "item_type",
    "document_type",
    "source_type",
    "canonical_type",
    "type",
    "mime_type",
    "document_kind",
    "source_kind",
    "content_type",
    "path",
    "relative_path",
    "source_path",
    "lifecycle_status",
    "retrieval_promotion",
    "captured_source_version_id",
    "source_version_id",
    "version_id",
    "persisted_payload_fingerprint",
    "withheld_payload_keys",
    "withheld_payload_digests",
    "withheld_source_item",
    "full_source_item_withheld",
    "full_source_items_withheld",
})

# The same rule for the source metadata nested in a basket item.
ALLOWED_CONTENT_FREE_SOURCE_METADATA_KEYS = frozenset({
    "item_id",
    "document_id",
    "doc_id",
    "item_type",
    "document_type",
    "source_type",
    "canonical_type",
    "type",
    "mime_type",
    "document_kind",
    "source_kind",
    "content_type",
    "path",
    "relative_path",
    "source_path",
    "version_id",
    "source_version_id",
})

# The project metadata row that holds durable basket membership for retrieval
# promotions only; the key says so. The basket checkpoint snapshots this row.
DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY = "retrieval_basket_promotion_ids"

# Statuses a recorded failed model attempt may carry; any other is recorded
# as "failed".
KNOWN_FALLBACK_ATTEMPT_STATUSES = frozenset({
    "failed",
    "unavailable",
    "timeout",
    "error",
    "rate_limited",
    "rejected",
    "skipped",
    "canceled",
    "cancelled",
})

# What the engine states about a model's part in an output. A caller's own
# value must not reach a card or a patch under these names. Failed attempts
# are evidence the engine records from a model reply, so a caller's list must
# not stand in for it either.
MODEL_STATE_METADATA_KEYS = frozenset({
    "generation_mode",
    "model_dispatched",
    "model_outcome",
    "producing_model_id",
    "producing_provider",
    "producing_runtime",
    "provider",
    "runtime",
    "model_id",
    "model_error",
    "model_request",
    "model_details",
    "model_run_id",
    "model_name",
    "model_provider",
    "model_duration_ms",
    "model_tokens_in",
    "model_tokens_out",
    "fallback_attempts",
    "fallback_attempts_count",
})


# Caller instruction text aliases in read order. Workflow records name the
# canonical instruction by ID instead of retaining a second copy of its text.
_CALLER_INSTRUCTION_TEXT_KEYS: tuple[str, ...] = ("instruction", "prompt")

_WORKFLOW_TEXT_REFERENCE_KEYS = (
    "instruction_message_id", "notebook_message_id", "message_id", "session_id", "conversation_id",
    "caller_run_id", "source_run_id", "run_id",
    "intended_target", "target_document_id", "target_doc_id", "target_document", "target_path",
)
_WORKFLOW_MESSAGE_VERSION_KEYS = ("message_version", "version")

# Model and provider Plan, Draft and ordinary Revise requests share these
# instruction, conversation, caller run and intended document fields.
_WORKFLOW_CALLER_METADATA_KEYS = frozenset({
    *_CALLER_INSTRUCTION_TEXT_KEYS,
    *_WORKFLOW_TEXT_REFERENCE_KEYS,
    *_WORKFLOW_MESSAGE_VERSION_KEYS,
})


# Client generation provenance shared by Draft registration and generated Revise.
_DRAFT_GENERATION_TEXT_KEYS: tuple[str, ...] = (
    "instruction_message_id",
    "runtime",
    "model_source",
    "chat_slug",
    "request_id",
    "response_id",
    "provider",
    "producing_model_id",
    "configured_model_id",
    "instruction_text",
    "context_digest",
    "context_summary",
    "session_id",
)


_CALLER_UNTRUSTED_ACTION_METADATA_KEYS = frozenset(
    {
        "origin_actor_kind",
        "actor_kind",
        "content_origin_actor",
        "author_principal_id",
        "device_instance_id",
        "authorization_id",
        "device_authorization_id",
        "device_signature",
        "device_sequence_number",
        "device_signature_schema",
        "public_key_fingerprint",
        "public_key",
        "signing_key",
        "device_signing_key",
        "trusted_system_operation",
        "event_id",
        "version_id",
        "source_version_id",
        "proposal_id",
        "model_run_id",
        "producing_model_run_id",
        "model_id",
        "producing_model",
        "producing_model_id",
        "producing_provider",
        "producing_runtime",
        "provider",
        "runtime",
        "instruction_message_id",
        "instruction_hash",
        "instruction_message_hash",
        "session_id",
        "source_path",
        "initiated_by",
        "decision_actor",
        "committed_by",
        "lineage",
        "canonical_storage_mutation",
        "canonical_mutation",
        # Where the request came from and how it was confirmed are the
        # request's own fields, which the executor records; a caller's
        # metadata does not get to state them beside the engine's attribution.
        "source",
        "request_source",
        "confirmation_source",
        "app_action_id",
    }
)


_DOCUMENT_CALLER_METADATA_TYPES = {
    "note": (str,),
    "reason": (str,),
    "confirm": (bool, type(None)),
    "confirmed": (bool, type(None)),
}


_SAVE_TO_PROJECT_CALLER_METADATA_TYPES = {
    **_DOCUMENT_CALLER_METADATA_TYPES,
    "a2ui_candidate_id": (str,),
}


def _document_caller_metadata(
    metadata: Any,
    *,
    operation: str,
    fields: Mapping[str, tuple[type, ...]] = _DOCUMENT_CALLER_METADATA_TYPES,
    noncaller_fields: frozenset[str] = _CALLER_UNTRUSTED_ACTION_METADATA_KEYS,
) -> dict[str, Any] | None:
    """Accept caller annotations and confirmation aliases for document actions."""
    if metadata is None:
        return None
    if type(metadata) is not dict:
        raise TypeError(f"{operation} metadata must be a dictionary")
    caller_metadata = {}
    for field, value in metadata.items():
        if type(field) is not str:
            raise TypeError(f"{operation} metadata keys must be strings")
        accepted_types = fields.get(field)
        if accepted_types is None:
            if field in noncaller_fields:
                continue
            raise ValueError(f"unsupported {operation} metadata field")
        if type(value) not in accepted_types:
            raise TypeError(f"invalid {operation} metadata value")
        caller_metadata[field] = value
    return caller_metadata


# The nine statistics of a patch, in the order every record writes them: the
# document's characters, words and lines before and after, and the change in
# each between the patch's original and proposed text.
_PATCH_STATISTIC_KEYS = (
    "pre_char_count",
    "pre_word_count",
    "pre_line_count",
    "post_char_count",
    "post_word_count",
    "post_line_count",
    "patch_char_delta",
    "patch_word_delta",
    "patch_line_delta",
)

_PATCH_RESOLUTION_PROTECTED_METADATA_KEYS = {
    # Target / Document aliases
    "target_path",
    "intended_target",
    "target_document_id",
    "target_doc_id",
    "target_document",
    "target_doc",
    "document_id",
    "doc_id",
    "source_document_id",
    "old_doc_id",
    "new_doc_id",
    "target_file",
    "target_file_path",
    "file_path",
    "document_path",
    "continuation_document_id",
    "continuation_document_content",
    "project_id_or_path",
    "project_path",
    # Run aliases
    "source_run_id",
    "run_id",
    "workflow_run_id",
    "engine_run_id",
    "model_run_id",
    "execution_run_id",
    "source_run",
    "action_run_id",
    "caller_run_id",
    "request_id",
    "record_id",
    # Actor aliases
    "actor",
    "resolution_actor",
    "decision_actor",
    "user",
    "author",
    "decision_author",
    "user_id",
    "decision_maker",
    "decision_maker_principal_id",
    "initiator",
    "initiator_principal_id",
    "initiator_actor",
    "author_principal_id",
    # Decision / Outcome / Status / Action aliases
    "patch_id",
    "proposal_id",
    "decision",
    "outcome",
    "terminal_outcome",
    "decision_outcome",
    "patch_decision",
    "patch_outcome",
    "resolution_outcome",
    "status",
    "action",
    "event_type",
    "timestamp",
    "decision_timestamp",
    "decision_record",
    "decision_fingerprint",
    "reason",
    "decision_reason",
    # Version aliases
    "resulting_version_id",
    "version_id",
    "target_version_id",
    "new_version_id",
    "post_version_id",
    "version",
    "ver_id",
    "resulting_version",
    # Proposal / Artifact / Event IDs & metrics
    "proposal_artifact_id",
    "decision_artifact_id",
    "decision_event_id",
    "artifact_id",
    "event_id",
    "kind",
    "proposal_patch_hash",
    "proposal_line_count",
    "proposal_is_empty",
    "patch_hash",
    "line_count",
    "is_empty",
    # Range / Content / Diff / Preview / Fingerprints
    "target_range",
    "original_text",
    "proposed_text",
    "preview_text",
    "persisted",
    "previewed_before_resolution",
    "preview_status",
    "preview_can_apply",
    *_PATCH_STATISTIC_KEYS,
    "original_text_sha256",
    "proposed_text_sha256",
    "preview_text_sha256",
    "original_text_char_count",
    "proposed_text_char_count",
    "preview_text_char_count",
    "pre_document_hash",
    "post_document_hash",
    # Context / Confidentiality / Provider policy
    "confidentiality_profile",
    "provider_lock",
    "local_full_transcript_permitted",
    "full_source_items_withheld",
    "withheld_source_item_count",
    "context_policy",
    "context_assembly",
    "redaction_policy",
    # Request attribution: who asked, and whether and how it was confirmed,
    # is the request's own source and the executor's confirmation check. The
    # engine names the workflow that made a patch under "source" itself; a
    # caller's word under these names would stand beside those fields.
    "source",
    "confirmed",
    "confirmation_source",
}

# Planning and revision workflows accept benign custom attribution metadata,
# while canonical target, run, actor, decision, and version fields must still
# be derived by the app service. Patch resolution keeps the stricter policy
# above because its actor attribution is authoritative decision provenance.
_WORKFLOW_PROTECTED_METADATA_KEYS = frozenset(
    _PATCH_RESOLUTION_PROTECTED_METADATA_KEYS - {
        "author",
        "initiator",
        "initiator_principal_id",
        "initiator_actor",
        "author_principal_id",
    }
)

# The application also withholds a caller's instruction_message_id: it links
# an output to the instruction the engine itself recorded. The workflow
# services keep the key, because the id they are handed comes from here.
_MODEL_STATE_PROTECTED_KEYS = MODEL_STATE_METADATA_KEYS | {"instruction_message_id"}

# What the engine's card validation reads to choose a card's schema and its
# blocks, and what it writes to say the card fell back. On a plan's, a draft's
# or a patch's metadata these are the engine's to set; a caller's value would
# choose the schema its own card is checked against or report a fallback that
# did not happen. A client that renders a card of its own hands the card to
# capture_generated_a2ui_surface, which does not go through the caller filter.
_CARD_VALIDATION_METADATA_KEYS = frozenset({
    "card_schema_id",
    "blocks",
    "card_dict",
    "validation_status",
})

_PATCH_RESOLUTION_NONCALLER_METADATA_KEYS = (
    frozenset(_PATCH_RESOLUTION_PROTECTED_METADATA_KEYS) | _MODEL_STATE_PROTECTED_KEYS | _CARD_VALIDATION_METADATA_KEYS
)
_WORKFLOW_NONCALLER_METADATA_KEYS = (
    _WORKFLOW_PROTECTED_METADATA_KEYS | _MODEL_STATE_PROTECTED_KEYS | _CARD_VALIDATION_METADATA_KEYS
)

_PATCH_DECISION_CALLER_METADATA_TYPES = {
    **_DOCUMENT_CALLER_METADATA_TYPES,
    "a2ui_candidate_id": (str,),
    "block_insert": (bool,),
}
_PATCH_DECISION_NONCALLER_METADATA_KEYS = (
    _CALLER_UNTRUSTED_ACTION_METADATA_KEYS | _PATCH_RESOLUTION_NONCALLER_METADATA_KEYS
)


def _patch_decision_metadata(metadata: Any) -> dict[str, Any] | None:
    return _document_caller_metadata(
        metadata, operation="patch decision",
        fields=_PATCH_DECISION_CALLER_METADATA_TYPES, noncaller_fields=_PATCH_DECISION_NONCALLER_METADATA_KEYS,
    )


_DRAFT_REGISTRATION_CALLER_METADATA_TYPES = {
    **_DOCUMENT_CALLER_METADATA_TYPES,
    "instruction": (str,),
    "instruction_text": (str,),
    "prompt": (str,),
    "source_chat_slug": (str,),
    "block_insert": (bool,),
}
# Model claims are admitted only for direct draft registration and require
# producing evidence. A generated revision binds its own generation record.
_DRAFT_REGISTRATION_MODEL_CLAIM_TYPES = {
    "model_run_id": (str,),
    "source_run_id": (str,),
    "action_run_id": (str,),
    "model_id": (str,),
    "producing_model": (str,),
    "producing_model_id": (str,),
    "origin_actor_kind": (str,),
    "actor_kind": (str,),
    "content_origin_actor": (str,),
}
_DRAFT_REGISTRATION_WITH_MODEL_CLAIM_TYPES = {
    **_DRAFT_REGISTRATION_CALLER_METADATA_TYPES,
    **_DRAFT_REGISTRATION_MODEL_CLAIM_TYPES,
}
_DRAFT_REGISTRATION_NONCALLER_METADATA_KEYS = (
    _CALLER_UNTRUSTED_ACTION_METADATA_KEYS
    | _WORKFLOW_NONCALLER_METADATA_KEYS
    | frozenset(_DRAFT_REGISTRATION_MODEL_CLAIM_TYPES)
    | {
        "document_slug",
        "initiator",
        "requested_by_principal_id",
        "is_draft",
        "model_dispatched",
        "proposal_type",
        "target_document_id",
        "intended_target",
    }
)


def _draft_registration_metadata(metadata: Any, *, generated_revision: bool) -> dict[str, Any] | None:
    return _document_caller_metadata(
        metadata,
        operation="draft registration",
        fields=(
            _DRAFT_REGISTRATION_CALLER_METADATA_TYPES if generated_revision
            else _DRAFT_REGISTRATION_WITH_MODEL_CLAIM_TYPES
        ),
        noncaller_fields=_DRAFT_REGISTRATION_NONCALLER_METADATA_KEYS,
    )
