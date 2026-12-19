from __future__ import annotations

from datetime import datetime
import functools
import json
import re
from dataclasses import dataclass
from typing import Any

from exegesis_shared.contracts.actions import (
    ALLOWED_ACTION_IDS,
    ActionRef,
    PATCH_DECISION_ACTION_IDS,
    engine_authoritative_action_ref,
    validate_action_ref,
)
from exegesis_shared.contracts.cards import (
    A2UICapabilities,
    GENERIC_CARD_TYPE,
    KNOWN_CARD_TYPES,
    UNKNOWN_CARD_TYPE,
    validate_capabilities,
    negotiate_capabilities,
    validate_card_payload_size,
    validate_known_card,
    validate_unknown_card,
    validate_primitive_block,
)


_VALIDATION_STATUSES = frozenset({"valid", "invalid", "fallback"})
PROMOTION_STATUSES = ("draft", "under_review", "promoted", "rejected")
_PROMOTION_STATUSES = frozenset(PROMOTION_STATUSES)
_SCHEMA_ID_KINDS = frozenset({"card", "action", "event"})
MAX_CANDIDATE_CARD_SCHEMA_IDS = 100
_A2UI_V1_STREAM_EVENT_SCHEMA_IDS = frozenset({"card_published", "action_selected", "action_resolved"})
_A2UI_V1_VERSIONED_CARD_SCHEMA_IDS = frozenset(
    f"a2ui.v1.card.{card_type}" for card_type in (*KNOWN_CARD_TYPES, UNKNOWN_CARD_TYPE)
)
_A2UI_V1_CARD_SCHEMA_TO_CARD_TYPE = {
    f"a2ui.v1.card.{card_type}": card_type for card_type in (*KNOWN_CARD_TYPES, UNKNOWN_CARD_TYPE)
}
_A2UI_V1_VERSIONED_ACTION_SCHEMA_IDS = frozenset(
    (
        *[f"a2ui.v1.action.{action_id}" for action_id in ALLOWED_ACTION_IDS],
        "a2ui.v1.action.patch_review",
    )
)
_A2UI_V1_PATCH_REVIEW_ACTION_SCHEMA_ID = "a2ui.v1.action.patch_review"
_PATCH_REVIEW_ACTION_IDS = frozenset(("preview_patch", *PATCH_DECISION_ACTION_IDS))
_A2UI_V1_ACTION_SCHEMA_TO_ACTION_ID = {
    f"a2ui.v1.action.{action_id}": action_id for action_id in ALLOWED_ACTION_IDS
}
_A2UI_V1_VERSIONED_EVENT_SCHEMA_IDS = frozenset({"a2ui.v1.event.stream"})
_A2UI_V1_FALLBACK_CARD_FIELDS = frozenset(
    {
        "type",
        "title",
        "blocks",
        "actions",
        "patch_id",
        "action_selection",
        "patch_preview",
        "patch_decision",
        "patch_review",
        "patch_review_controls",
        "complete_patch_review_actions",
        "metadata",
        "meta_version",
        "metainfo",
    }
)
_SCHEMA_ID_VALUES = {
    "card": frozenset((*KNOWN_CARD_TYPES, UNKNOWN_CARD_TYPE, *_A2UI_V1_VERSIONED_CARD_SCHEMA_IDS)),
    "action": frozenset((*ALLOWED_ACTION_IDS, *_A2UI_V1_VERSIONED_ACTION_SCHEMA_IDS)),
    "event": frozenset((*_A2UI_V1_STREAM_EVENT_SCHEMA_IDS, *_A2UI_V1_VERSIONED_EVENT_SCHEMA_IDS)),
}
_CANDIDATE_V1_FIELDS = frozenset(
    {
        "candidate_id",
        "a2ui_version",
        "app_version",
        "capability_set",
        "schema_ids",
        "card_schema_ids",
        "action_refs",
        "validation_status",
        "validation_errors",
        "provenance",
        "usage_outcome",
        "feedback",
        "promotion_status",
        "promotion_history",
    }
)
from exegesis_shared.models._a2ui_denylists import (
    _FORBIDDEN_AMBIGUOUS_PATTERNS,
    _FORBIDDEN_AMBIGUOUS_PROVIDER_NAMESPACES,
    _FORBIDDEN_DB_LIBRARY_NAMESPACES,
    _FORBIDDEN_DB_LIBRARY_PATTERNS,
    _FORBIDDEN_DB_LIBRARY_SUFFIXES,
    _FORBIDDEN_FALLBACK_EXECUTABLE_KEYS,
    _FORBIDDEN_PROVIDER_KEYS,
    _FORBIDDEN_PROVIDER_NAMESPACE_SUFFIXES,
    _FORBIDDEN_PROVIDER_PREFIXES,
    _FORBIDDEN_PROVIDER_TOKEN_PATTERN,
    _FORBIDDEN_SHORT_PROVIDER_PREFIXES,
)



_PROVIDER_KEY_CACHE_MAX_KEY_LENGTH = 64
_PROVIDER_KEY_CACHE_SIZE = 4096


def _is_forbidden_provider_key(key: str) -> bool:
    # Validation re-checks the same structural keys for every nested mapping of
    # every stored candidate.  The answer depends only on the key text and on
    # vocabularies fixed at import, so short plain-string keys are memoized in
    # a bounded cache; anything else is classified directly and not retained.
    if type(key) is str and len(key) <= _PROVIDER_KEY_CACHE_MAX_KEY_LENGTH:
        return _memoized_forbidden_provider_key(key)
    return _classify_forbidden_provider_key(key)


@functools.lru_cache(maxsize=_PROVIDER_KEY_CACHE_SIZE)
def _memoized_forbidden_provider_key(key: str) -> bool:
    return _classify_forbidden_provider_key(key)


def _classify_forbidden_provider_key(key: str) -> bool:
    # Split camelCase and PascalCase to handle equivalent camelCase/delimited forms
    split_key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    split_key = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", split_key)
    lower_key = split_key.lower()
    norm_key = re.sub(r"[^a-z0-9]+", "", lower_key)
    if norm_key.startswith(_FORBIDDEN_PROVIDER_PREFIXES):
        return True
    # A provider namespace as a delimited token (e.g. "my_openai_key", "custom-claude-token")
    if _FORBIDDEN_PROVIDER_TOKEN_PATTERN.search(lower_key):
        return True
    for prefix in _FORBIDDEN_SHORT_PROVIDER_PREFIXES:
        if norm_key == prefix:
            return True
        if norm_key.startswith(prefix):
            suffix = norm_key[len(prefix):]
            if any(suffix.startswith(forbidden) for forbidden in _FORBIDDEN_PROVIDER_NAMESPACE_SUFFIXES):
                return True
    for prefix in _FORBIDDEN_DB_LIBRARY_NAMESPACES:
        if norm_key == prefix:
            return True
        if norm_key.startswith(prefix):
            suffix = norm_key[len(prefix):]
            if any(suffix.startswith(forbidden) for forbidden in _FORBIDDEN_DB_LIBRARY_SUFFIXES):
                return True
        if prefix not in lower_key:
            continue
        # Check if the database/library prefix appears as a delimited token
        # and is followed by a forbidden suffix in that token position.
        pattern = _FORBIDDEN_DB_LIBRARY_PATTERNS[prefix]
        for match in pattern.finditer(lower_key):
            idx = match.start()
            rest = lower_key[idx + len(prefix):]
            rest_tokens = [t for t in re.split(r"[^a-z0-9]+", rest) if t]
            for i in range(len(rest_tokens)):
                joined = "".join(rest_tokens[i:])
                if any(joined.startswith(forbidden) for forbidden in _FORBIDDEN_DB_LIBRARY_SUFFIXES):
                    return True
    for prefix in _FORBIDDEN_AMBIGUOUS_PROVIDER_NAMESPACES:
        if norm_key == prefix:
            return True
        if norm_key.startswith(prefix):
            suffix = norm_key[len(prefix):]
            if any(suffix.startswith(forbidden) for forbidden in _FORBIDDEN_PROVIDER_NAMESPACE_SUFFIXES):
                return True
        if prefix not in lower_key:
            continue
        # Check if the ambiguous prefix appears as a delimited token
        # and is followed by a forbidden suffix in that token position.
        pattern = _FORBIDDEN_AMBIGUOUS_PATTERNS[prefix]
        for match in pattern.finditer(lower_key):
            idx = match.start()
            rest = lower_key[idx + len(prefix):]
            norm_rest = re.sub(r"[^a-z0-9]+", "", rest)
            if any(norm_rest.startswith(forbidden) for forbidden in _FORBIDDEN_PROVIDER_NAMESPACE_SUFFIXES):
                return True
    if norm_key in _FORBIDDEN_PROVIDER_KEYS:
        return True
    return False


def _is_strict_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _reject_provider_payload(value: Any, *, path: str, seen: set[int] | None = None) -> None:
    if seen is None:
        seen = set()
    val_id = id(value)
    if val_id in seen:
        return
    if isinstance(value, dict):
        seen.add(val_id)
        for key, nested in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path} keys must be strings")
            if not key.strip():
                raise ValueError(f"{path} contains empty or whitespace-only key")
            if _is_forbidden_provider_key(key):
                raise ValueError(f"{path} contains provider payload field: {key}")
            _reject_provider_payload(nested, path=f"{path}.{key}", seen=seen)
    elif isinstance(value, (list, tuple)):
        seen.add(val_id)
        for index, nested in enumerate(value):
            _reject_provider_payload(nested, path=f"{path}[{index}]", seen=seen)


def _is_forbidden_fallback_executable_key(key: str) -> bool:
    norm_key = re.sub(r"[^a-z0-9]+", "", key.lower())
    return norm_key in _FORBIDDEN_FALLBACK_EXECUTABLE_KEYS


def _reject_fallback_executable_payload(value: Any, *, path: str, seen: set[int] | None = None) -> None:
    if seen is None:
        seen = set()
    val_id = id(value)
    if val_id in seen:
        return
    if isinstance(value, dict):
        seen.add(val_id)
        for key, nested in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path} keys must be strings")
            if _is_forbidden_fallback_executable_key(key):
                raise ValueError(f"{path} contains executable payload field: {key}")
            _reject_fallback_executable_payload(nested, path=f"{path}.{key}", seen=seen)
    elif isinstance(value, (list, tuple)):
        seen.add(val_id)
        for index, nested in enumerate(value):
            _reject_fallback_executable_payload(nested, path=f"{path}[{index}]", seen=seen)


def _validate_candidate_note(value: Any, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None")
    if len(value) > 5000:
        raise ValueError(f"{field_name} must not exceed 5000 characters")
    if value != value.strip():
        raise ValueError(f"{field_name} must be normalized")
    _reject_note_provider_payload(value, field_name=field_name)
    return value


def _validate_candidate_notes(value: Any, *, field_name: str) -> list[str]:
    notes = _validate_string_list(value, field_name=field_name)
    for index, note in enumerate(notes):
        _reject_note_provider_payload(note, field_name=f"{field_name}[{index}]")
    return notes


def _reject_note_provider_payload(value: str, *, field_name: str, _depth: int = 0) -> None:
    if _depth > 8:
        return
    stripped = value.lstrip()
    if not stripped.startswith(("{", "[")):
        return
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return
    _reject_provider_payload(decoded, path=field_name)
    _reject_fallback_executable_payload(decoded, path=field_name)
    _reject_nested_json_strings(decoded, path=field_name, _depth=_depth + 1)


def _reject_nested_json_strings(value: Any, *, path: str, _depth: int) -> None:
    if _depth > 8:
        return
    if isinstance(value, str):
        _reject_note_provider_payload(value, field_name=path, _depth=_depth)
    elif isinstance(value, dict):
        for key, nested in value.items():
            _reject_nested_json_strings(nested, path=f"{path}.{key}", _depth=_depth)
    elif isinstance(value, (list, tuple)):
        for index, nested in enumerate(value):
            _reject_nested_json_strings(nested, path=f"{path}[{index}]", _depth=_depth)


def _json_dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _redacted_action_ref_for_review(action_ref: dict[str, Any]) -> dict[str, Any]:
    payload = action_ref.get("payload", {})
    payload_fields = sorted(payload) if isinstance(payload, dict) else []
    redacted: dict[str, Any] = {
        "id": action_ref["id"],
        "label": action_ref["label"],
        "payload_fields": payload_fields,
    }
    if action_ref.get("confirm") is not None:
        redacted["confirm"] = action_ref["confirm"]
    if action_ref.get("policy_sensitive", False):
        redacted["policy_sensitive"] = True
    return redacted


def candidate_review_bundle(record: A2UICandidateRecord) -> dict[str, Any]:
    """Return a review-safe export without payload values, notes, or reviewer labels."""
    if not isinstance(record, A2UICandidateRecord):
        raise TypeError("record must be an instance of A2UICandidateRecord")
    return {
        "candidate_id": record.candidate_id,
        "a2ui_version": record.a2ui_version,
        "app_version": record.app_version,
        "capability_set": record.capability_set,
        "schema_ids": record.schema_ids,
        "card_schema_ids": record.card_schema_ids,
        "action_refs": [
            _redacted_action_ref_for_review(action_ref)
            for action_ref in record.action_refs
        ],
        "validation_status": record.validation_status,
        "validation_error_count": len(record.validation_errors),
        "provenance": record.provenance,
        "usage_feedback": {
            "has_usage_outcome": record.usage_outcome is not None,
            "has_feedback": record.feedback is not None,
        },
        "promotion_status": record.promotion_status,
        "promotion_history": [
            {key: entry[key] for key in ("status", "changed_at", "actor") if key in entry}
            for entry in record.promotion_history or []
        ],
    }


def _validate_string_list(
    value: Any,
    *,
    field_name: str,
    require_unique: bool = False,
) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list of strings")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name} must be a list of non-empty strings")
        if item != item.strip():
            raise ValueError(f"{field_name} entries must be normalized")
        if require_unique:
            if item in seen:
                raise ValueError(f"{field_name} entries must be unique")
            seen.add(item)
        normalized.append(item)
    return normalized


def normalize_promotion_reviewer_label(value: object) -> str:
    """Validate a locally stored CLI reviewer label."""
    error = "Reviewer label must contain 1 to 80 printable characters"
    if type(value) is not str or not value.isprintable():
        raise ValueError(error)
    label = value.strip()
    if not 1 <= len(label) <= 80:
        raise ValueError(error)
    return label


def _validate_history_entries(value: Any, *, field_name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list")
    normalized: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError(f"{field_name} entries must be dictionaries")
        _reject_provider_payload(entry, path=f"{field_name}[]")
        status = entry.get("status")
        changed_at = entry.get("changed_at")
        actor = entry.get("actor")
        if not isinstance(status, str) or status not in _PROMOTION_STATUSES:
            raise ValueError(f"{field_name} entries require a valid status")
        if not isinstance(changed_at, str) or not changed_at.strip():
            raise ValueError(f"{field_name} entries require changed_at")
        if changed_at != changed_at.strip():
            raise ValueError(f"{field_name} changed_at must be normalized")
        try:
            curr_time = datetime.fromisoformat(changed_at)
        except ValueError:
            raise ValueError(f"{field_name} changed_at must be a valid ISO 8601 timestamp")
        if normalized:
            prev_time = datetime.fromisoformat(normalized[-1]["changed_at"])
            if curr_time < prev_time:
                raise ValueError(f"{field_name} entries must be chronologically ordered")
        if actor is not None and not isinstance(actor, str):
            raise ValueError(f"{field_name} actor must be a string or None")
        if isinstance(actor, str):
            if not actor.strip():
                raise ValueError(f"{field_name} actor must not be empty if provided")
            if actor != actor.strip():
                raise ValueError(f"{field_name} actor must be normalized")
            if len(actor) > 100:
                raise ValueError(f"{field_name} actor must not exceed 100 characters")
        allowed_keys = {"status", "changed_at", "actor", "reviewer_label"}
        extra_keys = set(entry.keys()) - allowed_keys
        if extra_keys:
            raise ValueError(f"{field_name} entry contains unsupported fields: {', '.join(sorted(extra_keys))}")
        clean_entry = dict(entry)
        if "reviewer_label" in entry:
            if status not in {"under_review", "rejected"}:
                raise ValueError(f"{field_name} reviewer label requires a review decision")
            clean_entry["reviewer_label"] = normalize_promotion_reviewer_label(entry["reviewer_label"])
        normalized.append(clean_entry)
    return normalized


def _validate_provenance(value: Any, seen: set[int] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("provenance must be a dictionary")
    if seen is None:
        seen = set()
    val_id = id(value)
    if val_id in seen:
        raise ValueError("provenance contains cyclic references")
    seen.add(val_id)
    try:
        _reject_provider_payload(value, path="provenance")
        _reject_fallback_executable_payload(value, path="provenance")
        normalized: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str) or not k.strip():
                raise ValueError("provenance keys must be non-empty strings")
            if k != k.strip():
                raise ValueError("provenance keys must be normalized")
            if len(k) > 255:
                raise ValueError("provenance keys must not exceed 255 characters")
            if isinstance(v, str):
                if not v.strip():
                    raise ValueError(f"provenance.{k} must be a non-empty string")
                if v != v.strip():
                    raise ValueError(f"provenance.{k} must be normalized")
                if len(v) > 5000:
                    raise ValueError(f"provenance.{k} must not exceed 5000 characters")
                _reject_note_provider_payload(v, field_name=f"provenance.{k}")
                normalized[k] = v
            elif isinstance(v, dict):
                normalized[k] = _validate_provenance(v, seen)
            elif isinstance(v, (list, tuple)):
                normalized[k] = _validate_provenance_list(v, path=f"provenance.{k}", seen=seen)
            elif isinstance(v, (int, float, bool)) or v is None:
                normalized[k] = v
            else:
                raise ValueError(f"provenance.{k} must be a JSON primitive, list, or dictionary")
        return normalized
    finally:
        seen.remove(val_id)


def _validate_provenance_list(
    value: list[Any] | tuple[Any, ...],
    *,
    path: str,
    seen: set[int] | None = None,
) -> list[Any]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{path} must be a list")
    if seen is None:
        seen = set()
    val_id = id(value)
    if val_id in seen:
        raise ValueError("provenance contains cyclic references")
    seen.add(val_id)
    try:
        normalized: list[Any] = []
        for item in value:
            if isinstance(item, str):
                if not item.strip():
                    raise ValueError(f"{path} list elements must be non-empty strings")
                if item != item.strip():
                    raise ValueError(f"{path} list elements must be normalized")
                if len(item) > 5000:
                    raise ValueError(f"{path} list elements must not exceed 5000 characters")
                _reject_note_provider_payload(item, field_name=f"{path}[]")
                normalized.append(item)
            elif isinstance(item, dict):
                normalized.append(_validate_provenance(item, seen))
            elif isinstance(item, (list, tuple)):
                normalized.append(_validate_provenance_list(item, path=f"{path}[]", seen=seen))
            elif isinstance(item, (int, float, bool)) or item is None:
                normalized.append(item)
            else:
                raise ValueError(f"{path} list elements must be JSON primitives, lists, or dictionaries")
        return normalized
    finally:
        seen.remove(val_id)



def _validate_schema_ids(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        raise ValueError("schema_ids must be a dictionary")
    normalized: dict[str, list[str]] = {}
    for schema_kind, schema_values in value.items():
        if not isinstance(schema_kind, str) or not schema_kind.strip():
            raise ValueError("schema_ids keys must be non-empty strings")
        if schema_kind != schema_kind.strip():
            raise ValueError("schema_ids keys must be normalized")
        if _is_forbidden_provider_key(schema_kind):
            raise ValueError(f"schema_ids contains provider payload field: {schema_kind}")
        _reject_provider_payload(schema_values, path=f"schema_ids.{schema_kind}")
        if schema_kind not in _SCHEMA_ID_KINDS:
            allowed = ", ".join(sorted(_SCHEMA_ID_KINDS))
            raise ValueError(f"schema_ids keys must be one of: {allowed}")
        normalized[schema_kind] = _validate_string_list(
            schema_values,
            field_name=f"schema_ids.{schema_kind}",
            require_unique=True,
        )
        unsupported_values = set(normalized[schema_kind]) - _SCHEMA_ID_VALUES[schema_kind]
        if unsupported_values:
            formatted_values = ", ".join(sorted(unsupported_values))
            raise ValueError(f"schema_ids.{schema_kind} contains unsupported schema IDs: {formatted_values}")
    return normalized


def _normalize_action_refs(action_refs: Any) -> list[dict[str, Any]]:
    if not isinstance(action_refs, list):
        raise ValueError("action_refs must be a list")
    normalized: list[dict[str, Any]] = []
    seen_action_refs: set[str] = set()
    for action_data in action_refs:
        ref = engine_authoritative_action_ref(ActionRef.from_dict(action_data))
        contract = ref.as_contract()
        identity = json.dumps(contract, sort_keys=True, separators=(",", ":"))
        if identity in seen_action_refs:
            raise ValueError("action_refs entries must be unique")
        seen_action_refs.add(identity)
        normalized.append(contract)
    return normalized


def _action_ids_for_action_schema_id(schema_id: str) -> tuple[str, ...]:
    if schema_id == _A2UI_V1_PATCH_REVIEW_ACTION_SCHEMA_ID:
        return tuple(sorted(_PATCH_REVIEW_ACTION_IDS))
    action_id = _A2UI_V1_ACTION_SCHEMA_TO_ACTION_ID.get(schema_id, schema_id)
    if action_id in ALLOWED_ACTION_IDS:
        return (action_id,)
    return ()


def _validate_action_schema_refs(schema_ids: dict[str, list[str]], action_refs: list[dict[str, Any]]) -> None:
    action_ref_ids = {str(action_ref["id"]) for action_ref in action_refs}
    if (
        _A2UI_V1_PATCH_REVIEW_ACTION_SCHEMA_ID in schema_ids["action"]
        and not _PATCH_REVIEW_ACTION_IDS.issubset(action_ref_ids)
    ):
        missing_patch_refs = ", ".join(sorted(_PATCH_REVIEW_ACTION_IDS - action_ref_ids))
        raise ValueError(
            "schema_ids.action patch_review must reference the complete "
            f"persisted patch review action_ref set; missing: {missing_patch_refs}"
        )
    referenced_action_ids = {
        _A2UI_V1_ACTION_SCHEMA_TO_ACTION_ID.get(schema_id, schema_id)
        for schema_id in schema_ids["action"]
    }
    referenced_action_ids = {
        action_id for action_id in referenced_action_ids if action_id in ALLOWED_ACTION_IDS
    }
    missing_action_refs = sorted(referenced_action_ids - action_ref_ids)
    if missing_action_refs:
        formatted_values = ", ".join(missing_action_refs)
        raise ValueError(
            "schema_ids.action must reference persisted action_refs; "
            f"missing action_refs for: {formatted_values}"
        )
    covered_action_ids: set[str] = set()
    duplicate_action_ids: set[str] = set()
    for schema_id in schema_ids["action"]:
        for action_id in _action_ids_for_action_schema_id(schema_id):
            if action_id in covered_action_ids:
                duplicate_action_ids.add(action_id)
            covered_action_ids.add(action_id)
    if duplicate_action_ids:
        formatted_values = ", ".join(sorted(duplicate_action_ids))
        raise ValueError(
            "schema_ids.action contains duplicate normalized AppAction coverage: "
            f"{formatted_values}"
        )
    if schema_ids["action"]:
        uncovered_action_refs = sorted(action_ref_ids - covered_action_ids)
        if uncovered_action_refs:
            formatted_values = ", ".join(uncovered_action_refs)
            raise ValueError(
                "schema_ids.action must cover persisted action_refs; "
                f"missing schema coverage for: {formatted_values}"
            )


def _validate_card_schema_refs(schema_ids: dict[str, list[str]], capabilities: A2UICapabilities) -> None:
    unsupported_card_refs = sorted(
        schema_id
        for schema_id in schema_ids["card"]
        if not capabilities.supports_card(
            GENERIC_CARD_TYPE
            if _A2UI_V1_CARD_SCHEMA_TO_CARD_TYPE.get(schema_id, schema_id) == UNKNOWN_CARD_TYPE
            else _A2UI_V1_CARD_SCHEMA_TO_CARD_TYPE.get(schema_id, schema_id)
        )
    )
    if unsupported_card_refs:
        formatted_values = ", ".join(unsupported_card_refs)
        raise ValueError(
            "schema_ids.card contains schemas unsupported by the capability_set: "
            f"{formatted_values}"
        )


def _validate_event_schema_refs(schema_ids: dict[str, list[str]], capabilities: A2UICapabilities) -> None:
    stream_event_refs = _A2UI_V1_STREAM_EVENT_SCHEMA_IDS | _A2UI_V1_VERSIONED_EVENT_SCHEMA_IDS
    if stream_event_refs.intersection(schema_ids["event"]) and not capabilities.supports_streaming:
        raise ValueError("schema_ids.event stream requires supports_streaming")


def _has_unknown_card_schema(schema_ids: dict[str, list[str]]) -> bool:
    return any(
        _A2UI_V1_CARD_SCHEMA_TO_CARD_TYPE.get(schema_id, schema_id) == UNKNOWN_CARD_TYPE
        for schema_id in schema_ids["card"]
    )


def _validate_future_card_fallback_fields(payload: dict[str, Any]) -> None:
    unsupported_fields = set(payload) - _A2UI_V1_FALLBACK_CARD_FIELDS
    if unsupported_fields:
        field_list = ", ".join(sorted(unsupported_fields))
        raise ValueError(f"Unsupported A2UI fallback card field(s): {field_list}")
    _reject_fallback_executable_payload(payload, path="payload")


def _validate_candidate_capabilities(capabilities: A2UICapabilities, record_version: int) -> None:
    if not isinstance(capabilities.a2ui_version, int) or isinstance(capabilities.a2ui_version, bool):
        raise ValueError("a2ui_version must be a positive integer")
    if capabilities.a2ui_version != record_version:
        raise ValueError("Unsupported a2ui version")

    from exegesis_shared.contracts.cards import A2UI_VERSION
    test_caps = A2UICapabilities(
        a2ui_version=A2UI_VERSION,
        client_name=capabilities.client_name,
        cards_supported=capabilities.cards_supported,
        primitive_blocks_supported=capabilities.primitive_blocks_supported,
        actions_supported=capabilities.actions_supported,
        max_payload_bytes=capabilities.max_payload_bytes,
        supports_streaming=capabilities.supports_streaming,
    )
    validate_capabilities(test_caps)


def _validate_candidate_id(candidate_id: Any) -> None:
    if not isinstance(candidate_id, str) or not candidate_id.strip():
        raise ValueError("candidate_id must be a non-empty string")
    if candidate_id != candidate_id.strip():
        raise ValueError("candidate_id must be normalized")
    if not re.match(r"^[\w-]+$", candidate_id):
        raise ValueError("candidate_id must contain only alphanumeric characters, hyphens, and underscores")
    if len(candidate_id) > 255:
        raise ValueError("candidate_id must not exceed 255 characters")


def _validate_candidate_app_version(app_version: Any) -> None:
    if not isinstance(app_version, str) or not app_version.strip():
        raise ValueError("app_version must be a non-empty string")
    if app_version != app_version.strip():
        raise ValueError("app_version must be normalized")
    if not re.match(r"^[a-zA-Z0-9._-]+$", app_version):
        raise ValueError("app_version must contain only alphanumeric characters, dots, hyphens, and underscores")
    if len(app_version) > 100:
        raise ValueError("app_version must not exceed 100 characters")


def _candidate_capabilities(capability_set: Any, record_version: int) -> A2UICapabilities:
    if not isinstance(capability_set, dict):
        raise ValueError("capability_set must be a dictionary")
    _reject_provider_payload(capability_set, path="capability_set")
    capabilities = A2UICapabilities.from_dict(capability_set)
    _validate_candidate_capabilities(capabilities, record_version)
    return capabilities


def _normalize_candidate_card_schema_ids(value: Any) -> list[str]:
    card_schema_ids = _validate_string_list(
        value,
        field_name="card_schema_ids",
        require_unique=True,
    )
    if not card_schema_ids:
        raise ValueError("card_schema_ids must not be empty")
    if len(card_schema_ids) > MAX_CANDIDATE_CARD_SCHEMA_IDS:
        raise ValueError(f"card_schema_ids must not exceed {MAX_CANDIDATE_CARD_SCHEMA_IDS} entries")
    return card_schema_ids


def _normalize_candidate_schema_ids(value: Any, card_schema_ids: list[str]) -> dict[str, list[str]]:
    """Normalize schema_ids, defaulting to the card ids, which they must match."""
    schema_ids = (
        {"card": card_schema_ids, "action": [], "event": []}
        if value is None
        else _validate_schema_ids(value)
    )
    if "card" not in schema_ids:
        schema_ids["card"] = list(card_schema_ids)
    schema_ids["card"] = _validate_string_list(
        schema_ids["card"],
        field_name="schema_ids.card",
        require_unique=True,
    )
    schema_ids.setdefault("action", [])
    schema_ids.setdefault("event", [])
    for schema_kind, schema_values in schema_ids.items():
        unsupported_values = set(schema_values) - _SCHEMA_ID_VALUES[schema_kind]
        if unsupported_values:
            formatted_values = ", ".join(sorted(unsupported_values))
            raise ValueError(
                f"schema_ids.{schema_kind} contains unsupported schema IDs: {formatted_values}"
            )
    if schema_ids["card"] != card_schema_ids:
        raise ValueError("schema_ids.card must match card_schema_ids")
    return schema_ids


def _normalize_candidate_action_refs(value: Any, capabilities: A2UICapabilities) -> list[dict[str, Any]]:
    _reject_provider_payload(value, path="action_refs")
    _reject_fallback_executable_payload(value, path="action_refs")
    action_refs = _normalize_action_refs(value)
    for action_ref in action_refs:
        action_id = action_ref["id"]
        if not capabilities.supports_action(action_id):
            raise ValueError(
                f"action_refs contains action ID '{action_id}' "
                "which is unsupported by the capability_set"
            )
    return action_refs


def _validate_candidate_validation_status(validation_status: Any, schema_ids: dict[str, list[str]]) -> None:
    if validation_status not in _VALIDATION_STATUSES:
        raise ValueError("invalid validation_status")
    if validation_status == "fallback" and not _has_unknown_card_schema(schema_ids):
        raise ValueError("fallback candidates must include UnknownCard schema_ids.card evidence")


def _normalize_candidate_validation_errors(value: Any, validation_status: str) -> list[str]:
    """Normalize validation_errors; only an invalid candidate may, and must, carry them."""
    validation_errors = (
        []
        if value is None
        else _validate_candidate_notes(value, field_name="validation_errors")
    )
    for err in validation_errors:
        if len(err) > 5000:
            raise ValueError("validation_errors entry must not exceed 5000 characters")
    if validation_status == "invalid" and not validation_errors:
        raise ValueError("invalid candidates must include validation_errors")
    if validation_status in ("valid", "fallback") and validation_errors:
        raise ValueError(f"validation_errors must be empty for validation_status '{validation_status}'")
    return validation_errors


def _normalize_candidate_promotion_history(value: Any, promotion_status: Any) -> list[dict[str, Any]]:
    """Check promotion_status and return its history, whose latest entry must agree."""
    if not isinstance(promotion_status, str) or promotion_status not in _PROMOTION_STATUSES:
        raise ValueError("invalid promotion_status")
    promotion_history = (
        []
        if value is None
        else _validate_history_entries(value, field_name="promotion_history")
    )
    if promotion_history and promotion_history[-1]["status"] != promotion_status:
        raise ValueError("promotion_history latest status must match promotion_status")
    return promotion_history


@dataclass(frozen=True)
class A2UICandidateRecord:
    candidate_id: str
    a2ui_version: int
    app_version: str
    capability_set: dict[str, Any]
    card_schema_ids: list[str]
    action_refs: list[dict[str, Any]]
    validation_status: str
    schema_ids: dict[str, list[str]] | None = None
    validation_errors: list[str] | None = None
    provenance: dict[str, Any] | None = None
    usage_outcome: str | None = None
    feedback: str | None = None
    promotion_status: str = "draft"
    promotion_history: list[dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        # The order of these checks decides which error an invalid record
        # reports (the first failing check raises), so keep it.
        _validate_candidate_id(self.candidate_id)
        if not _is_strict_positive_int(self.a2ui_version):
            raise ValueError("a2ui_version must be a positive integer")
        _validate_candidate_app_version(self.app_version)
        capabilities = _candidate_capabilities(self.capability_set, self.a2ui_version)
        capability_set = capabilities.as_dict()
        card_schema_ids = _normalize_candidate_card_schema_ids(self.card_schema_ids)
        schema_ids = _normalize_candidate_schema_ids(self.schema_ids, card_schema_ids)
        action_refs = _normalize_candidate_action_refs(self.action_refs, capabilities)
        _validate_card_schema_refs(schema_ids, capabilities)
        _validate_action_schema_refs(schema_ids, action_refs)
        _validate_event_schema_refs(schema_ids, capabilities)
        _validate_candidate_validation_status(self.validation_status, schema_ids)
        validation_errors = _normalize_candidate_validation_errors(
            self.validation_errors,
            self.validation_status,
        )
        if self.provenance is None:
            provenance = {}
        else:
            provenance = _validate_provenance(self.provenance)

        usage_outcome = _validate_candidate_note(self.usage_outcome, field_name="usage_outcome")
        feedback = _validate_candidate_note(self.feedback, field_name="feedback")
        promotion_history = _normalize_candidate_promotion_history(
            self.promotion_history,
            self.promotion_status,
        )
        object.__setattr__(self, "capability_set", capability_set)
        object.__setattr__(self, "schema_ids", schema_ids)
        object.__setattr__(self, "card_schema_ids", card_schema_ids)
        object.__setattr__(self, "action_refs", action_refs)
        object.__setattr__(self, "validation_errors", validation_errors)
        object.__setattr__(self, "provenance", provenance)
        object.__setattr__(self, "usage_outcome", usage_outcome)
        object.__setattr__(self, "feedback", feedback)
        object.__setattr__(self, "promotion_history", promotion_history)

    @property
    def is_valid(self) -> bool:
        """Return True if the candidate is validated successfully (either valid or fallback)."""
        return self.validation_status in ("valid", "fallback")

    @property
    def is_fallback(self) -> bool:
        """Return True if the candidate is validated with fallback status."""
        return self.validation_status == "fallback"

    @property
    def is_promotable(self) -> bool:
        """Return True if the candidate is valid and has not yet been promoted or rejected."""
        return self.is_valid and self.promotion_status in ("draft", "under_review")

    @property
    def is_draft(self) -> bool:
        """Return True if the candidate is in draft status."""
        return self.promotion_status == "draft"

    @property
    def is_under_review(self) -> bool:
        """Return True if the candidate is under review."""
        return self.promotion_status == "under_review"

    @property
    def is_promoted(self) -> bool:
        """Return True if the candidate has been promoted."""
        return self.promotion_status == "promoted"

    @property
    def is_rejected(self) -> bool:
        """Return True if the candidate has been rejected."""
        return self.promotion_status == "rejected"

    @property
    def has_validation_errors(self) -> bool:
        """Return True if there are any validation errors."""
        return bool(self.validation_errors)

    @property
    def validation_errors_count(self) -> int:
        """Return the number of validation errors."""
        return len(self.validation_errors) if self.validation_errors else 0




class A2UICandidateAdapterV1:
    def serialize(self, record: A2UICandidateRecord) -> dict[str, Any]:
        """Serialize A2UICandidateRecord to a standard v1 dictionary format."""
        if not _is_strict_positive_int(record.a2ui_version) or record.a2ui_version != 1:
            raise ValueError(f"A2UICandidateAdapterV1 cannot serialize version {record.a2ui_version}")
        return {
            "candidate_id": record.candidate_id,
            "a2ui_version": 1,
            "app_version": record.app_version,
            "capability_set": record.capability_set,
            "schema_ids": record.schema_ids,
            "card_schema_ids": record.card_schema_ids,
            "action_refs": record.action_refs,
            "validation_status": record.validation_status,
            "validation_errors": record.validation_errors,
            "provenance": record.provenance,
            "usage_outcome": record.usage_outcome,
            "feedback": record.feedback,
            "promotion_status": record.promotion_status,
            "promotion_history": record.promotion_history,
        }

    def deserialize(self, data: dict[str, Any]) -> A2UICandidateRecord:
        """Deserialize from dictionary to A2UICandidateRecord validating all rules."""
        if not isinstance(data, dict):
            raise ValueError("A2UI candidate data must be a dictionary")
        a2ui_version = data.get("a2ui_version")
        if not _is_strict_positive_int(a2ui_version) or a2ui_version != 1:
            raise ValueError(f"A2UICandidateAdapterV1 expected version 1, got {a2ui_version}")
        unexpected_fields = set(data) - _CANDIDATE_V1_FIELDS
        if unexpected_fields:
            field_list = ", ".join(sorted(unexpected_fields))
            raise ValueError(f"Unsupported A2UI candidate field(s): {field_list}")
        _reject_provider_payload(data, path="candidate")
        for field_name in (
            "candidate_id",
            "app_version",
            "capability_set",
            "card_schema_ids",
            "action_refs",
            "validation_status",
            "provenance",
        ):
            if field_name not in data:
                raise ValueError(f"Missing required field in deserialization: {field_name}")

        return A2UICandidateRecord(
            candidate_id=data["candidate_id"],
            a2ui_version=1,
            app_version=data["app_version"],
            capability_set=data["capability_set"],
            schema_ids=data.get("schema_ids"),
            card_schema_ids=data["card_schema_ids"],
            action_refs=data["action_refs"],
            validation_status=data["validation_status"],
            validation_errors=data.get("validation_errors"),
            provenance=data["provenance"],
            usage_outcome=data.get("usage_outcome"),
            feedback=data.get("feedback"),
            promotion_status=data.get("promotion_status", "draft"),
            promotion_history=data.get("promotion_history"),
        )


_CANDIDATE_ADAPTERS: dict[int, Any] = {
    1: A2UICandidateAdapterV1,
}


def get_candidate_adapter(version: int) -> Any:
    """Retrieve the candidate adapter for a given protocol version."""
    if isinstance(version, bool):
        raise ValueError("A2UI version must be a positive integer")
    if not isinstance(version, int):
        raise TypeError("version must be an integer")
    if version <= 0:
        raise ValueError("A2UI version must be a positive integer")
    adapter_cls = _CANDIDATE_ADAPTERS.get(version)
    if adapter_cls is None:
        raise ValueError(f"No adapter registered for A2UI version {version}")
    return adapter_cls()


def register_candidate_adapter(version: int, adapter_class: Any) -> None:
    """Register a candidate adapter for a given protocol version."""
    if not isinstance(version, int) or isinstance(version, bool):
        raise TypeError("version must be an integer")
    if version <= 0:
        raise ValueError("A2UI version must be a positive integer")
    if adapter_class is None:
        raise ValueError("adapter_class must not be None")
    if not hasattr(adapter_class, "serialize") or not callable(getattr(adapter_class, "serialize")):
        raise TypeError("adapter_class must implement serialize method")
    if not hasattr(adapter_class, "deserialize") or not callable(getattr(adapter_class, "deserialize")):
        raise TypeError("adapter_class must implement deserialize method")
    _CANDIDATE_ADAPTERS[version] = adapter_class


def unregister_candidate_adapter(version: int) -> None:
    """Unregister a candidate adapter for a given protocol version."""
    if not isinstance(version, int) or isinstance(version, bool):
        raise TypeError("version must be an integer")
    if version <= 0:
        raise ValueError("A2UI version must be a positive integer")
    _CANDIDATE_ADAPTERS.pop(version, None)


def negotiate_session_capabilities(
    client_capabilities: dict[str, Any],
    engine_capabilities: A2UICapabilities,
) -> A2UICapabilities:
    """Negotiate and validate session capabilities between client and engine."""
    _reject_provider_payload(client_capabilities, path="client_capabilities")
    return negotiate_capabilities(client_capabilities, engine_capabilities)


def validate_a2ui_payload(payload: dict[str, Any], capabilities: A2UICapabilities) -> None:
    """Validate an A2UI payload against negotiated capabilities."""
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a dictionary")

    _reject_provider_payload(payload, path="payload")

    card_type = payload.get("type")
    if card_type is None:
        raise ValueError("Payload missing required 'type' field")
    if not isinstance(card_type, str):
        raise ValueError("Payload 'type' field must be a string")
    card_type = card_type.strip()
    if not card_type:
        raise ValueError("Payload 'type' field must be a non-empty string")

    validate_card_payload_size(payload, capabilities)

    if card_type in KNOWN_CARD_TYPES:
        if not capabilities.supports_card(card_type):
            raise ValueError(f"Unsupported card type '{card_type}' under negotiated capabilities")
        validate_known_card(payload)
    elif card_type == UNKNOWN_CARD_TYPE:
        if not capabilities.supports_card(GENERIC_CARD_TYPE):
            raise ValueError(
                f"Unsupported fallback card type '{GENERIC_CARD_TYPE}' under negotiated capabilities"
            )
        validate_unknown_card(payload)
    else:
        if not capabilities.supports_card(GENERIC_CARD_TYPE):
            raise ValueError(
                f"Unsupported fallback card type '{GENERIC_CARD_TYPE}' under negotiated capabilities"
            )
        _validate_future_card_fallback_fields(payload)
        # Fallback card type. Validate blocks and actions if present.
        blocks = payload.get("blocks")
        if blocks is not None:
            if not isinstance(blocks, list):
                raise ValueError("blocks must be a list")
            for block in blocks:
                validate_primitive_block(block)
        actions = payload.get("actions")
        if actions is not None:
            if not isinstance(actions, list):
                raise ValueError("actions must be a list")
            for action in actions:
                validate_action_ref(action)

    _reject_fallback_executable_payload(payload, path="payload")

    # Validate block capabilities if blocks are present in the payload
    blocks = payload.get("blocks")
    if isinstance(blocks, list):
        for block in blocks:
            if isinstance(block, dict):
                block_type = block.get("type")
                if block_type and not capabilities.supports_block(block_type):
                    raise ValueError(f"Unsupported block type '{block_type}' under negotiated capabilities")

    # Validate action capabilities if actions are present in the payload
    actions = payload.get("actions")
    if isinstance(actions, list):
        for action in actions:
            if isinstance(action, dict):
                action_id = action.get("id")
                if action_id and not capabilities.supports_action(action_id):
                    raise ValueError(f"Unsupported action ID '{action_id}' under negotiated capabilities")


def __getattr__(name: str) -> Any:
    # A2UICandidateStore lives in a2ui_candidate_store, which imports this
    # module; resolve it lazily so existing imports from here keep working.
    if name == "A2UICandidateStore":
        from exegesis_shared.models.a2ui_candidate_store import A2UICandidateStore

        return A2UICandidateStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "MAX_CANDIDATE_CARD_SCHEMA_IDS",
    "A2UICandidateAdapterV1",
    "A2UICandidateRecord",
    "A2UICandidateStore",
    "candidate_review_bundle",
    "get_candidate_adapter",
    "negotiate_session_capabilities",
    "register_candidate_adapter",
    "unregister_candidate_adapter",
    "validate_a2ui_payload",
]

# Trigger live reviewer re-run
