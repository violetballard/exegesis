"""Notebook data records: chat state, history entries, request targets and generation provenance.

These are plain dataclasses and pure helpers with no Textual widget dependency.
The notebook codec in ``services/notebook_state.py`` serializes history entries by
class name, so the class names here are part of the encrypted project metadata format.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from uuid import uuid4

from exegesis_textual.services.model_settings import DEFAULT_CONTEXT_WINDOW_TOKENS
from exegesis_textual.workflow.mistral_chat import ChatMessage, ShellChatContext

PRIMARY_CHAT_SLUG = "chat-main"
# The primary chat cannot be renamed, so its name is fixed copy wherever it is shown.
PRIMARY_CHAT_TITLE = "Main Chat"
# The title earlier builds saved for the primary chat; a restored notebook shows it as PRIMARY_CHAT_TITLE.
LEGACY_PRIMARY_CHAT_TITLE = "Main chat"
TERMINAL_CONTEXT_WINDOW_TOKENS = DEFAULT_CONTEXT_WINDOW_TOKENS
REWRITE_CARD_TEXT_LIMIT = 1_200
EMPTY_CONTEXT_USAGE_TEXT = f"0% context used (~0 / {TERMINAL_CONTEXT_WINDOW_TOKENS:,} tokens)"


@dataclass(frozen=True)
class SearchResultMatch:
    snippet: str
    match_range: tuple[int, int]
    excerpt_range: tuple[int, int] | None = None


@dataclass(frozen=True)
class SearchResultItem:
    document_slug: str
    title: str
    document_type: str
    snippet: str
    token_count: int
    location: str
    match_range: tuple[int, int] | None = None
    matches: tuple[SearchResultMatch, ...] = ()
    source_version_id: str = ""
    match_kind: str = ""

    def match_count(self) -> int:
        return len(self.matches) or (1 if self.match_range is not None else 0)

    def match_at(self, index: int) -> SearchResultMatch | None:
        if self.matches:
            return self.matches[index % len(self.matches)]
        if self.match_range is None:
            return None
        return SearchResultMatch(snippet=self.snippet, match_range=self.match_range)


@dataclass
class HistoryTextEntry:
    role: str
    content: str
    streaming: bool = False
    visible: bool = True


@dataclass(frozen=True)
class HistoryStatusEntry:
    content: str
    error_title: str = ""


@dataclass
class HistoryReasoningEntry:
    content: str
    streaming: bool = False
    revealed: bool = False
    visible: bool = True
    interrupted: bool = False


@dataclass
class HistoryRestoredConversationEntry:
    title: str
    location: str
    content: str
    revealed: bool = False


@dataclass
class HistoryPromotionEntry:
    candidate_id: str
    details: dict[str, object]
    decision: str = "pending"
    revealed: bool = False
    interaction_completed: bool = False


def _display_chat_role(role: str) -> str:
    return "Exegesis" if role == "assistant" else role.capitalize()


def _display_document_type(document_type: str) -> str:
    normalized = " ".join(document_type.replace("_", " ").replace("-", " ").split())
    return normalized.title() if normalized else "Document"


@dataclass
class HistorySearchEntry:
    query: str
    results: list[SearchResultItem]
    selected_match_indices: dict[str, int] = field(default_factory=dict)
    reference_scope: str = ""

    def result_reference(self, ordinal: int) -> str:
        return f"result-{self.reference_scope}-{ordinal}" if self.reference_scope else ""

    def result_groups(self):
        groups = (
            ("Term matches", "term"),
            ("Related results", "related"),
            ("Saved results", ""),
        )
        indexed = list(enumerate(self.results, start=1))
        for label, kind in groups:
            rows = [(index, result) for index, result in indexed if result.match_kind == kind]
            if rows:
                yield label, rows

    def resolve_result(self, document: str, requested_range: tuple[int, int] | None):
        target = document.strip().casefold()
        if not target:
            return None
        if re.fullmatch(r"result-[a-f0-9]{32}-[1-9][0-9]*", target):
            candidates = [result for ordinal, result in enumerate(self.results, start=1)
                          if target == self.result_reference(ordinal)]
        else:
            candidates = [r for r in self.results if target in (r.document_slug.casefold(), r.title.casefold(), r.location.casefold())]
        if len(candidates) != 1:
            return None
        result = candidates[0]
        selected = self.selected_match_indices.get(result.document_slug, 0)
        match = result.match_at(selected)
        if requested_range is not None:
            match = next((candidate for i in range(result.match_count())
                          if (candidate := result.match_at(i)) and tuple(candidate.match_range) == requested_range), match)
        return result, tuple(match.match_range) if match is not None else None


@dataclass(frozen=True)
class HistoryRewriteEntry:
    patch_id: str
    document_title: str
    instruction_text: str
    source_chat_slug: str
    original_text: str
    proposed_text: str
    document_slug: str = ""
    target_range: tuple[int, int] | None = None
    block_insert: bool = False


@dataclass(frozen=True)
class HistoryCompactionEntry:
    transcript_title: str
    transcript_location: str
    source_chat_slug: str
    source_entry_count: int
    original_tokens: int
    compacted_tokens: int
    compression_ratio: float
    automatic: bool


@dataclass(frozen=True)
class HistoryCompactionPromptEntry:
    used_tokens: int
    token_capacity: int
    reason: str


def _format_context_usage(used_tokens: int, token_capacity: int) -> str:
    if token_capacity <= 0:
        return f"context used (~{used_tokens:,} tokens / unknown limit)"
    percentage = (used_tokens / token_capacity) * 100
    if used_tokens == 0:
        percentage_text = "0%"
    elif percentage < 1:
        percentage_text = f"{percentage:.2f}%"
    elif percentage < 10:
        percentage_text = f"{percentage:.1f}%"
    else:
        percentage_text = f"{percentage:.0f}%"
    return f"{percentage_text} context used (~{used_tokens:,} / {token_capacity:,} tokens)"


@dataclass(frozen=True)
class HistoryActionRequestEntry:
    action_id: str
    label: str
    message: str
    payload: dict[str, object] = field(default_factory=dict)
    conversation_turn_id: str | None = None
    options: tuple[dict[str, object], ...] = field(default_factory=tuple)
    input_name: str | None = None
    input_placeholder: str = ""
    request_id: str = field(default_factory=lambda: f"action-request-{uuid4().hex}")
    tool_result_index: int | None = None
    # Who asked: a model tool call, or a draft or rewrite the person typed into the Notebook (user_ui).
    source: str = "model_tool"


@dataclass(frozen=True)
class HistoryActionResultEntry:
    action_id: str
    label: str
    status: str
    message: str
    data: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelProposalApproval:
    """The source and affirmative channel from a confirmed Notebook action."""

    source: str
    confirmation_source: str


@dataclass(frozen=True)
class RewriteRequestTarget:
    document_slug: str
    document_title: str
    target_range: tuple[int, int]
    original_text: str
    block_insert: bool = False
    document_content: str | None = None
    document_version_id: str | None = None
    project_id: str | None = None
    document_id: str | None = None
    approval: ModelProposalApproval | None = None


@dataclass(frozen=True)
class DraftRequestTarget:
    project_id: str | None
    document_id: str
    document_slug: str
    document_content: str
    document_version_id: str | None
    target_range: tuple[int, int]
    approval: ModelProposalApproval | None = None


@dataclass(frozen=True)
class DraftGenerationProvenance:
    """Identity of the live model request that produced a draft proposal.

    Generation happens here, in the client, so the engine cannot rediscover
    which model ran, which instruction it answered, or which project context it
    was given. These links travel with the generated text across the engine
    seam so the proposal can be stored as model output rather than as an
    unattributed human draft.
    """

    chat_slug: str
    request_id: int
    instruction_text: str
    provider: str = ""
    configured_model_id: str = ""
    producing_model_id: str = ""
    response_id: str = ""
    context_digest: str = ""
    context_summary: str = ""
    instruction_message_id: str = ""

    def engine_payload(self) -> dict[str, str]:
        payload = {
            "chat_slug": self.chat_slug,
            "request_id": str(self.request_id),
            "instruction_text": self.instruction_text,
            "provider": self.provider,
            "configured_model_id": self.configured_model_id,
            "producing_model_id": self.producing_model_id,
            "response_id": self.response_id,
            "context_digest": self.context_digest,
            "context_summary": self.context_summary,
            "instruction_message_id": self.instruction_message_id,
            "session_id": f"sessions/{self.chat_slug}.md" if self.instruction_message_id else "",
            "runtime": ("openai-compatible-loopback" if self.provider == "local_openai" else "provider-api") if self.provider else "",
            "model_source": ("byom" if self.provider == "local_openai" else "byok") if self.provider else "",
        }
        return {key: value for key, value in payload.items() if value}


PROVIDER_MODEL_KEYS = ("model", "model_id", "modelVersion", "model_version")
PROVIDER_RESPONSE_ID_KEYS = ("id", "response_id", "responseId")


def provider_response_field(content: object, keys: tuple[str, ...]) -> str:
    """Read one identity field out of a raw provider response payload."""
    if not isinstance(content, dict):
        return ""
    for key in keys:
        value = content.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def generation_context_digest(context: ShellChatContext) -> str:
    """Fingerprint the exact context sent to the model, without copying it."""
    insert_at = context.visible_draft_insert_at()
    material = json.dumps(
        [
            context.project_name,
            context.document_title,
            context.document_type,
            context.document_content,
            context.confidentiality_mode,
            context.basket_context,
            context.selected_text,
            context.selection_start,
            context.selection_end,
            *([insert_at] if insert_at is not None else []),
        ],
        sort_keys=True,
    )
    return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def generation_context_summary(context: ShellChatContext) -> str:
    """Describe the generation context by shape, never by content."""
    return (
        f"document={context.document_title}; type={context.document_type}; "
        f"confidentiality={context.confidentiality_mode}; "
        f"basket={'present' if context.basket_context.strip() else 'empty'}; "
        f"selection={'present' if context.selected_text.strip() else 'none'}"
    )


@dataclass
class WorkflowChat:
    slug: str
    title: str
    summary: str
    context_available: str
    status_note: str
    messages: list[ChatMessage] = field(default_factory=list)
    history_entries: list[object] = field(default_factory=list)
    closable: bool = True
    generating: bool = False
    active_request_id: int | None = None
    active_request_mode: str | None = None
    active_context: ShellChatContext | None = None
    active_allow_tools: bool = True
    active_instruction_text: str = ""
    active_instruction_message_id: str | None = None
    active_model_identity: tuple[str, str] = ("", "")
    active_history_index: int | None = None
    active_history_visible: bool = True
    active_reasoning_index: int | None = None
    active_rewrite_target: RewriteRequestTarget | None = None
    active_draft_target: DraftRequestTarget | None = None
    active_draft_target_range: tuple[int, int] | None = None
    active_draft_block_insert: bool = False
    active_context_digest: str = ""
    active_context_summary: str = ""
    pending_patch_id: str | None = None
    command_history: list[str] = field(default_factory=list)
    command_history_index: int | None = None
    command_history_draft: str = ""

    @property
    def transcript_name(self) -> str:
        return f"{self.slug}.md"

    @property
    def transcript_location(self) -> str:
        return f"transcripts/{self.transcript_name}"

    @property
    def bullets(self) -> tuple[str, ...]:
        return (
            f"Context available: {self.context_available}.",
            f"Status: {self.status_note}.",
            "Notebook chat is connected to the active project, current document, basket context, and model provider.",
        )


def _default_workflow_chats() -> dict[str, WorkflowChat]:
    return {
        PRIMARY_CHAT_SLUG: WorkflowChat(
            slug=PRIMARY_CHAT_SLUG,
            title=PRIMARY_CHAT_TITLE,
            summary="Primary LLM conversation for the current draft and the default active chat.",
            context_available=EMPTY_CONTEXT_USAGE_TEXT,
            status_note="Live notebook chat with retrieval, basket, provider, and harness wiring.",
            closable=False,
            messages=[],
            history_entries=[],
        ),
        "chat-outline-pass": WorkflowChat(
            slug="chat-outline-pass",
            title="Outline pass",
            summary="Secondary chat for structural editing and outline experiments.",
            context_available=EMPTY_CONTEXT_USAGE_TEXT,
            status_note="Fresh context window; no transcript saved yet.",
            messages=[],
            history_entries=[],
        ),
    }


def chat_display_name(slug: str, title: str | None = None) -> str:
    if slug == PRIMARY_CHAT_SLUG:
        return PRIMARY_CHAT_TITLE
    return title if title is not None else "Saved Chat"


def clipped_rewrite_card_text(label: str, text: str, limit: int = REWRITE_CARD_TEXT_LIMIT) -> str:
    clean_text = text.strip()
    if len(clean_text) <= limit:
        return f"{label}\n{clean_text}"
    clipped = clean_text[:limit].rstrip()
    omitted = len(clean_text) - len(clipped)
    return f"{label}\n{clipped}\n\n[{omitted:,} more character(s) shown inline in the document preview.]"
