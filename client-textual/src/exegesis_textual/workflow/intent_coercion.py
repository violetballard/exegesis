"""Pure notebook prompt heuristics: Markdown sections, request intent, and tool-call coercion.

These functions read only the prompt text, the open document text, or a tool call's
arguments. They hold no pane, app, or chat state, so the notebook, the provider prompt
builder, and shell action dispatch all resolve headings and intents the same way.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace

from exegesis_textual.actions.registry import CONFIRMATION_ONLY_ARGUMENTS, ToolCallRequest

EXCERPT_INTENT_TERMS = (
    "excerpt",
    "quote",
    "quoted",
    "passage",
    "snippet",
    "selection",
    "selected text",
    "highlight",
    "highlighted",
)
SAFE_TRANSCRIPT_FILE_ACTION_TERMS = (
    "close",
    "close tab",
    "delete",
    "delete forever",
    "move to trash",
    "permanently delete",
    "remove",
    "rename",
    "restore",
    "trash",
    "update item",
)
SEARCH_INTENT_TERMS = (
    "find",
    "search",
    "look for",
    "locate",
    "reference",
    "references",
    "mention",
    "mentions",
    "snippet",
    "snippets",
)
_FILE_REQUEST_PREFIX = r"^\s*(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
_QUOTED_FILE = r'''(?:"([^"\r\n]+)"|'([^'\r\n]+)'|“([^”\r\n]+)”|`([^`\r\n]+)`)'''
_EXPLICIT_FILE_RENAME_RE = re.compile(
    _FILE_REQUEST_PREFIX + rf"rename\s+{_QUOTED_FILE}\s+to\s+{_QUOTED_FILE}", re.IGNORECASE,
)
_UNQUOTED_MARKDOWN_PATH = r'''(?:[^\s"'`“”/]+/)+[^\s"'`“”/]+\.md'''
_EXPLICIT_FILE_UPDATE_RE = re.compile(
    _FILE_REQUEST_PREFIX
    + rf"(?:move\s+and\s+rename|rename\s+and\s+move|move|rename)\s+(?P<source>{_QUOTED_FILE}|{_UNQUOTED_MARKDOWN_PATH})"
    rf"\s+to\s+(?P<destination>{_QUOTED_FILE}|{_UNQUOTED_MARKDOWN_PATH})\s*[.!?]?\s*$",
    re.IGNORECASE,
)
_TRASH_LOCATION = (
    r"(?:(?:the\s+)?(?:project\s+)?|(?:this|the|our|my)\s+project[’']s\s+)"
    r"(?:trash|recycle\s+bin)"
)
_MOVE_TO_TRASH_DESTINATION = (
    rf"\s+(?:to|into)\s+{_TRASH_LOCATION}(?:\s+again)?"
    r"(?:\s+so\s+(?:it|they)\s+can\s+be\s+(?:recovered|restored)\s+later)?\s*$"
)
_RESTORE_FILE_VERB = r"(?:restore|recover|put\s+back|bring\s+back)\b"
_RESTORE_FROM_TRASH_RE = re.compile(rf"\b(?:from|out\s+of)\s+{_TRASH_LOCATION}\b", re.IGNORECASE)
_RESTORE_TRASHED_ITEM_RE = re.compile(
    _FILE_REQUEST_PREFIX + _RESTORE_FILE_VERB + r"\s+(?:(?:the|a|this|that|my)\s+)?(?:trashed|deleted)\s+",
    re.IGNORECASE,
)
_PERMANENT_DELETE_VERB = r"(?:permanently\s+delete|permanent\s+delete|delete\s+forever|purge)\b"
_DELETE_FILE_VERB = r"(?:delete|remove|trash)\b"
_MOVE_FILE_VERB = r"(?:(?:request\s+)?mov(?:e|ing)|send|put)\b"
_DRAFT_REQUEST_PREFIX = _FILE_REQUEST_PREFIX + r"(?:(?:i[’']d\s+like|i\s+would\s+like)\s+you\s+to\s+)?"
_WRITE_EXISTING_EDITS_RE = re.compile(
    _DRAFT_REQUEST_PREFIX + r"write\s+(?:(?:the|my|these)\s+)?"
    r"(?:(?:(?:pending|unsaved|existing|current)\s+)?(?:changes|edits)"
    r"|(?:current|open|active|existing)\s+(?:document|file|draft|memo))\b[^\r\n]*?\bto\s+disk\b",
    re.IGNORECASE,
)
_DRAFT_INTENT_RE = re.compile(
    _DRAFT_REQUEST_PREFIX + r"(?:write|draft|compose|generate)\b",
    re.IGNORECASE,
)
_DRAFT_ABSTRACT_PROPOSAL_RE = re.compile(
    _DRAFT_REQUEST_PREFIX + r"propose\s+(?:(?:writing|drafting)\s+)?(?:(?:an|the|a\s+new)\s+)?abstract\b",
    re.IGNORECASE,
)
_DRAFT_TEXT_OBJECT_RE = re.compile(
    r"\b(?:abstract|body|conclusion|draft|finding|findings|introduction|paragraph|passage|section|sentence)\b",
    re.IGNORECASE,
)
_DRAFT_ADD_CREATE_RE = re.compile(r"^\s*(?:please\s+)?(?:add|create)\b", re.IGNORECASE)
_ADD_DESTINATION_RE = re.compile(
    _FILE_REQUEST_PREFIX + r"add\s+[^\r\n]*?\b(?:"
    r"(?:to|into)\s+(?P<basket>(?:(?:my|the|our|this)\s+)?(?:context\s+)?basket\b)?"
    r"|as\s+(?:an?\s+)?(?P<excerpt>(?:(?:source|context|basket)\s+)?excerpt\b))",
    re.IGNORECASE,
)
_DRAFT_CURSOR_RE = re.compile(
    r"\b(?:at|where)\s+(?:(?:my|the)\s+)?(?:current\s+)?(?:cursor|insertion\s+point)\b",
    re.IGNORECASE,
)
_DRAFT_OPEN_DOCUMENT_RE = re.compile(
    r"\b(?:into|in)\s+the\s+(?:current|open|active)\s+(?:draft|document)\b", re.IGNORECASE,
)
_DRAFT_NAMED_HEADING_RE = re.compile(
    r"\b(?:under|below|after)\s+(?:the\s+)?(?P<heading>[^,.;!?\r\n]+?)\s+(?:heading|section)\b",
    re.IGNORECASE,
)
_DRAFT_PROPOSAL_RE = re.compile(r"\b(?:i\s+would\s+like|i[’']d\s+like|propose)\b", re.IGNORECASE)
_DRAFT_FILE_CREATION_RE = re.compile(
    _DRAFT_REQUEST_PREFIX
    + r"(?:create|add)\s+(?:(?:a|an|one)\s+)?(?:new\s+)?"
      r"(?:(?:blank|empty)\s+draft\b|draft\s+(?:document|file)\b|draft\s+(?:named|called|titled)\b)",
    re.IGNORECASE,
)
_OTHER_DOCUMENT_CREATION_RE = re.compile(
    _DRAFT_REQUEST_PREFIX + r"(?:create|add|write|draft|compose|generate)\s+(?:a|an|one)\s+(?:new\s+)?(?:(?:blank|empty)\s+)?"
    r"(?:memo|summary|transcript|literature)(?:\s+(?:document|file))?\b",
    re.IGNORECASE,
)
_SAVE_SUMMARY_LENGTH_RE = re.compile(
    _DRAFT_REQUEST_PREFIX + r"(?:save|write|generate|create|produce)\s+(?:a\s+)?(?P<length>short|medium|long)\s+summary\b",
    re.IGNORECASE,
)
_OPEN_SEARCH_RESULT_RE = re.compile(
    r"\bopen\b[^\r\n]*\b(?:search results?|verified (?:search )?occurrence)\b"
    r"|\bopen_search_result\b|\b(?:highlight|select)\s+(?:the\s+)?(?:match(?:ed\b|\b)|(?:verified\s+)?occurrence)\b",
    re.IGNORECASE,
)
_REWRITE_VERB_RE = re.compile(
    r"\b(?:shorten|tighten|condense|revise|rewrite|edit|polish|clarify|simplify|expand)\b",
    re.IGNORECASE,
)
_REWRITE_MAKE_RE = re.compile(
    r"\bmake\s+(?:it|this|that|the\s+(?:(?:(?:current|selected|highlighted)\s+)?"
    r"(?:selection|excerpt|passage|text)|(?:selected|highlighted)\s+(?:abstract|paragraph|sentence|section)))\b.*"
    r"\b(?:shorter|longer|clearer|stronger|tighter|more|less|concise|specific|polished|academic|readable)\b",
    re.IGNORECASE,
)
_REWRITE_VERSION_RE = re.compile(
    r"\b(?:more\s+concise|shorter|clearer|longer)\s+version\s+(?:of|for)\s+"
    r"(?:(?:the|this|my)\s+)?(?:selected|highlighted)\s+"
    r"(?:text|abstract|paragraph|sentence|section|passage|excerpt)\b",
    re.IGNORECASE,
)
_REWRITE_SELECTION_REFERENCE_RE = re.compile(
    r"\b(?:(?:selected|highlighted)\s+(?:text|passage|paragraph|sentence|excerpt)|text\s+i\s+(?:selected|highlighted))\b",
    re.IGNORECASE,
)
_REWRITE_PROPOSAL_RE = re.compile(r"\b(?:document\s+)?(?:edit|change)\s+proposal\b", re.IGNORECASE)
_GENERAL_QUESTION_RE = re.compile(
    r"^\s*(?:how\s+(?:do|should|can)\s+i|what\s+(?:is|are)|why\b|where\b|when\b|who\b|explain\b|tell\s+me\s+about\b)",
    re.IGNORECASE,
)
_HEADING_LINE_RE = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<title>.+?)\s*$")
_DRAFT_HEADING_ALIASES = {
    "abstract": ("abstract",),
    "introduction": ("introduction", "intro"),
    "background": ("background",),
    "methods": ("methods", "methodology", "method"),
    "methodology": ("methodology", "methods", "method"),
    "findings": ("findings", "finding", "results", "result"),
    "results": ("results", "result", "findings", "finding"),
    "discussion": ("discussion",),
    "conclusion": ("conclusion", "concluding"),
    "references": ("references", "reference", "bibliography"),
}


@dataclass(frozen=True)
class DirectAppCommand:
    action_id: str
    payload: dict[str, object]


def normalized_prompt_match_text(value: str) -> str:
    """Casefold ``value`` and collapse every run of non-letter, non-mark, non-digit characters to one space.

    Letters, combining marks and digits of every script are kept, so Cyrillic, CJK or
    accented headings keep their identity instead of normalising to their digits or to
    nothing.
    """
    folded = unicodedata.normalize("NFKC", value.casefold())
    kept = "".join(char if unicodedata.category(char)[0] in "LMN" else " " for char in folded)
    return " ".join(kept.split())


def prompt_contains_phrase(prompt_text: str, phrase: str) -> bool:
    normalized_phrase = normalized_prompt_match_text(phrase)
    if not normalized_phrase:
        return False
    return bool(re.search(rf"(?:^|\s){re.escape(normalized_phrase)}(?:\s|$)", prompt_text))


def document_headings(document_text: str) -> tuple[str, ...]:
    headings: list[str] = []
    for line in document_text.splitlines():
        match = _HEADING_LINE_RE.match(line.strip())
        if not match:
            continue
        title = match.group("title").strip().strip("*_`").rstrip(":").strip()
        if title:
            headings.append(title)
    return tuple(headings)


def _exact_heading_label(value: str) -> str:
    label = unicodedata.normalize("NFKC", value).strip().lstrip("#").strip()
    label = label.strip("*_`").strip().rstrip(":").strip()
    return " ".join(label.casefold().split())


def document_section_body_range(document_text: str, heading: str) -> tuple[int, int] | None:
    """Return the body range under the Markdown heading matching ``heading``, or None.

    A heading whose label equals ``heading`` after casefolding (and stripping Markdown
    emphasis and a trailing colon) wins, first occurrence first. Otherwise labels compare
    after punctuation-insensitive normalisation, but only when that names one distinct
    heading label: if two different headings normalise alike, the target is ambiguous and
    None is returned rather than guessing a section.
    """
    exact_target = _exact_heading_label(heading)
    normalized_target = normalized_prompt_match_text(heading)
    if not exact_target and not normalized_target:
        return None
    lines = document_text.splitlines(keepends=True)
    heading_lines: list[tuple[int, str]] = []
    line_starts: list[int] = []
    offset = 0
    for index, line in enumerate(lines):
        line_starts.append(offset)
        match = _HEADING_LINE_RE.match(line.strip())
        if match is not None:
            heading_lines.append((index, match.group("title")))
        offset += len(line)

    def body_range(position: int) -> tuple[int, int]:
        index = heading_lines[position][0]
        section_start = line_starts[index] + len(lines[index])
        if position + 1 < len(heading_lines):
            return (section_start, line_starts[heading_lines[position + 1][0]])
        return (section_start, len(document_text))

    for position, (_index, title) in enumerate(heading_lines):
        if exact_target and _exact_heading_label(title) == exact_target:
            return body_range(position)
    if not normalized_target:
        return None
    matches = [
        position
        for position, (_index, title) in enumerate(heading_lines)
        if normalized_prompt_match_text(title) == normalized_target
    ]
    if not matches:
        return None
    if len({_exact_heading_label(heading_lines[position][1]) for position in matches}) > 1:
        return None
    return body_range(matches[0])


def prompt_targets_draft_cursor(prompt: str) -> bool:
    return bool(_DRAFT_CURSOR_RE.search(prompt))


def explicit_draft_heading(prompt: str) -> str:
    match = _DRAFT_NAMED_HEADING_RE.search(prompt)
    return match["heading"].strip(" \t\"'‘’“”`") if match else ""


def draft_heading_from_prompt(prompt: str, document_text: str) -> str | None:
    """Return a named heading, preferring a stated insertion location over other mentions."""
    if heading := explicit_draft_heading(prompt):
        return heading if document_section_body_range(document_text, heading) is not None else None
    headings = document_headings(document_text)
    if not headings:
        return None
    prompt_text = normalized_prompt_match_text(prompt)
    for heading in sorted(headings, key=lambda value: len(value), reverse=True):
        heading_key = normalized_prompt_match_text(heading)
        if not heading_key:
            continue
        variants = _DRAFT_HEADING_ALIASES.get(heading_key, (heading_key,))
        if any(prompt_contains_phrase(prompt_text, variant) for variant in variants):
            return heading
    return None


def looks_like_file_operation_question(prompt: str) -> bool:
    normalized = prompt.strip().casefold()
    return normalized.startswith(("how do i ", "how can i ", "what happens", "why "))


def looks_like_general_instruction_question(prompt: str) -> bool:
    return bool(_GENERAL_QUESTION_RE.search(prompt.strip()))


def prompt_adds_to_basket_or_excerpt(prompt: str) -> bool:
    add_destination = _ADD_DESTINATION_RE.match(prompt)
    return bool(add_destination and (add_destination.group("basket") or add_destination.group("excerpt")))


def prompt_requests_selection_rewrite(prompt: str) -> bool:
    normalized = prompt.strip()
    return bool(
        _REWRITE_VERB_RE.search(normalized)
        or _REWRITE_MAKE_RE.search(normalized)
        or _REWRITE_VERSION_RE.search(normalized)
        or (_REWRITE_SELECTION_REFERENCE_RE.search(normalized) and _REWRITE_PROPOSAL_RE.search(normalized))
    )


def prompt_requests_document_creation(prompt: str) -> bool:
    return bool(_DRAFT_FILE_CREATION_RE.match(prompt) or _OTHER_DOCUMENT_CREATION_RE.match(prompt))


def prompt_requests_active_document_draft(prompt: str) -> bool:
    normalized = prompt.strip()
    if prompt_requests_document_creation(normalized) or _WRITE_EXISTING_EDITS_RE.match(normalized):
        return False
    if _DRAFT_INTENT_RE.search(normalized):
        return True
    if _DRAFT_ABSTRACT_PROPOSAL_RE.match(normalized) and not prompt_requests_selection_rewrite(normalized):
        return True
    return bool(_DRAFT_TEXT_OBJECT_RE.search(normalized) and (
        _DRAFT_ADD_CREATE_RE.search(normalized)
        or (_DRAFT_CURSOR_RE.search(normalized) and _DRAFT_PROPOSAL_RE.search(normalized))
    ))


def user_prompt_requests_excerpt(prompt: str) -> bool:
    normalized = prompt.casefold()
    return any(term in normalized for term in EXCERPT_INTENT_TERMS)


def user_prompt_requests_safe_transcript_file_action(prompt: str) -> bool:
    normalized = prompt.casefold()
    return any(term in normalized for term in SAFE_TRANSCRIPT_FILE_ACTION_TERMS)


def user_prompt_requests_search(prompt: str) -> bool:
    normalized = prompt.casefold()
    return any(term in normalized for term in SEARCH_INTENT_TERMS)


def user_prompt_requests_restore(prompt: str) -> bool:
    return bool(_RESTORE_TRASHED_ITEM_RE.match(prompt) or (
        re.match(_FILE_REQUEST_PREFIX + _RESTORE_FILE_VERB, prompt, re.IGNORECASE)
        and _RESTORE_FROM_TRASH_RE.search(prompt)
    ))


def user_prompt_requests_permanent_delete(prompt: str) -> bool:
    return bool(re.match(_FILE_REQUEST_PREFIX + _PERMANENT_DELETE_VERB, prompt, re.IGNORECASE))


def user_prompt_requests_delete_to_trash(prompt: str) -> bool:
    if user_prompt_requests_permanent_delete(prompt):
        return False
    if re.match(_FILE_REQUEST_PREFIX + _DELETE_FILE_VERB, prompt, re.IGNORECASE):
        return True
    return bool(re.match(_FILE_REQUEST_PREFIX + _MOVE_FILE_VERB, prompt, re.IGNORECASE)
                and re.search(_MOVE_TO_TRASH_DESTINATION, prompt.strip().rstrip(".!?"), re.IGNORECASE))


def direct_file_operation_target(prompt: str, operation: str) -> str:
    target = prompt.strip().strip(" \t\r\n.!?")
    target = re.sub(_FILE_REQUEST_PREFIX, "", target, flags=re.IGNORECASE)
    from_trash = rf"\s+(?:from|out\s+of)\s+{_TRASH_LOCATION}\s*$"
    if operation == "restore":
        target = re.sub(rf"^{_RESTORE_FILE_VERB}\s*", "", target, flags=re.IGNORECASE)
        target = re.sub(from_trash, "", target, flags=re.IGNORECASE)
        target = re.sub(r"^(?:(?:the|a|this|that|my)\s+)?(?:trashed|deleted)\s+", "", target, flags=re.IGNORECASE)
    elif operation == "permanent_delete":
        target = re.sub(rf"^{_PERMANENT_DELETE_VERB}\s*", "", target, flags=re.IGNORECASE)
        target = re.sub(r"^only\s+", "", target, flags=re.IGNORECASE)
        target = re.sub(from_trash, "", target, flags=re.IGNORECASE)
    else:
        target = re.sub(_MOVE_TO_TRASH_DESTINATION, "", target, flags=re.IGNORECASE)
        target = re.sub(rf"^(?:{_DELETE_FILE_VERB}|{_MOVE_FILE_VERB})\s*", "", target, flags=re.IGNORECASE)
        target = re.sub(r"\s+from\s+(the\s+)?project\s*$", "", target, flags=re.IGNORECASE)
    referential_memo = bool(re.match(r"^\s*that\s+same\s+", target, flags=re.IGNORECASE))
    target = re.sub(r"^\s*that\s+same\s+", "", target, flags=re.IGNORECASE)
    target = re.sub(
        r"^\s*(?:(?:the|this|that|my)\s+)?(?:selected\s+)?(document|file|item|memo)\s+(?:named\s+|called\s+)?",
        "", target, flags=re.IGNORECASE,
    )
    if referential_memo:
        target = re.sub(r"\s+memo\s*$", "", target, flags=re.IGNORECASE)
    target = target.strip(" \t\r\n\"'`")
    if target.casefold() in {"", "it", "this", "that", "current", "selected"}:
        return ""
    return target


def direct_app_command_from_prompt(prompt: str) -> DirectAppCommand | None:
    text = prompt.strip()
    if not text or looks_like_file_operation_question(text):
        return None
    if user_prompt_requests_permanent_delete(text):
        target = direct_file_operation_target(text, "permanent_delete")
        return DirectAppCommand("permanently_delete_trash_item", {"trash_item": target} if target else {})
    if user_prompt_requests_restore(text):
        target = direct_file_operation_target(text, "restore")
        return DirectAppCommand("restore_trash_item", {"trash_item": target} if target else {})
    if user_prompt_requests_delete_to_trash(text):
        target = direct_file_operation_target(text, "delete")
        return DirectAppCommand("move_document_to_trash", {"document": target} if target else {})
    return None


def sanitize_unconfirmed_tool_arguments(arguments: dict[str, object]) -> dict[str, object]:
    return {
        key: value
        for key, value in arguments.items()
        if not str(key).startswith("_")
        and key not in CONFIRMATION_ONLY_ARGUMENTS
    }


def tool_payload_requests_excerpt(arguments: dict[str, object]) -> bool:
    if any(
        arguments.get(key) not in (None, "")
        for key in (
            "excerpt",
            "selected_text",
            "selection",
            "text",
            "snippet",
            "quote",
            "passage",
            "source_excerpt",
            "start",
            "end",
        )
    ):
        return True
    raw_range = arguments.get("match_range") or arguments.get("range")
    return isinstance(raw_range, (list, tuple)) and len(raw_range) >= 2


def _explicit_file_update_arguments(prompt: str) -> dict[str, object] | None:
    if match := _EXPLICIT_FILE_UPDATE_RE.match(prompt):
        source = match["source"].strip("\"'“”\x60")
        destination = match["destination"].strip("\"'“”\x60")
        folder, _, title = destination.rpartition("/")
        category, separator, _ = source.partition("/")
        if separator and category and folder.split("/", 1)[0].casefold() == category.casefold() and title.lower().endswith(".md"):
            return {"document": source, "title": title, "folder": folder if "/" in folder else ""}
    return None


def coerce_tool_call_from_prompt(prompt: str, tool_call: ToolCallRequest) -> ToolCallRequest:
    """Correct a model tool call toward what the latest user prompt explicitly asked for."""
    sanitized = sanitize_unconfirmed_tool_arguments(tool_call.arguments)
    if sanitized != tool_call.arguments:
        tool_call = replace(tool_call, arguments=sanitized)
    if tool_call.action_id == "compact_chat" and not re.search(r"\bcompact\w*\b", prompt, re.IGNORECASE) and re.match(
        r"^\s*(?:please\s+)?(?:start|open|create)\s+(?:a\s+)?(?:new|fresh|blank)\s+"
        r"(?:(?:new|fresh|blank|notebook)\s+)*chat\b",
        prompt, re.IGNORECASE,
    ):
        return replace(tool_call, tool_name="start_new_chat_from_compaction", arguments={})
    if (
        tool_call.action_id == "open_document" and _OPEN_SEARCH_RESULT_RE.search(prompt)
        and not looks_like_general_instruction_question(prompt)
    ):
        return replace(
            tool_call, tool_name="open_search_result",
            arguments={"document_slug": tool_call.arguments.get("document", "")},
        )
    if tool_call.action_id == "save_summary" and (summary := _SAVE_SUMMARY_LENGTH_RE.match(prompt)):
        return replace(tool_call, arguments={**tool_call.arguments, "length": summary["length"].lower()})
    if tool_call.action_id == "search_documents" and re.search(
        r"\b(?:exact|literal)\s+(?:word|phrase|term|match(?:es)?)\b", prompt, re.IGNORECASE
    ):
        tool_call = replace(tool_call, arguments={**tool_call.arguments, "exact_only": True})
    if tool_call.action_id == "update_selected_project_item":
        if update := _explicit_file_update_arguments(prompt):
            return replace(tool_call, arguments=update)
        rename = _EXPLICIT_FILE_RENAME_RE.match(prompt)
        if rename:
            document, title = (value for value in rename.groups() if value is not None)
            arguments = {**tool_call.arguments, "document": document, "title": title}
            arguments.pop("duplicate_action", None)
            arguments.pop("duplicate_title", None)
            return replace(tool_call, arguments=arguments)
    if tool_call.action_id == "draft_into_document":
        at_cursor = prompt_targets_draft_cursor(prompt)
        heading = explicit_draft_heading(prompt)
        if at_cursor or heading or _DRAFT_OPEN_DOCUMENT_RE.search(prompt):
            arguments = {**tool_call.arguments, "instruction": prompt}
            if at_cursor:
                arguments.pop("insert_after_heading", None)
                arguments.pop("after_heading", None)
            elif heading:
                arguments["insert_after_heading"] = heading
                arguments.pop("after_heading", None)
            return replace(tool_call, arguments=arguments)
    if tool_call.action_id == "rewrite_selection" and _REWRITE_SELECTION_REFERENCE_RE.search(prompt):
        return replace(tool_call, arguments={"instruction": prompt})
    tool_call = coerce_trash_tool_call_from_prompt(prompt, tool_call)
    return coerce_basket_tool_call_from_prompt(prompt, tool_call)


def coerce_trash_tool_call_from_prompt(prompt: str, tool_call: ToolCallRequest) -> ToolCallRequest:
    if tool_call.action_id == "permanently_delete_trash_item" and user_prompt_requests_restore(prompt):
        return replace(tool_call, tool_name="restore_trash_item")
    if tool_call.action_id == "restore_trash_item" and user_prompt_requests_permanent_delete(prompt):
        return replace(tool_call, tool_name="permanently_delete_trash_item")
    if tool_call.action_id in {"restore_trash_item", "permanently_delete_trash_item"} and user_prompt_requests_delete_to_trash(prompt):
        return replace(tool_call, tool_name="move_document_to_trash")
    return tool_call


def coerce_basket_tool_call_from_prompt(prompt: str, tool_call: ToolCallRequest) -> ToolCallRequest:
    if tool_call.action_id != "add_document_to_basket":
        return tool_call
    if tool_payload_requests_excerpt(tool_call.arguments):
        return replace(tool_call, tool_name="add_excerpt_to_basket")
    if user_prompt_requests_excerpt(prompt):
        return replace(tool_call, tool_name="add_excerpt_to_basket")
    return tool_call
