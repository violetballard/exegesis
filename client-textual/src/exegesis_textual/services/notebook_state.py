"""Explicit JSON notebook codec for encrypted project metadata, never pickle."""
from __future__ import annotations

from dataclasses import fields, is_dataclass
from copy import deepcopy

from exegesis_engine.api.notebook_metadata import is_valid_chat_message_fields


def encode(value):
    if is_dataclass(value):
        return {"record_type": type(value).__name__, "fields": {f.name: encode(getattr(value, f.name)) for f in fields(value)}}
    if isinstance(value, dict):
        return {str(key): encode(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [encode(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError("Notebook contains a non-serializable value.")


def storage_snapshot(snapshot):
    """Reference/promotion expansion is transient; autosave must not persist it."""
    result = encode(snapshot)
    for chat in result["chats"]:
        for entry in chat["history"]:
            if (
                isinstance(entry, dict)
                and entry.get("record_type") in {"HistoryPromotionEntry", "HistoryRestoredConversationEntry"}
                and isinstance(entry.get("fields"), dict)
            ):
                entry["fields"]["revealed"] = False
    return result


# Fields copied verbatim: provider replay payloads and promotion details are
# opaque JSON, never decoded into records.
_RAW_RECORD_FIELDS = {"ChatMessage": frozenset({"provider_content"}), "HistoryPromotionEntry": frozenset({"details"})}
# JSON arrays restored to the tuples these frozen records declare.
_TUPLE_RECORD_FIELDS = {
    "SearchResultMatch": ("match_range", "excerpt_range"),
    "SearchResultItem": ("match_range", "matches"),
}
# Records whose invalid fields fail the whole load instead of degrading to a status line.
_STRICT_RECORDS = frozenset({"ChatMessage", "SearchResultItem", "SearchResultMatch"})
# Transient UI flags that must never be restored as set.
_TRANSIENT_FLAGS = ("streaming", "revealed")


def _decode_dataclass_record(name, fields_dict, allowed, status_entry):
    cls = allowed.get(name)
    if cls is None or not isinstance(fields_dict, dict):
        return status_entry("Unsupported saved history entry.")
    raw_fields = _RAW_RECORD_FIELDS.get(name, frozenset())
    declared = {f.name for f in fields(cls)}
    kwargs = {
        key: (deepcopy(item) if key in raw_fields else decode(item))
        for key, item in fields_dict.items()
        if key in declared
    }
    for key in _TUPLE_RECORD_FIELDS.get(name, ()):
        if isinstance(kwargs.get(key), list):
            kwargs[key] = tuple(kwargs[key])
    for flag in _TRANSIENT_FLAGS:
        if flag in kwargs:
            kwargs[flag] = False
    try:
        if name == "ChatMessage" and not is_valid_chat_message_fields(kwargs):
            raise TypeError("Invalid ChatMessage fields.")
        return cls(**kwargs)
    except TypeError:
        if name in _STRICT_RECORDS:
            raise
        return status_entry("Unsupported saved history entry.")


def decode(value):
    from exegesis_textual.workflow import workflow_pane as w
    from exegesis_textual.workflow.mistral_chat import ChatMessage
    allowed = {cls.__name__: cls for cls in (
        ChatMessage, w.HistoryTextEntry, w.HistoryStatusEntry, w.HistoryReasoningEntry, w.HistoryPromotionEntry, w.HistoryRestoredConversationEntry,
        w.HistorySearchEntry, w.SearchResultItem, w.SearchResultMatch,
        w.HistoryCompactionEntry, w.HistoryActionResultEntry,
    )}
    if isinstance(value, list):
        return [decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    name = value.get("record_type")
    if name in {"HistoryActionRequestEntry", "HistoryRewriteEntry", "HistoryCompactionPromptEntry"}:
        return w.HistoryStatusEntry("An earlier proposal or confirmation was pending. Request a fresh preview before applying changes.")
    if isinstance(name, str) and "fields" in value:
        return _decode_dataclass_record(name, value["fields"], allowed, w.HistoryStatusEntry)
    return {key: decode(item) for key, item in value.items()}
