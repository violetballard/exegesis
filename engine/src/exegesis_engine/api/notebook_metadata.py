"""Read validated Notebook metadata from the authenticated project database."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import re
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from exegesis_engine.storage.sqlite_store import TrustStoreDB


SHARED_NOTEBOOK_KEY = "textual_notebook_shared_v2"


_CHAT_MESSAGE_ROLES = frozenset({"user", "assistant", "system", "tool"})


def is_valid_chat_message_fields(fields_dict: dict[str, Any]) -> bool:
    """The ChatMessage schema shared by saved-metadata validation and live decoding."""
    return (
        fields_dict.get("role") in _CHAT_MESSAGE_ROLES
        and isinstance(fields_dict.get("content"), str)
        and isinstance(fields_dict.get("local_only", False), bool)
        and isinstance(fields_dict.get("remote_content"), (str, type(None)))
    )


def _validate_notebook_snapshot(value: object) -> dict[str, Any] | None:
    if value is None or value == {}:
        return None
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("chats"), list):
        raise ValueError("Saved chat format is unsupported. Existing histories were preserved.")
    if not isinstance(value.get("composer_draft", ""), str):
        raise ValueError("Saved unsent text is invalid. Existing histories were preserved.")
    if value.get("active_slug") is not None and not isinstance(value.get("active_slug"), str):
        raise ValueError("Saved chat identities are invalid. Existing histories were preserved.")
    chats_by_slug = {}
    for row in value["chats"]:
        if not isinstance(row, dict) or not isinstance(row.get("slug"), str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", row["slug"]):
            raise ValueError("Saved chat identities are invalid. Existing histories were preserved.")
        slug = row["slug"]
        if slug in chats_by_slug:
            # A restored tab ID collision could autosave the same tab twice.
            if row != chats_by_slug[slug]:
                raise ValueError("Saved chat identities are invalid. Existing histories were preserved.")
            continue
        if not isinstance(row.get("title", "Chat"), str) or any(
            not isinstance(row.get(key, []), list) for key in ("messages", "history", "command_history")
        ) or any(not isinstance(cmd, str) for cmd in row.get("command_history", [])):
            raise ValueError("Saved chat records are invalid. Existing histories were preserved.")
        for message in row.get("messages", []):
            if not isinstance(message, dict) or message.get("record_type") != "ChatMessage" or not isinstance(message.get("fields"), dict):
                raise ValueError("Saved chat messages are invalid. Existing histories were preserved.")
            if not is_valid_chat_message_fields(message["fields"]):
                raise ValueError("Saved chat messages are unsupported. Existing histories were preserved.")
        chats_by_slug[slug] = row
    return deepcopy({**value, "chats": list(chats_by_slug.values())})


def load_shared_notebook(database: TrustStoreDB, *, prefer_confidential: bool) -> dict[str, Any] | None:
    """Retain legacy records, importing their chats once without unsafe replay."""
    current = database.get_project_metadata(SHARED_NOTEBOOK_KEY)
    if current is not None:
        result = _validate_notebook_snapshot(current)
        if result is None:
            raise ValueError("Saved chat is incomplete. Existing histories were preserved.")
        return result
    origins = [
        ("cloud", _validate_notebook_snapshot(database.get_project_metadata("textual_notebook_v1"))),
        ("local", _validate_notebook_snapshot(database.get_project_metadata("textual_notebook_confidential_v1"))),
    ]
    if prefer_confidential:
        origins.reverse()
    merged, used, active = [], set(), None
    for origin, snapshot in origins:
        if not snapshot:
            continue
        for row in snapshot["chats"]:
            original = row["slug"]
            if original in used:
                base = "history-" + hashlib.sha256(f"{origin}:{original}".encode()).hexdigest()[:16]
                row["slug"] = base
                while row["slug"] in used:
                    row["slug"] += "-old"
                row["title"] = f"Earlier {origin} chat: {row.get('title', 'Chat')}"
            # Older partitions cannot prove every context source was classified.
            for message in row.get("messages", []):
                message["fields"]["local_only"] = True
            used.add(row["slug"])
            merged.append(row)
            if active is None and original == snapshot.get("active_slug"):
                active = row["slug"]
    if not merged:
        return None
    result = {"version": 1, "active_slug": active or merged[0]["slug"], "composer_draft": "", "chats": merged}
    with database.document_write_transaction():
        database.set_project_metadata(SHARED_NOTEBOOK_KEY, result)
    return result


def save_shared_notebook(database: TrustStoreDB, snapshot: dict[str, object]) -> None:
    """Validate and save one complete snapshot at the canonical metadata key."""
    checked = _validate_notebook_snapshot(snapshot)
    if checked is None:
        raise ValueError("Saved chat is incomplete. Existing histories were preserved.")
    database.set_project_metadata(SHARED_NOTEBOOK_KEY, checked)
