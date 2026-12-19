from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import AsyncIterator, Protocol

from exegesis_shared.contracts.generation_limits import (
    MAX_GENERATED_TEXT_CHARS,
    MODEL_REPLY_TOO_LARGE,
    MODEL_REPLY_TOO_LARGE_MESSAGE,
)
from exegesis_textual.actions.providers import (
    claude_tools_from_specs,
    google_tools_from_specs,
    mistral_tools_from_specs,
    openai_tools_from_specs,
    tool_call_request_from_claude,
    tool_call_request_from_google,
    tool_call_request_from_openai,
)
from exegesis_textual.actions.registry import ProviderToolSpec, ToolCallRequest
from exegesis_textual.services.credentials import (
    CredentialStore,
    CredentialStoreError,
    KeyringCredentialStore,
    LOCAL_OPENAI_ACCOUNT,
    MISTRAL_ACCOUNT,
    PROVIDER_CREDENTIAL_ACCOUNTS,
    ProviderKeyringCredentialStore,
)
from exegesis_textual.services.model_settings import (
    CLAUDE_PROVIDER,
    DEFAULT_LOCAL_OPENAI_API_KEY,
    DEFAULT_MISTRAL_MODEL,
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    GOOGLE_PROVIDER,
    LOCAL_OPENAI_PROVIDER,
    MISTRAL_PROVIDER,
    OPENAI_PROVIDER,
    ModelSettings,
    load_model_settings,
    model_supports_reasoning,
    model_option,
    is_loopback_endpoint,
    normalize_local_openai_base_url,
    provider_label,
    save_model_settings,
)
from exegesis_textual.services.projects import is_local_developer_mode, is_release_mode
from exegesis_textual.services.prompt_integrity import PromptIntegrityError, load_verified_prompt
from exegesis_textual.services.model_run_observer import (
    ModelContextPolicyError,
    carries_restored_transcript_context,
    is_local_confidential_route,
    requests_transcript_text,
)
from exegesis_textual.workflow.intent_coercion import document_headings
from exegesis_textual.workflow import local_reasoning, provider_errors, provider_messages
from exegesis_textual.workflow.status import context_overage_message

DEFAULT_SYSTEM_PROMPT_PATH = Path(__file__).with_name("prompts") / "writer_system_prompt.md"
DEFAULT_SYSTEM_PROMPT_MANIFEST_PATH = DEFAULT_SYSTEM_PROMPT_PATH.with_name("writer_system_prompt.manifest.json")
RAW_GEMMA_TOOL_CALL = re.compile(r"<\|tool_call>|<tool_call\|>|<tool_call>\s*call:")
PROVIDER_REQUEST_TIMEOUT_SECONDS = 180
PROVIDER_CONNECTION_TIMEOUT_SECONDS = 60
PROVIDER_TEST_MAX_TOKENS = 2048
PROVIDER_REPLY_MAX_TOKENS = 4096
CLAUDE_API_VERSION = "2023-06-01"


@dataclass(frozen=True)
class ProposalFeedback:
    """Feedback the person typed on a pending proposal, and the proposal it revises."""

    text: str
    patch_id: str


@dataclass
class ChatMessage:
    role: str
    content: str
    streaming: bool = False
    provider_content: object | None = None
    local_only: bool = False
    remote_content: str | None = None
    # A feedback request's content wraps the person's words in the proposal being revised;
    # the request's instruction message records the words themselves.
    proposal_feedback: ProposalFeedback | None = field(default=None, compare=False)

    def payload_content(self) -> object:
        return self.provider_content if self.provider_content is not None else self.content


DRAFT_INSERTION_MARKER = "<insertion_point />"


@dataclass(frozen=True)
class ShellChatContext:
    project_name: str
    document_title: str
    document_type: str
    document_content: str
    confidentiality_mode: str
    basket_context: str
    selected_text: str = ""
    selection_start: int | None = None
    selection_end: int | None = None
    basket_contains_transcript: bool = False
    draft_insert_at: int | None = None
    remote_basket_context: str = ""

    def visible_draft_insert_at(self) -> int | None:
        offset = self.draft_insert_at
        if (
            offset is None
            or not 0 <= offset <= len(self.document_content)
            or (self.document_type == "transcript" and self.confidentiality_mode != "local-confidential")
        ):
            return None
        return offset

    def marked_draft_document(self, mode: str) -> str | None:
        offset = self.visible_draft_insert_at() if mode == "draft" else None
        if offset is None:
            return None
        return self.document_content[:offset] + DRAFT_INSERTION_MARKER + self.document_content[offset:]


DRAFT_INSERTION_INSTRUCTION = (
    f"Exegesis will insert your response at {DRAFT_INSERTION_MARKER} and preserve all text around it. "
    "Follow the latest user instruction and return only the new prose for the insertion. "
    "Treat existing document text as context. Do not copy it into the insertion or include the marker.\n"
)


def chat_action_inference_text() -> str:
    return (
        "Notebook action inference:\n"
        "- Choose an action based on the latest user request. Earlier conversation excerpts are reference material. For a new blank or fresh chat, use start_new_chat_from_compaction, which leaves the current conversation intact.\n"
        "- For a request to do something in Exegesis, call the matching available tool. Requests to put, add, replace, or save text in a document count even when the user asks to review the change first. For document changes and saved content, send an action request instead of returning the proposed text in chat. Exegesis handles generation, review, and confirmation.\n"
        "- Answer questions about content already supplied in the conversation, editor, or basket in chat. Open a document only when the user asks to open, show, or navigate to it.\n"
        "- Questions about the name, type, or contents of an already open or attached document are answered directly from the supplied context. Use a project search tool when the user asks to search the project.\n"
        "- For questions about saved versions, authorship, or which model produced the active document or a saved change, use document_history before answering. "
        "This read-only tool returns the open document's recorded history. The editor context contains the document text but not these version records.\n"
        "- When the active document already contains the text the user wants, use save_current_document to save the existing edits. "
        "Requests to write pending changes to disk or persist existing edits ask for this action.\n"
        "- For new prose, use draft_into_document in the open document by default. Pass the user's writing request as instruction. The tool generates the prose. Leave insert_after_heading unset for the cursor or insertion point.\n"
        "- If the user wants a changed version of the selected or highlighted text, use rewrite_selection. Pass the user's requested edit as instruction. The tool generates the replacement. Leave target_heading and section_heading unset for a selection.\n"
        "- If the user asks to summarize the active document and save the result, use save_summary with the requested length (use medium if unspecified). Use create_summary for a new, empty summary file. Answer in chat if they only ask for a summary in chat.\n"
        "- Use at most one tool per reply. If the user asks to compact this chat and keep or save the full transcript, use only compact_chat. It saves the full transcript automatically. Use save_transcript only for a standalone transcript export without compaction.\n"
        "- Match a requested new file's type to its tool: draft (create_draft), memo (create_memo), empty summary (create_summary), "
        "transcript (create_transcript), or literature (create_literature). Pass the title from the latest request without its destination folder.\n"
        "- For update_selected_project_item, pass the existing file as document, the new filename as title, and the destination as folder. Include both title and folder when asked to rename and move in the same request.\n"
        "- For restore_trash_item and permanently_delete_trash_item, pass the exact named file or path from the request as trash_item.\n"
        "- If the user names an existing section such as abstract, introduction, findings, or conclusion, infer that section as the draft insertion target and set insert_after_heading when using draft_into_document.\n"
        "\n"
    )


def document_sections_context(document_content: str) -> str:
    headings = document_headings(document_content)
    if not headings:
        return "(none detected)"
    return "\n".join(f"- {heading}" for heading in headings)


def shell_context_selection_block(shell_context: ShellChatContext) -> str:
    if shell_context.document_type == "transcript" and shell_context.confidentiality_mode != "local-confidential":
        return ""
    if not shell_context.selected_text:
        return ""
    start = shell_context.selection_start
    end = shell_context.selection_end
    range_text = f"{start}-{end}" if start is not None and end is not None else "unknown"
    return (
        "Active rewrite selection:\n"
        f"- Character range: {range_text}\n"
        "<selected_text>\n"
        f"{shell_context.selected_text.strip()}\n"
        "</selected_text>\n\n"
    )


def mode_instruction_text(request_mode: str, basket_context: str) -> str:
    if request_mode == "view":
        return (
            "Mode: read-only Notebook view\n"
            "Return a single JSON object with type \"GenericCard\", a short title, an empty actions array, "
            "and a nonempty blocks array. Choose the composition that best fits the user's request. "
            "Use MarkdownBlock with markdown text, ListBlock with string items, KeyValueBlock with "
            "items of {key, value}, or TableBlock with string columns and rows of primitive values. "
            "Use only supplied context. Do not include buttons, URLs, action bindings, or any text outside the JSON.\n\n"
            f"<basket>\n{basket_context.strip()}\n</basket>\n"
        )
    if request_mode == "draft":
        basket_block = (
            "Current basket context:\n"
            "<basket>\n"
            f"{basket_context.strip()}\n"
            "</basket>\n\n"
            if basket_context.strip()
            else "Current basket context:\n<basket>\n(empty basket)\n</basket>\n\n"
        )
        return (
            "Mode: draft\n"
            "- Use the terminal instruction plus the open document and basket context to generate new text for direct insertion into the open document.\n"
            "- If the user asks for a body section, paragraph, or passage, return only that body text. Do not repeat the document title, current section heading, or surrounding outline headings unless the user explicitly asks for headings.\n"
            "- Document types are opinionated workflow signals: drafts are the main manuscript, memos are writer guidance, summaries are compressed synthesis, transcripts are raw source material, and literature docs are evidence/reference material.\n"
            "- Return only the text to insert into the document. Do not add preambles, explanations, markdown fences, or chatty framing.\n\n"
            f"{basket_block}"
        )
    if request_mode == "rewrite":
        basket_block = (
            "Current basket context:\n"
            "<basket>\n"
            f"{basket_context.strip()}\n"
            "</basket>\n\n"
            if basket_context.strip()
            else "Current basket context:\n<basket>\n(empty basket)\n</basket>\n\n"
        )
        return (
            "Mode: rewrite\n"
            "- Use the terminal instruction, the current open document, basket context, and the explicit <selected_text> block to rewrite only the selected passage.\n"
            "- Return only replacement text for the <selected_text> block. Do not rewrite or summarize the whole document.\n"
            "- Do not add commentary, explanations, markdown fences, or diff markers.\n"
            "- Preserve the surrounding document voice unless the instruction clearly asks for a stronger shift.\n\n"
            f"{basket_block}"
        )
    if request_mode == "summary":
        return (
            "Mode: summary\n"
            "- Summarize the current open document according to the user's requested target length.\n"
            "- Use the current open document as the source of truth.\n"
            "- Return only the summary text. Do not add preambles, explanations, markdown fences, or provenance notes.\n"
        )
    basket_block = (
        "\nCurrent basket context:\n"
        "<basket>\n"
        f"{basket_context.strip()}\n"
        "</basket>\n\n"
        "When asked about a basket item, answer directly from that content.\n\n"
        if basket_context.strip()
        else ""
    )
    return (
        "Mode: chat\n"
        "- Answer questions using the supplied source they refer to, including documents added to the basket.\n"
        "- Keep answers grounded in the context explicitly provided by Exegesis.\n"
        f"{basket_block}"
    )


def build_shell_context_prompt(
    shell_context: ShellChatContext,
    request_mode: str,
    *,
    allow_tools: bool = True,
    remote: bool = False,
) -> str:
    """Return the shell-context system message sent to providers ahead of chat history."""
    mode = request_mode if request_mode in {"chat", "draft", "rewrite", "summary", "view"} else "chat"
    selection_context = shell_context_selection_block(shell_context)
    if mode == "view":
        action_instruction = "Generate only the requested read-only view. Do not call a tool.\n\n"
    elif mode != "chat":
        action_instruction = "Exegesis has already selected the action and target. Do not call a tool or emit a tool call. Return only the requested prose.\n\n"
    elif allow_tools:
        action_instruction = chat_action_inference_text()
        if selection_context:
            action_instruction += (
                "The user has highlighted text in the open document. The <selected_text> block above is that highlight. "
                "If the user asks to replace or revise it, call rewrite_selection with their instruction. "
                "The editor supplies the selection to the tool.\n"
            )
    else:
        action_instruction = "Answer using the supplied context and any tool result. Do not call a tool.\n\n"
    transcript_policy = ""
    if shell_context.document_type == "transcript" and shell_context.confidentiality_mode != "local-confidential":
        document_content = (
            "[Transcript metadata only. The full transcript text is intentionally withheld because this is a "
            "non-confidential model mode. Do not claim to know, summarize, quote, analyze, or answer questions about "
            "the transcript content. Transcript excerpts and selections are also withheld. "
            "Anonymize and save derived text in a memo or summary before cloud use.]"
        )
        transcript_policy = (
            "- Transcript context policy: full transcript text is not available in this non-confidential model "
            "context. If the user asks about the active transcript, start the response by saying the full "
            "transcript is withheld in non-confidential mode. Do not ask how you can assist with the transcript. "
            "Ask how you can assist with the project, or invite the user to use anonymized text saved in a memo or summary. "
            "Do not request direct transcript excerpts.\n"
        )
    else:
        document_content = shell_context.document_content.strip() or "(empty document)"
    section_context = document_sections_context(document_content)
    marked_document = shell_context.marked_draft_document(mode)
    if marked_document is not None:
        document_content = marked_document.strip()
    identity = "" if remote else f"- Project: {shell_context.project_name}\n- Active document: {shell_context.document_title}\n"
    basket_context = shell_context.remote_basket_context if remote else shell_context.basket_context
    return (
        "Current shell context:\n"
        f"{identity}"
        f"- Active document type: {shell_context.document_type}\n"
        f"- Confidentiality mode: {shell_context.confidentiality_mode}\n"
        f"{transcript_policy}"
        "- Use only the project, document, basket, selected-text, and notebook context provided here. "
        "Do not claim unavailable capabilities or hidden context.\n\n"
        "Available document sections:\n"
        f"{section_context}\n\n"
        "Current open document content:\n"
        "<current_document>\n"
        f"{document_content}\n"
        "</current_document>\n\n"
        f"{selection_context}"
        f"{mode_instruction_text(mode, basket_context)}"
        f"{DRAFT_INSERTION_INSTRUCTION if marked_document is not None else ''}\n"
        f"{action_instruction}"
    )


@dataclass(frozen=True)
class ChatEvent:
    kind: str
    text: str = ""
    error: str = ""
    replay_content: object | None = None
    tool_call: ToolCallRequest | None = None
    instruction_message_id: str | None = None
    # Structured kind of an "error" event (provider_errors.CONTEXT_LIMIT_ERROR), set
    # where the failure is classified; "" leaves classification to the wording.
    error_kind: str = ""


@dataclass(frozen=True)
class ConnectionTestResult:
    ok: bool
    message: str


@dataclass(frozen=True)
class _ProviderResponse:
    text: str = ""
    reasoning: str = ""
    replay_content: object | None = None
    tool_call: ToolCallRequest | None = None


class TerminalChatBackend(Protocol):
    def is_configured(self) -> bool: ...

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: tuple[ProviderToolSpec, ...] | None = None,
    ) -> AsyncIterator[ChatEvent]: ...

    def cancel(self, chat_slug: str) -> None: ...


class MistralChatBackend:
    def __init__(self, credential_store: CredentialStore | None = None) -> None:
        self._client = None
        self._client_api_key = ""
        self._credential_store = credential_store or ProviderKeyringCredentialStore()
        self._credential_presence: dict[str, bool] = {}
        self._streams: dict[str, object] = {}
        self.request_observer = None

    def is_configured(self) -> bool:
        settings = self.model_settings()
        if settings.provider == LOCAL_OPENAI_PROVIDER:
            return settings.local_endpoint_configured()
        return self.has_api_key(settings.provider)

    def model_settings(self) -> ModelSettings:
        return load_model_settings()

    def save_model_settings(self, settings: ModelSettings) -> None:
        save_model_settings(settings)

    def has_api_key(self, provider: str | None = None) -> bool:
        resolved_provider = provider or self.model_settings().provider
        # Rendering must never trigger a blocking OS credential dialog.
        if isinstance(self._credential_store, KeyringCredentialStore):
            return self._credential_presence.get(resolved_provider, False)
        return self._read_key_presence(resolved_provider)

    def _read_key_presence(self, provider: str) -> bool:
        try:
            present = bool(self._credential_store.get_secret(self._credential_account(provider)).strip())
        except CredentialStoreError:
            present = False
        self._credential_presence[provider] = present
        return present

    async def refresh_credentials(self) -> None:
        if isinstance(self._credential_store, ProviderKeyringCredentialStore):
            try:
                self._credential_presence = await asyncio.to_thread(self._credential_store.presence)
            except CredentialStoreError:
                self._credential_presence = {}
            return
        for provider in PROVIDER_CREDENTIAL_ACCOUNTS:
            await asyncio.to_thread(self._read_key_presence, provider)

    def set_api_key(self, api_key: str, provider: str | None = None) -> None:
        clean = api_key.strip()
        if not clean:
            return
        self._credential_store.set_secret(self._credential_account(provider or self.model_settings().provider), clean)
        self._credential_presence[provider or self.model_settings().provider] = True
        self._client = None
        self._client_api_key = ""

    def clear_api_key(self, provider: str | None = None) -> None:
        self._credential_store.delete_secret(self._credential_account(provider or self.model_settings().provider))
        self._credential_presence[provider or self.model_settings().provider] = False
        self._client = None
        self._client_api_key = ""

    def credential_status(self):
        return self._credential_store.status()

    def context_window_tokens(self) -> int:
        try:
            return self.model_settings().context_window_tokens
        except Exception:
            return DEFAULT_CONTEXT_WINDOW_TOKENS

    def _validate_model_settings(self, settings):
        from exegesis_textual.services.model_settings import MODEL_CATALOG
        if settings.provider == LOCAL_OPENAI_PROVIDER:
            if not settings.local_endpoint_configured():
                raise RuntimeError("Configure a loopback endpoint and local model ID.")
            return
        option = MODEL_CATALOG.get(settings.model)
        if option is None or option.provider != settings.provider:
            raise RuntimeError("Selected model is retired or unsupported. Choose a current model in Model Settings.")
        if settings.reasoning_effort not in option.reasoning_efforts:
            raise RuntimeError("The selected reasoning level is not supported by this model.")

    async def test_connection(self, settings: ModelSettings, api_key: str = "") -> ConnectionTestResult:
        from exegesis_textual.workflow.provider_streams import TEST_OUTPUT_LIMIT
        try:
            self._validate_model_settings(settings)
            self._load_system_prompt()
        except RuntimeError as exc:
            return ConnectionTestResult(False, str(exc))
        key = api_key.strip() or await asyncio.to_thread(self._api_key, settings.provider)
        if not key and settings.provider != LOCAL_OPENAI_PROVIDER:
            return ConnectionTestResult(False, "An API key is missing. Paste a key or save one first.")
        try:
            response = await asyncio.wait_for(self._connection_reply(settings, key, TEST_OUTPUT_LIMIT), timeout=PROVIDER_CONNECTION_TIMEOUT_SECONDS)
            if not response.strip():
                return ConnectionTestResult(False, "The provider returned no final answer. Its reasoning may have exhausted the connection-test output budget.")
        except asyncio.TimeoutError:
            return ConnectionTestResult(False, f"The connection test timed out after {PROVIDER_CONNECTION_TIMEOUT_SECONDS} seconds.")
        except Exception as exc:
            return ConnectionTestResult(False, self._format_provider_error(exc, provider=settings.provider, for_connection=True))
        return ConnectionTestResult(True, f"Live {settings.provider_label()} connection succeeded. {settings.model_label()} is ready.")

    async def _connection_reply(self, settings, key, limit):
        if settings.provider == LOCAL_OPENAI_PROVIDER:
            result = await self._complete_local_openai_once(settings=settings, api_key=key,
                system_prompt="Reply exactly: OK", messages=[{"role": "user", "content": "Connection test. Reply exactly: OK"}], tools=None, max_tokens=limit)
            return result.text
        from exegesis_textual.workflow.provider_streams import stream_claude, stream_google, stream_openai, stream_mistral
        stream = {CLAUDE_PROVIDER: stream_claude, GOOGLE_PROVIDER: stream_google,
                  OPENAI_PROVIDER: stream_openai, MISTRAL_PROVIDER: stream_mistral}[settings.provider]
        text = []
        async for event in stream(self, chat_slug="connection-test", settings=settings, api_key=key,
            system_prompt="Reply exactly: OK", messages=[{"role": "user", "content": "Connection test. Reply exactly: OK"}], tools=None, max_tokens=limit):
            if event.kind == "assistant_delta":
                text.append(event.text)
            elif event.kind == "error":
                raise RuntimeError("Connection test did not complete.")
        return "".join(text)

    def cancel(self, chat_slug: str) -> None:
        stream = self._streams.get(chat_slug)
        if stream is None:
            return
        response = getattr(stream, "response", None)
        if response is not None:
            asyncio.create_task(response.aclose())
            return
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            asyncio.create_task(aclose())

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: tuple[ProviderToolSpec, ...] | None = None,
    ) -> AsyncIterator[ChatEvent]:
        settings = self.model_settings()
        observer = self.request_observer
        token = None
        completed = False
        output: list[str] = []
        prose_only = request_mode in {"draft", "rewrite", "summary"}
        try:
            if observer is not None:
                token = await observer.begin(settings, shell_context, messages, request_mode, chat_slug)
            async for event in self._stream_reply_with_settings(chat_slug, messages, shell_context, request_mode, tools, settings):
                if event.kind == "assistant_delta":
                    output.append(event.text)
                    if prose_only:
                        continue
                if prose_only and (event.kind == "tool_call" or (
                    event.kind == "assistant_done" and RAW_GEMMA_TOOL_CALL.search("".join(output))
                )):
                    output.clear()
                    event = ChatEvent(kind="error", error="The model returned an action instead of proposal text. No changes were made. Try again.")
                elif prose_only and event.kind == "assistant_done" and output:
                    yield ChatEvent(kind="assistant_delta", text="".join(output))
                if event.error_kind == MODEL_REPLY_TOO_LARGE:
                    output.clear()
                if event.kind in {"assistant_done", "tool_call", "error"}:
                    outcome = {"assistant_done": "completed", "tool_call": "tool_requested", "error": "failed"}[event.kind]
                    if token is not None:
                        await observer.finish(token, outcome, "".join(output), event.replay_content)
                        event = replace(event, instruction_message_id=token[1])
                    completed = True
                yield event
        except asyncio.CancelledError:
            raise
        except ModelContextPolicyError as exc:
            yield ChatEvent(kind="error", error=str(exc))
        except Exception:
            yield ChatEvent(kind="error", error="The model request could not be safely recorded or completed. Check project storage and provider settings.")
        finally:
            if token is not None and not completed:
                try:
                    await observer.finish(token, "interrupted", "", None)
                except Exception:
                    # The caller already sees a safe failure; cleanup must not
                    # replace it with a secret-bearing storage traceback.
                    pass

    async def _stream_reply_with_settings(self, chat_slug, messages, shell_context, request_mode, tools, settings):
        local_route = is_local_confidential_route(settings, shell_context)
        if carries_restored_transcript_context(shell_context, messages) and not local_route:
            yield ChatEvent(kind="error", error="Restored transcript context requires a configured loopback model. No request was sent.")
            return
        if requests_transcript_text(shell_context, request_mode) and not local_route:
            yield ChatEvent(
                kind="error",
                error="Transcript text and excerpts cannot enter non-confidential model context. No request was sent.",
            )
            return
        try:
            self._validate_model_settings(settings)
        except RuntimeError as exc:
            yield ChatEvent(kind="error", error=str(exc))
            return
        if shell_context.confidentiality_mode == "local-confidential" and (
            settings.provider != LOCAL_OPENAI_PROVIDER or not is_loopback_endpoint(settings.endpoint_url)
        ):
            yield ChatEvent(kind="error", error="Confidential context requires a loopback model. No request was sent.")
            return
        api_key = await asyncio.to_thread(self._api_key, settings.provider)
        if not api_key and settings.provider != LOCAL_OPENAI_PROVIDER:
            yield ChatEvent(
                kind="error",
                error=f"{provider_label(settings.provider)} is not configured. Open Model Settings and save an API key.",
            )
            return
        try:
            system_prompt = self._load_system_prompt()
        except RuntimeError as exc:
            yield ChatEvent(kind="error", error=str(exc))
            return

        tools = tools if request_mode == "chat" else None
        payload = self._build_messages(
            system_prompt, messages, shell_context, request_mode, allow_tools=bool(tools), settings=settings,
        )
        budget = settings.context_window_tokens
        if budget > 0:
            estimate = self._estimate_provider_input(settings, system_prompt, payload, tools)
            input_limit = self._provider_input_limit(settings)
            if input_limit is not None and estimate > input_limit:
                yield ChatEvent(kind="error", error=context_overage_message(
                    f"~{estimate:,} / {input_limit:,} input tokens ({budget - input_limit:,} reserved for the response)."))
                return

        if settings.provider == LOCAL_OPENAI_PROVIDER and not settings.model.strip():
            yield ChatEvent(kind="error", error="Local model ID is missing. Open Model Settings and enter the model loaded by your local endpoint.")
            return

        from exegesis_textual.workflow.provider_streams import stream_mistral

        open_stream = {
            LOCAL_OPENAI_PROVIDER: self._stream_local_openai,
            OPENAI_PROVIDER: self._stream_openai_responses,
            CLAUDE_PROVIDER: self._stream_claude_messages,
            GOOGLE_PROVIDER: self._stream_google_generate_content,
        }.get(settings.provider)
        stream_args = {
            "chat_slug": chat_slug,
            "settings": settings,
            "api_key": api_key or DEFAULT_LOCAL_OPENAI_API_KEY,
            "system_prompt": system_prompt,
            "messages": payload,
            "tools": tools,
        }
        stream = (
            open_stream(**stream_args)
            if open_stream is not None
            else self._provider_events(stream_mistral, **stream_args)
        )
        reply_chars = 0
        async with aclosing(stream):
            async for event in stream:
                if event.kind in {"assistant_delta", "reasoning_delta"}:
                    reply_chars += len(event.text)
                    if reply_chars > MAX_GENERATED_TEXT_CHARS:
                        break
                yield event
            else:
                return
        yield ChatEvent(kind="error", error=MODEL_REPLY_TOO_LARGE_MESSAGE, error_kind=MODEL_REPLY_TOO_LARGE)

    @staticmethod
    def _provider_input_limit(settings: ModelSettings) -> int | None:
        from exegesis_textual.workflow.provider_streams import OUTPUT_LIMIT
        budget = settings.context_window_tokens
        if budget <= 0:
            return None
        if settings.provider == LOCAL_OPENAI_PROVIDER:
            return max(0, budget - PROVIDER_REPLY_MAX_TOKENS)
        return model_option(settings.model).input_limit(budget, OUTPUT_LIMIT)

    def _estimate_provider_input(self, settings, system_prompt, payload, tools) -> int:
        from exegesis_textual.workflow.provider_streams import OUTPUT_LIMIT, provider_request_kwargs
        limit = PROVIDER_REPLY_MAX_TOKENS if settings.provider == LOCAL_OPENAI_PROVIDER else OUTPUT_LIMIT
        request = provider_request_kwargs(self, settings, system_prompt, payload, tools, limit)
        # Approximate tokens from the provider request, not the archived replay envelope.
        return (len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 3) // 4

    def estimate_context(self, messages, shell_context, request_mode, tools) -> tuple[int, int | None]:
        settings = self.model_settings()
        system_prompt = self._load_system_prompt()
        tools = tools if request_mode == "chat" else None
        payload = self._build_messages(
            system_prompt, messages, shell_context, request_mode, allow_tools=bool(tools), settings=settings,
        )
        return (self._estimate_provider_input(settings, system_prompt, payload, tools),
                self._provider_input_limit(settings))

    def context_input_limit(self) -> int | None:
        return self._provider_input_limit(self.model_settings())

    def _api_key(self, provider: str = MISTRAL_PROVIDER) -> str:
        try:
            secret = self._credential_store.get_secret(self._credential_account(provider)).strip()
        except CredentialStoreError:
            return ""
        if provider == LOCAL_OPENAI_PROVIDER:
            return secret or DEFAULT_LOCAL_OPENAI_API_KEY
        return secret

    @staticmethod
    def _credential_account(provider: str) -> str:
        if provider == LOCAL_OPENAI_PROVIDER:
            return LOCAL_OPENAI_ACCOUNT
        return PROVIDER_CREDENTIAL_ACCOUNTS.get(provider, MISTRAL_ACCOUNT)

    def _format_provider_error(
        self, exc: Exception, *, provider: str = MISTRAL_PROVIDER, for_connection: bool = False, local_endpoint: str = "",
    ) -> str:
        return provider_errors.format_provider_error(
            exc, provider=provider, for_connection=for_connection, local_endpoint=local_endpoint,
        )

    def _provider_error_event(self, exc: Exception, *, provider: str, local_endpoint: str = "") -> ChatEvent:
        return ChatEvent(kind="error", error=self._format_provider_error(exc, provider=provider, local_endpoint=local_endpoint),
                         error_kind=provider_errors.provider_error_kind(exc, provider=provider))

    # Error classification lives in provider_errors; these names stay for callers and tests.
    _is_rate_limit_error = staticmethod(provider_errors.is_rate_limit_error)
    _is_auth_error = staticmethod(provider_errors.is_auth_error)
    _is_configuration_error = staticmethod(provider_errors.is_configuration_error)
    _retry_after_text = staticmethod(provider_errors.retry_after_text)

    def _get_client(self, api_key: str):
        if self._client is None or self._client_api_key != api_key:
            from mistralai.client import Mistral

            self._client = Mistral(api_key=api_key, server_url="https://api.mistral.ai", timeout_ms=180000)
            self._client_api_key = api_key
        return self._client

    # Loopback client setup and <think> tag parsing live in local_reasoning.
    _local_openai_client = staticmethod(local_reasoning.local_openai_client)
    _local_openai_headers = staticmethod(local_reasoning.local_openai_headers)
    _local_reasoning_content = staticmethod(local_reasoning.local_reasoning_content)
    _parse_local_reasoning_text = staticmethod(local_reasoning.parse_local_reasoning_text)
    _safe_reasoning_holdback = staticmethod(local_reasoning.safe_reasoning_holdback)
    _consume_local_reasoning_delta = staticmethod(local_reasoning.consume_local_reasoning_delta)
    _flush_local_reasoning = staticmethod(local_reasoning.flush_local_reasoning)

    async def _complete_local_openai_once(
        self,
        *,
        settings: ModelSettings,
        api_key: str,
        system_prompt: str,
        messages: list[dict[str, object]],
        tools: tuple[ProviderToolSpec, ...] | None,
        max_tokens: int,
    ) -> _ProviderResponse:
        async with local_reasoning.local_openai_http_client() as http_client:
            client = self._local_openai_client(settings, api_key, http_client)
            kwargs = self._local_openai_chat_kwargs(
                settings, messages, tools, max_tokens=max_tokens, stream=False, system_prompt=system_prompt
            )
            response = await client.chat.completions.create(**kwargs, extra_headers=self._local_openai_headers(api_key))
        message = response.choices[0].message if getattr(response, "choices", None) else None
        raw_message = self._dump_provider_model(message)
        content = getattr(message, "content", "") if message is not None else ""
        parsed_text, parsed_reasoning = self._parse_local_reasoning_text(str(content or ""), settings)
        reasoning = self._local_reasoning_content(message) or parsed_reasoning
        tool_calls = self._raw_tool_calls(message)
        if tool_calls:
            call = tool_call_request_from_openai(tool_calls[0])
            if call is not None:
                return _ProviderResponse(reasoning=reasoning, tool_call=call, replay_content=raw_message)
        return _ProviderResponse(parsed_text, reasoning, replay_content=raw_message)

    async def _provider_events(self, open_stream, **kwargs):
        try:
            async with aclosing(open_stream(self, **kwargs)) as stream:
                async for event in stream:
                    yield event
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            settings = kwargs["settings"]
            local_endpoint = str(getattr(settings, "endpoint_url", "") or "") if settings.provider == LOCAL_OPENAI_PROVIDER else ""
            yield self._provider_error_event(exc, provider=settings.provider, local_endpoint=local_endpoint)

    def _stream_local_openai(self, **kwargs):
        from exegesis_textual.workflow.provider_streams import stream_local_openai

        return self._provider_events(stream_local_openai, **kwargs)

    def _stream_claude_messages(self, **kwargs):
        from exegesis_textual.workflow.provider_streams import stream_claude

        return self._provider_events(stream_claude, **kwargs)

    def _stream_google_generate_content(self, **kwargs):
        from exegesis_textual.workflow.provider_streams import stream_google

        return self._provider_events(stream_google, **kwargs)

    def _stream_openai_responses(self, **kwargs):
        from exegesis_textual.workflow.provider_streams import stream_openai

        return self._provider_events(stream_openai, **kwargs)

    def _local_openai_chat_kwargs(
        self,
        settings: ModelSettings,
        messages: list[dict[str, object]],
        tools: tuple[ProviderToolSpec, ...] | None,
        *,
        max_tokens: int,
        stream: bool,
        system_prompt: str = "",
    ) -> dict[str, object]:
        kwargs: dict[str, object] = {
            "model": settings.model,
            "messages": self._local_openai_messages(messages, system_prompt=system_prompt),
            "max_tokens": max_tokens,
            "temperature": 0.2,
            "stream": stream,
        }
        effort = settings.provider_payload_reasoning_effort()
        if effort:
            kwargs["extra_body"] = {"reasoning_effort": effort}
        if tools:
            kwargs["tools"] = openai_tools_from_specs(tools)
            kwargs["tool_choice"] = "auto"
            kwargs["parallel_tool_calls"] = False
        return kwargs

    # Replay/message conversion and legacy Mistral chunk parsing live in provider_messages.
    _provider_system_and_messages = staticmethod(provider_messages.provider_system_and_messages)
    _claude_messages = staticmethod(provider_messages.claude_messages)
    _google_contents = staticmethod(provider_messages.google_contents)
    _openai_responses_input = staticmethod(provider_messages.openai_responses_input)
    _openai_responses_tools = staticmethod(provider_messages.openai_responses_tools)
    _local_openai_messages = staticmethod(provider_messages.local_openai_messages)
    _content_to_text = staticmethod(provider_messages.content_to_text)
    _message_provider_content = staticmethod(provider_messages.message_provider_content)
    _provider_content_tool_call_id = staticmethod(provider_messages.provider_content_tool_call_id)
    _provider_content_tool_name = staticmethod(provider_messages.provider_content_tool_name)
    _openai_chat_tool_calls = staticmethod(provider_messages.openai_chat_tool_calls)
    _claude_tool_use_blocks = staticmethod(provider_messages.claude_tool_use_blocks)
    _google_function_call_parts = staticmethod(provider_messages.google_function_call_parts)
    _openai_function_call_items = staticmethod(provider_messages.openai_function_call_items)
    _provider_content_tool_calls = staticmethod(provider_messages.provider_content_tool_calls)
    _json_arguments = staticmethod(provider_messages.json_arguments)
    _dump_provider_model = staticmethod(provider_messages.dump_provider_model)
    _raw_tool_calls = staticmethod(provider_messages.raw_tool_calls)
    _parse_content = staticmethod(provider_messages.parse_content)
    _extract_chunk_text = staticmethod(provider_messages.extract_chunk_text)
    _extract_reasoning_text = staticmethod(provider_messages.extract_reasoning_text)
    _extract_visible_text = staticmethod(provider_messages.extract_visible_text)
    _coerce_text = staticmethod(provider_messages.coerce_text)
    _chunk_replay_payload = staticmethod(provider_messages.chunk_replay_payload)
    _canonical_replay_chunk = staticmethod(provider_messages.canonical_replay_chunk)
    _canonical_thinking_chunks = staticmethod(provider_messages.canonical_thinking_chunks)

    def _system_prompt_path(self) -> Path:
        override = os.environ.get("EXEGESIS_SYSTEM_PROMPT_PATH")
        if override and is_local_developer_mode():
            return Path(override).expanduser()
        return DEFAULT_SYSTEM_PROMPT_PATH

    @staticmethod
    def _load_packaged_system_prompt():
        return load_verified_prompt(
            DEFAULT_SYSTEM_PROMPT_PATH,
            DEFAULT_SYSTEM_PROMPT_MANIFEST_PATH,
            require_manifest=True,
        )

    def system_prompt_diagnostic_label(self) -> str:
        """Prompt id, version and short hash for diagnostics; never the prompt text or a path."""
        if self._system_prompt_path() != DEFAULT_SYSTEM_PROMPT_PATH:
            return "developer override (unverified)"
        try:
            _prompt, identity = self._load_packaged_system_prompt()
        except PromptIntegrityError:
            return "unavailable (integrity check failed)"
        return identity.diagnostic_label()

    def _load_system_prompt(self) -> str:
        path = self._system_prompt_path()
        if path == DEFAULT_SYSTEM_PROMPT_PATH:
            try:
                prompt, _identity = self._load_packaged_system_prompt()
            except PromptIntegrityError as exc:
                raise RuntimeError(str(exc)) from exc
            return prompt
        try:
            prompt = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"System prompt is unavailable: {path} ({exc})") from exc
        if not prompt:
            raise RuntimeError(f"System prompt is empty: {path}")
        return prompt

    def _build_messages(
        self,
        system_prompt: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str,
        *,
        allow_tools: bool = True,
        settings: ModelSettings | None = None,
    ) -> list[dict[str, object]]:
        remote = settings is not None and (
            settings.provider != LOCAL_OPENAI_PROVIDER or not is_loopback_endpoint(settings.endpoint_url)
        )
        payload: list[dict[str, object]] = [
            {"role": "system", "content": system_prompt},
            {"role": "system", "content": build_shell_context_prompt(
                shell_context, request_mode, allow_tools=allow_tools, remote=remote,
            )},
        ]
        for message in messages:
            if not message.content and message.streaming:
                continue
            message_payload = message.payload_content()
            if remote and message.role == "tool":
                tool_payload: dict[str, object] = {
                    "role": "tool", "content": message.remote_content or "The action result is available in Exegesis.",
                }
                if isinstance(message_payload, dict):
                    tool_payload.update({key: message_payload[key] for key in ("name", "tool_call_id")
                                         if isinstance(message_payload.get(key), str)})
                payload.append(tool_payload)
                continue
            if remote and message.remote_content is not None:
                message_payload = message.remote_content
            if isinstance(message_payload, list) and any(isinstance(item, dict) and ("candidates" in item or str(item.get("type", "")).startswith(("response.", "message_", "content_block_"))) for item in message_payload):
                # Old gateway versions stored SSE logs instead of replayable turns.
                message_payload = message.content
            if isinstance(message_payload, dict) and isinstance(message_payload.get("role"), str):
                if message_payload.get("role") == message.role and message.role in {"assistant", "tool"}:
                    payload.append(message_payload)
                else:
                    payload.append({"role": message.role, "content": message.content})
            else:
                payload.append({"role": message.role, "content": message_payload})
        if (
            settings is not None
            and settings.provider == MISTRAL_PROVIDER
            and request_mode in {"draft", "rewrite"}
            and payload[-1]["role"] == "tool"
        ):
            instruction = next((message for message in reversed(payload) if message["role"] == "user"), None)
            if instruction is not None:
                tool_result = payload[-1]
                assistant = payload[-2]
                calls = assistant.get("tool_calls")
                call_id = tool_result.get("tool_call_id")
                if (
                    request_mode == "draft"
                    and payload[-3] is instruction
                    and tool_result.get("name") == "draft_into_document"
                    and assistant["role"] == "assistant"
                    and isinstance(calls, list)
                    and len(calls) == 1
                    and isinstance(calls[0], dict)
                    and isinstance(call_id, str)
                    and bool(call_id)
                    and calls[0].get("id") == call_id
                ):
                    # Native confirmation completed routing. Generate prose from the approved user turn.
                    del payload[-2:]
                else:
                    # End a proposal follow-up with the existing user instruction.
                    payload.append(dict(instruction))
        return payload


__all__ = [
    "ChatEvent",
    "ChatMessage",
    "DEFAULT_MISTRAL_MODEL",
    "DEFAULT_SYSTEM_PROMPT_MANIFEST_PATH",
    "DEFAULT_SYSTEM_PROMPT_PATH",
    "MistralChatBackend",
    "ShellChatContext",
    "TerminalChatBackend",
]
