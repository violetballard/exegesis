"""Redaction, digests and caller-metadata filters for the application service.

These are the pure functions the application service applies before it
writes an action's request and result, an audit event, a model address or a
caller's metadata into a record: the two redaction passes, the two
caller-metadata policies and the key sets they protect, the text and mapping
digests, the model-address record, the run-id and target resolvers, and the
action trace.  None of them reads or changes service state.

``ExegesisAppService`` keeps its methods of the same names (``_redact_value``,
``_redact_audit_metadata``, ``_workflow_untrusted_metadata`` and the rest) as
thin wrappers over these functions, so its callers, the executor's lookup of
``_action_trace_for_request`` and the UI scripts keep working unchanged.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import uuid
from collections import Counter
from typing import Any, Literal
from urllib.parse import urlparse

from exegesis_engine.audit.redaction import (
    TRANSCRIPT_OR_UNVERIFIED_SOURCE_REASON,
    TRUSTED_ERROR_TYPES as _TRUSTED_ERROR_TYPES,
    TRUSTED_STRUCTURAL_ERROR_CODES as _TRUSTED_STRUCTURAL_ERROR_CODES,
    audit_field_redaction_marker,
    is_audit_provenance_type_key,
    is_audit_scope_key,
    is_event_id_key as _is_event_id_key,
    is_event_ids_key as _is_event_ids_key,
    is_safe_audit_usage_outcome,
    is_terminal_audit_outcome_key,
    is_trusted_error_value,
    is_valid_redaction_envelope,
    normalize_audit_confidentiality_profile,
    normalize_audit_key,
    sanitize_audit_event_id,
    sanitize_audit_payload,
    sanitize_audit_reason,
)
from exegesis_engine.audit.payload_sanitizer import (
    AWS_KEY_RE as _AWS_KEY_RE,
    SECRET_VALUE_RE as _SECRET_VALUE_RE,
    SENSITIVE_INDICATORS as _SENSITIVE_INDICATORS,
    TRUSTED_DIGEST_FINGERPRINT_KEYS as _TRUSTED_DIGEST_FINGERPRINT_KEYS,
    format_redacted_error,
    identifier_prefix_for_key as _identifier_prefix_for_key,
    is_canonical_digest_or_fingerprint,
    is_content_bearing_identifier_key as _is_content_bearing_identifier_key,
    is_content_container_key,
    is_content_key,
    is_non_content_key,
    is_safe_canonical_identifier,
    is_sensitive_key,
    payload_fingerprint,
    redact_decision_reason_fields,
    sanitize_untrusted_identifier,
    sanitize_with_redactions,
)
from exegesis_engine.services.a2ui_surface_lifecycle import identity_reference_fingerprint
from exegesis_engine.services.policy_gate import is_loopback_http_url
from exegesis_engine.workflow.executor.executor import (
    AppActionRequest,
    PATCH_DECISION_ACTIONS,
)
from exegesis_engine.workflow.metadata_keys import (
    KNOWN_FALLBACK_ATTEMPT_STATUSES,
    _MODEL_STATE_PROTECTED_KEYS,
    _PATCH_RESOLUTION_NONCALLER_METADATA_KEYS,
    _PATCH_RESOLUTION_PROTECTED_METADATA_KEYS,
    _PATCH_STATISTIC_KEYS as _PATCH_STATISTIC_KEYS,
    _WORKFLOW_NONCALLER_METADATA_KEYS,
)
from exegesis_shared.contracts.cards import KNOWN_CARD_TYPES


# The redaction policy a provenance record declares: it keeps only ids,
# digests and counts, never the text itself.
_HASHES_AND_COUNTS_ONLY = "hashes-and-counts-only"

# What the engine's validation of a card writes about the output it replaced.
# A plan's or a draft's provenance takes the output's digest and counts from
# there, so a caller's own value must not reach a card under these names.
_CARD_ORIGINAL_OUTPUT_METADATA_KEYS = frozenset({
    "original_output_provenance",
    "original_output_sha256",
    "original_output_char_count",
})

_KNOWN_FALLBACK_ATTEMPT_STATUSES = KNOWN_FALLBACK_ATTEMPT_STATUSES

_KNOWN_CARD_TYPES_SET = frozenset(
    set(KNOWN_CARD_TYPES)
    | {
        "draft",
        "plan",
        "patch",
        "patch_resolution",
        "system_notification",
        "notification",
        "review",
        "diff",
    }
)

# Keys whose string value is kept verbatim in audit and workflow metadata when
# it is a safe canonical identifier (otherwise it is fingerprinted).  Every
# check reads ``k in _STRUCTURAL_ENUM_KEYS or is_non_content_key(k)``, so this
# set holds only the keys the shared executor predicate does not already
# accept.  Path keys (``path``, ``source_path``, ``target_path``, ...), actor,
# status, outcome, timestamp and model-setting keys are decided by
# ``is_non_content_key`` alone; tightening that predicate tightens this
# service too.  ``label`` stays verbatim because a document's label is its
# store identity, which ``document_id`` already carries unchanged.
_STRUCTURAL_ENUM_KEYS = frozenset({
    "label",
    "resolution",
})


def short_text_fingerprint(text: str, *, errors: str = "strict") -> str:
    """Return the first 16 hex digits of the SHA-256 of ``text`` as UTF-8.

    Every short fingerprint this module writes in place of a value it does not
    keep (a title, a card type, a label, a reason, an error) is made here, so a
    change to how such values are digested is made in one place.  ``errors``
    is the codec error handler; ``"replace"`` serves values that may hold
    unpaired surrogates.
    """
    return hashlib.sha256(text.encode("utf-8", errors)).hexdigest()[:16]


def sanitize_fallback_attempt(attempt: dict[str, Any]) -> dict[str, Any]:
    """One failed model attempt, as a record or an audit event may hold it.

    Failed attempts are non-authoring. Identifiers and error fingerprints
    are included only when the attempt carries them.
    """
    raw_status = str(attempt.get("status") or "").strip().lower()
    clean: dict[str, Any] = {
        "status": raw_status if raw_status in _KNOWN_FALLBACK_ATTEMPT_STATUSES else "failed",
        "non_authoring": True,
        "authorship_claim": False,
    }
    for key, prefix in (
        ("model_id", "model"), ("provider", "provider"), ("runtime", "runtime"),
        ("run_id", "run"), ("source_run_id", "run"), ("action_run_id", "run"),
        ("instruction_message_id", "msg"),
    ):
        identifier = sanitize_untrusted_identifier(attempt.get(key), prefix=prefix)
        if identifier and identifier != "unknown":
            clean[key] = identifier
    error_fp = attempt.get("error_fingerprint")
    if not error_fp and attempt.get("error"):
        error_fp = short_text_fingerprint(str(attempt["error"]), errors="replace")
    if error_fp:
        clean["error_fingerprint"] = sanitize_untrusted_identifier(error_fp, prefix="fp") or str(error_fp)
    return clean


# A mapping key the application's redaction passes, its action trace and its
# basket provenance keep as written: an identifier, not text. Any other key (a
# sentence, a path, a secret-shaped token) is replaced by its fingerprint and
# its value is treated as content.
_REDACTION_IDENTIFIER_KEY_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@+\-]{0,127}")


def redaction_key_is_identifier(key: str) -> bool:
    """Whether a caller's mapping key may be written into a record as it is."""
    return (
        _REDACTION_IDENTIFIER_KEY_RE.fullmatch(key) is not None
        and _SECRET_VALUE_RE.search(key) is None
    )


def redaction_key_fingerprint(key: str) -> str:
    """The name a record writes in place of a key that is not an identifier."""
    return f"key_fp_{short_text_fingerprint(key, errors='surrogatepass')}"


_REDACTION_INSTRUCTION_KEYS = (
    "instruction_message_id",
    "instruction_event_id",
    "instruction_session_id",
    "instruction_message_version",
    "instruction_message_hash",
)
_REDACTION_RUN_ID_KEYS = ("source_run_id", "run_id", "model_run_id", "workflow_run_id", "engine_run_id")


def _redact_identity_field(
    redacted: dict[str, Any],
    key: Any,
    key_str: str,
    value: Any,
    *,
    in_content_context: bool,
    audit_pass: bool,
) -> bool:
    """Redact one candidate, title, card-type, instruction, run or model field.

    Both application redaction passes (an action's request and result, and
    every audit event) handle these keys by this one rule and return True when
    ``key`` was one of them. The audit pass (``audit_pass``) also keeps an
    instruction message id that is already a redaction envelope and a numeric
    run id as they are; the action pass writes both as sanitized identifiers.
    """
    if key == "a2ui_candidate_id":
        if isinstance(value, str) and value:
            redacted["candidate_ref_sha256"] = identity_reference_fingerprint(value)
        elif value is not None and str(value):
            redacted["candidate_ref_sha256"] = identity_reference_fingerprint(str(value))
        return True
    if key in ("title_hint", "original_title", "title", "output_title") or key_str.endswith("title_hint") or key_str.endswith("original_title"):
        if isinstance(value, str) and value:
            redacted[f"{key_str}_fingerprint"] = short_text_fingerprint(value)
        elif value is not None and str(value):
            redacted[f"{key_str}_fingerprint"] = short_text_fingerprint(str(value))
        return True
    if key in ("original_card_type", "card_type", "output_card_type"):
        if isinstance(value, str) and value in _KNOWN_CARD_TYPES_SET:
            redacted[key] = value
        elif value is not None:
            redacted[f"{key_str}_fingerprint"] = short_text_fingerprint(str(value))
        return True
    if in_content_context:
        return False
    if key in _REDACTION_INSTRUCTION_KEYS:
        if audit_pass and key == "instruction_message_id" and is_valid_redaction_envelope(value):
            redacted[key] = {
                "value_fingerprint": value["value_fingerprint"],
                "char_count": value["char_count"],
            }
        else:
            redacted[key] = sanitize_untrusted_identifier(value, prefix="instruction")
        return True
    if key == "instruction_event_type":
        if value in ("instruction_message.linked", "action_instruction.created"):
            redacted[key] = value
        return True
    if key == "instruction_origin":
        if value in ("notebook", "app_action"):
            redacted[key] = value
        return True
    if key in _REDACTION_RUN_ID_KEYS:
        if audit_pass and isinstance(value, (int, float)) and not isinstance(value, bool):
            redacted[key] = value
        else:
            redacted[key] = sanitize_untrusted_identifier(value, prefix="run")
        return True
    if key in ("producing_model_id", "model_id"):
        redacted[key] = sanitize_untrusted_identifier(value, prefix="model")
        return True
    return False


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def text_provenance(text: str, *, prefix: str) -> dict[str, object]:
    return {
        f"{prefix}_sha256": sha256_text(text),
        f"{prefix}_char_count": len(text),
        f"{prefix}_word_count": len(text.split()),
        f"{prefix}_line_count": len(text.splitlines()),
    }


def stable_mapping_digest(payload: dict[str, object]) -> str:
    normalized = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


CONTENT_BEARING_AUDIT_KEYS = {
    "body",
    "comment",
    "description",
    "excerpt",
    "input",
    "instruction",
    "instructions",
    "message",
    "note",
    "output",
    "prompt",
    "prompts",
    "query",
    "response",
    "result",
    "snippet",
    "snippets",
    "summary",
    "target",
    "targetextra",
    "title",
    "titlehint",
}


def should_redact_text_key(key_context: str) -> bool:
    norm = key_context.lower().replace("_", "").replace("-", "")
    return (
        norm in CONTENT_BEARING_AUDIT_KEYS
        or norm == "preview"
        or norm == "content"
        or norm == "reason"
        or norm.endswith("text")
        or norm.endswith("texts")
        or norm.endswith("content")
        or norm.endswith("contents")
        or norm.endswith("titlehint")
        or norm.endswith("instruction")
        or norm.endswith("instructions")
        or norm.endswith("prompt")
        or norm.endswith("prompts")
        or norm.endswith("query")
        or norm.endswith("queries")
        or norm.endswith("snippet")
        or norm.endswith("snippets")
        or norm.endswith("summary")
        or norm.endswith("body")
        or norm.endswith("excerpt")
        or norm.endswith("excerpts")
        or norm.endswith("note")
        or norm.endswith("notes")
        or norm.endswith("comment")
        or norm.endswith("comments")
        or norm.endswith("description")
        or norm.endswith("descriptions")
        or norm.endswith("message")
        or norm.endswith("messages")
        or norm.endswith("output")
        or norm.endswith("response")
        or norm.endswith("responses")
    )


def redact_action_value(val: Any, key_context: str = "", in_content_context: bool = False) -> Any:
    """Redact an action's request or result as its audit event carries it.

    The action's value is first structured (:func:`structure_action_value`)
    and then passed through the audit rule (:func:`redact_audit_value`), the
    same two steps ``_record_workflow_action`` and ``_record_audit_event``
    apply before the event reaches the audit sinks.  So no string under a key the audit
    rule does not keep as an identifier is returned as written, and the
    result does not depend on a later pass to be safe.
    """
    structured = structure_action_value(val, key_context, in_content_context)
    return redact_audit_value(structured, key_context=key_context, in_content_context=in_content_context)


def structure_action_value(val: Any, key_context: str = "", in_content_context: bool = False) -> Any:
    """Structure an action's request or result for the audit rule.

    This step is not a redaction on its own: every caller passes its output to
    the audit rule (directly in :func:`redact_action_value`, or through
    ``_record_audit_event``).  It drops sensitive keys, fingerprints keys that
    are not identifiers and the identity fields, turns a dataclass into its
    fields with text provenance for its body fields, and replaces any value
    under a key :func:`should_redact_text_key` names with its text provenance.
    Strings under other keys are left for the audit rule.
    """
    is_content = in_content_context or should_redact_text_key(key_context)
    if isinstance(val, dict):
        redacted = {}
        for k, v in val.items():
            k_str = str(k)
            if is_sensitive_key(k_str) and k not in (
                "payload",
                "stored_payload",
                "provenance",
                "metadata",
                "request",
                "result",
                "session",
                "sessions",
                "model_request",
            ):
                continue
            if not redaction_key_is_identifier(k_str):
                redacted[redaction_key_fingerprint(k_str)] = structure_action_value(v, in_content_context=True)
                continue
            if _redact_identity_field(redacted, k, k_str, v, in_content_context=in_content_context, audit_pass=False):
                continue
            child_is_content = is_content or should_redact_text_key(k_str)
            redacted[k] = structure_action_value(v, key_context=k_str, in_content_context=child_is_content)
        return redacted
    elif isinstance(val, list):
        return [structure_action_value(item, key_context=key_context, in_content_context=is_content) for item in val]
    elif isinstance(val, tuple):
        return tuple(structure_action_value(item, key_context=key_context, in_content_context=is_content) for item in val)
    elif dataclasses.is_dataclass(val) and not isinstance(val, type):
        fields_dict = {}
        for field in dataclasses.fields(val):
            if is_sensitive_key(field.name):
                continue
            child = getattr(val, field.name)
            child_is_content = is_content or should_redact_text_key(field.name)
            if field.name in ("body", "original_text", "proposed_text", "preview_text", "text", "content", "document_content", "result_document_content"):
                if child is not None:
                    s_child = str(child) if not isinstance(child, (bytes, bytearray, memoryview)) else bytes(child).decode("utf-8", errors="replace")
                    fields_dict.update(text_provenance(s_child, prefix=field.name))
                    continue
            fields_dict[field.name] = structure_action_value(child, key_context=field.name, in_content_context=child_is_content)
        return fields_dict
    elif is_content:
        if val is not None:
            s_val = str(val) if not isinstance(val, (bytes, bytearray, memoryview)) else bytes(val).decode("utf-8", errors="replace")
            return text_provenance(s_val, prefix=key_context or "text")
        return None
    return val


def redact_audit_metadata(data: dict[str, object]) -> dict[str, object]:
    """Redact an audit event's metadata before it is written to the audit log."""
    return redact_audit_value(data)


def redact_audit_value(val: Any, key_context: str = "", in_content_context: bool = False) -> Any:
    """The audit rule: redact one value found under ``key_context``.

    :func:`redact_audit_metadata` applies it to an event's metadata and
    :func:`redact_action_value` to a structured action value.
    """

    def _names_event(value: Any) -> bool:
        return value is not None and not (isinstance(value, str) and not value.strip())

    def redact_val(val: Any, key_context: str = "", in_content_context: bool = False) -> Any:
        if (
            isinstance(val, dict)
            and set(val.keys()) == {"value_fingerprint", "char_count"}
            and isinstance(val.get("value_fingerprint"), str)
            and is_canonical_digest_or_fingerprint(val.get("value_fingerprint"))
            and isinstance(val.get("char_count"), int)
            and not isinstance(val.get("char_count"), bool)
            and val.get("char_count", -1) >= 0
        ):
            return {
                "value_fingerprint": val["value_fingerprint"],
                "char_count": val["char_count"],
            }
        if isinstance(val, dict):
            # Detect ambiguity before this pass fingerprints an alias.
            normalized_keys = Counter(normalize_audit_key(key) for key in val if isinstance(key, str))
            ambiguous_fields = {key for key, count in normalized_keys.items() if count > 1}
            redacted: dict[str, Any] = {}
            digest_fallbacks: dict[str, str] = {}
            for k, v in val.items():
                k_str = str(k)
                normalized_key = normalize_audit_key(k_str) if ambiguous_fields else k_str
                if normalized_key in ambiguous_fields:
                    if normalized_key in ("reason", "status"):
                        redacted[normalized_key] = "[REDACTED]"
                    elif not is_sensitive_key(k_str):
                        redacted.update(sanitize_audit_payload({k_str: "[REDACTED]"}))
                    continue
                if is_sensitive_key(k_str) and k not in (
                    "payload",
                    "stored_payload",
                    "provenance",
                    "metadata",
                    "request",
                    "result",
                    "session",
                    "sessions",
                    "model_request",
                    "output",
                    "preview",
                    "data",
                    "card_dict",
                    "context_policy",
                    "context_assembly",
                    "model_details",
                    "model_base_url",
                    "llm_base_url",
                    "payload_redaction",
                    "decision_record",
                    "context_references",
                    "context_snippets",
                    "target_range",
                    "provider_lock",
                    "local_full_transcript_permitted",
                ):
                    continue
                if type(v) is str and v == "[REDACTED]" and k_str.startswith("key_fp_"):
                    # Replaying a redacted mapping name keeps the marker.
                    redacted.update(sanitize_audit_payload({k_str: v}))
                    continue
                if not redaction_key_is_identifier(k_str):
                    redacted[redaction_key_fingerprint(k_str)] = redact_val(v, in_content_context=True)
                    continue
                if _redact_identity_field(redacted, k, k_str, v, in_content_context=in_content_context, audit_pass=True):
                    continue
                if not in_content_context and k in (
                    "actor",
                    "principal",
                    "initiator",
                    "decision_maker",
                    "author_principal_id",
                    "initiator_principal_id",
                    "decision_maker_principal_id",
                    "decision_actor",
                    "resolution_actor",
                    "authoritative_principal",
                    "mutation_actor",
                ):
                    # A principal the caller did not name stays unnamed:
                    # writing a default would attribute the event to one.
                    redacted[k] = sanitize_untrusted_identifier(v, prefix="principal") if v else None
                    continue
                if not in_content_context and k == "fallback_attempts" and isinstance(v, (list, tuple)):
                    redacted[k] = [sanitize_fallback_attempt(att) for att in v if isinstance(att, dict)]
                    continue
                if not in_content_context and not _is_content_bearing_identifier_key(k_str) and not isinstance(v, (list, tuple, set, dict)) and (
                    k in (
                        "document_id",
                        "target_document_id",
                        "source_document_id",
                        "continuation_document_id",
                        "patch_id",
                        "card_id",
                        "item_id",
                        "basket_item_id",
                        "resulting_version_id",
                        "doc_id",
                        "reservation_event_id",
                        "context_ref",
                        "context_fingerprint",
                        "model_run_ref",
                        "document_ref",
                        "event_ref",
                        "intended_target",
                        "project_path",
                        "target_doc_id",
                        "target_document",
                        "author",
                        "model",
                        "plan_tag",
                        "draft_tag",
                        "revision_tag",
                        "selection_tag",
                    )
                    or k_str.endswith("_id")
                    or k_str.endswith("-id")
                    or (k_str.endswith("Id") and len(k_str) > 2)
                ):
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        redacted[k] = v
                        continue
                    if _is_event_id_key(k_str):
                        # A missing reference stays missing rather than
                        # naming a freshly minted event that does not exist.
                        redacted[k] = sanitize_audit_event_id(v) if _names_event(v) else None
                        continue
                    prefix = _identifier_prefix_for_key(k_str)
                    redacted[k] = sanitize_untrusted_identifier(v, prefix=prefix)
                    continue
                if not in_content_context and not _is_content_bearing_identifier_key(k_str) and (
                    k in (
                        "basket_item_ids",
                        "basket_item_refs",
                        "context_item_ids",
                        "context_refs",
                        "patch_ids",
                        "retained_event_ids",
                        "deleted_event_ids",
                        "event_ids",
                        "candidate_ids",
                    )
                    or k_str.endswith("_ids")
                    or k_str.endswith("-ids")
                    or (k_str.endswith("Ids") and len(k_str) > 3)
                ) and isinstance(v, (list, tuple, set)):
                    if _is_event_ids_key(k_str):
                        redacted[k] = [
                            sanitize_audit_event_id(item) if _names_event(item) else None
                            for item in v
                        ]
                        continue
                    prefix = _identifier_prefix_for_key(k_str)
                    redacted[k] = [sanitize_untrusted_identifier(item, prefix=prefix) for item in v]
                    continue
                if not in_content_context and (marker := audit_field_redaction_marker(k_str, v)) is not None:
                    redacted[k] = marker
                    continue
                if k == "reason" and isinstance(v, str):
                    if "://" in v or "\n" in v or "@" in v or len(v) > 128:
                        redacted["reason"] = "policy_refusal_fingerprinted"
                        redacted["reason_fingerprint"] = short_text_fingerprint(v)
                        continue
                    elif type(v) is str and v == TRANSCRIPT_OR_UNVERIFIED_SOURCE_REASON:
                        redacted["reason"] = TRANSCRIPT_OR_UNVERIFIED_SOURCE_REASON
                        continue
                    elif is_safe_canonical_identifier(v, max_len=128):
                        redacted["reason"] = sanitize_audit_reason(v)
                        continue
                    else:
                        redacted["reason"] = "policy_refusal_fingerprinted"
                        redacted["reason_fingerprint"] = short_text_fingerprint(v)
                        continue
                if (
                    k in ("error", "rollback_error", "error_message", "exception", "exc", "error_detail", "model_error")
                    or k_str.endswith("_error")
                    or k_str.endswith("-error")
                ):
                    default_t = "RollbackError" if "rollback" in k_str else "RuntimeError"
                    formatted = format_redacted_error(v, default_type=default_t)
                    if isinstance(v, str) and is_trusted_error_value(v) and "[fingerprint:" in v:
                        fp = v.split("[fingerprint:")[1].split("]")[0]
                    else:
                        fp = short_text_fingerprint(str(v), errors="replace")
                    redacted[k] = formatted
                    redacted[f"{k_str}_fingerprint"] = fp
                    continue
                if k in ("error_type", "error_name", "exception_type", "failure_type") and isinstance(v, str):
                    if (
                        (v not in _TRUSTED_ERROR_TYPES and v not in _TRUSTED_STRUCTURAL_ERROR_CODES)
                        or _SECRET_VALUE_RE.search(v) is not None
                        or _AWS_KEY_RE.search(v) is not None
                        or any(v.lower().startswith(ind) for ind in _SENSITIVE_INDICATORS)
                        or "://" in v
                        or "\n" in v
                        or "@" in v
                        or len(v) > 128
                        or any(c in v for c in " \t\r\x0b\x0c")
                        or not is_safe_canonical_identifier(v, max_len=128)
                    ):
                        redacted[f"{k}_fingerprint"] = short_text_fingerprint(v)
                        redacted[k] = "Error"
                        continue
                    else:
                        redacted[k] = v
                        continue
                if (k_str == "usage_outcome" or k_str.endswith("_usage_outcome")) and isinstance(v, str):
                    if not is_safe_audit_usage_outcome(v):
                        redacted[f"{k_str}_fingerprint"] = short_text_fingerprint(v)
                        continue
                    else:
                        redacted[k] = v
                        continue
                child_is_content = in_content_context or is_content_container_key(k_str)
                if k in (
                    "original_text",
                    "proposed_text",
                    "preview_text",
                    "result_document_content",
                    "document_content",
                    "continuation_document_content",
                    "decision_reason",
                    "body",
                    "text",
                    "prompt",
                    "instruction",
                    "query",
                    "snippet",
                    "summary",
                ) or is_content_key(k_str):
                    if isinstance(v, (str, int, float, bool, bytes, bytearray, memoryview)):
                        s_v = str(v) if not isinstance(v, (bytes, bytearray, memoryview)) else bytes(v).decode("utf-8", errors="replace")
                        redacted.update(text_provenance(s_v, prefix=k))
                    else:
                        redacted[k] = redact_val(v, key_context=k_str, in_content_context=True)
                elif k in (
                    "payload",
                    "stored_payload",
                    "provenance",
                    "metadata",
                    "request",
                    "result",
                    "session",
                    "sessions",
                    "model_request",
                    "output_provenance",
                    "output",
                    "preview",
                    "data",
                    "card_dict",
                    "context_policy",
                    "context_assembly",
                    "model_details",
                    "model_base_url",
                    "llm_base_url",
                    "payload_redaction",
                    "decision_record",
                    "context_references",
                    "context_snippets",
                    "target_range",
                ):
                    redacted[k] = redact_val(v, key_context=k_str, in_content_context=in_content_context)
                elif (
                    k_str in _TRUSTED_DIGEST_FINGERPRINT_KEYS
                    or k_str.endswith(("_sha256", "_fingerprint", "_digest", "_hash", "_hashes", "_fingerprints", "_digests"))
                    or k_str in ("sha256", "fingerprint", "digest", "hash", "hashes", "fingerprints", "digests")
                ):
                    if type(v) is str and v == "[REDACTED]":
                        redacted[k] = "[REDACTED]"
                    elif isinstance(v, str) and is_canonical_digest_or_fingerprint(v, key_context=k_str):
                        redacted[k] = v
                    elif isinstance(v, (list, tuple)) and all(
                        isinstance(x, str) and is_canonical_digest_or_fingerprint(x, key_context=k_str) for x in v
                    ):
                        redacted[k] = list(v)
                    elif v is None:
                        redacted[k] = None
                    else:
                        fallback_key = f"{k_str}_fingerprint"
                        digest_fallbacks[k_str] = fallback_key
                        if fallback_key not in val:
                            redacted[fallback_key] = short_text_fingerprint(str(v))
                elif not child_is_content and is_audit_scope_key(k_str) and (
                    isinstance(v, str) or type(v) in (list, tuple, dict)
                ):
                    redacted.update(sanitize_audit_payload({k_str: v}))
                elif not child_is_content and isinstance(v, str) and (
                    k_str in {"status", "lifecycle_status", "locality", "provider_kind", "restore_mode"}
                    or is_terminal_audit_outcome_key(k_str)
                ):
                    redacted.update(sanitize_audit_payload({k_str: v}))
                elif not child_is_content and (k_str == "category" or is_audit_provenance_type_key(k_str)):
                    redacted.update(sanitize_audit_payload({k_str: v}))
                elif (k_str in _STRUCTURAL_ENUM_KEYS or is_non_content_key(k_str)):
                    if isinstance(v, str) and (profile := normalize_audit_confidentiality_profile(k_str, v)) is not None:
                        redacted[k] = profile
                    elif isinstance(v, str):
                        if (
                            is_safe_canonical_identifier(v, max_len=128)
                            and not is_sensitive_key(v)
                            and not any(v.lower().startswith(ind) for ind in _SENSITIVE_INDICATORS)
                        ):
                            if k == "item_type":
                                redacted[k] = sanitize_audit_payload({"item_type": v})["item_type"]
                            elif k_str == "source" and not child_is_content:
                                redacted[k] = sanitize_audit_payload({"source": v})["source"]
                            elif (
                                type(k) is str
                                and type(v) is str
                                and k != "status"
                                and normalize_audit_key(k) == "status"
                            ):
                                # Case aliases use the durable generic value policy.
                                redacted[k] = sanitize_audit_payload({k: v})[k]
                            else:
                                redacted[k] = v
                        else:
                            redacted[f"{k_str}_fingerprint"] = short_text_fingerprint(v)
                    elif isinstance(v, (int, float, bool)) or v is None:
                        redacted[k] = v
                    else:
                        redacted[k] = redact_val(v, key_context=k_str, in_content_context=in_content_context)
                elif isinstance(v, (int, float, bool)) or v is None:
                    redacted[k] = v
                elif isinstance(v, str):
                    if (profile := normalize_audit_confidentiality_profile(k_str, v)) is not None:
                        redacted[k] = profile
                    elif (
                        is_non_content_key(k_str)
                        and is_safe_canonical_identifier(v, max_len=128)
                        and not is_sensitive_key(v)
                        and not any(v.lower().startswith(ind) for ind in _SENSITIVE_INDICATORS)
                    ):
                        redacted[k] = v
                    else:
                        redacted[f"{k_str}_fingerprint"] = short_text_fingerprint(v)
                else:
                    redacted[k] = redact_val(v, key_context=k_str, in_content_context=child_is_content)
            for fallback_key in digest_fallbacks.values():
                if fallback_key in val:
                    # The competing explicit field cannot retain its own derived fingerprint.
                    competing_fallback = digest_fallbacks.get(fallback_key)
                    if competing_fallback is not None and competing_fallback not in val:
                        redacted.pop(competing_fallback, None)
                    redacted[fallback_key] = "[REDACTED]"
            return redacted
        elif isinstance(val, list):
            return [redact_val(item, key_context=key_context, in_content_context=in_content_context) for item in val]
        elif isinstance(val, tuple):
            return tuple(redact_val(item, key_context=key_context, in_content_context=in_content_context) for item in val)
        elif isinstance(val, (int, float, bool)) or val is None:
            return val
        elif isinstance(val, Exception):
            default_t = "RollbackError" if "rollback" in key_context else "RuntimeError"
            return format_redacted_error(val, default_type=default_t)
        elif isinstance(val, str):
            if (
                key_context in ("error", "rollback_error", "error_message", "exception", "exc", "error_detail", "model_error")
                or key_context.endswith("_error")
                or key_context.endswith("-error")
            ):
                default_t = "RollbackError" if "rollback" in key_context else "RuntimeError"
                return format_redacted_error(val, default_type=default_t)
            if (
                key_context in _TRUSTED_DIGEST_FINGERPRINT_KEYS
                or key_context.endswith(("_sha256", "_fingerprint", "_digest", "_hash", "_hashes", "_fingerprints", "_digests"))
                or key_context in ("sha256", "fingerprint", "digest", "hash", "hashes", "fingerprints", "digests")
            ):
                if is_canonical_digest_or_fingerprint(val, key_context=key_context):
                    return val
                return {
                    "value_fingerprint": short_text_fingerprint(val),
                    "char_count": len(val),
                }
            if (profile := normalize_audit_confidentiality_profile(key_context, val)) is not None:
                return profile
            if (
                (key_context in _STRUCTURAL_ENUM_KEYS or is_non_content_key(key_context))
                and is_safe_canonical_identifier(val, max_len=128)
                and not is_sensitive_key(val)
            ):
                return val
            return {
                "value_fingerprint": short_text_fingerprint(val),
                "char_count": len(val),
            }
        else:
            sanitized, _ = sanitize_with_redactions(val, key_context=key_context, in_content_context=in_content_context)
            return sanitized

    return redact_val(val, key_context=key_context, in_content_context=in_content_context)


# The provider a model-address record names, by the domain of its host: the
# host is the domain or one of its subdomains.  This table is the only list of
# domains; every label in it, and the three below, is one of the audit's
# provider_kind vocabulary (a test checks it), so a label the record states is
# never one the audit would refuse to store.
MODEL_PROVIDER_KIND_BY_DOMAIN: tuple[tuple[str, str], ...] = (
    ("openai.com", "openai"),
    ("anthropic.com", "anthropic"),
    ("mistral.ai", "mistral"),
    ("ollama.ai", "ollama"),
    ("ollama.com", "ollama"),
)
# A loopback address on Ollama's default port is recorded as Ollama.
_OLLAMA_PROVIDER_KIND = "ollama"
_OLLAMA_DEFAULT_PORT = 11434
# Any other address the record can read, and one it cannot.
MODEL_PROVIDER_KIND_UNMATCHED = "custom"
MODEL_PROVIDER_KIND_UNREADABLE = "unknown"


def _model_provider_kind(hostname: str, *, is_local: bool, port: int | None) -> str:
    # A loopback host is localhost or an IP literal, which no domain below
    # matches, so the domain table and the port rule never both apply.
    if hostname:
        for domain, provider_kind in MODEL_PROVIDER_KIND_BY_DOMAIN:
            if hostname == domain or hostname.endswith("." + domain):
                return provider_kind
    if is_local and port == _OLLAMA_DEFAULT_PORT:
        return _OLLAMA_PROVIDER_KIND
    return MODEL_PROVIDER_KIND_UNMATCHED


def redact_model_base_url(url: str) -> dict[str, str]:
    if not url:
        return {}
    # An address without a scheme is read as http, as the client reads
    # it. urlparse would take the host of 'localhost:11434' for a scheme
    # and find no host at all.
    if "://" not in url:
        url = f"http://{url}"
    try:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "http").lower()
        try:
            hostname = (parsed.hostname or "").lower()
        except ValueError:
            hostname = ""
        try:
            port = parsed.port
        except ValueError:
            port = None
    except Exception:
        return {
            "provider_kind": MODEL_PROVIDER_KIND_UNREADABLE,
            "locality": "unknown",
            "digest": "",
        }

    # The policy gate's own loopback test, so for an address with a scheme
    # the record cannot state a locality the gate did not decide on.
    is_local = is_loopback_http_url(url)

    locality = "local" if is_local else "remote"
    provider_kind = _model_provider_kind(hostname, is_local=is_local, port=port)

    if is_local:
        normalized_for_digest = f"{scheme}://localhost"
    else:
        normalized_for_digest = f"{scheme}://{hostname}"

    digest = short_text_fingerprint(normalized_for_digest)

    return {
        "provider_kind": provider_kind,
        "locality": locality,
        "digest": digest,
    }


def resolve_caller_run_id(user_meta: dict[str, object] | None) -> str | None:
    if not user_meta:
        return None
    for candidate_key in ("caller_run_id", "source_run_id", "run_id"):
        candidate = user_meta.get(candidate_key)
        if candidate is None:
            continue
        if isinstance(candidate, str) and not candidate.strip():
            continue
        cleaned = sanitize_untrusted_identifier(candidate, prefix="run")
        if cleaned is not None:
            return cleaned
    return None


def resolve_intended_target(user_meta: dict[str, object] | None, default_target: str) -> str:
    safe_default = sanitize_untrusted_identifier(default_target, prefix="doc") or "new_document"
    if not user_meta:
        return safe_default
    for candidate_key in (
        "intended_target",
        "target_document_id",
        "target_doc_id",
        "target_document",
        "target_path",
    ):
        candidate = user_meta.get(candidate_key)
        if candidate is None:
            continue
        if isinstance(candidate, str) and not candidate.strip():
            continue
        cleaned = sanitize_untrusted_identifier(candidate, prefix="doc")
        if cleaned is not None:
            return cleaned
    return safe_default


def extract_canonical_source_run_id(
    *,
    default_prefix: str = "run",
    trace_req_id: str | None = None,
    fallback_id: str | None = None,
) -> str:
    if trace_req_id:
        sanitized_trace = sanitize_untrusted_identifier(trace_req_id, prefix="trace")
        if sanitized_trace is not None:
            return f"run-{default_prefix}-{sanitized_trace}"
    if fallback_id is not None:
        sanitized = sanitize_untrusted_identifier(fallback_id, prefix="run")
        if sanitized is not None:
            return sanitized
    return f"run-{default_prefix}-{uuid.uuid4()}"


def patch_resolution_untrusted_metadata(metadata: dict[str, object]) -> dict[str, object]:
    """Keep the part of a caller's metadata a patch decision may record."""
    return untrusted_caller_metadata(metadata, policy="patch_resolution")


def workflow_untrusted_metadata(metadata: dict[str, object]) -> dict[str, object]:
    """Keep the part of a caller's metadata a plan, draft or revision may record."""
    return untrusted_caller_metadata(metadata, policy="workflow")


def untrusted_caller_metadata(
    metadata: dict[str, object],
    *,
    policy: Literal["patch_resolution", "workflow"],
) -> dict[str, object]:
    """Filter a caller's metadata under one of the two policies.

    Both policies run the same rules in the same order. They differ only
    where a step below is limited to the workflow policy, and in the
    protected set: a patch decision also protects the author and initiator
    names a workflow accepts as attribution. The workflow policy keeps an
    instruction and session id under the "instruction" prefix, drops what
    the engine's card validation writes about an output it replaced, and
    keeps only a fingerprint of a caller's original card type and title.
    """
    workflow = policy == "workflow"
    protected = _WORKFLOW_NONCALLER_METADATA_KEYS if workflow else _PATCH_RESOLUTION_NONCALLER_METADATA_KEYS
    filtered: dict[str, object] = {}
    for key, value in metadata.items():
        k_str = str(key)
        if workflow and key in ("notebook_message_id", "message_id"):
            continue
        if workflow and key in ("instruction_message_id", "session_id"):
            clean_id = sanitize_untrusted_identifier(value, prefix="instruction")
            if clean_id is not None:
                filtered[key] = clean_id
            continue
        if key in protected:
            continue
        if workflow and key in _CARD_ORIGINAL_OUTPUT_METADATA_KEYS:
            continue
        if workflow and key in ("original_card_type", "original_title"):
            # Under their own names these say which card the engine's
            # validation replaced, and the provenance reads the output's
            # card type and title from them. A caller's value, whatever
            # its type, keeps a fingerprint only.
            if value is not None:
                filtered[f"{k_str}_fingerprint"] = short_text_fingerprint(str(value))
            continue
        if is_sensitive_key(k_str):
            continue
        if is_content_key(k_str) or is_content_container_key(k_str):
            sanitized_val, _ = sanitize_with_redactions(value, key_context=k_str, in_content_context=True)
            filtered[key] = sanitized_val
            continue
        if isinstance(value, (int, float, bool)) or value is None:
            filtered[key] = value
            continue
        # Every one of these names is protected under the patch-decision
        # policy, so only the workflow policy reaches this step.
        if key in ("initiator", "decision_maker", "author_principal_id", "initiator_principal_id", "decision_maker_principal_id", "decision_actor"):
            clean_principal = sanitize_untrusted_identifier(value, prefix="principal")
            if clean_principal is not None:
                filtered[key] = clean_principal
            continue
        if (
            not _is_content_bearing_identifier_key(k_str)
            and not isinstance(value, (list, tuple, set, dict))
            and (
                key in (
                    "card_id",
                    "item_id",
                    "basket_item_id",
                    "author",
                    "model",
                    "plan_tag",
                    "draft_tag",
                    "revision_tag",
                    "selection_tag",
                )
                or k_str.endswith("_id")
                or k_str.endswith("-id")
                or (k_str.endswith("Id") and len(k_str) > 2)
            )
        ):
            prefix = _identifier_prefix_for_key(k_str)
            clean_id = sanitize_untrusted_identifier(value, prefix=prefix)
            if clean_id is not None:
                filtered[key] = clean_id
            continue
        if (
            key in ("basket_item_ids", "context_item_ids")
            or k_str.endswith("_ids")
            or k_str.endswith("-ids")
            or (k_str.endswith("Ids") and len(k_str) > 3)
        ) and isinstance(value, (list, tuple, set)):
            prefix = _identifier_prefix_for_key(k_str)
            filtered[key] = [sanitize_untrusted_identifier(item, prefix=prefix) for item in value]
            continue
        if key in ("original_title", "title_hint", "title", "new_title", "old_title"):
            if value is not None:
                filtered[f"{k_str}_fingerprint"] = short_text_fingerprint(str(value))
            continue
        if key in ("original_card_type", "card_type"):
            if isinstance(value, str) and value in _KNOWN_CARD_TYPES_SET:
                filtered[key] = value
            elif value is not None:
                filtered[f"{k_str}_fingerprint"] = short_text_fingerprint(str(value))
            continue
        if (
            k_str in _TRUSTED_DIGEST_FINGERPRINT_KEYS
            or k_str.endswith(("_sha256", "_fingerprint", "_digest", "_hash"))
            or k_str in ("sha256", "fingerprint", "digest", "hash")
        ):
            if isinstance(value, str) and is_canonical_digest_or_fingerprint(value):
                filtered[key] = value
            elif value is not None:
                filtered[f"{k_str}_fingerprint"] = short_text_fingerprint(str(value))
            continue
        if (k_str in _STRUCTURAL_ENUM_KEYS or is_non_content_key(k_str)) and isinstance(value, str):
            if is_safe_canonical_identifier(value, max_len=128) and not is_sensitive_key(value):
                filtered[key] = value
            else:
                filtered[f"{k_str}_fingerprint"] = short_text_fingerprint(value)
            continue
        if isinstance(value, str):
            if is_non_content_key(k_str) and is_safe_canonical_identifier(value, max_len=128) and not is_sensitive_key(value):
                filtered[key] = value
            else:
                filtered[f"{k_str}_fingerprint"] = short_text_fingerprint(value)
        elif isinstance(value, (dict, list)):
            sanitized_val, _ = sanitize_with_redactions(value, key_context=k_str)
            filtered[key] = sanitized_val
    return filtered


def _fingerprint_trace_keys(
    value: Any,
    raw_path: tuple[str, ...],
    trace_path: tuple[str, ...],
    trace_paths: dict[str, str],
    redactions: list[dict[str, object]],
) -> Any:
    """Copy a sanitized request with each key that is not an identifier fingerprinted.

    The rule is the redaction passes' rule: such a key is written as
    ``key_fp_<16 hex>`` and what it holds is sanitized again as content.  Each
    node's path as the sanitizer wrote it is mapped to its path in the copy,
    so the sanitizer's redaction records can be moved onto the copy's keys.
    """
    if isinstance(value, dict):
        copied: dict[str, Any] = {}
        for key, child in value.items():
            k_str = str(key)
            child_raw = (*raw_path, k_str)
            if redaction_key_is_identifier(k_str):
                child_trace = (*trace_path, k_str)
                copied[k_str] = _fingerprint_trace_keys(child, child_raw, child_trace, trace_paths, redactions)
            else:
                fp_key = redaction_key_fingerprint(k_str)
                child_trace = (*trace_path, fp_key)
                rekeyed = _fingerprint_trace_keys(child, child_raw, child_trace, trace_paths, redactions)
                content, content_redactions = sanitize_with_redactions(
                    rekeyed,
                    key_context=fp_key,
                    path=child_trace,
                    in_content_context=True,
                )
                copied[fp_key] = content
                redactions.extend(content_redactions)
            trace_paths.setdefault(".".join(child_raw), ".".join(child_trace))
        return copied
    if isinstance(value, (list, tuple)):
        items = [
            _fingerprint_trace_keys(item, (*raw_path, str(index)), (*trace_path, str(index)), trace_paths, redactions)
            for index, item in enumerate(value)
        ]
        return items if isinstance(value, list) else tuple(items)
    return value


def _fingerprint_redaction_path(path: object, trace_paths: dict[str, str]) -> object:
    """A sanitizer redaction path, written with the trace copy's keys.

    A path names a node of the copy, or a key the sanitizer dropped under one
    (a sensitive key).  The dropped key, or the whole path when no node of the
    copy prefixes it, is kept only if it is an identifier.
    """
    if not isinstance(path, str) or not path:
        return path
    mapped = trace_paths.get(path)
    if mapped is not None:
        return mapped
    parent = max(
        (raw for raw in trace_paths if path.startswith(raw + ".")),
        key=len,
        default="",
    )
    tail = path[len(parent) + 1:] if parent else path
    if not redaction_key_is_identifier(tail):
        tail = redaction_key_fingerprint(tail)
    return f"{trace_paths[parent]}.{tail}" if parent else tail


def _trace_request_args(
    sanitized_payload: Any, payload_redactions: list[dict[str, object]]
) -> tuple[Any, list[dict[str, object]]]:
    """The trace's request_args and redaction records, without a caller's text keys."""
    trace_paths: dict[str, str] = {}
    content_redactions: list[dict[str, object]] = []
    request_args = _fingerprint_trace_keys(sanitized_payload, (), (), trace_paths, content_redactions)
    redactions = [
        {**entry, "path": _fingerprint_redaction_path(entry["path"], trace_paths)}
        if isinstance(entry, dict) and "path" in entry
        else entry
        for entry in payload_redactions
    ]
    redactions.extend(content_redactions)
    return request_args, redactions


def action_trace_for_request(request: AppActionRequest) -> dict[str, object]:
    """The record of one action request that its provenance and audit events carry.

    The input fingerprint is taken over the sanitized request as the
    executor's request events fingerprint it, so the two still match.  The
    request_args and the redaction paths that are kept go through the
    redaction passes' key rule: a key that is not an identifier is written as
    its fingerprint, and what it holds is kept only as content digests.
    """
    sanitized_payload, payload_redactions = sanitize_with_redactions(request.payload)
    if isinstance(sanitized_payload, dict) and "metadata" in sanitized_payload and isinstance(sanitized_payload["metadata"], dict):
        clean_meta = {}
        for k, v in sanitized_payload["metadata"].items():
            if k in _MODEL_STATE_PROTECTED_KEYS or k in _PATCH_RESOLUTION_PROTECTED_METADATA_KEYS:
                continue
            clean_meta[k] = v
        sanitized_payload["metadata"] = clean_meta
    if request.action_id in PATCH_DECISION_ACTIONS:
        sanitized_payload, decision_reason_redactions = redact_decision_reason_fields(sanitized_payload)
        payload_redactions.extend(decision_reason_redactions)
    input_fingerprint = payload_fingerprint(sanitized_payload)
    request_args, payload_redactions = _trace_request_args(sanitized_payload, payload_redactions)
    return {
        "request_id": request.request_id,
        "action_id": request.action_id,
        "source": request.source,
        "timestamp": request.timestamp,
        "request_event_name": f"action.request.{request.action_id}",
        "response_event_name": f"action.response.{request.action_id}",
        "input_fingerprint": input_fingerprint,
        "request_args": request_args,
        "payload_redaction": {
            "redacted_field_count": len(payload_redactions),
            "redacted_fields": payload_redactions,
        },
    }
