"""Presentation only: never infer authorship or change saved history records."""
from __future__ import annotations

from datetime import datetime, timezone
from collections.abc import Sequence
from difflib import SequenceMatcher
from pathlib import PurePosixPath
import re
from exegesis_engine.api.history_records import history_parent_ids
from exegesis_textual.services.model_settings import MODEL_CATALOG
from exegesis_textual.widgets.presentation import ViewMarkdown as Markdown, ViewMarkdownFence as MarkdownFence

ORIGINS = {"human": "Manual edit", "import": "Imported source", "model": "Model-assisted writing", "system": "System-generated"}
PREVIEW_CHARS = 800
PREVIEW_LINES = 12


def _text_preview(content: str, *, chars: int = PREVIEW_CHARS, lines: int = PREVIEW_LINES) -> tuple[str, bool]:
    preview = "\n".join(content[:chars].split("\n")[:lines])
    return preview.rstrip(), len(preview) < len(content)


def _text_block(title: str, content: str) -> str:
    fence = "`" * max(3, max((len(match) for match in re.findall(r"`+", content)), default=0) + 1)
    return "\n".join((f"### {title}", "", f"{fence}markdown", content, fence))


def _document_preview(content: str, notice: str = "") -> str:
    preview, _ = _text_preview(content)
    return (notice + "\n\n" if notice else "") + _text_block("Document preview", preview)


def _common_affix_bounds(old: list[str], new: list[str]) -> tuple[int, int, int]:
    """Trim the shared prefix and suffix; return (start, old_end, new_end) of the changed middle."""
    start, old_end, new_end = 0, len(old), len(new)
    while start < min(old_end, new_end) and old[start] == new[start]:
        start += 1
    while old_end > start and new_end > start and old[old_end - 1] == new[new_end - 1]:
        old_end -= 1
        new_end -= 1
    return start, old_end, new_end


def _single_paragraph_delta(previous: str, content: str) -> tuple[str, str] | None:
    # Match whole paragraphs before a shared first word can shift an insertion.
    boundary = r"(\r?\n(?:[^\S\r\n]*\r?\n)+)"
    old, new = re.split(boundary, previous), re.split(boundary, content)
    start, old_end, new_end = _common_affix_bounds(old, new)
    if (old_end == start) == (new_end == start):
        return None
    if old_end == start:
        return "Added text", "".join(new[start:new_end]).strip("\r\n")
    return "Removed text", "".join(old[start:old_end]).strip("\r\n")


def _resolve_single_parent_content(row: dict, parent_id: str, versions: dict[str, dict]) -> str | None:
    """The recorded parent's text, or None when that parent is unavailable or is the row itself."""
    parent = versions.get(parent_id)
    supplied = row.get("history_display_parent")
    if parent is None and isinstance(supplied, dict) and supplied.get("version_id") == parent_id:
        parent = supplied
    if parent is None or parent_id == row.get("version_id"):
        return None
    return str(parent.get("content") or "")


def _changed_text_sections(changes: list[tuple[str, str, str]]) -> str:
    sections = []
    for _, removed, added in changes:
        if not removed.strip() and not added.strip():
            if "Formatting changed." not in sections:
                sections.append("Formatting changed.")
            continue
        title = "Added text" if not removed.strip() else "Removed text" if not added.strip() else "Changed text"
        sections.append(_text_block(title, (removed if not added.strip() else added).strip()))
    return "\n\n".join(sections)


def _word_level_diff_sections(previous: str, content: str) -> str:
    old, new = re.findall(r"\S+|\s+", previous), re.findall(r"\S+|\s+", content)
    old_count, new_count = len(old), len(new)
    start, old_end, new_end = _common_affix_bounds(old, new)
    old, new = old[start:old_end], new[start:new_end]
    removed_text, added_text = "".join(old).strip(), "".join(new).strip()
    if not removed_text:
        return _text_block("Added text", added_text) if added_text else "Formatting changed."
    if not added_text:
        return _text_block("Removed text", removed_text)
    # Avoid quadratic comparison on large, heavily rewritten documents.
    if len(old) + len(new) > 4_000 or len(old) * len(new) > 250_000:
        return _document_preview(content, "Large text change; showing a document preview.")
    changes = [(kind, "".join(old[a:b]), "".join(new[c:d])) for kind, a, b, c, d in SequenceMatcher(None, old, new, autojunk=False).get_opcodes() if kind != "equal"]
    if start == 0 and old_end == old_count and new_end == new_count and len(changes) == 1 and changes[0][0] == "replace":
        return _document_preview(content)
    return _changed_text_sections(changes)


def history_change_text(row: dict, versions: dict[str, dict]) -> str:
    """Compare recorded parents only; this presentation is not authorship evidence."""
    content, parents = str(row.get("content") or ""), history_parent_ids(row)
    if not parents:
        return _document_preview(content)
    if len(parents) != 1:
        return _document_preview(content, "This version has multiple parents; showing a document preview.")
    previous = _resolve_single_parent_content(row, parents[0], versions)
    if previous is None:
        return _document_preview(content, "The earlier version is unavailable; showing a document preview.")
    if previous == content:
        return "No text changes."
    if not previous.strip():
        return _document_preview(content)
    if not content.strip():
        preview, more = _text_preview(previous)
        return _text_block("Removed text preview" if more else "Removed text", preview)
    paragraph_delta = _single_paragraph_delta(previous, content)
    if paragraph_delta is not None and paragraph_delta[1].strip():
        return _text_block(*paragraph_delta)
    return _word_level_diff_sections(previous, content)


class HistoryTextBlock(MarkdownFence):
    DEFAULT_CSS = """
    HistoryTextBlock { overflow: hidden hidden; }
    HistoryTextBlock > Label { width: 1fr; height: auto; text-wrap: wrap; }
    """

    @property
    def allow_horizontal_scroll(self) -> bool:
        return False


class HistoryMarkdown(Markdown):
    BLOCKS = {**Markdown.BLOCKS, "fence": HistoryTextBlock, "code_block": HistoryTextBlock}


def _code(value: object) -> str:
    text = " ".join(str(value).split())
    fence = "`" * (max((len(match) for match in re.findall(r"`+", text)), default=0) + 1)
    return f"{fence} {text} {fence}"


def _timestamp(value: object) -> str:
    text = str(value or "Not recorded")
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d at %H:%M:%S %Z").strip()
    except ValueError:
        return text


def _event_time(value: object) -> float:
    try:
        parsed = datetime.fromisoformat(str(value))
        return (parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OverflowError):
        return float("-inf")


def is_model_history(row: dict) -> bool:
    metadata, evidence = row.get("metadata") or {}, row.get("authorship") or {}
    origin = metadata.get("content_origin_actor", metadata.get("actor"))
    return origin == "model" or (origin is None and bool(evidence.get("producing_model_id")))


def _is_verified_version(evidence: dict) -> bool:
    return evidence.get("signature_valid") is True and evidence.get("envelope_valid") is True


def _is_verified_system_version(evidence: dict) -> bool:
    return evidence.get("system_authentication_valid") is True and evidence.get("envelope_valid") is True


def _rejected_model_values(row: dict) -> tuple:
    origin = row.get("origin") or ("model" if row.get("model_id") or row.get("model_run_id") else None)
    verification = "Request and source links verified" if row.get("verified") is True else "Not verified"
    return (origin, row.get("model_id"), row.get("provider"), row.get("runtime"), None, row.get("decision_actor"),
            verification, "Not created", [row.get("proposal_id")], [row.get("base_version_id")])


def _saved_model_values(row: dict) -> tuple:
    evidence = row.get("authorship") or {}
    verification = "Signature and history links verified" if _is_verified_version(evidence) else "Not verified"
    bases = row.get("base_version_ids") or evidence.get("parent_version_ids") or []
    return ("model", evidence.get("producing_model_id"), evidence.get("producing_provider"), evidence.get("producing_runtime"),
            evidence.get("author_principal_id"), evidence.get("decision_maker"), verification, row.get("version_id"),
            row.get("proposal_ids") or [], bases)


def model_history_fields(row: dict, *, rejected: bool = False) -> tuple:
    (origin, model, provider, runtime, author, decision, verification, version,
     proposals, bases) = _rejected_model_values(row) if rejected else _saved_model_values(row)
    def joined(values):
        return ", ".join(str(value) for value in values if value) or "Not recorded"
    return tuple((key, value or "Not recorded") for key, value in (
        ("Origin", ORIGINS.get(origin, "Not recorded")), ("Writing model", model), ("Provider", provider), ("Runtime", runtime),
        ("Author identity", author), ("Decision by", decision), ("Verification", verification), ("Version ID", version),
        ("Proposal ID", joined(proposals)), ("Based on version", joined(bases))))


def render_history_fields(fields, *, formatted: bool = True) -> str:
    if not formatted:
        return "\n".join(f"{key}: {value}" for key, value in fields)
    return "\n".join(f"- **{key}:** " + (str(value) if key == "Verification" else _code(value)) for key, value in fields)


def _verified_rename_paths(row: dict) -> list[PurePosixPath | None]:
    """The original and new labels from an envelope-verified rename record, else unknown."""
    evidence = row.get("authorship") or {}
    recorded = evidence.get("lifecycle") or {}
    if evidence.get("envelope_valid") is not True or not isinstance(recorded, dict) or recorded.get("operation") != "rename":
        recorded = {}
    labels = [value if isinstance(value, str) and value.strip() else None for value in (recorded.get("original_label"), recorded.get("new_label"))]
    return [PurePosixPath(value) if value else None for value in labels]


def _rename_heading(old: PurePosixPath | None, new: PurePosixPath | None) -> str:
    if old and new and old.parent != new.parent:
        return "Moved document" if old.name == new.name else "Renamed and moved document"
    return "Renamed document"


def lifecycle_history_fields(row: dict) -> tuple[str | None, tuple]:
    if (row.get("metadata") or {}).get("operation") != "rename":
        return None, ()
    old, new = _verified_rename_paths(row)
    heading = _rename_heading(old, new)
    def location(path):
        return str(path.parent) if path and str(path.parent) != "." else "Project root" if path else "Not recorded"
    fields = (("Original name", old.name if old else "Not recorded"), ("New name", new.name if new else "Not recorded"),
              ("Original location", location(old)), ("New location", location(new)))
    return heading, fields


def format_rejection(row: dict, *, formatted: bool = True) -> str:
    title = "Rejected draft" if row.get("proposal_type") == "draft" else "Rejected rewrite"
    fields = (("Rejected", _timestamp(row.get("decided_at"))), *model_history_fields(row, rejected=True))
    if not formatted:
        decision_fields = tuple(
            (key, value) for key, value in fields if key not in {"Version ID", "Proposal ID", "Based on version"}
        )
        return "\n".join((f"{title} proposal", "Saved version created: no",
            render_history_fields(decision_fields, formatted=False),
            "The local Document History view has the proposal ID and proposed text."))
    content = str(row.get("proposed_content") or "")
    return "\n".join((f"## {title}", "", render_history_fields(fields), "", "Not applied. No saved version was created.",
        "", _text_block("Proposed text (not saved)", content)))


def format_history(history: list[dict], *, decisions: Sequence[dict] = ()) -> str:
    entries = []
    versions = {row.get("version_id"): row for row in history}
    timeline = [(row.get("created_at"), str(row.get("version_id") or ""), False, row) for row in history]
    timeline.extend((row.get("decided_at"), str(row.get("proposal_id") or ""), True, row) for row in decisions if row.get("status") == "rejected")
    for _, _, rejected, row in sorted(timeline, key=lambda event: (_event_time(event[0]), event[1]), reverse=True):
        entries.append(format_rejection(row) if rejected else _format_version_entry(row, versions))
    return "\n\n".join(entries) or "No saved versions yet."


def format_history_text(history: list[dict], *, decisions: Sequence[dict] = ()) -> str:
    """Local model history with saved version IDs and separate proposal decisions."""
    if history:
        latest_version = history[0].get("version_id") or "Not recorded"
        entries = [f"Saved versions returned: {len(history)}\nLatest saved version ID: {latest_version}"]
    else:
        entries = ["No saved versions yet."]
    rejected = [row for row in decisions if row.get("status") == "rejected"]
    if rejected:
        entries[0] += "\nSaved versions created by rejected proposals: 0"
    for row in history:
        lifecycle_label, lifecycle_fields = lifecycle_history_fields(row)
        lifecycle_text = lifecycle_label + "\n" + render_history_fields(lifecycle_fields, formatted=False) + "\n" if lifecycle_label else ""
        if is_model_history(row):
            entries.append(lifecycle_text + f"{row.get('created_at', '')} | {row.get('version_id', '')}\n" + render_history_fields(model_history_fields(row), formatted=False) + "\n" + str(row.get("content") or ""))
            continue
        metadata = row.get("metadata") or {}
        evidence = row.get("authorship") or {}
        origin = metadata.get("content_origin_actor", metadata.get("actor", "Unknown"))
        model = evidence.get("producing_model_id") or "Unknown"
        author = evidence.get("author_principal_id") or "Unknown"
        decision = evidence.get("decision_maker") or "Unknown"
        verified = evidence.get("signature_valid") is True and evidence.get("envelope_valid") is True
        entries.append(lifecycle_text + f"{row.get('created_at', '')} | {row.get('version_id', '')}\nOrigin: {origin}; Model: {model}\nAuthor: {author}; Decision: {decision}; Verified: {verified}\n{row.get('content', '')}")
    entries.extend(format_rejection(row, formatted=False) for row in rejected)
    return "\n\n".join(entries)


def format_remote_history_text(history: list[dict], *, decisions: Sequence[dict] = ()) -> str:
    """Provide allowed history prose and facts with local version references."""
    entries = [f"Saved versions returned: {len(history)}" if history else "No saved versions yet."]
    rejected = [row for row in decisions if row.get("status") == "rejected"]
    if rejected:
        entries[0] += "\nSaved versions created by rejected proposals: 0"
    for index, row in enumerate(history, start=1):
        metadata, authorship = row.get("metadata") or {}, row.get("authorship") or {}
        origin = "model" if is_model_history(row) else str(metadata.get("content_origin_actor", metadata.get("actor")))
        fields = [f"Saved version {index}", f"Origin: {ORIGINS.get(origin, 'Not recorded')}",
                  f"Verified: {_is_verified_version(authorship) or _is_verified_system_version(authorship)}"]
        timestamp = _event_time(row.get("created_at"))
        if timestamp != float("-inf"):
            fields.append(datetime.fromtimestamp(timestamp, timezone.utc).isoformat())
        model = authorship.get("producing_model_id")
        if isinstance(model, str) and model in MODEL_CATALOG:
            fields.append(f"Writing model: {model}")
        lifecycle_label, _ = lifecycle_history_fields(row)
        if lifecycle_label:
            fields.append(lifecycle_label)
        entries.append("\n".join((*fields, str(row.get("content") or ""))))
    for row in rejected:
        kind = "draft" if row.get("proposal_type") == "draft" else "rewrite"
        entries.append(f"Rejected {kind} proposal. Saved version created: no.")
    return "\n\n".join(entries)


def _format_model_version(label: str, saved: str, lifecycle_fields: tuple, row: dict, content: str) -> str:
    return "\n".join((f"## {label}", "", render_history_fields((("Saved", saved), *lifecycle_fields, *model_history_fields(row))),
        "", content)).rstrip()


def _format_saved_version(label: str, saved: str, lifecycle_fields: tuple, origin: str | None, row: dict, content: str) -> str:
    """A human, imported, system or lifecycle version with its recorded attribution."""
    evidence = row.get("authorship") or {}
    verification = "Not verified"
    if _is_verified_version(evidence):
        verification = "Signature and history links verified"
    elif _is_verified_system_version(evidence):
        verification = "System authentication and history links verified"
    return "\n".join((
        f"## {label}", "",
        f"- **Saved:** {_code(saved)}",
        *((render_history_fields(lifecycle_fields),) if lifecycle_fields else ()),
        f"- **Origin:** {_code(ORIGINS.get(origin, origin or 'Not recorded'))}",
        f"- **Writing model:** {_code(evidence.get('producing_model_id') or 'Not recorded')}",
        f"- **Author identity:** {_code(evidence.get('author_principal_id') or 'Not recorded')}",
        f"- **Approved by:** {_code(evidence.get('decision_maker') or 'Not recorded')}",
        f"- **Verification:** {verification}",
        f"- **Version ID:** {_code(row.get('version_id') or 'Not recorded')}",
        "", content,
    )).rstrip()


def _format_version_entry(row: dict, versions: dict[str, dict]) -> str:
    metadata = row.get("metadata") or {}
    origin = metadata.get("content_origin_actor", metadata.get("actor"))
    if not isinstance(origin, str):
        origin = None
    model_history = is_model_history(row)
    lifecycle_label, lifecycle_fields = lifecycle_history_fields(row)
    label = lifecycle_label or ("Model-assisted writing" if model_history else ORIGINS.get(origin, "Saved version"))
    saved = _timestamp(row.get("created_at"))
    content = history_change_text(row, versions)
    if content == "No text changes.":
        content = ""
    if model_history:
        return _format_model_version(label, saved, lifecycle_fields, row, content)
    return _format_saved_version(label, saved, lifecycle_fields, origin, row, content)
