from __future__ import annotations

import asyncio
from contextlib import ExitStack, closing
from dataclasses import replace
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from rich.style import Style
from textual import events
from textual.app import App, ComposeResult
from textual.document._document import Selection
from textual.widgets import Button, Header, Input, Markdown, OptionList, RadioButton, Select, Static, TabbedContent, TextArea

from exegesis_engine.api.app_service import ExegesisAppService
from exegesis_engine.api.project_credentials import project_envelope_identity
from exegesis_engine.storage.project_store import ProjectStore
from exegesis_textual.actions.registry import AppActionResult, ToolCallRequest, provider_tool_specs
from exegesis_textual.cards.patch_card import PatchReviewCardData
from exegesis_textual.commands.palette import ExegesisCommandProvider, default_palette_commands
from exegesis_textual.layout.modals import (
    MODEL_SETTINGS_API_KEY_ID,
    MODEL_SETTINGS_API_KEY_GROUP_ID,
    MODEL_SETTINGS_CLEAR_ID,
    MODEL_SETTINGS_CONTEXT_ID,
    MODEL_SETTINGS_LOCAL_FIELDS_ID,
    MODEL_SETTINGS_LOCAL_CONTEXT_INPUT_ID,
    MODEL_SETTINGS_LOCAL_CONTEXT_SLIDER_ID,
    MODEL_SETTINGS_LOCAL_ENDPOINT_ID,
    MODEL_SETTINGS_LOCAL_MODEL_ID,
    MODEL_SETTINGS_MODEL_ID,
    MODEL_SETTINGS_REASONING_ID,
    MODEL_SETTINGS_SAVE_ID,
    MODEL_SETTINGS_STANDARD_FIELDS_ID,
    MODEL_SETTINGS_STATUS_ID,
    MODEL_SETTINGS_TEST_ID,
    DEFAULT_IMPORT_CATEGORY,
    DUPLICATE_REPLACE_ALL_ID,
    DUPLICATE_REPLACE_ID,
    DUPLICATE_RENAME_ID,
    DUPLICATE_RENAME_INPUT_ID,
    DUPLICATE_CANCEL_IMPORT_ID,
    DUPLICATE_CANCEL_ID,
    DUPLICATE_SKIP_ALL_IMPORT_ID,
    DeleteFolderConfirmModal,
    DuplicateDocumentModal,
    DuplicateProjectModal,
    IMPORT_BROWSER_OPTIONS_ID,
    ImportMarkdownModal,
    ImportProgressModal,
    NewProjectFolderModal,
    NewProjectModal,
    OpenProjectModal,
    PermanentDeleteTrashConfirmModal,
    PROJECT_DELETE_CANCEL_ID,
    PROJECT_DELETE_CONFIRM_ID,
    PROJECT_RENAME_ACTIVE_INPUT_ID,
    PROJECT_UPDATE_CANCEL_ID,
    PROJECT_UPDATE_CONFIRM_ID,
    PROJECT_UPDATE_SELECTED_FOLDER_ID,
    PROJECT_UPDATE_TITLE_INPUT_ID,
    PROJECTS_DIRECTORY_CREATE_FOLDER_ID,
    PROJECTS_DIRECTORY_NEW_FOLDER_INPUT_ID,
    PROJECTS_DIRECTORY_PATH_ID,
    PROJECT_PICKER_OPTIONS_ID,
    PROJECT_DUPLICATE_RENAME_INPUT_ID,
    RenameActiveProjectModal,
    SelectProjectsDirectoryModal,
    TRASH_CANCEL_ID,
    TRASH_PERMANENT_DELETE_ID,
    TRASH_RESTORE_ID,
    TrashDocumentModal,
    UpdateFolderPickerTree,
    UpdateProjectItemModal,
    ModelSettingsModal,
    SUMMARY_PROGRESS_CANCEL_ID,
    SUMMARY_PROGRESS_MODAL_ID,
)
from exegesis_textual.layout import project_controller
from exegesis_textual.layout.shell import (
    FOOTER_CONFIDENTIALITY_ID,
    FOOTER_PALETTE_ID,
    FOOTER_LOCK_ID,
    FOOTER_QUIT_ID,
    FOOTER_RESTART_ID,
    FOOTER_RESET_ID,
    NON_CONFIDENTIAL_MODE_LABEL,
    COMMAND_BAR_FILE_ID,
    COMMAND_BAR_NOTEBOOK_ID,
    TOP_DELETE_ID,
    TOP_MOVE_TO_TRASH_ID,
    TOP_NEW_FOLDER_ID,
    TOP_PERMANENT_DELETE_TRASH_ID,
    TOP_RESTORE_TRASH_ID,
    TOP_SAVE_DOCUMENT_ID,
    TOP_SAVE_SHORT_SUMMARY_ID,
    TOP_TERMINAL_ACCEPT_ID,
    TOP_TERMINAL_DRAFT_ID,
    TOP_TERMINAL_NEW_CHAT_ID,
    TOP_TERMINAL_REJECT_ID,
    TOP_TERMINAL_REWRITE_ID,
    TOP_TERMINAL_SAVE_ID,
    TOP_TERMINAL_SEARCH_ID,
    TOP_UPDATE_ITEM_ID,
    QualShellApp,
)
from exegesis_textual.layout.trust_modals import ProjectUnlockModal
from exegesis_textual.services.project_fixtures import reset_default_demo_project
from exegesis_textual.panes.document_pane import (
    CURRENT_DRAFT_SLUG,
    DOCUMENT_FIXTURES,
    DOCUMENT_SAVE_BUTTON_ID,
    DOCUMENT_TABBED_CONTENT_ID,
    DocumentPane,
    PendingRewritePreview,
    clean_generated_draft_text,
    generated_text_insert_location,
    insert_generated_text_at_range,
    new_document_registry,
    render_review_document_rich,
    render_review_document_text,
)
from exegesis_textual.panes.basket_pane import (
    BASKET_DOCUMENTS_LIST_ID,
    BasketEntry,
    BasketPane,
    basket_entry_prompt,
)
from exegesis_textual.panes.inspector_pane import (
    INSPECTOR_EXCERPT_TEXT_ID,
    INSPECTOR_MARKDOWN_ID,
    INSPECTOR_SAVE_SHORT_SUMMARY_ID,
    INSPECTOR_SUMMARY_ACTIONS_ID,
    InspectorPane,
    render_inspector_markdown,
)
from exegesis_textual.panes.project_pane import (
    PROJECT_BROWSER_LABEL_WRAP_WIDTH,
    PROJECT_DELETE_ID,
    PROJECT_TRASH_DELETE_ID,
    PROJECT_TRASH_RESTORE_ID,
    ProjectBrowserTree,
    ProjectPane,
    ProjectTitle,
)
from exegesis_textual.services.credentials import (
    CLAUDE_ACCOUNT,
    CredentialStoreError,
    GOOGLE_ACCOUNT,
    InMemoryCredentialStore,
    KEYRING_SERVICE,
    LOCAL_OPENAI_ACCOUNT,
    MISTRAL_ACCOUNT,
    OPENAI_ACCOUNT,
    UnavailableCredentialStore,
)
from exegesis_textual.services.project_security import ProjectCredentialStore
from exegesis_textual.services.model_settings import (
    CLAUDE_FABLE_MODEL,
    CLAUDE_HAIKU_MODEL,
    CLAUDE_OPUS_MODEL,
    CLAUDE_PROVIDER,
    CLAUDE_SONNET_MODEL,
    CONTEXT_1M_TOKENS,
    CONTEXT_1M_TOKENS,
    CONTEXT_256K_TOKENS,
    GOOGLE_GEMINI_HYDROGEN_MODEL,
    GOOGLE_PROVIDER,
    LOCAL_OPENAI_PROVIDER,
    ModelSettings,
    MISTRAL_LARGE_MODEL,
    MISTRAL_MEDIUM_MODEL,
    OPENAI_GPT_55_MODEL,
    OPENAI_PROVIDER,
    ProviderModelProfile,
    is_loopback_endpoint,
    load_model_settings,
    normalize_local_openai_base_url,
    reasoning_options_for_model,
    save_model_settings,
)
from exegesis_textual.services.projects import (
    CONFIDENTIALITY_CONFIDENTIAL,
    ProjectRecord,
    LOCAL_DEVELOPER_ENV,
    TEXTUAL_SETTINGS_PATH_ENV,
    textual_settings_path,
)
from exegesis_textual.workflow.mistral_chat import (
    DEFAULT_SYSTEM_PROMPT_PATH,
    DEFAULT_MISTRAL_MODEL,
    ChatEvent,
    ChatMessage,
    MistralChatBackend,
    ShellChatContext,
)
from exegesis_textual.workflow.rewrite_adapter import MockRewriteSessionAdapter
from exegesis_textual.workflow.cards import RewriteReviewHistoryCard
from exegesis_textual.workflow.workflow_pane import (
    generation_context_digest,
    generation_context_summary,
    EMPTY_CONTEXT_USAGE_TEXT,
    PRIMARY_CHAT_SLUG,
    WORKFLOW_COMPOSER_INPUT_ID,
    WORKFLOW_COMPACT_CHAT_ID,
    WORKFLOW_DRAFT_ID,
    WORKFLOW_REWRITE_SELECTION_ID,
    WORKFLOW_SEARCH_ID,
    WORKFLOW_SEND_ID,
    HistoryCompactionEntry,
    HistoryCompactionPromptEntry,
    HistoryReasoningEntry,
    HistoryRewriteEntry,
    HistorySearchEntry,
    HistoryStatusEntry,
    HistoryTextEntry,
    NON_CONFIDENTIAL_TRANSCRIPT_WARNING,
    SearchResultItem,
    SearchResultMatch,
    SearchResultsCard,
    WorkflowChat,
    WorkflowPane,
    ActionRequestCard,
    ActionResultCard,
    HistoryActionRequestEntry,
    HistoryActionResultEntry,
    clipped_rewrite_card_text,
    _display_document_type,
)
from exegesis_textual.widgets import SystemClipboardInput


def _audit_text(audit_log) -> str:
    """The audit log's events as text; it keeps them only in its encrypted database."""
    return "\n".join(json.dumps({"name": e.name, "metadata": e.metadata}, sort_keys=True, default=str) for e in audit_log.read_events())


DEMO_MEMO_FOLDER = "fieldwork/round_1"
DEMO_MEMO_DOCUMENT_ID = f"memos/{DEMO_MEMO_FOLDER}/data_memo_1.md"


def _project_content_exists(app, path):
    path = Path(path).resolve()
    store = app._engine_adapter.service._project_store
    if store and getattr(store, "database_only", False) and path.is_relative_to(store.project_root.resolve()):
        assert not Path(path).exists(), "Plaintext project content was recreated"
        return store.exists(path.relative_to(store.project_root.resolve()).as_posix())
    return Path(path).exists()


def _project_content(app, path):
    path = Path(path).resolve()
    store = app._engine_adapter.service._project_store
    if store and getattr(store, "database_only", False) and path.is_relative_to(store.project_root.resolve()):
        assert not Path(path).exists(), "Plaintext project content was recreated"
        return app._engine_adapter.read_document(path.relative_to(store.project_root.resolve()).as_posix())
    return Path(path).read_text(encoding="utf-8")


class FakeBackend:
    def __init__(self, configured: bool = True) -> None:
        self._configured = configured
        self.last_mode: str | None = None
        self.last_context: ShellChatContext | None = None
        self.cancelled_chats: list[str] = []

    def is_configured(self) -> bool:
        return self._configured

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, messages
        self.last_mode = request_mode
        self.last_context = shell_context
        await asyncio.sleep(0)
        first = "hello " if request_mode == "chat" else "Drafted " if request_mode == "draft" else "Rewritten "
        second = "world" if request_mode == "chat" else "paragraph." if request_mode == "draft" else "section."
        yield ChatEvent(kind="assistant_delta", text=first)
        await asyncio.sleep(0)
        yield ChatEvent(kind="assistant_delta", text=second)
        yield ChatEvent(kind="assistant_done")

    def cancel(self, chat_slug: str) -> None:
        self.cancelled_chats.append(chat_slug)


class ReasoningBackend(FakeBackend):
    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, messages, shell_context, request_mode
        await asyncio.sleep(0)
        yield ChatEvent(kind="reasoning_delta", text="reasoning ")
        yield ChatEvent(kind="assistant_delta", text="answer")
        yield ChatEvent(kind="assistant_done", replay_content=[{"type": "thinking", "thinking": "reasoning "}, {"type": "text", "text": "answer"}])


class NoDoneBackend(FakeBackend):
    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, messages, shell_context, request_mode, tools
        await asyncio.sleep(0)
        yield ChatEvent(kind="assistant_delta", text="completed without explicit done")


class ToolCallWithPreambleBackend(FakeBackend):
    def __init__(self, tool_call: ToolCallRequest) -> None:
        super().__init__(configured=True)
        self.tool_call = tool_call

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, messages, shell_context, request_mode, tools
        await asyncio.sleep(0)
        yield ChatEvent(kind="assistant_delta", text="I will rewrite the user's request into a more detailed prompt.")
        yield ChatEvent(kind="tool_call", tool_call=self.tool_call)


class DelayedToolCallWithPreambleBackend(FakeBackend):
    def __init__(self, tool_call: ToolCallRequest) -> None:
        super().__init__(configured=True)
        self.tool_call = tool_call
        self.preamble_sent = asyncio.Event()
        self.release_tool_call = asyncio.Event()

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, messages, shell_context, request_mode, tools
        await asyncio.sleep(0)
        yield ChatEvent(kind="assistant_delta", text="I will rewrite the user's request into a more detailed prompt.")
        self.preamble_sent.set()
        await self.release_tool_call.wait()
        yield ChatEvent(kind="tool_call", tool_call=self.tool_call)


class SequencedDraftBackend(FakeBackend):
    def __init__(self, draft_outputs: list[str]) -> None:
        super().__init__(configured=True)
        self.draft_outputs = draft_outputs
        self.prompts: list[str] = []

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug
        self.last_mode = request_mode
        self.last_context = shell_context
        latest_user_message = next((message.content for message in reversed(messages) if message.role == "user"), "")
        self.prompts.append(latest_user_message)
        await asyncio.sleep(0)
        if request_mode == "draft":
            text = self.draft_outputs.pop(0)
        else:
            text = "hello world"
        yield ChatEvent(kind="assistant_delta", text=text)
        yield ChatEvent(kind="assistant_done")


class DraftProvenanceBackend(FakeBackend):
    """Draft backend that reports provider model identity like a live response."""

    PRODUCING_MODEL = "mistral-large-2411"

    def __init__(self, draft_outputs: list[str]) -> None:
        super().__init__(configured=True)
        self.draft_outputs = draft_outputs
        self.response_ids: list[str] = []

    def model_settings(self) -> ModelSettings:
        return ModelSettings(model=MISTRAL_LARGE_MODEL)

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, messages, tools
        self.last_mode = request_mode
        self.last_context = shell_context
        await asyncio.sleep(0)
        text = self.draft_outputs.pop(0) if request_mode in {"draft", "rewrite"} else "hello world"
        response_id = f"resp-draft-{len(self.response_ids) + 1:03d}"
        self.response_ids.append(response_id)
        yield ChatEvent(kind="assistant_delta", text=text)
        yield ChatEvent(
            kind="assistant_done",
            replay_content={
                "id": response_id,
                "object": "chat.completion",
                "model": self.PRODUCING_MODEL,
            },
        )


class SequencedRewriteBackend(FakeBackend):
    def __init__(self, rewrite_outputs: list[str]) -> None:
        super().__init__(configured=True)
        self.rewrite_outputs = rewrite_outputs
        self.prompts: list[str] = []

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug
        self.last_mode = request_mode
        self.last_context = shell_context
        latest_user_message = next((message.content for message in reversed(messages) if message.role == "user"), "")
        self.prompts.append(latest_user_message)
        await asyncio.sleep(0)
        if request_mode == "rewrite":
            text = self.rewrite_outputs.pop(0)
        else:
            text = "hello world"
        yield ChatEvent(kind="assistant_delta", text=text)
        yield ChatEvent(kind="assistant_done")


class ContextLimitBackend(FakeBackend):
    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, messages
        self.last_mode = request_mode
        self.last_context = shell_context
        await asyncio.sleep(0)
        yield ChatEvent(kind="error", error="context length exceeded for this model")


class RateLimitBackend(FakeBackend):
    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, messages
        self.last_mode = request_mode
        self.last_context = shell_context
        await asyncio.sleep(0)
        yield ChatEvent(
            kind="error",
            error=(
                "Mistral rate limit reached.\n\n"
                "Try again in about 1 minute.\n\n"
                "This request was not completed. Reduce basket context, use excerpts instead of whole files, "
                "or wait before trying again."
            ),
        )


class SlowSummaryBackend(FakeBackend):
    def __init__(self) -> None:
        super().__init__(configured=True)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, messages
        self.last_mode = request_mode
        self.last_context = shell_context
        self.started.set()
        await self.release.wait()
        yield ChatEvent(kind="assistant_delta", text="Slow summary complete.")
        yield ChatEvent(kind="assistant_done")


class ToolCallBackend(FakeBackend):
    def __init__(self, tool_call: ToolCallRequest, follow_up: str = "Tool result acknowledged.") -> None:
        super().__init__(configured=True)
        self.tool_call = tool_call
        self.follow_up = follow_up
        self.calls = 0
        self.seen_tools: list[object] = []

    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, shell_context
        self.last_mode = request_mode
        self.seen_tools.append(tools)
        self.calls += 1
        await asyncio.sleep(0)
        if self.calls == 1:
            yield ChatEvent(kind="tool_call", tool_call=self.tool_call)
            return
        latest_tool_text = next((message.content for message in reversed(messages) if message.role == "tool"), "")
        yield ChatEvent(kind="assistant_delta", text=f"{self.follow_up} {latest_tool_text}".strip())
        yield ChatEvent(kind="assistant_done")


class ToolCallWithReasoningFollowUpBackend(ToolCallBackend):
    async def stream_reply(
        self,
        chat_slug: str,
        messages: list[ChatMessage],
        shell_context: ShellChatContext,
        request_mode: str = "chat",
        tools: object | None = None,
    ):
        del chat_slug, shell_context
        self.last_mode = request_mode
        self.seen_tools.append(tools)
        self.calls += 1
        await asyncio.sleep(0)
        if self.calls == 1:
            yield ChatEvent(kind="tool_call", tool_call=self.tool_call)
            return
        latest_tool_text = next((message.content for message in reversed(messages) if message.role == "tool"), "")
        yield ChatEvent(kind="reasoning_delta", text="tool follow-up thinking")
        yield ChatEvent(kind="assistant_delta", text=f"Tool follow-up answer. {latest_tool_text}".strip())
        yield ChatEvent(kind="assistant_done")


class ProjectBrowserTreeTests(unittest.TestCase):
    def test_moved_entry_becomes_cursor_target_after_conflict_removal(self) -> None:
        tree = ProjectBrowserTree()
        tree.remove_entry("project-lit-review")
        # This unmounted unit proves cursor identity; the Pilot case covers scroll/render.
        with patch.object(tree, "scroll_to_node"):
            result = tree.move_entry("project-demo-essay", category="Memos", title="Moved memo.md", location="memos/nested/moved_memo.md")
        self.assertIsNotNone(result)
        self.assertIs(tree.cursor_node, tree._entry_nodes["project-demo-essay"])
        self.assertEqual(tree.cursor_node.data.title, "Moved memo.md")

    def test_long_project_entry_titles_render_as_continuation_rows(self) -> None:
        tree = ProjectBrowserTree()
        _ = tree._tree_lines
        node = tree._entry_nodes["project-notebook"]
        line = next(line for line in tree._tree_lines if line.node is node)
        wrapped = tree._wrapped_title_lines(
            "Transcript 1 - Participant 1 - 5.1.26",
            width=tree._available_label_width(line.path),
        )

        self.assertGreater(len(wrapped), 1)
        self.assertTrue(all(len(line) <= PROJECT_BROWSER_LABEL_WRAP_WIDTH for line in wrapped))
        self.assertIn(wrapped[1], [line.plain for line in tree._wrapped_continuations.values()])

    def test_unmark_collapses_to_remaining_single_selection(self) -> None:
        tree = ProjectBrowserTree()
        _ = tree._tree_lines
        tree._normal_click_anchor_slug = "project-demo-essay"

        tree.toggle_marked_entry("project-demo-essay")
        tree.toggle_marked_entry("project-lit-review")
        self.assertEqual(
            {info.slug for info in tree.marked_entry_infos(kinds={"entry"})},
            {"project-demo-essay", "project-lit-review"},
        )

        tree.toggle_marked_entry("project-demo-essay")

        self.assertEqual(tree.marked_entry_infos(kinds={"entry"}), ())
        self.assertEqual(tree.selected_info().slug, "project-lit-review")
        self.assertIs(tree.cursor_node, tree._entry_nodes["project-lit-review"])
        self.assertFalse(tree._entry_nodes["project-lit-review"].label.plain.startswith("[*] "))
        self.assertFalse(tree._entry_nodes["project-demo-essay"].label.plain.startswith("[*] "))
        self.assertEqual(tree._normal_click_anchor_slug, "project-lit-review")

    def test_shift_click_uses_remaining_single_selection_without_resurrecting_removed_item(self) -> None:
        tree = ProjectBrowserTree()
        _ = tree._tree_lines

        tree._normal_click_anchor_slug = "project-demo-essay"
        tree.toggle_marked_entry("project-demo-essay")
        tree.toggle_marked_entry("project-lit-review")

        demo_node = tree._entry_nodes["project-demo-essay"]
        asyncio.run(
            tree._on_click(
                events.Click(
                    tree,
                    x=0,
                    y=demo_node._line,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=True,
                    meta=False,
                    ctrl=False,
                    style=Style(meta={"line": demo_node._line}),
                )
            )
        )
        self.assertEqual(tree.marked_entry_infos(kinds={"entry"}), ())
        self.assertEqual(tree.selected_info().slug, "project-lit-review")
        self.assertIs(tree.cursor_node, tree._entry_nodes["project-lit-review"])
        self.assertEqual(tree._normal_click_anchor_slug, "project-lit-review")

        notebook_node = tree._entry_nodes["project-notebook"]
        asyncio.run(
            tree._on_click(
                events.Click(
                    tree,
                    x=0,
                    y=notebook_node._line,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=True,
                    meta=False,
                    ctrl=False,
                    style=Style(meta={"line": notebook_node._line}),
                )
            )
        )

        self.assertEqual(
            {info.slug for info in tree.marked_entry_infos(kinds={"entry"})},
            {"project-lit-review", "project-notebook"},
        )
        self.assertFalse(str(tree._entry_nodes["project-demo-essay"].label).startswith("[*] "))
        self.assertTrue(tree._entry_nodes["project-lit-review"].label.plain.startswith("[*] "))

    def test_space_toggles_folders_but_marks_file_entries(self) -> None:
        tree = ProjectBrowserTree()
        _ = tree._tree_lines
        folder_node = tree._folder_nodes[("Memos", "fieldwork")]

        tree.cursor_line = folder_node._line
        self.assertTrue(folder_node.is_expanded)
        tree.action_toggle_marked_cursor()

        self.assertFalse(folder_node.is_expanded)
        self.assertEqual(tree.marked_entry_infos(kinds={"entry"}), ())

        _ = tree._tree_lines
        entry_node = tree._entry_nodes["project-root-memo"]
        tree.cursor_line = entry_node._line
        tree.action_toggle_marked_cursor()

        self.assertEqual(
            {info.slug for info in tree.marked_entry_infos(kinds={"entry"})},
            {"project-root-memo"},
        )

    def test_folder_click_toggles_expand_collapse(self) -> None:
        tree = ProjectBrowserTree()
        _ = tree._tree_lines
        folder_node = tree._folder_nodes[("Memos", "fieldwork")]
        self.assertTrue(folder_node.is_expanded)

        asyncio.run(
            tree._on_click(
                events.Click(
                    tree,
                    x=0,
                    y=folder_node._line,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                    style=Style(meta={"line": folder_node._line}),
                )
            )
        )

        self.assertFalse(folder_node.is_expanded)
        self.assertEqual(tree.cursor_line, folder_node._line)

    def test_folder_label_click_with_node_metadata_toggles_expand_collapse(self) -> None:
        tree = ProjectBrowserTree()
        _ = tree._tree_lines
        folder_node = tree._folder_nodes[("Memos", "fieldwork")]
        self.assertTrue(folder_node.is_expanded)

        asyncio.run(
            tree._on_click(
                events.Click(
                    tree,
                    x=2,
                    y=0,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                    style=Style(meta={"node": folder_node._id}),
                )
            )
        )

        self.assertFalse(folder_node.is_expanded)
        self.assertEqual(tree.cursor_line, folder_node._line)

    def test_nested_entries_wrap_with_available_indented_width(self) -> None:
        tree = ProjectBrowserTree()
        _ = tree._tree_lines

        nested_transcript = tree._entry_nodes["project-notebook"]
        line = next(line for line in tree._tree_lines if line.node is nested_transcript)
        wrapped_lines = tree._wrapped_title_lines(
            nested_transcript.data.title,
            width=tree._available_label_width(line.path),
        )

        self.assertGreater(len(wrapped_lines), 1)
        self.assertEqual(str(nested_transcript.label), wrapped_lines[0])
        self.assertTrue(
            any(text.plain in wrapped_lines[1:] for text in tree._wrapped_continuations.values())
        )

    def test_shift_click_on_wrapped_continuation_marks_entry_once(self) -> None:
        tree = ProjectBrowserTree()
        _ = tree._tree_lines
        selected_node = tree._entry_nodes["project-root-memo"]
        wrapped_node = tree._entry_nodes["project-notebook"]
        tree.cursor_line = selected_node._line
        tree._normal_click_anchor_slug = selected_node.data.slug
        continuation_line = next(
            index
            for index, line in enumerate(tree._tree_lines)
            if line.node is wrapped_node and index in tree._wrapped_continuations
        )

        asyncio.run(
            tree._on_click(
                events.Click(
                    tree,
                    x=4,
                    y=continuation_line,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=True,
                    meta=False,
                    ctrl=False,
                    style=Style(meta={"line": continuation_line}),
                )
            )
        )

        self.assertEqual(
            {info.slug for info in tree.marked_entry_infos(kinds={"entry"})},
            {"project-root-memo", "project-notebook"},
        )

    def test_shift_click_keeps_normal_click_anchor_when_cursor_has_moved(self) -> None:
        tree = ProjectBrowserTree()
        tree.post_message = Mock()
        _ = tree._tree_lines
        first_node = tree._entry_nodes["project-root-memo"]
        second_node = tree._entry_nodes["project-lit-review"]

        asyncio.run(
            tree._on_click(
                events.Click(
                    tree,
                    x=0,
                    y=first_node._line,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                    style=Style(),
                )
            )
        )
        self.assertEqual(tree.selected_entry_info().slug, "project-root-memo")

        asyncio.run(
            tree._on_click(
                events.Click(
                    tree,
                    x=0,
                    y=second_node._line,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=True,
                    meta=False,
                    ctrl=False,
                    style=Style(),
                )
            )
        )

        self.assertEqual(
            {info.slug for info in tree.marked_entry_infos(kinds={"entry"})},
            {"project-root-memo", "project-lit-review"},
        )

    def test_shift_click_on_highlighted_entry_marks_that_entry(self) -> None:
        tree = ProjectBrowserTree()
        tree.post_message = Mock()
        _ = tree._tree_lines
        node = tree._entry_nodes["project-root-memo"]

        asyncio.run(
            tree._on_click(
                events.Click(
                    tree,
                    x=0,
                    y=node._line,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=False,
                    meta=False,
                    ctrl=False,
                    style=Style(),
                )
            )
        )
        self.assertEqual(tree.selected_entry_info().slug, "project-root-memo")

        asyncio.run(
            tree._on_click(
                events.Click(
                    tree,
                    x=0,
                    y=node._line,
                    delta_x=0,
                    delta_y=0,
                    button=1,
                    shift=True,
                    meta=False,
                    ctrl=False,
                    style=Style(),
                )
            )
        )

        self.assertEqual(
            {info.slug for info in tree.marked_entry_infos(kinds={"entry"})},
            {"project-root-memo"},
        )

    def test_project_title_double_click_requests_project_rename(self) -> None:
        title = ProjectTitle("Demo Project")
        event = Mock()
        event.chain = 2
        title.focus = Mock()
        title.post_message = Mock()

        title.on_click(event)

        title.focus.assert_called_once_with()
        event.stop.assert_called_once_with()
        title.post_message.assert_called_once()
        message = title.post_message.call_args.args[0]
        self.assertIsInstance(message, ProjectTitle.RenameRequested)
        self.assertIs(message.title, title)


class WorkflowTestApp(App[None]):
    def __init__(self, backend: FakeBackend) -> None:
        super().__init__()
        self._backend = backend
        self.messages: list[object] = []

    def compose(self) -> ComposeResult:
        yield WorkflowPane(backend=self._backend)

    def shell_chat_context(self) -> dict[str, str]:
        return {
            "project_name": "Test Project",
            "document_title": "current_draft.md",
            "document_type": "draft",
            "document_content": "# Current Draft\n\nExisting body.",
            "confidentiality_mode": "online",
            "basket_context": "[1] kind=excerpt\nsource_title=current_draft.md\nsource_type=draft\ncontent:\nSeed context",
        }

    def on_workflow_pane_search_result_selected(self, message: WorkflowPane.SearchResultSelected) -> None:
        self.messages.append(message)

    def on_workflow_pane_search_result_add_to_basket_requested(self, message: WorkflowPane.SearchResultAddToBasketRequested) -> None:
        self.messages.append(message)


class WorkflowActionDispatchTestApp(WorkflowTestApp):
    def __init__(self, backend: FakeBackend) -> None:
        super().__init__(backend)
        self.dispatched_actions: list[tuple[str, dict[str, object], str, bool]] = []

    async def dispatch_app_action(
        self,
        action_id: str,
        payload: dict[str, object] | None = None,
        source: str = "system",
        conversation_turn_id: str | None = None,
        *,
        confirmed: bool = False,
    ):
        del conversation_turn_id
        clean_payload = dict(payload or {})
        self.dispatched_actions.append((action_id, clean_payload, source, confirmed))
        if action_id == "search_documents":
            return AppActionResult(
                "completed",
                "Search found 1 matching document: current_draft.md.",
                data={"query": clean_payload.get("query", ""), "results": self.shell_search_documents(str(clean_payload.get("query", "")))},
            )
        if action_id == "add_document_to_basket" and clean_payload.get("document") == "Transcript":
            return AppActionResult(
                "refused",
                "Transcripts and transcript excerpts require a confidential local model. Anonymize and save excerpts in a memo or summary first.",
            )
        if action_id == "add_document_to_basket" and not confirmed:
            return AppActionResult("pending_confirmation", "Add document requires confirmation.")
        if action_id in {"draft_into_document", "rewrite_selection"} and source == "model_tool" and not confirmed:
            return AppActionResult("pending_confirmation", "Review the document target before generating.")
        if action_id == "update_selected_project_item" and not confirmed:
            return AppActionResult(
                "pending_confirmation",
                "memos/data_memo_1.md already exists. Replace it or enter a different name.",
                card={
                    "type": "action_request",
                    "action_id": action_id,
                    "label": "Update item",
                    "payload": clean_payload,
                    "options": [
                        {"label": "Replace", "payload": {"duplicate_action": "replace"}},
                        {"label": "Rename", "payload": {"duplicate_action": "rename"}},
                        {"label": "Cancel", "payload": {"duplicate_action": "cancel"}, "cancel": True},
                    ],
                    "input": {"name": "duplicate_title", "placeholder": "Alternate file name"},
                },
            )
        return AppActionResult("completed", f"{action_id} completed.")

    def shell_search_documents(self, query: str) -> list[dict[str, object]]:
        return [
            {
                "document_slug": CURRENT_DRAFT_SLUG,
                "title": "current_draft.md",
                "document_type": "draft",
                "snippet": f"Match for {query}",
                "token_count": 12,
                "location": "current_draft.md",
                "match_range": (0, len(query)),
                "matches": [{"snippet": f"Match for {query}", "match_range": (0, len(query))}],
            }
        ]


class WorkflowTranscriptActionDispatchTestApp(WorkflowActionDispatchTestApp):
    def shell_chat_context(self) -> dict[str, str]:
        return {
            "project_name": "Test Project",
            "document_title": "Transcript 1",
            "document_type": "transcript",
            "document_content": "Sensitive transcript text should stay withheld.",
            "confidentiality_mode": "online",
            "basket_context": "",
        }


class SlowWorkflowActionDispatchTestApp(WorkflowActionDispatchTestApp):
    def __init__(self, backend: FakeBackend) -> None:
        super().__init__(backend)
        self.dispatch_started = asyncio.Event()
        self.dispatch_release = asyncio.Event()

    async def dispatch_app_action(
        self,
        action_id: str,
        payload: dict[str, object] | None = None,
        source: str = "system",
        conversation_turn_id: str | None = None,
        *,
        confirmed: bool = False,
    ):
        self.dispatch_started.set()
        await self.dispatch_release.wait()
        return await super().dispatch_app_action(
            action_id,
            payload,
            source,
            conversation_turn_id,
            confirmed=confirmed,
        )


class WorkflowTranscriptTestApp(WorkflowTestApp):
    def shell_chat_context(self) -> dict[str, str]:
        return {
            "project_name": "Test Project",
            "document_title": "Transcript 1",
            "document_type": "transcript",
            "document_content": "Sensitive transcript text should stay withheld.",
            "confidentiality_mode": "online",
            "basket_context": "",
        }


class WorkflowHugeFixedContextApp(WorkflowTestApp):
    def shell_chat_context(self) -> dict[str, str]:
        context = super().shell_chat_context()
        context["basket_context"] = "Huge basket context. " * 70_000
        return context


class WorkflowDraftTestApp(App[None]):
    def __init__(self, backend: FakeBackend) -> None:
        super().__init__()
        self._backend = backend

    def compose(self) -> ComposeResult:
        yield DocumentPane()
        yield WorkflowPane(backend=self._backend)

    def shell_chat_context(self) -> dict[str, str]:
        document = self.query_one(DocumentPane).active_document
        return {
            "project_name": "Test Project",
            "document_title": document.title,
            "document_type": document.document_type,
            "document_content": document.content,
            "confidentiality_mode": "online",
            "basket_context": "[1] kind=excerpt\nsource_title=current_draft.md\nsource_type=draft\ncontent:\nSeed context",
        }

    def on_workflow_pane_draft_requested(self, message: WorkflowPane.DraftRequested) -> None:
        document_pane = self.query_one(DocumentPane)
        active = document_pane.active_document
        preview = document_pane.show_pending_generated_text(
            slug=active.slug,
            patch_id="draft-test-proposal",
            generated_text=message.generated_text,
            instruction_text=message.instruction_text,
            source_chat_slug=message.chat_slug,
            target_range=message.target_range,
            block_insert=message.block_insert,
        )
        if preview is not None:
            self.query_one(WorkflowPane).show_patch_review(
                PatchReviewCardData(
                    patch_id=preview.patch_id,
                    document_title=active.title,
                    instruction_text=preview.instruction_text,
                    source_chat_slug=preview.source_chat_slug,
                    original_text=preview.original_text,
                    proposed_text=preview.proposed_text,
                    document_slug=preview.document_slug,
                    target_range=preview.target_range,
                    block_insert=preview.block_insert,
                )
            )


class GenerationAwareMockRewriteAdapter(MockRewriteSessionAdapter):
    def revise_selection(self, *, generation=None, **kwargs):
        return super().revise_selection(**kwargs)


async def _request_and_confirm_file_trash(app, pilot):
    from exegesis_textual.layout.trust_modals import ChoiceModal
    await app._delete_selected_project_document()
    if isinstance(app.screen, ChoiceModal) and app.screen.title_text == "Move to Trash":
        assert app.screen.query_one("#trust-cancel", Button).variant == "default"
        assert app.screen.query_one("#trust-delete", Button).variant == "warning"
        assert await pilot.click("#trust-delete")
        await pilot.pause()


class ShellWorkflowTestApp(QualShellApp):
    def __init__(
        self,
        backend: FakeBackend,
        projects_base_dir: Path | None = None,
        use_real_rewrite: bool = False,
    ) -> None:
        use_mock_rewrite = not use_real_rewrite and projects_base_dir is None
        self._fixture_tmp = None
        if projects_base_dir is None and not os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR"):
            self._fixture_tmp = tempfile.TemporaryDirectory()
            projects_base_dir = Path(self._fixture_tmp.name)
        super().__init__(workflow_backend=backend, projects_base_dir=projects_base_dir)
        self._backend = backend
        self._current_project_name = "Demo Project"
        self._current_project_slug = "demo-project"
        self._project_root = self._projects_base_dir / "demo-project"
        self._engine_adapter.open_project(self._project_root)
        self._ensure_default_project_documents()
        self._map_default_project_documents()
        self._rewrite_adapter.set_document_mapping(self._document_id_by_slug)
        self._project_ready = True
        if use_mock_rewrite:
            self._rewrite_adapter = GenerationAwareMockRewriteAdapter()

    async def _run_startup_prompts(self):
        # These legacy workflow cases start after authentication. Dedicated
        # trust_ui tests exercise actual setup, passwords and recovery screens.
        self._index_timer.stop()
        self.query_one("#shell-body").disabled = False

    def _switch_project(self, project_name, *, created, project_slug=None, confidentiality=None, engine_adapter=None, document_contents=None):
        if engine_adapter is None:
            from exegesis_textual.engine_adapter import ShellEngineAdapter
            engine_adapter = ShellEngineAdapter(trusted_ui_boundary=True)
            target = self._projects_base_dir / (project_slug or self._safe_project_dir_name(project_name))
            engine_adapter.open_project(target)
        super()._switch_project(project_name, created=created, project_slug=project_slug,
            confidentiality=confidentiality, engine_adapter=engine_adapter, document_contents=document_contents)

    def shell_search_documents(self, query: str) -> list[dict[str, object]]:
        return [
            {
                "document_slug": CURRENT_DRAFT_SLUG,
                "title": "current_draft.md",
                "document_type": "draft",
                "snippet": f"Match for {query}",
                "token_count": 12,
                "location": "current_draft.md",
            }
        ]

    def shell_rewrite_context(self) -> dict[str, object] | None:
        return {
            "document_slug": CURRENT_DRAFT_SLUG,
            "document_title": "current_draft.md",
            "target_range": (0, 5),
            "original_text": DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content[:5],
        }


class ShellConfidentialityModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # Match the file picker's physical paths, including macOS's /var alias.
        self.enterContext(patch("tempfile.tempdir", str(Path(tempfile.gettempdir()).resolve())))
        settings = tempfile.TemporaryDirectory()
        self.addCleanup(settings.cleanup)
        isolated = patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(settings.name) / "settings.json"),
            "EXEGESIS_TEXTUAL_PROJECTS_DIR": str(Path(settings.name) / "projects"),
        })
        isolated.start()
        self.addCleanup(isolated.stop)
        self._previous_local_developer = os.environ.get("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER")
        os.environ["EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"] = "1"

    def tearDown(self) -> None:
        if self._previous_local_developer is None:
            os.environ.pop("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER", None)
        else:
            os.environ["EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"] = self._previous_local_developer

    async def test_shell_is_fixed_non_confidential_mode(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            footer = app.query_one(f"#{FOOTER_CONFIDENTIALITY_ID}", Button)
            self.assertEqual(footer.label.plain, NON_CONFIDENTIAL_MODE_LABEL)
            self.assertEqual(app.shell_chat_context()["confidentiality_mode"], "non-confidential")
            from unittest.mock import AsyncMock
            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch, \
                 patch.object(app, "_open_model_settings", new_callable=AsyncMock) as open_settings:
                self.assertTrue(await pilot.click(f"#{FOOTER_CONFIDENTIALITY_ID}"))
                await pilot.pause()
                dispatch.assert_awaited_once_with("model_settings", source="button")
                open_settings.assert_awaited_once_with(first_launch=False)

    async def test_local_model_footer_uses_confidential_badge(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            from exegesis_textual.services.model_settings import ModelSettings
            with patch("exegesis_textual.layout.project_controller.load_model_settings", return_value=ModelSettings(provider="local_openai", model="synthetic-local")):
                app._sync_footer_bar()

            footer = app.query_one(f"#{FOOTER_CONFIDENTIALITY_ID}", Button)
            self.assertEqual(footer.label.plain, "Confidential")
            self.assertTrue(footer.has_class("confidential"))
            self.assertFalse(footer.has_class("non-confidential"))
            self.assertNotEqual(str(footer.styles.background), "#ff1744")

    async def test_empty_projects_root_creates_demo_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
            try:
                with patch("exegesis_textual.layout.shell.textual_projects_dir", return_value=Path(tmp)):
                    app = ShellWorkflowTestApp(FakeBackend(configured=True), projects_base_dir=Path(tmp))
                    async with app.run_test() as pilot:
                        await pilot.pause()

                        project_root = Path(tmp) / "demo-project"
                        self.assertEqual(app._current_project_name, "Demo Project")
                        self.assertEqual(app._project_root, project_root)
                        self.assertIn("current-draft", app._document_id_by_slug)
                        self.assertTrue(_project_content_exists(app, project_root / "drafts" / "current_draft.md"))
                        self.assertTrue(_project_content_exists(app, project_root / DEMO_MEMO_DOCUMENT_ID))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_active_project_rename_moves_folder_and_updates_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    app._handle_new_project_result("Field Project")
                    await pilot.pause()
                    old_root = Path(tmp) / "field-project"
                    self.assertTrue(old_root.exists())

                    app._handle_active_project_rename_result("Renamed Field Project")
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()

                    new_root = Path(tmp) / "renamed-field-project"
                    self.assertFalse(old_root.exists())
                    self.assertTrue(_project_content_exists(app, new_root / "drafts" / "current_draft.md"))
                    self.assertEqual(app._current_project_name, "Renamed Field Project")
                    self.assertEqual(app._project_root, new_root)
                    self.assertIn(
                        '"name": "Renamed Field Project"',
                        (new_root / ".exegesis" / "project.json").read_text(encoding="utf-8"),
                    )
                    self.assertEqual(app.query_one(ProjectPane)._project_name, "Renamed Field Project")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_full_transcript_cannot_be_added_to_basket(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.query_one(DocumentPane).open_document("project-notebook")
            await pilot.pause()
            await app.action_add_file_to_basket()
            await pilot.pause()
            self.assertNotIn("project-notebook", app._serialize_basket_context())

    async def test_notebook_can_restore_trashed_transcript_in_non_confidential_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                tool_call = ToolCallRequest(
                    provider="mistral",
                    tool_name="restore_trash_item",
                    arguments={},
                    raw_call_id="call-restore-transcript",
                )
                app = ShellWorkflowTestApp(ToolCallBackend(tool_call))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    await app._create_project_document("Transcripts")
                    await pilot.pause()
                    transcript_slug = app.query_one(DocumentPane).active_document.slug
                    transcript_id = app._document_id_by_slug[transcript_slug]
                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[transcript_slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())
                    tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                    await app.query_one(DocumentPane).open_document(trash_slug, focus=False)
                    await pilot.pause()

                    workflow = app.query_one(WorkflowPane)
                    app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Restore this transcript from the trash."
                    workflow.send_active_message()
                    for _ in range(6):
                        await pilot.pause()

                    self.assertFalse(any(isinstance(entry, HistoryStatusEntry) and "full transcripts" in entry.content.casefold() for entry in workflow.active_chat.history_entries))
                    request_entries = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryActionRequestEntry)]
                    self.assertEqual(len(request_entries), 1)
                    self.assertEqual(request_entries[0].action_id, "restore_trash_item")

                    await workflow.on_action_request_card_confirm_requested(
                        ActionRequestCard.ConfirmRequested(ActionRequestCard(request_entries[0]), request_entries[0])
                    )
                    await pilot.pause()
                    await pilot.pause()

                    self.assertNotIn(trash_slug, app._trash_id_by_slug)
                    self.assertIn(transcript_id, app._document_id_by_slug.values())
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_notebook_can_restore_named_nested_trashed_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                tool_call = ToolCallRequest(
                    provider="openai",
                    tool_name="restore_trash_item",
                    arguments={"document": "Transcript 1 - Participant 1 - 5.1.26"},
                    raw_call_id="call-restore-named-transcript",
                )
                app = ShellWorkflowTestApp(ToolCallBackend(tool_call))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    transcript_slug = "project-notebook"
                    transcript_id = app._document_id_by_slug[transcript_slug]
                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[transcript_slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())
                    self.assertNotIn(transcript_slug, app._document_id_by_slug)

                    tree.move_cursor(tree._entry_nodes[CURRENT_DRAFT_SLUG], animate=False)
                    await app.query_one(DocumentPane).open_document(CURRENT_DRAFT_SLUG, focus=False)
                    await pilot.pause()

                    workflow = app.query_one(WorkflowPane)
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Restore Transcript 1 from the trash."
                    workflow.send_active_message()
                    for _ in range(6):
                        await pilot.pause()

                    request_entries = [
                        entry
                        for entry in workflow.active_chat.history_entries
                        if isinstance(entry, HistoryActionRequestEntry)
                    ]
                    self.assertEqual(len(request_entries), 1)
                    self.assertEqual(request_entries[0].action_id, "restore_trash_item")

                    await workflow.on_action_request_card_confirm_requested(
                        ActionRequestCard.ConfirmRequested(ActionRequestCard(request_entries[0]), request_entries[0])
                    )
                    await pilot.pause()
                    await pilot.pause()

                    self.assertNotIn(trash_slug, app._trash_id_by_slug)
                    self.assertIn(transcript_id, app._document_id_by_slug.values())
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_model_can_restore_trash_item_by_same_partial_title_used_to_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    created = await app.dispatch_app_action(
                        "create_transcript",
                        {"title": "Alpha Restore Transcript"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(created.status, "completed")
                    created_slug = next(
                        slug
                        for slug, fixture in DOCUMENT_FIXTURES.items()
                        if fixture.title == "Alpha Restore Transcript.md"
                    )
                    transcript_id = app._document_id_by_slug[created_slug]
                    unbound = await app.dispatch_app_action(
                        "move_document_to_trash", {"document": "Alpha Restore"}, source="model_tool", confirmed=True,
                    )
                    self.assertEqual(unbound.status, "failed")
                    self.assertTrue(app._engine_adapter.project_store.exists(transcript_id))
                    proposed_move = await app.dispatch_app_action(
                        "move_document_to_trash", {"document": "Alpha Restore"}, source="model_tool",
                    )
                    self.assertEqual(proposed_move.status, "pending_confirmation")
                    moved = await app.dispatch_app_action(
                        "move_document_to_trash",
                        proposed_move.card["payload"],
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(moved.status, "completed")
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())
                    [move_request] = app._engine_adapter.project_store.db.get_audit_events("action.request.delete_document")
                    self.assertEqual(move_request["payload"]["source"], "model_tool")
                    self.assertEqual(move_request["payload"]["confirmation_source"], "user_ui")
                    self.assertIs(move_request["payload"]["confirmed"], True)

                    unbound = await app.dispatch_app_action(
                        "restore_trash_item", {"trash_item": "Alpha Restore"}, source="model_tool", confirmed=True,
                    )
                    self.assertEqual(unbound.status, "failed")
                    self.assertIn(trash_slug, app._trash_id_by_slug)
                    pending = await app.dispatch_app_action(
                        "restore_trash_item", {"trash_item": "Alpha Restore"}, source="model_tool",
                    )
                    self.assertEqual(pending.status, "pending_confirmation")
                    reviewed = pending.card["payload"]
                    self.assertEqual(reviewed["trash_item"], trash_slug)

                    with patch.object(app._engine_adapter, "restore_trash_document", side_effect=RuntimeError("restore failed")):
                        failed = await app.dispatch_app_action("restore_trash_item", reviewed, source="model_tool", confirmed=True)
                    self.assertEqual(failed.status, "failed")
                    self.assertIn(trash_slug, app._trash_id_by_slug)

                    restored = await app.dispatch_app_action(
                        "restore_trash_item",
                        reviewed,
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()

                    self.assertEqual(restored.status, "completed")
                    self.assertNotIn(trash_slug, app._trash_id_by_slug)
                    self.assertIn(transcript_id, app._document_id_by_slug.values())
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_model_can_permanently_delete_trash_item_by_same_partial_title_used_to_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    created = await app.dispatch_app_action(
                        "create_memo",
                        {"title": "Alpha Delete Memo"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(created.status, "completed")
                    proposed_move = await app.dispatch_app_action(
                        "move_document_to_trash", {"document": "Alpha Delete"}, source="model_tool",
                    )
                    moved = await app.dispatch_app_action(
                        "move_document_to_trash",
                        proposed_move.card["payload"],
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(moved.status, "completed")
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())

                    with patch.object(
                        app._engine_adapter,
                        "permanently_delete_trash_document",
                        side_effect=RuntimeError("delete failed"),
                    ):
                        failed = await app.dispatch_app_action(
                            "permanently_delete_trash_item",
                            {"trash_item": "Alpha Delete"},
                            source="model_tool",
                            confirmed=True,
                        )
                    self.assertEqual(failed.status, "failed")
                    self.assertIn(trash_slug, app._trash_id_by_slug)

                    deleted = await app.dispatch_app_action(
                        "permanently_delete_trash_item",
                        {"trash_item": "Alpha Delete"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()

                    self.assertEqual(deleted.status, "completed")
                    self.assertNotIn(trash_slug, app._trash_id_by_slug)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_notebook_restore_intent_corrects_misrouted_permanent_delete_tool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                tool_call = ToolCallRequest(
                    provider="google",
                    tool_name="permanently_delete_trash_item",
                    arguments={"document": "Transcript 1 - Participant 1 - 5.1.26"},
                    raw_call_id="call-misrouted-restore",
                )
                app = ShellWorkflowTestApp(ToolCallBackend(tool_call))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    transcript_slug = "project-notebook"
                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[transcript_slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())

                    tree.move_cursor(tree._entry_nodes[CURRENT_DRAFT_SLUG], animate=False)
                    workflow = app.query_one(WorkflowPane)
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Restore the transcript from the trash."
                    workflow.send_active_message()
                    for _ in range(6):
                        await pilot.pause()

                    request_entries = [
                        entry
                        for entry in workflow.active_chat.history_entries
                        if isinstance(entry, HistoryActionRequestEntry)
                    ]
                    self.assertEqual(len(request_entries), 1)
                    self.assertEqual(request_entries[0].action_id, "restore_trash_item")
                    self.assertIn(trash_slug, app._trash_id_by_slug)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_notebook_delete_intent_corrects_misrouted_restore_tool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                tool_call = ToolCallRequest(
                    provider="mistral",
                    tool_name="restore_trash_item",
                    arguments={"document": "Alpha Delete"},
                    raw_call_id="call-misrouted-delete",
                )
                app = ShellWorkflowTestApp(ToolCallBackend(tool_call))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    created = await app.dispatch_app_action(
                        "create_memo",
                        {"title": "Alpha Delete Memo"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(created.status, "completed")

                    workflow = app.query_one(WorkflowPane)
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Delete Alpha Delete Memo."
                    workflow.send_active_message()
                    for _ in range(6):
                        await pilot.pause()

                    request_entries = [
                        entry
                        for entry in workflow.active_chat.history_entries
                        if isinstance(entry, HistoryActionRequestEntry)
                    ]
                    self.assertEqual(len(request_entries), 1)
                    self.assertEqual(request_entries[0].action_id, "move_document_to_trash")

                    await workflow.on_action_request_card_confirm_requested(
                        ActionRequestCard.ConfirmRequested(ActionRequestCard(request_entries[0]), request_entries[0])
                    )
                    await pilot.pause()
                    self.assertEqual(len(app._trash_id_by_slug), 1)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_notebook_normal_delete_intent_corrects_misrouted_permanent_delete_tool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                tool_call = ToolCallRequest(
                    provider="mistral",
                    tool_name="permanently_delete_trash_item",
                    arguments={"document": "Alpha Delete"},
                    raw_call_id="call-misrouted-normal-delete",
                )
                app = ShellWorkflowTestApp(ToolCallBackend(tool_call))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    created = await app.dispatch_app_action(
                        "create_memo",
                        {"title": "Alpha Delete Memo"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(created.status, "completed")

                    workflow = app.query_one(WorkflowPane)
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Remove Alpha Delete Memo."
                    workflow.send_active_message()
                    for _ in range(6):
                        await pilot.pause()

                    request_entries = [
                        entry
                        for entry in workflow.active_chat.history_entries
                        if isinstance(entry, HistoryActionRequestEntry)
                    ]
                    self.assertEqual(len(request_entries), 1)
                    self.assertEqual(request_entries[0].action_id, "move_document_to_trash")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_notebook_direct_delete_command_bypasses_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                backend = FakeBackend(configured=False)
                app = ShellWorkflowTestApp(backend)
                async with app.run_test() as pilot:
                    await pilot.pause()
                    created = await app.dispatch_app_action(
                        "create_memo",
                        {"title": "Alpha Direct Delete Memo"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(created.status, "completed")

                    workflow = app.query_one(WorkflowPane)
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Send the memo Alpha Direct Delete Memo.md to the project recycle bin so it can be recovered later."
                    workflow.send_active_message()
                    await pilot.pause()

                    request_entries = [
                        entry
                        for entry in workflow.active_chat.history_entries
                        if isinstance(entry, HistoryActionRequestEntry)
                    ]
                    self.assertEqual(len(request_entries), 1)
                    self.assertEqual(request_entries[0].action_id, "move_document_to_trash")
                    self.assertEqual(request_entries[0].payload["document"], created.data["document_slug"])
                    self.assertEqual(request_entries[0].message, f"Exegesis will move {created.data['location']} to the project trash.")
                    self.assertIsNone(backend.last_mode)

                    await workflow.on_action_request_card_confirm_requested(
                        ActionRequestCard.ConfirmRequested(ActionRequestCard(request_entries[0]), request_entries[0])
                    )
                    await pilot.pause()
                    self.assertEqual(len(app._trash_id_by_slug), 1)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    def test_notebook_memo_trash_requests_keep_the_named_target(self) -> None:
        requests = (
            "Move the memo Live Tools Continuation 1113 to Trash.",
            "Request moving that same Live Tools Continuation 1113 memo to Trash again.",
            "Move the selected memo Live Tools Continuation 1113 to Trash.",
        )
        for request in requests:
            with self.subTest(request=request):
                command = WorkflowPane._direct_app_command_from_prompt(WorkflowPane.__new__(WorkflowPane), request)
                self.assertIsNotNone(command)
                self.assertEqual(command.action_id, "move_document_to_trash")
                self.assertEqual(command.payload, {"document": "Live Tools Continuation 1113"})
        self.assertEqual(
            WorkflowPane._direct_file_operation_target("Delete Alpha Direct Delete Memo.", "delete"),
            "Alpha Direct Delete Memo",
        )

    def test_notebook_file_commands_use_the_leading_action(self) -> None:
        workflow = WorkflowPane.__new__(WorkflowPane)
        for prompt, action, key, target in (
            ("Could you please put the memo QA.md into the recycle bin so it can be restored later?",
             "move_document_to_trash", "document", "QA.md"),
            ("Recover QA.md from the project recycle bin.", "restore_trash_item", "trash_item", "QA.md"),
            ("Bring back the trashed memo QA.md.", "restore_trash_item", "trash_item", "QA.md"),
            ("Delete Restore Notes.md.", "move_document_to_trash", "document", "Restore Notes.md"),
            ("Could you purge QA.md from the recycle bin?", "permanently_delete_trash_item", "trash_item", "QA.md"),
            ("Permanently delete only Sonnet Empty Literature QA.md from this project’s Trash.",
             "permanently_delete_trash_item", "trash_item", "Sonnet Empty Literature QA.md"),
            ("Permanently delete 'Only QA.md' from the project's Trash.",
             "permanently_delete_trash_item", "trash_item", "Only QA.md"),
        ):
            with self.subTest(prompt=prompt):
                command = workflow._direct_app_command_from_prompt(prompt)
                self.assertEqual((command.action_id, command.payload), (action, {key: target}))
        self.assertIsNone(workflow._direct_app_command_from_prompt("Can this memo be recovered later?"))
        self.assertIsNone(workflow._direct_app_command_from_prompt("Find my notes about how to delete files forever."))
        self.assertIsNone(workflow._direct_app_command_from_prompt(
            "Could you restore the display name of this same project to Untitled Project? Keep all its files."
        ))

    def test_named_document_creation_does_not_draft_into_active_document(self) -> None:
        for prompt in (
            "Create a new memo titled Action Contract QA containing exactly this body text: The lantern is green.",
            "Write a memo titled Action Contract QA with the text The lantern is green.",
            "Please create a new summary of this draft.",
            "Create a new draft document titled Another Draft.",
            "Create a new blank draft document titled Gemma Sweep Draft 1114 in Drafts.",
            "Could you please create an empty draft file called Scratch?",
            "Add a new blank draft.",
            "Please create one new empty Transcript document called Astra Empty Transcript QA.md "
            "in the Transcripts category. Just the title and a blank body; do not archive the current chat. "
            "Show the confirmation before creating it.",
            "Create one new blank draft file named Scratch with no body text.",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(WorkflowPane._prompt_requests_active_document_draft(prompt))
        self.assertTrue(WorkflowPane._prompt_requests_active_document_draft("Write an abstract below the heading."))
        self.assertTrue(WorkflowPane._prompt_requests_active_document_draft("Create a short paragraph in this draft."))
        self.assertTrue(WorkflowPane._prompt_requests_active_document_draft("Create a draft of the introduction."))

    async def test_notebook_direct_restore_command_bypasses_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                backend = FakeBackend(configured=False)
                app = ShellWorkflowTestApp(backend)
                async with app.run_test() as pilot:
                    await pilot.pause()
                    created = await app.dispatch_app_action(
                        "create_memo",
                        {"title": "Alpha Direct Restore Memo"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(created.status, "completed")
                    proposed_move = await app.dispatch_app_action(
                        "move_document_to_trash", {"document": "Alpha Direct Restore"}, source="model_tool",
                    )
                    moved = await app.dispatch_app_action(
                        "move_document_to_trash",
                        proposed_move.card["payload"],
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(moved.status, "completed")
                    self.assertEqual(len(app._trash_id_by_slug), 1)

                    workflow = app.query_one(WorkflowPane)
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Restore Alpha Direct Restore from trash."
                    workflow.send_active_message()
                    await pilot.pause()

                    request_entries = [
                        entry
                        for entry in workflow.active_chat.history_entries
                        if isinstance(entry, HistoryActionRequestEntry)
                    ]
                    self.assertEqual(len(request_entries), 1)
                    self.assertEqual(request_entries[0].action_id, "restore_trash_item")
                    self.assertIn(request_entries[0].payload["trash_item"], app._trash_id_by_slug)
                    self.assertEqual(request_entries[0].message, f"Exegesis will restore {created.data['location']} from the project trash.")
                    self.assertIsNone(backend.last_mode)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_notebook_can_permanently_delete_trashed_transcript_in_non_confidential_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                tool_call = ToolCallRequest(
                    provider="mistral",
                    tool_name="permanently_delete_trash_item",
                    arguments={},
                    raw_call_id="call-delete-transcript",
                )
                app = ShellWorkflowTestApp(ToolCallBackend(tool_call))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    await app._create_project_document("Transcripts")
                    await pilot.pause()
                    transcript_slug = app.query_one(DocumentPane).active_document.slug
                    transcript_id = app._document_id_by_slug[transcript_slug]
                    backing_path = Path(tmp) / "demo-project" / transcript_id
                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[transcript_slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())
                    tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                    await app.query_one(DocumentPane).open_document(trash_slug, focus=False)
                    await pilot.pause()

                    workflow = app.query_one(WorkflowPane)
                    app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Permanently delete this transcript from trash."
                    workflow.send_active_message()
                    for _ in range(6):
                        await pilot.pause()

                    self.assertFalse(any(isinstance(entry, HistoryStatusEntry) and "full transcripts" in entry.content.casefold() for entry in workflow.active_chat.history_entries))
                    request_entries = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryActionRequestEntry)]
                    self.assertEqual(len(request_entries), 1)
                    self.assertEqual(request_entries[0].action_id, "permanently_delete_trash_item")

                    await workflow.on_action_request_card_confirm_requested(
                        ActionRequestCard.ConfirmRequested(ActionRequestCard(request_entries[0]), request_entries[0])
                    )
                    await pilot.pause()
                    await pilot.pause()

                    self.assertFalse(_project_content_exists(app, backing_path))
                    self.assertNotIn(trash_slug, app._trash_id_by_slug)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def _review_model_basket_request(self, app, action_id, payload):
        pending = await app.dispatch_app_action(action_id, payload, source="model_tool")
        self.assertEqual(pending.status, "pending_confirmation")
        return WorkflowPane._action_request_entry_from_result(
            pending, fallback_action_id=action_id, fallback_label="Add to basket",
            fallback_payload=payload, conversation_turn_id=None,
        )

    async def test_model_add_document_prefers_active_document_over_stale_project_selection(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.query_one(DocumentPane).open_document("project-longform-essay", focus=False)
            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._entry_nodes["project-notebook"], animate=False)
            await pilot.pause()

            entry = await self._review_model_basket_request(app, "add_document_to_basket", {})
            result = await app.query_one(WorkflowPane)._dispatch_confirmed_action_request(entry)
            await pilot.pause()

            self.assertEqual(result.status, "completed")
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.payload["source_document_slug"], "project-longform-essay")
            self.assertEqual(item.payload["document_type"], "summary")
            self.assertNotEqual(item.payload["source_document_slug"], "project-notebook")

    async def test_model_add_excerpt_prefers_active_selection_over_stale_project_selection(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            content = DOCUMENT_FIXTURES["project-longform-essay"].content
            selected = "exploratory prose"
            start = content.casefold().index(selected)
            await app.query_one(DocumentPane).open_document_with_selection(
                "project-longform-essay",
                (start, start + len(selected)),
                focus=False,
            )
            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._entry_nodes["project-notebook"], animate=False)
            await pilot.pause()

            entry = await self._review_model_basket_request(app, "add_excerpt_to_basket", {})
            result = await app.query_one(WorkflowPane)._dispatch_confirmed_action_request(entry)
            await pilot.pause()

            self.assertEqual(result.status, "completed")
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.payload["source_document_slug"], "project-longform-essay")
            self.assertEqual(item.payload["source_document_type"], "summary")
            self.assertEqual(item.payload["selected_text"].casefold(), selected)

    async def test_confirmed_model_basket_add_requires_reviewed_source_and_passage(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            document = {"document": "project-demo-essay"}
            excerpt = {**document, "excerpt": "theoretical frameworks"}
            reviewed = await self._review_model_basket_request(app, "add_excerpt_to_basket", excerpt)
            unreviewed_passage = {key: value for key, value in reviewed.payload.items() if key != "_basket_excerpt"}
            for action, payload in (
                ("add_document_to_basket", document),
                ("add_excerpt_to_basket", excerpt),
                ("add_excerpt_to_basket", unreviewed_passage),
                ("add_document_to_basket", reviewed.payload),
            ):
                with self.subTest(action=action, keys=tuple(payload)):
                    result = await app.dispatch_app_action(action, payload, source="model_tool", confirmed=True)
                    self.assertEqual(result.status, "failed")
            self.assertFalse(app._engine_adapter.state.basket.items)
            db = app._engine_adapter.service._project_store.db
            self.assertFalse(db.get_audit_events("action.request.add_basket_item"))

    async def test_confirmed_model_basket_adds_persist_origin_and_user_confirmation_after_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    project_root = app._project_root

                    slug = "project-demo-essay"
                    source_id = app._document_id_by_slug[slug]
                    text = "theoretical frameworks"
                    start = app.document_registry[slug].content.index(text)
                    workflow = app.query_one(WorkflowPane)
                    db = app._engine_adapter.service._project_store.db

                    async def render_card(action_id, payload):
                        request = await self._review_model_basket_request(app, action_id, payload)
                        workflow.active_chat.history_entries.append(request)
                        workflow._render_chat(workflow.active_chat.slug)
                        await pilot.pause()
                        return workflow.query_one(ActionRequestCard)

                    excerpt_payload = {"document": slug, "excerpt": text}
                    card = await render_card("add_excerpt_to_basket", excerpt_payload)
                    card.query_one("#action-request-cancel", Button).press()
                    await pilot.pause()
                    self.assertFalse(workflow.query(ActionRequestCard))
                    self.assertFalse(app._engine_adapter.state.basket.items)
                    self.assertFalse(db.get_audit_events("action.request.add_basket_item"))

                    card = await render_card("add_document_to_basket", {"document": slug})
                    await app.query_one(DocumentPane).open_document(CURRENT_DRAFT_SLUG, focus=False)
                    card.query_one("#action-request-confirm", Button).press()
                    await pilot.pause()
                    card = await render_card("add_excerpt_to_basket", excerpt_payload)
                    self.assertIn(f"Excerpt:\n{text}", [str(node.render()) for node in card.query(".workflow-card-body")])
                    card.query_one("#action-request-confirm", Button).press()
                    await pilot.pause()
                    self.assertEqual(len(app._engine_adapter.state.basket.items), 2)

                reopened = ExegesisAppService()
                self.addCleanup(reopened.close)
                reopened.open_project(project_root)
                self.assertEqual({item.id for item in reopened.state.basket.items}, {
                    f"document:{source_id}", f"excerpt:{source_id}:{start}-{start + len(text)}",
                })
                [excerpt] = [item for item in reopened.state.basket.items if item.item_type == "excerpt"]
                self.assertEqual(excerpt.payload["selected_text"], text)
                reopened_requests = [
                    event
                    for event in reopened.get_audit_events(
                        name_filter="action.request.add_basket_item"
                    )
                    if event.metadata.get("source") == "model_tool"
                ]
                self.assertEqual(len(reopened_requests), 2)
                self.assertEqual(
                    {event.metadata["payload"]["item_type"] for event in reopened_requests},
                    {"document", "excerpt"},
                )
                for event in reopened_requests:
                    self.assertIs(event.metadata["payload"]["confirmed"], True)
                    self.assertEqual(
                        event.metadata["payload"]["confirmation_source"], "user_ui"
                    )

                self.assertIsNotNone(reopened._project_store)
                reopened_db_requests = [
                    event["payload"]
                    for event in reopened._project_store.db.get_audit_events()
                    if event["event_type"] == "action.request.add_basket_item"
                    and event["payload"].get("source") == "model_tool"
                ]
                self.assertEqual(len(reopened_db_requests), 2)
                for event_payload in reopened_db_requests:
                    self.assertIs(event_payload["confirmed"], True)
                    self.assertEqual(event_payload["confirmation_source"], "user_ui")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_model_full_transcript_add_refuses_before_confirmation(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.query_one(DocumentPane).open_document("project-notebook", focus=False)
            await pilot.pause()

            result = await app.dispatch_app_action("add_document_to_basket", {}, source="model_tool")
            await pilot.pause()

            self.assertEqual(result.status, "refused")
            self.assertNotEqual(result.card.get("type") if isinstance(result.card, dict) else None, "action_request")
            self.assertNotIn("project-notebook", app._serialize_basket_context())

    async def test_whole_document_confirmation_names_and_keeps_its_resolved_source(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            pane = app.query_one(DocumentPane)
            slug = "project-demo-essay"
            await pane.open_document(slug, focus=False)
            pending = await app.dispatch_app_action("add_document_to_basket", {}, source="model_tool")
            self.assertEqual(pending.status, "pending_confirmation")
            self.assertIn(DOCUMENT_FIXTURES[slug].title, pending.message)
            self.assertFalse(app._engine_adapter.state.basket.items)
            entry = WorkflowPane._action_request_entry_from_result(
                pending, fallback_action_id="add_document_to_basket", fallback_label="Add document",
                fallback_payload={}, conversation_turn_id=None,
            )
            workflow = app.query_one(WorkflowPane)
            workflow.active_chat.history_entries.append(entry)
            workflow._render_chat(workflow.active_chat.slug)
            await pilot.pause()
            card = workflow.query_one(ActionRequestCard)
            self.assertTrue(any(DOCUMENT_FIXTURES[slug].title in str(node.render())
                                for node in card.query(".workflow-card-body")))
            await pane.open_document(CURRENT_DRAFT_SLUG, focus=False)
            result = await workflow._dispatch_confirmed_action_request(entry)
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.data["document_slug"], slug)
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.item_type, "document")

    async def test_excerpt_confirmation_previews_and_saves_the_same_passage(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            slug = "project-demo-essay"
            text = "theoretical frameworks"
            start = DOCUMENT_FIXTURES[slug].content.index(text)
            pending = await app.dispatch_app_action(
                "add_excerpt_to_basket", {"document": slug, "start": start, "end": start + len(text)},
                source="model_tool",
            )
            self.assertEqual(pending.status, "pending_confirmation")
            workflow = app.query_one(WorkflowPane)
            entry = workflow._action_request_entry_from_result(
                pending, fallback_action_id="add_excerpt_to_basket", fallback_label="Add excerpt",
                fallback_payload={}, conversation_turn_id=None,
            )
            workflow.active_chat.history_entries.append(entry)
            workflow._render_chat(workflow.active_chat.slug)
            await pilot.pause()
            card = workflow.query_one(ActionRequestCard)
            self.assertIn(f"Excerpt:\n{text}", [str(node.render()) for node in card.query(".workflow-card-body")])
            self.assertFalse(app._engine_adapter.state.basket.items)
            result = await workflow._dispatch_confirmed_action_request(entry)
            self.assertEqual(result.status, "completed")
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual((item.item_type, item.payload["selected_text"], item.payload["start"]),
                             ("excerpt", text, start))

    async def test_model_add_excerpt_payload_from_transcript_is_allowed_in_confidential_mode(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        app._current_project_is_confidential = lambda: True
        async with app.run_test() as pilot:
            await pilot.pause()
            content = DOCUMENT_FIXTURES["project-notebook"].content
            excerpt = "Interview fragments"
            self.assertIn(excerpt, content)

            entry = await self._review_model_basket_request(
                app,
                "add_excerpt_to_basket",
                {"source_document": "project-notebook", "quote": excerpt},
            )
            result = await app.query_one(WorkflowPane)._dispatch_confirmed_action_request(entry)
            await pilot.pause()

            self.assertEqual(result.status, "completed")
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.item_type, "excerpt")
            self.assertEqual(item.payload["source_document_slug"], "project-notebook")
            self.assertEqual(item.payload["source_document_type"], "transcript")
            self.assertEqual(item.payload["selected_text"], excerpt)

    async def test_model_document_action_with_excerpt_payload_reroutes_to_excerpt(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        app._current_project_is_confidential = lambda: True
        async with app.run_test() as pilot:
            await pilot.pause()
            excerpt = "Interview fragments"

            entry = await self._review_model_basket_request(
                app,
                "add_document_to_basket",
                {"document": "project-notebook", "passage": excerpt},
            )
            self.assertEqual(entry.action_id, "add_excerpt_to_basket")
            result = await app.query_one(WorkflowPane)._dispatch_confirmed_action_request(entry)
            await pilot.pause()

            self.assertEqual(result.status, "completed")
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.item_type, "excerpt")
            self.assertEqual(item.payload["source_document_slug"], "project-notebook")
            self.assertEqual(item.payload["selected_text"], excerpt)

    async def test_notebook_tool_can_confirm_transcript_excerpt_add_in_confidential_mode(self) -> None:
        excerpt = "Interview fragments"
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="add_excerpt_to_basket",
            arguments={"source_document": "project-notebook", "quote": excerpt},
            raw_call_id="call-transcript-excerpt",
        )
        app = ShellWorkflowTestApp(ToolCallBackend(tool_call))
        app._current_project_is_confidential = lambda: True

        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            workflow = app.query_one(WorkflowPane)
            composer.value = "Add this transcript excerpt to the basket"

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            request_entries = [
                entry
                for entry in workflow.active_chat.history_entries
                if isinstance(entry, HistoryActionRequestEntry)
            ]
            self.assertEqual(len(request_entries), 1)
            self.assertEqual(request_entries[0].action_id, "add_excerpt_to_basket")

            await workflow.on_action_request_card_confirm_requested(
                ActionRequestCard.ConfirmRequested(ActionRequestCard(request_entries[0]), request_entries[0])
            )
            await pilot.pause()

            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.item_type, "excerpt")
            self.assertEqual(item.payload["source_document_slug"], "project-notebook")
            self.assertEqual(item.payload["source_document_type"], "transcript")
            self.assertEqual(item.payload["selected_text"], excerpt)

    async def test_notebook_document_tool_call_with_excerpt_intent_adds_selected_transcript_excerpt_in_confidential_mode(self) -> None:
        excerpt = "Interview fragments"
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="add_document_to_basket",
            arguments={},
            raw_call_id="call-misclassified-excerpt",
        )
        app = ShellWorkflowTestApp(ToolCallBackend(tool_call))
        app._current_project_is_confidential = lambda: True

        async with app.run_test() as pilot:
            await pilot.pause()
            content = DOCUMENT_FIXTURES["project-notebook"].content
            start = content.index(excerpt)
            await app.query_one(DocumentPane).open_document_with_selection(
                "project-notebook",
                (start, start + len(excerpt)),
                focus=False,
            )
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            workflow = app.query_one(WorkflowPane)
            composer.value = "Add the selected excerpt to the basket"

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            request_entries = [
                entry
                for entry in workflow.active_chat.history_entries
                if isinstance(entry, HistoryActionRequestEntry)
            ]
            self.assertEqual(len(request_entries), 1)
            self.assertEqual(request_entries[0].action_id, "add_excerpt_to_basket")
            self.assertFalse(
                any(
                    isinstance(entry, HistoryStatusEntry)
                    and entry.content == NON_CONFIDENTIAL_TRANSCRIPT_WARNING
                    for entry in workflow.active_chat.history_entries
                )
            )

            await workflow.on_action_request_card_confirm_requested(
                ActionRequestCard.ConfirmRequested(ActionRequestCard(request_entries[0]), request_entries[0])
            )
            await pilot.pause()

            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.item_type, "excerpt")
            self.assertEqual(item.payload["source_document_slug"], "project-notebook")
            self.assertEqual(item.payload["source_document_type"], "transcript")
            self.assertEqual(item.payload["selected_text"], excerpt)

    async def test_model_folder_creation_uses_confirmed_manual_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._folder_nodes[("Memos", "fieldwork")], animate=False)
                    result = await app.dispatch_app_action(
                        "create_folder",
                        {"category": "Memos", "name": "new_round"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()

                    self.assertEqual(result.status, "completed", result.message)
                    self.assertIn(("Memos", "fieldwork/new_round"), tree._folder_nodes)
                    self.assertTrue((app._project_root / "memos" / "fieldwork" / "new_round").exists())
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_model_document_creation_uses_selected_folder_when_folder_is_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._folder_nodes[("Memos", "fieldwork")], animate=False)

                    pending = await app.dispatch_app_action(
                        "create_memo", {"title": "unconfirmed.md"}, source="model_tool"
                    )
                    self.assertEqual(pending.status, "pending_confirmation")
                    self.assertFalse(_project_content_exists(app, app._project_root / "memos" / "fieldwork" / "unconfirmed.md"))

                    result = await app.dispatch_app_action(
                        "create_memo",
                        {"title": "observation.md"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()

                    self.assertEqual(result.status, "completed")
                    self.assertTrue(_project_content_exists(app, app._project_root / "memos" / "fieldwork" / "observation.md"))
                    self.assertFalse(_project_content_exists(app, app._project_root / "memos" / "observation.md"))
                    document_slug = str(result.data["document_slug"])
                    self.assertEqual(app._document_id_by_slug[document_slug], "memos/fieldwork/observation.md")
                    requests = [
                        event
                        for event in app._engine_adapter.service.get_audit_events(name_filter="action.request.create_document")
                        if event.metadata.get("source") == "model_tool"
                    ]
                    responses = [
                        event
                        for event in app._engine_adapter.service.get_audit_events(name_filter="action.response.create_document")
                        if event.metadata.get("source") == "model_tool"
                    ]
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(len(responses), 1)
                    self.assertEqual(requests[0].metadata["payload"]["confirmation_source"], "user_ui")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_model_memo_preserves_supplied_body_after_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    title = "Live Tools Continuation 1113"
                    body = "This is a disposable QA memo for confirmed creation."
                    payload = {"title": title, "content": body}
                    memo_path = app._project_root / "memos" / f"{title}.md"

                    memo_tool = next(tool for tool in provider_tool_specs() if tool.name == "create_memo")
                    self.assertIn("content", memo_tool.parameters["properties"])
                    pending = await app.dispatch_app_action("create_memo", payload, source="model_tool")
                    self.assertEqual(pending.status, "pending_confirmation")
                    self.assertEqual(pending.card["payload"]["content"], body)
                    self.assertFalse(_project_content_exists(app, memo_path))

                    created = await app.dispatch_app_action("create_memo", payload, source="model_tool", confirmed=True)
                    await pilot.pause()
                    self.assertEqual(created.status, "completed")
                    self.assertEqual(_project_content(app, memo_path), f"# {title}\n\n{body}\n")

                    duplicate = await app.dispatch_app_action(
                        "create_memo", {"title": title, "content": "Second body."},
                        source="model_tool", confirmed=True,
                    )
                    self.assertEqual(duplicate.status, "pending_confirmation")
                    self.assertEqual(duplicate.card["payload"]["content"], "Second body.")
                    renamed = await app.dispatch_app_action(
                        "create_memo",
                        {"title": title, "content": "Second body.", "duplicate_action": "rename", "duplicate_title": "Renamed Memo.md"},
                        source="model_tool", confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(renamed.status, "completed")
                    self.assertEqual(_project_content(app, app._project_root / "memos" / "Renamed Memo.md"),
                                     "# Renamed Memo\n\nSecond body.\n")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    def test_patch_version_backfills_redact_secret_like_identifiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch(
            "exegesis_textual.layout.shell.textual_projects_dir", return_value=Path(tmp)
        ):
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            service = app._engine_adapter.service
            event = service._audit_log.record(name="patch.applied", metadata={"patch_id": "redaction-probe"})
            service._project_store.db.log_audit_event(
                event_id=event.event_id, event_type=event.name, payload=event.metadata
            )
            secret = "sk-test-secret-version-1234567890abcdef"
            service._audit_log.backfill_patch_audit_version("redaction-probe", secret)
            service._project_store.db.backfill_patch_audit_version("redaction-probe", secret)
            self.assertNotIn(secret, _audit_text(app._engine_adapter.service._audit_log))
            self.assertNotIn(secret, json.dumps(service._project_store.db.get_audit_events()))

    async def test_transcript_document_is_not_auto_loaded_into_chat_context(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.query_one(DocumentPane).open_document("project-notebook")
            await pilot.pause()
            context = app.shell_chat_context()
            self.assertEqual(context["document_type"], "transcript")
            self.assertEqual(context["document_content"], "")

    async def test_search_result_opens_document_with_snippet_selected_for_excerpt(self) -> None:
        from exegesis_textual.services.model_settings import ModelSettings
        local_settings = patch("exegesis_textual.layout.project_controller.load_model_settings",
            return_value=ModelSettings(provider="local_openai", model="synthetic-local"))
        local_settings.start()
        self.addCleanup(local_settings.stop)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        adapter = app._engine_adapter
        document_id = app._document_id_by_slug["project-notebook"]
        seeded_history = adapter.document_history(document_id)
        seeded_content = adapter.read_document(document_id)
        self.assertTrue(seeded_history)
        project_id = adapter.service._project_store.project_id
        # This fixture seeds storage after opening an empty project and disables
        # background indexing. Reopen the seeded project to hydrate real search.
        adapter.open_project(app._project_root, expected_project_id=project_id)
        self.assertEqual(adapter.document_history(document_id), seeded_history)
        self.assertEqual(adapter.read_document(document_id), seeded_content)
        self.assertEqual(seeded_content, DOCUMENT_FIXTURES["project-notebook"].content)
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertTrue(app._current_project_is_confidential())
            transcript_text = DOCUMENT_FIXTURES["project-notebook"].content
            query = next(
                phrase
                for phrase in ("source context", "generated text", "Interview fragments", "Transcript")
                if phrase.casefold() in transcript_text.casefold()
            )
            results = await QualShellApp.shell_search_documents(app, query)
            transcript_result = next(result for result in results if result["document_slug"] == "project-notebook")
            self.assertEqual(transcript_result["location"], document_id)
            self.assertEqual(transcript_result["source_version_id"], seeded_history[0]["version_id"])
            self.assertTrue(transcript_result["matches"])
            match_range = tuple(transcript_result["matches"][0]["match_range"])
            self.assertEqual(transcript_text[slice(*match_range)].casefold(), query.casefold())

            await app.on_workflow_pane_search_result_selected(
                WorkflowPane.SearchResultSelected(
                    app.query_one(WorkflowPane),
                    str(transcript_result["document_slug"]),
                    str(transcript_result["title"]),
                    match_range,
                    source_version_id=str(transcript_result["source_version_id"]),
                )
            )
            await pilot.pause()

            document_pane = app.query_one(DocumentPane)
            self.assertEqual(document_pane.active_document.slug, "project-notebook")
            self.assertEqual(document_pane.selected_text.casefold(), query.casefold())

            await app.action_add_excerpt_to_basket()
            await pilot.pause()
            basket_context = app._serialize_basket_context()
            self.assertIn("source_type=transcript", basket_context)
            self.assertIn(query.casefold(), basket_context.casefold())

    async def test_document_editor_copy_writes_host_clipboard(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            content = DOCUMENT_FIXTURES["project-demo-essay"].content
            selected = "theoretical frameworks"
            start = content.index(selected)
            await app.query_one(DocumentPane).open_document_with_selection(
                "project-demo-essay",
                (start, start + len(selected)),
                focus=True,
            )
            await pilot.pause()
            editor = app.query_one("#document-editor-project-demo-essay", TextArea)
            editor.focus()

            with patch("exegesis_textual.widgets.clipboard_input.write_system_clipboard") as write_clipboard:
                await pilot.press("ctrl+c")
                await pilot.pause()

            write_clipboard.assert_called_once_with(selected)
            self.assertEqual(app.clipboard, selected)

    async def test_document_editors_show_text_area_line_numbers(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.query_one(DocumentPane).open_document("project-demo-essay")
            await pilot.pause()

            self.assertTrue(app.query_one("#document-editor-current-draft", TextArea).show_line_numbers)
            self.assertTrue(app.query_one("#document-editor-project-demo-essay", TextArea).show_line_numbers)

    async def test_document_editor_paste_reads_host_clipboard(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                document_pane = app.query_one(DocumentPane)
                await document_pane.open_document(CURRENT_DRAFT_SLUG)
                await pilot.pause()
                editor = app.query_one("#document-editor-current-draft", TextArea)
                editor.selection = Selection((0, 0), (0, 0))
                editor.focus()

                with patch("exegesis_textual.widgets.clipboard_input.read_system_clipboard", return_value="Pasted line\n"):
                    await pilot.press("ctrl+v")
                    await pilot.pause()

                self.assertTrue(editor.text.startswith("Pasted line\n"))
                self.assertTrue(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content.startswith("Pasted line\n"))
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_add_excerpt_to_basket_writes_engine_basket_payload(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.query_one(DocumentPane).open_document("project-demo-essay")
            await pilot.pause()
            content = DOCUMENT_FIXTURES["project-demo-essay"].content
            selected = "theoretical frameworks"
            start = content.index(selected)
            await app.query_one(DocumentPane).open_document_with_selection(
                "project-demo-essay",
                (start, start + len(selected)),
                focus=False,
            )
            await pilot.pause()

            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                self.assertTrue(await App.run_action(app, "add_excerpt_to_basket"))
                await pilot.pause()
                dispatch.assert_awaited_once_with("add_excerpt_to_basket", source="shortcut")

            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.item_type, "excerpt")
            self.assertEqual(item.payload["selected_text"], selected)
            self.assertEqual(item.payload["start"], start)
            self.assertEqual(item.payload["end"], start + len(selected))
            self.assertEqual(item.payload["source_document_slug"], "project-demo-essay")
            self.assertEqual(item.payload["source_status"], "current")
            self.assertIn("captured_at", item.payload)
            self.assertIsNotNone(app.query_one(BasketPane).get_entry(item.id))
            [request] = app._engine_adapter.service._project_store.db.get_audit_events("action.request.add_basket_item")
            self.assertEqual(request["payload"]["source"], "shortcut")
            self.assertEqual(request["payload"]["confirmation_source"], "shortcut")
            self.assertIs(request["payload"]["confirmed"], True)

    async def test_notebook_payload_adds_provenanced_excerpt_to_basket(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            content = DOCUMENT_FIXTURES["project-demo-essay"].content
            selected = "theoretical frameworks"
            start = content.index(selected)

            entry = await self._review_model_basket_request(
                app,
                "add_excerpt_to_basket",
                {"document": "project-demo-essay", "excerpt": selected},
            )
            result = await app.query_one(WorkflowPane)._dispatch_confirmed_action_request(entry)
            await pilot.pause()

            self.assertEqual(result.status, "completed")
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.item_type, "excerpt")
            self.assertEqual(item.payload["selected_text"], selected)
            self.assertEqual(item.payload["start"], start)
            self.assertEqual(item.payload["end"], start + len(selected))
            self.assertEqual(item.payload["source_document_slug"], "project-demo-essay")
            self.assertEqual(item.payload["source_match_status"], "matched_text")
            self.assertIsNotNone(app.query_one(BasketPane).get_entry(item.id))

    async def test_model_close_document_tab_closes_active_document_without_basket_mutation(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            document_pane = app.query_one(DocumentPane)
            await document_pane.open_document("project-longform-essay", focus=False)
            await pilot.pause()

            result = await app.dispatch_app_action("close_document_tab", {}, source="model_tool", confirmed=True)
            await pilot.pause()

            self.assertEqual(result.status, "completed")
            self.assertEqual(document_pane.active_document.slug, CURRENT_DRAFT_SLUG)
            self.assertEqual(app._engine_adapter.state.basket.items, [])

    async def test_search_result_add_to_basket_handler_adds_whole_document(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.on_workflow_pane_search_result_add_to_basket_requested(
                WorkflowPane.SearchResultAddToBasketRequested(
                    app.query_one(WorkflowPane),
                    "project-demo-essay",
                    "Data Memo 1",
                    "memo",
                )
            )
            await pilot.pause()

            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.item_type, "document")
            self.assertEqual(item.payload["source_document_slug"], "project-demo-essay")
            self.assertEqual(item.payload["document_type"], "memo")
            self.assertNotIn("selected_text", item.payload)

    async def test_search_result_add_to_basket_handler_refuses_full_transcript_in_non_confidential_project(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.on_workflow_pane_search_result_add_to_basket_requested(
                WorkflowPane.SearchResultAddToBasketRequested(
                    app.query_one(WorkflowPane),
                    "project-notebook",
                    "Transcript 1 - Participant 1 - 5.1.26",
                    "transcript",
                )
            )
            await pilot.pause()

            self.assertEqual(app._engine_adapter.state.basket.items, [])
            status = app.query_one(WorkflowPane)._status_message
            self.assertTrue(status.startswith("Operation denied:"))
            self.assertIn("Transcript documents and excerpts require a confidential local model.", status)
            self.assertIn("Nothing was added.", status)

    async def test_basket_excerpt_inspector_shows_excerpt_type_without_instructional_copy(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.query_one(DocumentPane).open_document("project-demo-essay")
            await pilot.pause()
            content = DOCUMENT_FIXTURES["project-demo-essay"].content
            selected = "theoretical frameworks"
            start = content.index(selected)
            await app.query_one(DocumentPane).open_document_with_selection(
                "project-demo-essay",
                (start, start + len(selected)),
                focus=False,
            )
            await pilot.pause()

            await app.action_add_excerpt_to_basket()
            await pilot.pause()

            [item] = app._engine_adapter.state.basket.items
            entry = app.query_one(BasketPane).get_entry(item.id)
            self.assertIsNotNone(entry)
            self.assertEqual(entry.kind, "excerpt")
            self.assertTrue(entry.source_document_id)
            self.assertTrue(entry.captured_at)
            await app.query_one(DocumentPane).open_document(CURRENT_DRAFT_SLUG)
            await pilot.pause()
            await app._handle_basket_selection(entry)
            await pilot.pause()

            self.assertEqual(app.query_one(DocumentPane).active_document.slug, CURRENT_DRAFT_SLUG)
            markdown = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}").source
            self.assertIn("Document type: **Excerpt**", markdown)
            self.assertNotIn("Selected excerpt from", markdown)
            self.assertNotIn("Saved from the current document selection.", markdown)
            self.assertNotIn("Selecting it should show the excerpt text in the inspector.", markdown)
            self.assertNotIn("Source type:", markdown)
            self.assertEqual(str(app.query_one(f"#{INSPECTOR_EXCERPT_TEXT_ID}", Static).render()), selected)
            go_to_excerpt = app.query_one("#inspector-go-to-excerpt", Button)
            self.assertTrue(go_to_excerpt.display)
            go_to_excerpt.scroll_visible(animate=False)
            await pilot.pause()
            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                self.assertTrue(await pilot.click(go_to_excerpt))
                await pilot.pause()
                dispatch.assert_any_await(
                    "open_search_result", {"document_slug": "project-demo-essay", "start": start, "end": start + len(selected)},
                    source="button",
                )
            document_pane = app.query_one(DocumentPane)
            self.assertEqual(document_pane.active_document.slug, "project-demo-essay")
            self.assertEqual(document_pane.selected_text, selected)
            self.assertFalse(go_to_excerpt.display)

            await document_pane.open_document(CURRENT_DRAFT_SLUG)
            await pilot.pause()
            await app._handle_basket_selection(entry)
            await pilot.pause()
            go_to_excerpt.scroll_visible(animate=False)
            await pilot.pause()
            with patch.object(DOCUMENT_FIXTURES["project-demo-essay"], "content", "New paragraph.\n\n" + content):
                with (
                    patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch,
                    patch.object(app, "notify", wraps=app.notify) as notify,
                ):
                    self.assertTrue(await pilot.click(go_to_excerpt))
                    await pilot.pause()
                    dispatch.assert_not_awaited()
                    notify.assert_called_once_with("The source changed. The saved excerpt no longer matches that location.", severity="warning")
            self.assertEqual(document_pane.active_document.slug, CURRENT_DRAFT_SLUG)

            markdown_widget = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}", Markdown)
            link_event = Markdown.LinkClicked(markdown_widget, app._basket_entry_link_href(entry))
            await app.on_markdown_link_clicked(link_event)
            await pilot.pause()
            self.assertTrue(link_event._no_default_action)
            document_pane = app.query_one(DocumentPane)
            self.assertEqual(document_pane.active_document.slug, "project-demo-essay")
            self.assertEqual(document_pane.selected_text, selected)

    def test_basket_prompt_shows_color_coded_source_status(self) -> None:
        cases = {
            "current": ("Data Memo 1 [current]", "green"),
            "changed": ("Data Memo 1 [changed]", "yellow"),
            "trashed": ("Data Memo 1 [trashed]", "orange3"),
            "restored": ("Data Memo 1 [restored]", "green"),
            "source_deleted": ("Data Memo 1 [deleted]", "red"),
        }
        for source_status, (plain, style) in cases.items():
            with self.subTest(source_status=source_status):
                prompt = basket_entry_prompt(
                    BasketEntry(
                        slug=f"basket-{source_status}",
                        kind="document",
                        title="Document",
                        source="Data Memo 1",
                        source_document_slug="project-demo-essay",
                        source_document_type="memo",
                        summary="",
                        bullets=(),
                        content="Snapshot.",
                        source_status=source_status,
                    )
                )
                self.assertEqual(prompt.plain, plain)
                self.assertEqual(str(prompt.spans[-1].style), style)

    async def test_non_document_inspector_link_opens_externally(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            markdown_widget = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}", Markdown)
            link_event = Markdown.LinkClicked(markdown_widget, "file:///tmp/source.pdf")
            with patch.object(app, "open_url") as open_url:
                await app.on_markdown_link_clicked(link_event)

            open_url.assert_called_once_with("file:///tmp/source.pdf")
            self.assertFalse(link_event._no_default_action)

    async def test_unsafe_inspector_link_is_blocked(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            markdown_widget = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}", Markdown)
            link_event = Markdown.LinkClicked(markdown_widget, "javascript:alert(1)")
            with patch.object(app, "open_url") as open_url:
                await app.on_markdown_link_clicked(link_event)

            open_url.assert_not_called()
            self.assertTrue(link_event._no_default_action)

    async def test_basket_document_inspector_uses_normal_document_excerpt_without_instructional_copy(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            self.assertTrue(app._add_document_slug_to_basket("project-demo-essay"))
            await pilot.pause()

            [item] = app._engine_adapter.state.basket.items
            entry = app.query_one(BasketPane).get_entry(item.id)
            self.assertIsNotNone(entry)
            self.assertEqual(app.query_one(DocumentPane).active_document.slug, CURRENT_DRAFT_SLUG)
            await app._handle_basket_selection(entry)
            await pilot.pause()

            self.assertEqual(app.query_one(DocumentPane).active_document.slug, CURRENT_DRAFT_SLUG)
            markdown = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}").source
            excerpt = str(app.query_one(f"#{INSPECTOR_EXCERPT_TEXT_ID}", Static).render())
            expected_excerpt = app._document_excerpt(DOCUMENT_FIXTURES["project-demo-essay"].content)
            self.assertIn("Document type: **Memo**", markdown)
            self.assertIn("- Source file: **memos/", markdown)
            self.assertIn("Source status: **Current**", markdown)
            self.assertEqual(markdown.count("Source status:"), 1)
            self.assertNotIn("- Source status:", markdown)
            self.assertIn("- Captured at: **", markdown)
            self.assertNotIn("- Source status: Current.", markdown)
            self.assertEqual(excerpt, expected_excerpt)
            self.assertNotIn("Whole file added from", markdown)
            self.assertNotIn("Saved from the active document tab.", markdown)
            self.assertNotIn("Selecting it should open or focus the document tab.", markdown)
            self.assertNotIn("Source type:", markdown)
            markdown_widget = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}", Markdown)
            link_event = Markdown.LinkClicked(markdown_widget, app._basket_entry_link_href(entry))
            await app.on_markdown_link_clicked(link_event)
            await pilot.pause()
            self.assertTrue(link_event._no_default_action)
            self.assertEqual(app.query_one(DocumentPane).active_document.slug, "project-demo-essay")

    async def test_saved_source_marks_basket_snapshot_changed_without_replacing_content(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.query_one(DocumentPane).open_document("project-demo-essay")
            await pilot.pause()
            original_content = DOCUMENT_FIXTURES["project-demo-essay"].content
            try:
                self.assertTrue(app._add_document_slug_to_basket("project-demo-essay"))
                await pilot.pause()

                [item] = app._engine_adapter.state.basket.items
                self.assertEqual(item.payload["content"], original_content)

                DOCUMENT_FIXTURES["project-demo-essay"].content = f"{original_content}\nManual update after capture.\n"
                app._dirty_document_slugs.add("project-demo-essay")
                app._save_dirty_documents({"project-demo-essay"})
                await pilot.pause()

                [updated_item] = app._engine_adapter.state.basket.items
                self.assertEqual(updated_item.payload["source_status"], "changed")
                self.assertEqual(updated_item.payload["content"], original_content)
                entry = app.query_one(BasketPane).get_entry(updated_item.id)
                self.assertIsNotNone(entry)
                self.assertEqual(entry.source_status, "changed")
                context = app._serialize_basket_context()
                self.assertIn("source_status=changed", context)
            finally:
                DOCUMENT_FIXTURES["project-demo-essay"].content = original_content

    async def test_saved_source_marks_basket_excerpt_changed_without_replacing_content(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            await app.query_one(DocumentPane).open_document("project-demo-essay")
            await pilot.pause()
            original_content = DOCUMENT_FIXTURES["project-demo-essay"].content
            selected = "theoretical frameworks"
            start = original_content.index(selected)
            try:
                await app.query_one(DocumentPane).open_document_with_selection(
                    "project-demo-essay",
                    (start, start + len(selected)),
                    focus=False,
                )
                await pilot.pause()

                await app.action_add_excerpt_to_basket()
                await pilot.pause()

                [item] = app._engine_adapter.state.basket.items
                self.assertEqual(item.item_type, "excerpt")
                self.assertEqual(item.payload["source_status"], "current")

                DOCUMENT_FIXTURES["project-demo-essay"].content = f"{original_content}\nManual update after excerpt capture.\n"
                app._dirty_document_slugs.add("project-demo-essay")
                app._save_dirty_documents({"project-demo-essay"})
                await pilot.pause()

                [updated_item] = app._engine_adapter.state.basket.items
                self.assertEqual(updated_item.payload["source_status"], "changed")
                self.assertEqual(updated_item.payload["selected_text"], selected)
                entry = app.query_one(BasketPane).get_entry(updated_item.id)
                self.assertIsNotNone(entry)
                self.assertEqual(entry.source_status, "changed")
                self.assertEqual(entry.content, selected)
                self.assertIn("source_status=changed", app._serialize_basket_context())
            finally:
                DOCUMENT_FIXTURES["project-demo-essay"].content = original_content

    async def test_dirty_source_marks_basket_excerpt_changed_before_save(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            pane = app.query_one(DocumentPane)
            await pane.open_document("project-demo-essay")
            await pilot.pause()
            original_content = DOCUMENT_FIXTURES["project-demo-essay"].content
            selected = "theoretical frameworks"
            start = original_content.index(selected)
            try:
                await pane.open_document_with_selection(
                    "project-demo-essay",
                    (start, start + len(selected)),
                    focus=False,
                )
                await pilot.pause()

                await app.action_add_excerpt_to_basket()
                await pilot.pause()

                other = await app.dispatch_app_action(
                    "add_document_to_basket", {"document": CURRENT_DRAFT_SLUG}, source="button"
                )
                self.assertEqual(other.status, "completed")
                basket_state = app._engine_adapter.state.basket
                original_items = basket_state.items
                item, sibling = original_items
                original_payload = dict(item.payload)
                self.assertEqual(original_payload["source_status"], "current")
                db = app._engine_adapter.project_store.db
                saved_basket = db.get_manual_basket_snapshot()

                editor = pane._editor_for_slug("project-demo-essay")
                changed_content = f"{original_content}\nManual unsaved update after excerpt capture.\n"
                editor.load_text(changed_content)
                await pilot.pause()

                self.assertIn("project-demo-essay", app._dirty_document_slugs)
                changed_items = basket_state.items
                updated_item, retained_sibling = changed_items
                self.assertEqual(updated_item.payload["source_status"], "changed")
                self.assertEqual(updated_item.payload["selected_text"], selected)
                entry = app.query_one(BasketPane).get_entry(updated_item.id)
                self.assertIsNotNone(entry)
                self.assertEqual(entry.source_status, "changed")
                self.assertEqual(entry.content, selected)
                self.assertEqual(item.payload, original_payload)
                self.assertIs(original_items[0], item)
                self.assertIsNot(changed_items, original_items)
                self.assertIsNot(updated_item, item)
                self.assertIs(retained_sibling, sibling)
                self.assertEqual(db.get_manual_basket_snapshot(), saved_basket)

                editor.load_text(f"{changed_content}Another unsaved change.\n")
                await pilot.pause()
                self.assertIs(basket_state.items, changed_items)
            finally:
                DOCUMENT_FIXTURES["project-demo-essay"].content = original_content

    async def test_trashed_and_permanently_deleted_sources_preserve_basket_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [(slug, document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    original_content = DOCUMENT_FIXTURES[slug].content

                    self.assertTrue(app._add_document_slug_to_basket(slug))
                    await pilot.pause()
                    [item] = app._engine_adapter.state.basket.items
                    self.assertEqual(item.payload["source_status"], "current")

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()

                    [trashed_item] = app._engine_adapter.state.basket.items
                    self.assertEqual(trashed_item.payload["source_status"], "trashed")
                    self.assertEqual(trashed_item.payload["content"], original_content)
                    self.assertNotIn(slug, app._document_id_by_slug)
                    context = app._serialize_basket_context()
                    self.assertIn("source_status=trashed", context)
                    self.assertIn(original_content.strip(), context)

                    [(trash_slug, trash_id)] = list(app._trash_id_by_slug.items())
                    app._handle_trash_document_result(trash_slug, "permanent_delete")
                    await pilot.pause()

                    self.assertIsInstance(app.screen, PermanentDeleteTrashConfirmModal)
                    await app._handle_permanent_delete_confirmed((trash_slug,), True)
                    await pilot.pause()

                    [deleted_item] = app._engine_adapter.state.basket.items
                    self.assertEqual(deleted_item.payload["source_status"], "source_deleted")
                    self.assertEqual(deleted_item.payload["content"], original_content)
                    self.assertIn("source_status=source_deleted", app._serialize_basket_context())
                    self.assertIn(original_content.strip(), app._serialize_basket_context())

                    await app.query_one(DocumentPane).open_document(CURRENT_DRAFT_SLUG)
                    await pilot.pause()
                    entry = app.query_one(BasketPane).get_entry(deleted_item.id)
                    self.assertIsNotNone(entry)
                    await app._handle_basket_selection(entry)
                    await pilot.pause()
                    self.assertEqual(app.query_one(DocumentPane).active_document.slug, CURRENT_DRAFT_SLUG)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_trash_document_opens_read_only_with_trashed_view_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [(slug, _document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())

                    await app.query_one(DocumentPane).open_document(trash_slug, focus=False)
                    await pilot.pause()

                    document_pane = app.query_one(DocumentPane)
                    editor = document_pane.query_one(f"#document-editor-{trash_slug}", TextArea)
                    self.assertEqual(document_pane.document_view_status(trash_slug), "trashed")
                    tab = app.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent).get_tab(trash_slug)
                    self.assertIsNotNone(tab)
                    self.assertTrue(tab.has_class("document-tab-trashed"))
                    self.assertTrue(editor.read_only)
                    self.assertTrue(app.query_one(f"#{DOCUMENT_SAVE_BUTTON_ID}", Button).disabled)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_deleted_basket_excerpt_title_opens_read_only_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [(slug, _document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    fixture = DOCUMENT_FIXTURES[slug]
                    fixture.content = "# Temporary memo\n\nA captured basket excerpt survives deletion.\n"
                    selected = "captured basket excerpt"
                    start = fixture.content.index(selected)
                    await app.query_one(DocumentPane).open_document_with_selection(slug, (start, start + len(selected)), focus=False)
                    await pilot.pause()

                    await app.action_add_excerpt_to_basket()
                    await pilot.pause()

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())
                    app._handle_trash_document_result(trash_slug, "permanent_delete")
                    await pilot.pause()
                    await app._handle_permanent_delete_confirmed((trash_slug,), True)
                    await pilot.pause()

                    [item] = app._engine_adapter.state.basket.items
                    entry = app.query_one(BasketPane).get_entry(item.id)
                    self.assertIsNotNone(entry)
                    self.assertEqual(entry.source_status, "source_deleted")
                    await app._handle_basket_selection(entry)
                    self.assertFalse(app.query_one("#inspector-go-to-excerpt", Button).display)
                    href = app._basket_entry_link_href(entry)
                    self.assertTrue(href.startswith("exegesis://basket/"))

                    markdown_widget = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}", Markdown)
                    link_event = Markdown.LinkClicked(markdown_widget, href)
                    await app.on_markdown_link_clicked(link_event)
                    await pilot.pause()

                    document_pane = app.query_one(DocumentPane)
                    snapshot_slug = app._basket_snapshot_slug(entry)
                    editor = document_pane.query_one(f"#document-editor-{snapshot_slug}", TextArea)
                    self.assertEqual(document_pane.active_document.slug, snapshot_slug)
                    self.assertEqual(document_pane.document_view_status(snapshot_slug), "source_deleted")
                    tab = app.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent).get_tab(snapshot_slug)
                    self.assertIsNotNone(tab)
                    self.assertTrue(tab.has_class("document-tab-deleted"))
                    self.assertTrue(editor.read_only)
                    self.assertFalse(editor.has_class("document-editor-deleted"))
                    self.assertIn(selected, editor.text)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_trash_lifecycle_ignores_another_basket_sources_reused_tab_slug(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}):
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                created = []
                for _ in range(2):
                    before = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [slug] = app._document_id_by_slug.keys() - before
                    self.assertTrue(app._add_document_slug_to_basket(slug))
                    created.append(slug)
                kept, target = app._engine_adapter.state.basket.items
                _, target_slug = created
                # Memos are assigned fresh tab slugs when the project is loaded.
                kept.payload["source_document_slug"] = target_slug
                kept_original = dict(kept.payload)
                store = app._engine_adapter.project_store
                snapshot = store.db.get_manual_basket_snapshot()

                tree = app.query_one(ProjectBrowserTree)
                tree.move_cursor(tree._entry_nodes[target_slug], animate=False)
                with patch.object(app, "_basket_entry_from_engine_item", wraps=app._basket_entry_from_engine_item) as render:
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                rendered = next(call.args[0] for call in reversed(render.call_args_list) if call.args[0].id == target.id)
                self.assertEqual(kept.payload, kept_original)
                _, projected = app._engine_adapter.state.basket.items
                self.assertEqual(projected.payload["source_status"], "trashed")
                with self.subTest(check="replaced record"):
                    self.assertIsNot(projected, target)
                self.assertEqual(store.db.get_manual_basket_snapshot(), snapshot)
                self.assertEqual(rendered.payload, projected.payload)
                with self.subTest(check="detached render record"):
                    self.assertIsNot(rendered, projected)
                    with self.assertRaises(TypeError):
                        rendered.payload.update({})

                basket = app.query_one(BasketPane)
                documents = basket.query_one(f"#{BASKET_DOCUMENTS_LIST_ID}", OptionList)
                self.assertEqual([documents.get_option_at_index(i).id for i in range(documents.option_count)], [kept.id, target.id])
                trashed_entry = basket.get_entry(target.id)
                self.assertIsNotNone(trashed_entry)
                assert trashed_entry is not None
                self.assertEqual(trashed_entry.source_status, "trashed")

                [(trash_slug, _)] = app._trash_id_by_slug.items()
                self.assertEqual(projected.payload["source_document_slug"], trash_slug)
                restored_document_id = app._trash_metadata_by_slug[trash_slug]["original_id"]
                restored_content = projected.payload["content"]
                kept.payload["source_document_slug"] = trash_slug
                kept_original = dict(kept.payload)
                trashed_status = projected.payload["source_status"]
                result = await app.dispatch_app_action("restore_trash_item", {"trash_item": trash_slug}, source="button")
                await pilot.pause()
                self.assertEqual(result.status, "completed")
                self.assertEqual(kept.payload, kept_original)
                _, restored = app._engine_adapter.state.basket.items
                with self.subTest(check="restore replaces the live record"):
                    self.assertIsNot(restored, projected)
                    self.assertEqual(projected.payload["source_status"], trashed_status)
                    self.assertEqual(projected.payload["source_document_slug"], trash_slug)
                self.assertEqual(restored.payload["source_status"], "restored")
                self.assertEqual(restored.payload["document_id"], restored_document_id)
                self.assertEqual(store.db.get_manual_basket_snapshot(), snapshot)
                self.assertEqual([documents.get_option_at_index(i).id for i in range(documents.option_count)], [kept.id, target.id])
                restored_entry = basket.get_entry(target.id)
                self.assertIsNotNone(restored_entry)
                assert restored_entry is not None
                self.assertEqual(restored_entry.source_status, "restored")
                with self.subTest(check="render history retains its original status"):
                    self.assertEqual(rendered.payload["source_status"], "trashed")
                project_root = app._project_root

            reopened = ExegesisAppService()
            try:
                reopened.open_project(project_root)
                self.assertEqual(reopened.open_document(restored_document_id).current_document_content, restored_content)
                self.assertEqual(reopened._project_store.db.get_manual_basket_snapshot(), snapshot)
            finally:
                reopened.close()

    async def test_restored_source_rebinds_basket_snapshot_to_restored_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [(slug, document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    original_content = DOCUMENT_FIXTURES[slug].content

                    self.assertTrue(app._add_document_slug_to_basket(slug))
                    await pilot.pause()

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())

                    await app.dispatch_app_action("restore_trash_item", {"trash_item": trash_slug}, source="button")
                    await pilot.pause()

                    [restored_item] = app._engine_adapter.state.basket.items
                    restored_slug = restored_item.payload["source_document_slug"]
                    self.assertEqual(restored_item.payload["source_status"], "restored")
                    self.assertEqual(restored_item.payload["document_id"], document_id)
                    self.assertIn(restored_slug, app._document_id_by_slug)
                    self.assertEqual(restored_item.payload["content"], original_content)
                    self.assertIn("source_status=restored", app._serialize_basket_context())

                    await app.query_one(DocumentPane).open_document(CURRENT_DRAFT_SLUG)
                    await pilot.pause()
                    entry = app.query_one(BasketPane).get_entry(restored_item.id)
                    self.assertIsNotNone(entry)
                    self.assertEqual(entry.source_status, "restored")
                    await app._handle_basket_selection(entry)
                    await pilot.pause()
                    self.assertEqual(app.query_one(DocumentPane).active_document.slug, CURRENT_DRAFT_SLUG)
                    markdown_widget = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}", Markdown)
                    link_event = Markdown.LinkClicked(markdown_widget, app._basket_entry_link_href(entry))
                    await app.on_markdown_link_clicked(link_event)
                    await pilot.pause()
                    self.assertTrue(link_event._no_default_action)
                    self.assertEqual(app.query_one(DocumentPane).active_document.slug, restored_slug)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_both_tab_strips_scroll_to_offscreen_tabs_at_narrow_width(self) -> None:
        from textual.events import MouseScrollRight
        from exegesis_textual.workflow.workflow_pane import WORKFLOW_TABBED_CONTENT_ID

        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(100, 42)) as pilot:
            await pilot.pause()
            for tab_id in (DOCUMENT_TABBED_CONTENT_ID, WORKFLOW_TABBED_CONTENT_ID):
                tabs = app.query_one(f"#{tab_id}", TabbedContent)
                first = tabs.active
                if tab_id == DOCUMENT_TABBED_CONTENT_ID:
                    pane = app.query_one(DocumentPane)
                    for slug in list(app._document_id_by_slug)[:8]:
                        await pane.open_document(slug, focus=False)
                    target_id = tabs.active
                else:
                    workflow = app.query_one(WorkflowPane)
                    for _ in range(16):
                        await workflow.new_chat()
                    target_id = tabs.active
                tabs.active = first
                await pilot.pause()
                strip = tabs.query_one("#tabs-scroll")
                target = tabs.get_tab(target_id)
                self.assertGreater(strip.max_scroll_x, 0)
                self.assertTrue(strip.horizontal_scrollbar.display)
                self.assertFalse(strip.content_region.overlaps(target.region))
                for _ in range(50):
                    if strip.content_region.contains_region(target.region):
                        break
                    strip.post_message(MouseScrollRight(strip, 0, 0, 0, 0, 0, False, False, False))
                    await pilot.pause(0.01)
                self.assertTrue(strip.content_region.contains_region(target.region))
                self.assertEqual(tabs.active, first)
                self.assertTrue(await pilot.click(target))
                await pilot.pause()
                self.assertEqual(tabs.active, target_id)

    async def test_closing_leftmost_active_document_tab_keeps_tab_selection_in_sync(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            document_pane = app.query_one(DocumentPane)
            tabbed_content = document_pane.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent)

            await document_pane.open_document("project-demo-essay")
            await document_pane.open_document(CURRENT_DRAFT_SLUG)
            await pilot.pause()
            self.assertEqual(document_pane._open_tabs[:2], [CURRENT_DRAFT_SLUG, "project-demo-essay"])
            self.assertEqual(tabbed_content.active, CURRENT_DRAFT_SLUG)

            closed = await document_pane.close_active_document()
            await pilot.pause()

            self.assertTrue(closed)
            self.assertNotIn(CURRENT_DRAFT_SLUG, document_pane._open_tabs)
            self.assertEqual(document_pane.active_document.slug, "project-demo-essay")
            self.assertEqual(tabbed_content.active, "project-demo-essay")

    async def test_trash_actions_are_exposed_in_top_shortcuts_and_palette(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            self.assertIsNotNone(app.query_one(f"#{TOP_RESTORE_TRASH_ID}", Button))
            self.assertIsNotNone(app.query_one(f"#{TOP_MOVE_TO_TRASH_ID}", Button))
            self.assertIsNotNone(app.query_one(f"#{TOP_PERMANENT_DELETE_TRASH_ID}", Button))
            self.assertIsNotNone(app.query_one(f"#{TOP_SAVE_DOCUMENT_ID}", Button))
            self.assertIsNotNone(app.query_one(f"#{TOP_UPDATE_ITEM_ID}", Button))
            self.assertIsNotNone(app.query_one(f"#{DOCUMENT_SAVE_BUTTON_ID}", Button))
            file_row_button_ids = [button.id for button in app.query_one(f"#{COMMAND_BAR_FILE_ID}").query(Button)]
            self.assertEqual(
                file_row_button_ids[:3],
                [TOP_SAVE_DOCUMENT_ID, TOP_NEW_FOLDER_ID, TOP_UPDATE_ITEM_ID],
            )

            labels = {command.label for command in default_palette_commands()}
            self.assertIn("Move document to trash", labels)
            self.assertIn("Restore trash item", labels)
            self.assertIn("Permanently delete trash item", labels)
            self.assertIn("Save document", labels)
            self.assertIn("Update item", labels)

    async def test_trash_modal_buttons_match_shell_action_styles(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await app.push_screen(TrashDocumentModal("Working Memo", "memos/memo_01.md"))
            await pilot.pause()

            modal = app.screen_stack[-1]
            self.assertIsNotNone(modal.query_one("#trash-document-modal"))
            for button_id in (TRASH_RESTORE_ID, TRASH_PERMANENT_DELETE_ID, TRASH_CANCEL_ID):
                self.assertTrue(modal.query_one(f"#{button_id}", Button).has_class("trash-modal-button"))
            self.assertTrue(modal.query_one(f"#{TRASH_RESTORE_ID}", Button).has_class("trash-modal-side-button"))
            self.assertTrue(modal.query_one(f"#{TRASH_CANCEL_ID}", Button).has_class("trash-modal-side-button"))
            self.assertTrue(modal.query_one(f"#{TRASH_PERMANENT_DELETE_ID}", Button).has_class("trash-modal-danger-button"))
            self.assertEqual(modal.query_one(f"#{TRASH_RESTORE_ID}", Button).variant, "warning")
            self.assertEqual(modal.query_one(f"#{TRASH_PERMANENT_DELETE_ID}", Button).variant, "error")
            self.assertEqual(modal.query_one(f"#{TRASH_CANCEL_ID}", Button).variant, "default")

    async def test_delete_folder_confirm_modal_buttons_match_shell_action_styles(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await app.push_screen(DeleteFolderConfirmModal("fieldwork/round_1", 1))
            await pilot.pause()

            modal = app.screen_stack[-1]
            self.assertIsNotNone(modal.query_one("#folder-delete-confirm-modal"))
            confirm = modal.query_one("#project-delete-confirm", Button)
            cancel = modal.query_one("#project-delete-cancel", Button)
            self.assertTrue(confirm.has_class("confirm-modal-button"))
            self.assertTrue(cancel.has_class("confirm-modal-button"))
            self.assertEqual(confirm.variant, "warning")
            self.assertEqual(cancel.variant, "default")

    async def test_permanent_delete_confirm_modal_buttons_match_shell_action_styles(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await app.push_screen(PermanentDeleteTrashConfirmModal("memo_01.md"))
            await pilot.pause()

            modal = app.screen_stack[-1]
            self.assertIsNotNone(modal.query_one("#trash-delete-confirm-modal"))
            confirm = modal.query_one("#project-delete-confirm", Button)
            cancel = modal.query_one("#project-delete-cancel", Button)
            self.assertTrue(confirm.has_class("confirm-modal-button"))
            self.assertTrue(cancel.has_class("confirm-modal-button"))
            self.assertEqual(confirm.variant, "error")
            self.assertEqual(cancel.variant, "default")

    async def test_shell_creates_restores_and_permanently_deletes_real_project_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Drafts")
                    await pilot.pause()

                    [(slug, document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    backing_path = Path(tmp) / "demo-project" / document_id
                    self.assertTrue(_project_content_exists(app, backing_path))

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()

                    self.assertFalse(_project_content_exists(app, backing_path))
                    trash_root = Path(tmp) / "demo-project" / ".trash" / "documents"
                    self.assertFalse(list(trash_root.rglob("*.md")))
                    self.assertTrue(app._engine_adapter.list_trash_items())
                    self.assertNotIn(slug, app._document_id_by_slug)
                    self.assertNotIn(slug, app.query_one(DocumentPane)._open_tabs)
                    [(trash_slug, trash_id)] = list(app._trash_id_by_slug.items())

                    await app.query_one(DocumentPane).open_document(trash_slug)
                    await pilot.pause()
                    self.assertIn(trash_slug, app.query_one(DocumentPane)._open_tabs)

                    await app.dispatch_app_action("restore_trash_item", {"trash_item": trash_slug}, source="button")
                    await pilot.pause()

                    self.assertTrue(_project_content_exists(app, backing_path))
                    self.assertNotIn(trash_slug, app._trash_id_by_slug)
                    self.assertNotIn(trash_slug, app.query_one(DocumentPane)._open_tabs)
                    restored_slug = next(
                        restored_slug
                        for restored_slug, restored_document_id in app._document_id_by_slug.items()
                        if restored_document_id == document_id
                    )

                    tree.move_cursor(tree._entry_nodes[restored_slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()

                    [(trash_slug, trash_id)] = list(app._trash_id_by_slug.items())
                    await app.query_one(DocumentPane).open_document(trash_slug)
                    await pilot.pause()
                    self.assertIn(trash_slug, app.query_one(DocumentPane)._open_tabs)

                    app._handle_trash_document_result(trash_slug, "permanent_delete")
                    await pilot.pause()

                    self.assertIsInstance(app.screen, PermanentDeleteTrashConfirmModal)
                    self.assertTrue(await pilot.click("#project-delete-cancel"))
                    await pilot.pause()
                    self.assertIn(trash_slug, app._trash_id_by_slug)
                    self.assertIn(trash_slug, app.query_one(DocumentPane)._open_tabs)
                    app._handle_trash_document_result(trash_slug, "permanent_delete")
                    await pilot.pause()
                    self.assertTrue(await pilot.click("#project-delete-confirm"))
                    await pilot.pause()

                    self.assertFalse(_project_content_exists(app, backing_path))
                    self.assertNotIn(trash_slug, app._trash_id_by_slug)
                    self.assertNotIn(trash_slug, app.query_one(DocumentPane)._open_tabs)
                    audit_text = _audit_text(app._engine_adapter.service._audit_log)
                    self.assertIn("document.permanently_deleted", audit_text)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_delete_key_moves_selected_document_to_trash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [(slug, document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    backing_path = Path(tmp) / "demo-project" / document_id

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    tree.focus()
                    binding = (str(app._project_root), document_id, app._engine_adapter.project_store.resolve_active_document_id(document_id))
                    from exegesis_textual.layout.trust_modals import ChoiceModal
                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        await pilot.press("delete")
                        await pilot.pause()

                        dispatch.assert_awaited_once_with("move_document_to_trash", source="button")
                        self.assertIsInstance(app.screen, ChoiceModal)
                        self.assertEqual(app.screen.title_text, "Move to Trash")
                        self.assertEqual(app.screen.query_one("#trust-cancel", Button).variant, "default")
                        self.assertEqual(app.screen.query_one("#trust-delete", Button).variant, "warning")
                        self.assertTrue(_project_content_exists(app, backing_path))
                        self.assertEqual(app._document_id_by_slug.get(slug), document_id)
                        self.assertEqual(app._trash_id_by_slug, {})

                        self.assertTrue(await pilot.click("#trust-delete"))
                        await pilot.pause()
                        self.assertEqual(dispatch.await_count, 2)
                        dispatch.assert_awaited_with("move_document_to_trash", {"document": slug, "_reviewed_move_to_trash": binding}, source="button", confirmed=True)

                    self.assertFalse(_project_content_exists(app, backing_path))
                    self.assertNotIn(slug, app._document_id_by_slug)
                    self.assertNotIn(slug, app.query_one(DocumentPane)._open_tabs)
                    self.assertEqual(len(app._trash_id_by_slug), 1)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_preserves_extensionless_display_title_in_trash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    slug = "project-demo-essay"
                    document_id = app._document_id_by_slug[slug]
                    tree = app.query_one(ProjectBrowserTree)
                    source_info = tree._entry_nodes[slug].data
                    self.assertIsNotNone(source_info)
                    self.assertEqual(source_info.title, "Data Memo 1")

                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()

                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())
                    trash_info = tree._entry_nodes[trash_slug].data
                    self.assertIsNotNone(trash_info)
                    self.assertEqual(trash_info.title, "Data Memo 1")
                    self.assertNotIn(".md", str(tree._entry_nodes[trash_slug].label))
                    self.assertEqual(app._engine_adapter.list_trash_items()[0].label, "Data Memo 1")

                    await app.dispatch_app_action("restore_trash_item", {"trash_item": trash_slug}, source="button")
                    await pilot.pause()

                    restored_slug = next(
                        candidate_slug
                        for candidate_slug, candidate_document_id in app._document_id_by_slug.items()
                        if candidate_document_id == document_id
                    )
                    restored_info = tree._entry_nodes[restored_slug].data
                    self.assertIsNotNone(restored_info)
                    self.assertEqual(restored_info.title, "Data Memo 1")
                    self.assertNotIn(".md", str(tree._entry_nodes[restored_slug].label))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_backspace_key_moves_selected_document_to_trash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [(slug, document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    backing_path = Path(tmp) / "demo-project" / document_id

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    tree.focus()
                    binding = (str(app._project_root), document_id, app._engine_adapter.project_store.resolve_active_document_id(document_id))
                    from exegesis_textual.layout.trust_modals import ChoiceModal
                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        await pilot.press("backspace")
                        await pilot.pause()

                        dispatch.assert_awaited_once_with("move_document_to_trash", source="button")
                        self.assertIsInstance(app.screen, ChoiceModal)
                        self.assertEqual(app.screen.title_text, "Move to Trash")
                        self.assertEqual(app.screen.query_one("#trust-cancel", Button).variant, "default")
                        self.assertEqual(app.screen.query_one("#trust-delete", Button).variant, "warning")
                        self.assertTrue(_project_content_exists(app, backing_path))
                        self.assertEqual(app._document_id_by_slug.get(slug), document_id)
                        self.assertEqual(app._trash_id_by_slug, {})

                        self.assertTrue(await pilot.click("#trust-delete"))
                        await pilot.pause()
                        self.assertEqual(dispatch.await_count, 2)
                        dispatch.assert_awaited_with("move_document_to_trash", {"document": slug, "_reviewed_move_to_trash": binding}, source="button", confirmed=True)

                    self.assertFalse(_project_content_exists(app, backing_path))
                    self.assertNotIn(slug, app._document_id_by_slug)
                    self.assertEqual(len(app._trash_id_by_slug), 1)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_enter_opens_update_item_modal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [(slug, document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    backing_path = Path(tmp) / "demo-project" / document_id

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    tree.focus()
                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        await pilot.press("enter")
                        await pilot.pause()
                        dispatch.assert_awaited_once_with("update_selected_project_item", source="button")

                    self.assertIsInstance(app.screen, UpdateProjectItemModal)
                    self.assertEqual(app.screen.query_one(f"#{PROJECT_UPDATE_TITLE_INPUT_ID}", Input).value, Path(document_id).name)
                    self.assertIn(
                        "Memos",
                        str(app.screen.query_one(f"#{PROJECT_UPDATE_SELECTED_FOLDER_ID}", Static).render()),
                    )
                    self.assertTrue(_project_content_exists(app, backing_path))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_mouse_click_toggles_folder_expand_collapse(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(254, 91)) as pilot:
            await pilot.pause()

            tree = app.query_one(ProjectBrowserTree)
            _ = tree._tree_lines
            folder_node = tree._folder_nodes[("Memos", "fieldwork")]
            self.assertTrue(folder_node.is_expanded)

            await pilot.click(tree, offset=(2, folder_node._line - int(tree.scroll_y)))
            await pilot.pause()

            self.assertFalse(folder_node.is_expanded)

            _ = tree._tree_lines
            await pilot.click(tree, offset=(2, folder_node._line - int(tree.scroll_y)))
            await pilot.pause()

            self.assertTrue(folder_node.is_expanded)

    async def test_new_folder_creation_selects_new_folder_and_expands_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_PROJECT_PASSWORD": "qa-folder-test-only-passphrase"}):
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    tree = app.query_one(ProjectBrowserTree)
                    parent_node = tree._folder_nodes[("Memos", "fieldwork")]
                    parent_node.collapse()
                    tree.move_cursor(parent_node, animate=False)

                    await app._handle_new_folder_result("Memos", "new_round")
                    await pilot.pause()

                    new_node = tree._folder_nodes[("Memos", "fieldwork/new_round")]
                    self.assertTrue(parent_node.is_expanded)
                    self.assertIs(tree.cursor_node, new_node)
                    self.assertEqual(tree.selected_folder_path(), "fieldwork/new_round")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_repeated_single_click_does_not_open_rename_modal(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._entry_nodes["project-demo-essay"], animate=False)
            await tree.run_action("select_cursor")
            await pilot.pause()
            await tree.run_action("select_cursor")
            await pilot.pause()

            self.assertEqual(app.screen.id, "_default")
            self.assertEqual(app.query_one(DocumentPane).active_document.slug, "project-demo-essay")

    async def test_project_browser_shift_click_marks_individual_documents_for_bulk_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await app._create_project_document("Literature")
                    await pilot.pause()
                    slugs = [
                        slug
                        for slug in app._document_id_by_slug
                        if slug not in before_create and slug in DOCUMENT_FIXTURES
                    ]
                    self.assertEqual(len(slugs), 2)

                    tree = app.query_one(ProjectBrowserTree)
                    first_node = tree._entry_nodes[slugs[0]]
                    await tree._on_click(
                        events.Click(
                            tree,
                            x=0,
                            y=first_node._line - int(tree.scroll_y),
                            delta_x=0,
                            delta_y=0,
                            button=1,
                            shift=False,
                            meta=False,
                            ctrl=False,
                            style=Style(),
                        )
                    )
                    node = tree._entry_nodes[slugs[1]]
                    await tree._on_click(
                        events.Click(
                            tree,
                            x=0,
                            y=node._line - int(tree.scroll_y),
                            delta_x=0,
                            delta_y=0,
                            button=1,
                            shift=True,
                            meta=False,
                            ctrl=False,
                            style=Style(),
                        )
                    )

                    marked = tree.marked_entry_infos(kinds={"entry"})
                    self.assertEqual({info.slug for info in marked}, set(slugs))
                    self.assertTrue(all(str(tree._entry_nodes[slug].label).startswith("[*] ") for slug in slugs))
                    await pilot.pause()

                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        self.assertTrue(await App.run_action(app, "add_file_to_basket"))
                        await pilot.pause()
                        dispatch.assert_awaited_once_with("add_document_to_basket", source="shortcut")

                    basket = app.query_one(BasketPane)
                    for slug in slugs:
                        self.assertIsNotNone(basket.get_entry(f"document:{app._document_id_by_slug[slug]}"))
                    self.assertEqual(
                        {item.id for item in app._engine_adapter.state.basket.items},
                        {f"document:{app._document_id_by_slug[slug]}" for slug in slugs},
                    )
                    self.assertEqual(tree.marked_entry_infos(kinds={"entry"}), ())
                    project_root = app._project_root
                    expected = {f"document:{app._document_id_by_slug[slug]}" for slug in slugs}

                reopened = ExegesisAppService()
                try:
                    reopened.open_project(project_root)
                    self.assertEqual({item.id for item in reopened.state.basket.items}, expected)
                    requests = reopened._project_store.db.get_audit_events("action.request.add_basket_item")
                    self.assertEqual(len(requests), 2)
                    for request in requests:
                        self.assertEqual(request["payload"]["source"], "shortcut")
                        self.assertEqual(request["payload"]["confirmation_source"], "shortcut")
                        self.assertIs(request["payload"]["confirmed"], True)
                finally:
                    reopened.close()
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_pilot_shift_click_marks_visible_documents_once(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(254, 91)) as pilot:
            await pilot.pause()

            tree = app.query_one(ProjectBrowserTree)
            first_node = tree._entry_nodes["project-demo-essay"]
            second_node = tree._entry_nodes["project-root-memo"]

            self.assertTrue(await pilot.click(tree, offset=(6, first_node._line - int(tree.scroll_y))))
            await pilot.pause()
            self.assertEqual(tree.selected_entry_info().slug, "project-demo-essay")

            self.assertTrue(
                await pilot.click(
                    tree,
                    offset=(6, second_node._line - int(tree.scroll_y)),
                    shift=True,
                )
            )
            await pilot.pause()

            self.assertEqual(
                {info.slug for info in tree.marked_entry_infos(kinds={"entry"})},
                {"project-demo-essay", "project-root-memo"},
            )

    async def test_project_browser_space_marks_individual_documents_for_keyboard_bulk_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await app._create_project_document("Literature")
                    await pilot.pause()
                    slugs = [
                        slug
                        for slug in app._document_id_by_slug
                        if slug not in before_create and slug in DOCUMENT_FIXTURES
                    ]
                    self.assertEqual(len(slugs), 2)

                    tree = app.query_one(ProjectBrowserTree)
                    tree.focus()
                    for slug in slugs:
                        tree.move_cursor(tree._entry_nodes[slug], animate=False)
                        await pilot.press("space")
                        await pilot.pause()

                    self.assertEqual({info.slug for info in tree.marked_entry_infos(kinds={"entry"})}, set(slugs))

                    await app.action_add_file_to_basket()
                    await pilot.pause()

                    basket = app.query_one(BasketPane)
                    for slug in slugs:
                        self.assertIsNotNone(basket.get_entry(f"document:{app._document_id_by_slug[slug]}"))
                    self.assertEqual(
                        {item.id for item in app._engine_adapter.state.basket.items},
                        {f"document:{app._document_id_by_slug[slug]}" for slug in slugs},
                    )
                    self.assertEqual(tree.marked_entry_infos(kinds={"entry"}), ())
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_bulk_delete_restore_and_permanent_delete_from_marked_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await app._create_project_document("Literature")
                    await pilot.pause()
                    created = {
                        slug: document_id
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    }
                    self.assertEqual(len(created), 2)

                    tree = app.query_one(ProjectBrowserTree)
                    for slug in created:
                        tree.toggle_marked_entry(slug)

                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()

                    self.assertTrue(all(slug not in app._document_id_by_slug for slug in created))
                    self.assertEqual(len(app._trash_id_by_slug), 2)
                    trash_slugs = tuple(app._trash_id_by_slug)

                    for trash_slug in trash_slugs:
                        tree.toggle_marked_entry(trash_slug)
                    await app.action_restore_selected_trash_item()
                    await pilot.pause()

                    self.assertEqual(app._trash_id_by_slug, {})
                    restored = {
                        slug: document_id
                        for slug, document_id in app._document_id_by_slug.items()
                        if document_id in set(created.values())
                    }
                    self.assertEqual(set(restored.values()), set(created.values()))

                    for slug in restored:
                        tree.toggle_marked_entry(slug)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    self.assertEqual(len(app._trash_id_by_slug), 2)
                    trash_slugs = tuple(app._trash_id_by_slug)

                    for trash_slug in trash_slugs:
                        tree.toggle_marked_entry(trash_slug)
                    await pilot.press("ctrl+shift+delete")
                    await pilot.pause()

                    self.assertIsInstance(app.screen, PermanentDeleteTrashConfirmModal)
                    self.assertTrue(await pilot.click("#project-delete-confirm"))
                    await pilot.pause()

                    self.assertEqual(app._trash_id_by_slug, {})
                    audit_text = _audit_text(app._engine_adapter.service._audit_log)
                    self.assertGreaterEqual(audit_text.count("document.permanently_deleted"), 2)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_folder_delete_moves_descendants_to_mirrored_trash_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    created = {
                        slug: document_id
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    }
                    self.assertEqual(len(created), 2)
                    for slug, document_id in tuple(created.items()):
                        app._update_project_item(slug, Path(document_id).name, "scratch/round_1")
                    await pilot.pause()

                    tree = app.query_one(ProjectBrowserTree)
                    folder_node = tree._folder_nodes[("Memos", "scratch")]
                    tree.move_cursor(folder_node, animate=False)
                    await app.dispatch_app_action("move_document_to_trash", source="shortcut")
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DeleteFolderConfirmModal)
                    app.screen.query_one(f"#{PROJECT_DELETE_CANCEL_ID}", Button).press()
                    await pilot.pause()
                    self.assertTrue(all(slug in app._document_id_by_slug for slug in created))
                    self.assertFalse(app._trash_id_by_slug)
                    await app.dispatch_app_action("move_document_to_trash", source="shortcut")
                    await pilot.pause()
                    adapter = app._engine_adapter
                    store = adapter.project_store
                    replacement_label = app._document_id_by_slug[next(iter(created))]
                    original_id = store.resolve_active_document_id(replacement_label)
                    moved_label = "memos/moved_reviewed_document.md"
                    adapter.move_document(replacement_label, moved_label, confirm=True, source="button")
                    adapter.create_document(category="Memos", title=Path(replacement_label).name,
                        relative_path=replacement_label, content="Replacement document text.", document_type="memo")
                    replacement_id = store.resolve_active_document_id(replacement_label)
                    self.assertIsNotNone(replacement_id)
                    self.assertNotEqual(original_id, replacement_id)
                    app.screen.query_one(f"#{PROJECT_DELETE_CONFIRM_ID}", Button).press()
                    await pilot.pause()
                    await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
                    self.assertFalse(store.list_trash_items())
                    self.assertFalse(store.db.get_audit_events("action.request.delete_document"))
                    self.assertEqual(store.read_document(replacement_label)[1], "Replacement document text.")
                    self.assertEqual(store.resolve_active_document_id(moved_label), original_id)

                    await app.dispatch_app_action("move_document_to_trash", source="shortcut")
                    await pilot.pause()
                    app.screen.query_one(f"#{PROJECT_DELETE_CONFIRM_ID}", Button).press()
                    await pilot.pause()
                    await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
                    await pilot.pause()

                    self.assertTrue(all(slug not in app._document_id_by_slug for slug in created))
                    self.assertEqual(len(app._trash_id_by_slug), 2)
                    self.assertNotIn(("Memos", "scratch"), tree._folder_nodes)
                    self.assertIn(("Trash", "Memos"), tree._folder_nodes)
                    self.assertIn(("Trash", "Memos/scratch"), tree._folder_nodes)
                    self.assertIn(("Trash", "Memos/scratch/round_1"), tree._folder_nodes)
                    for metadata in app._trash_metadata_by_slug.values():
                        self.assertIn("memos/scratch/round_1/", str(metadata.get("original_id") or ""))
                    self.assertIn(DEMO_MEMO_DOCUMENT_ID, app._document_id_by_slug.values())
                    self.assertEqual(store.resolve_active_document_id(moved_label), original_id)
                    self.assertIn(replacement_id, {item.metadata["internal_id"] for item in store.list_trash_items()})
                    requests = store.db.get_audit_events("action.request.delete_document")
                    self.assertEqual(len(requests), 2)
                    for request in requests:
                        self.assertEqual(request["payload"]["source"], "button")
                        self.assertEqual(request["payload"]["confirmation_source"], "button")
                        self.assertIs(request["payload"]["confirmed"], True)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_empty_folder_delete_removes_folder_after_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_PROJECT_PASSWORD": "qa-folder-test-only-passphrase"}):
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    await app._handle_new_folder_result("Memos", "empty_scratch")
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    empty_folder = project_root / "memos" / "empty_scratch"
                    self.assertTrue(empty_folder.is_dir())
                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._folder_nodes[("Memos", "empty_scratch")], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DeleteFolderConfirmModal)
                    app.screen.dismiss(True)
                    await pilot.pause()

                    self.assertFalse(empty_folder.exists())
                    self.assertNotIn(("Memos", "empty_scratch"), tree._folder_nodes)
                    self.assertEqual(app._trash_id_by_slug, {})
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_trash_folder_selection_restores_all_descendants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    created = {
                        slug: document_id
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    }
                    for slug, document_id in tuple(created.items()):
                        app._update_project_item(slug, Path(document_id).name, "scratch/round_1")
                    await pilot.pause()
                    moved_ids = {
                        slug: document_id
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug in created
                    }

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._folder_nodes[("Memos", "scratch")], animate=False)
                    await app.dispatch_app_action("move_document_to_trash", source="shortcut")
                    await pilot.pause()
                    app.screen.query_one(f"#{PROJECT_DELETE_CONFIRM_ID}", Button).press()
                    await pilot.pause()
                    await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
                    await pilot.pause()
                    self.assertEqual(len(app._trash_id_by_slug), 2)

                    tree.move_cursor(tree._folder_nodes[("Trash", "Memos/scratch")], animate=False)
                    await app.action_restore_selected_trash_item()
                    await pilot.pause()

                    self.assertEqual(app._trash_id_by_slug, {})
                    restored_ids = set(app._document_id_by_slug.values())
                    self.assertTrue(set(moved_ids.values()).issubset(restored_ids))
                    self.assertNotIn(("Trash", "Memos"), tree._folder_nodes)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_trash_selection_shows_full_file_details_in_inspector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [(slug, _document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())

                    tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                    tree.focus()
                    await pilot.press("enter")
                    await pilot.pause()

                    self.assertEqual(app.query_one(DocumentPane).active_document.slug, trash_slug)
                    markdown = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}").source
                    self.assertIn("Document type: **Memo**", markdown)
                    self.assertNotIn("Document Type:", markdown)
                    self.assertIn("Words:", markdown)
                    self.assertIn("Tokens:", markdown)
                    self.assertIn("is in the project trash. Double-select to restore or permanently delete it.", markdown)
                    self.assertIn("- Original location: memos/", markdown)
                    self.assertIn("- Deleted at:", markdown)
                    self.assertNotIn("- Deleted at: Unknown", markdown)
                    self.assertNotIn("- Double-select to restore", markdown)
                    excerpt = str(app.query_one(f"#{INSPECTOR_EXCERPT_TEXT_ID}", Static).render())
                    self.assertNotIn("Original location:", excerpt)
                    self.assertNotIn("Deleted at:", excerpt)
                    self.assertIn("This is a new memo document.", excerpt)
                    self.assertFalse(app.query_one(f"#{INSPECTOR_SUMMARY_ACTIONS_ID}").display)
                    self.assertTrue(app.query_one(f"#{INSPECTOR_SAVE_SHORT_SUMMARY_ID}").disabled)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_normal_document_inspector_hides_explanatory_summary_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    app._show_document_subject(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG])
                    await pilot.pause()
                    markdown = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}").source
                    self.assertIn("## [current\\_draft\\.md](exegesis://document/current-draft)", markdown)
                    self.assertIn("Document type: **Draft**", markdown)
                    self.assertNotIn("Document Type:", markdown)
                    self.assertIn("Words:", markdown)
                    self.assertIn("Tokens:", markdown)
                    self.assertNotIn("The primary manuscript for the project and the default writing tab.", markdown)
                    self.assertNotIn("Location:", markdown)

                    await app._create_project_document("Memos")
                    await pilot.pause()
                    active = app.query_one(DocumentPane).active_document
                    app._show_document_subject(active)
                    await pilot.pause()
                    markdown = app.query_one(f"#{INSPECTOR_MARKDOWN_ID}").source
                    self.assertIn("](", markdown.splitlines()[0])
                    self.assertIn("Document type: **Memo**", markdown)
                    self.assertNotIn("Document Type:", markdown)
                    self.assertNotIn("in memos.", markdown)
                    self.assertNotIn("Category:", markdown)
                    self.assertNotIn("Location:", markdown)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    def test_inspector_markdown_escapes_filename_titles(self) -> None:
        markdown = render_inspector_markdown(
            "Data Memo 1.md",
            "",
            (),
            selection_type="memo",
            word_count=38,
            token_count=60,
        )

        self.assertTrue(markdown.startswith("## Data Memo 1\\.md"))
        self.assertNotIn("[Data Memo 1]", markdown)
        self.assertNotIn("](1.md)", markdown)

    async def test_trash_shortcut_actions_restore_and_permanently_delete_selected_item(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Drafts")
                    await pilot.pause()
                    [(slug, document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    backing_path = Path(tmp) / "demo-project" / document_id

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())

                    tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                    pending = await app.dispatch_app_action("restore_trash_item", {"trash_item": trash_slug}, source="system")
                    self.assertEqual(pending.status, "pending_confirmation")
                    self.assertIn(trash_slug, app._trash_id_by_slug)
                    await pilot.press("ctrl+shift+r")
                    await pilot.pause()

                    self.assertTrue(_project_content_exists(app, backing_path))
                    [event] = app._engine_adapter.project_store.db.get_audit_events("action.request.restore_trash_document")
                    self.assertEqual(event["payload"]["source"], "shortcut")
                    self.assertEqual(event["payload"]["confirmation_source"], "shortcut")
                    self.assertIs(event["payload"]["confirmed"], True)
                    self.assertNotIn(trash_slug, app._trash_id_by_slug)
                    restored_slug = next(
                        restored_slug
                        for restored_slug, restored_document_id in app._document_id_by_slug.items()
                        if restored_document_id == document_id
                    )

                    tree.move_cursor(tree._entry_nodes[restored_slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, trash_id)] = list(app._trash_id_by_slug.items())

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Memos")
                    await pilot.pause()
                    [other_slug] = set(app._document_id_by_slug) - before_create
                    tree.move_cursor(tree._entry_nodes[other_slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [other_trash_id] = set(app._trash_id_by_slug.values()) - {trash_id}
                    before = {
                        item_id: app._engine_adapter.read_trash_document(item_id).content
                        for item_id in (trash_id, other_trash_id)
                    }
                    project_root = app._project_root

                    tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        await pilot.press("ctrl+shift+delete")
                        await pilot.pause()
                        dispatch.assert_awaited_once_with("permanently_delete_trash_item", source="shortcut")
                    self.assertIsInstance(app.screen, PermanentDeleteTrashConfirmModal)
                    self.assertTrue(await pilot.click("#project-delete-cancel"))
                    await pilot.pause()

                    with closing(ExegesisAppService()) as reopened:
                        reopened.open_project(project_root)
                        self.assertEqual({item.id for item in reopened.list_trash_items()}, set(before))
                        for item_id, content in before.items():
                            self.assertEqual(reopened.read_trash_document(item_id).current_document_content, content)
                        for phase in ("request", "response"):
                            self.assertFalse(reopened._project_store.db.get_audit_events(
                                f"action.{phase}.permanently_delete_trash_document",
                            ))

                    tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                    await pilot.press("ctrl+shift+backspace")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, PermanentDeleteTrashConfirmModal)
                    self.assertTrue(await pilot.click("#project-delete-confirm"))
                    await pilot.pause()
                    self.assertFalse(_project_content_exists(app, backing_path))
                    self.assertNotIn(trash_slug, app._trash_id_by_slug)

                with closing(ExegesisAppService()) as reopened:
                    reopened.open_project(project_root)
                    self.assertEqual({item.id for item in reopened.list_trash_items()}, {other_trash_id})
                    self.assertEqual(
                        reopened.read_trash_document(other_trash_id).current_document_content, before[other_trash_id],
                    )
                    [request] = reopened._project_store.db.get_audit_events(
                        "action.request.permanently_delete_trash_document",
                    )
                    self.assertEqual(request["payload"]["source"], "button")
                    self.assertEqual(request["payload"]["confirmation_source"], "button")
                    self.assertIs(request["payload"]["confirmed"], True)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_registered_restore_requires_named_requester(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = ShellWorkflowTestApp(FakeBackend(configured=True), projects_base_dir=root)
        async with app.run_test() as pilot:
            await pilot.pause()
            before_create = set(app._document_id_by_slug)
            await app._create_project_document("Drafts")
            await pilot.pause()
            [target_slug] = set(app._document_id_by_slug) - before_create
            target_label = app._document_id_by_slug[target_slug]
            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._entry_nodes[target_slug], animate=False)
            await _request_and_confirm_file_trash(app, pilot)
            await pilot.pause()
            [(trash_slug, trash_id)] = app._trash_id_by_slug.items()
            tree.move_cursor(tree._entry_nodes["project-demo-essay"], animate=False)
            await _request_and_confirm_file_trash(app, pilot)
            await pilot.pause()
            [other_id] = set(app._trash_id_by_slug.values()) - {trash_id}
            contents = {
                item_id: app._engine_adapter.read_trash_document(item_id).content
                for item_id in (trash_id, other_id)
            }
            for requester in ({}, {"source": "unspecified"}, {"source": " "}, {"source": "UNKNOWN"}):
                with self.subTest(requester=requester):
                    result = await app.dispatch_app_action(
                        "restore_trash_item", {"trash_item": trash_slug}, confirmed=True, **requester,
                    )
                    self.assertEqual(result.status, "pending_confirmation")
            project_root = app._project_root

        with self.subTest(check="omitted requester"):
            self.assertEqual(result.status, "pending_confirmation")
        with closing(ExegesisAppService()) as reopened:
            reopened.open_project(project_root)
            with self.subTest(check="both items still in Trash"):
                self.assertEqual({item.id for item in reopened.list_trash_items()}, set(contents))
                self.assertFalse(reopened._project_store.exists(target_label))
                for item_id, content in contents.items():
                    self.assertEqual(reopened.read_trash_document(item_id).current_document_content, content)
            for phase in ("request", "response"):
                with self.subTest(check=f"no Restore {phase}"):
                    events = reopened._project_store.db.get_audit_events(f"action.{phase}.restore_trash_document")
                    self.assertEqual(len(events), 0)

    async def test_registered_permanent_delete_requires_named_requester(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = ShellWorkflowTestApp(FakeBackend(configured=True), projects_base_dir=root)
        async with app.run_test() as pilot:
            await pilot.pause()
            before_create = set(app._document_id_by_slug)
            await app._create_project_document("Drafts")
            await pilot.pause()
            [slug] = set(app._document_id_by_slug) - before_create
            tree = app.query_one(ProjectBrowserTree)
            tree.move_cursor(tree._entry_nodes[slug], animate=False)
            await _request_and_confirm_file_trash(app, pilot)
            await pilot.pause()
            [(trash_slug, trash_id)] = app._trash_id_by_slug.items()
            payload = {"trash_item": trash_slug}
            denied = await app.dispatch_app_action("permanently_delete_trash_item", payload, source="model_tool")
            self.assertEqual(denied.status, "pending_confirmation")
            for requester in ({}, {"source": "unspecified"}, {"source": " "}, {"source": "UNKNOWN"}):
                with self.subTest(requester=requester):
                    unnamed = await app.dispatch_app_action(
                        "permanently_delete_trash_item", payload, confirmed=True, **requester,
                    )
                    self.assertEqual(unnamed.status, "pending_confirmation")
            self.assertIn(trash_slug, app._trash_id_by_slug)
            project_root = app._project_root

        with closing(ExegesisAppService()) as reopened:
            reopened.open_project(project_root)
            self.assertEqual([item.id for item in reopened.list_trash_items()], [trash_id])
            for phase in ("request", "response"):
                self.assertFalse(reopened._project_store.db.get_audit_events(
                    f"action.{phase}.permanently_delete_trash_document",
                ))

    async def test_project_browser_trash_selection_splits_delete_action_into_delete_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test(size=(120, 52)) as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Drafts")
                    await pilot.pause()
                    [(slug, document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]

                    tree = app.query_one(ProjectBrowserTree)
                    project_pane = app.query_one(ProjectPane)
                    self.assertTrue(project_pane.query_one(f"#{PROJECT_DELETE_ID}", Button).display)
                    self.assertFalse(project_pane.query_one(f"#{PROJECT_TRASH_DELETE_ID}", Button).display)
                    self.assertFalse(project_pane.query_one(f"#{PROJECT_TRASH_RESTORE_ID}", Button).display)

                    tree.move_cursor(tree._entry_nodes[slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())

                    trash_info = tree._entry_nodes[trash_slug].data
                    app._sync_project_context_actions(trash_info)
                    await pilot.pause()
                    self.assertFalse(project_pane.query_one(f"#{PROJECT_DELETE_ID}", Button).display)
                    self.assertTrue(project_pane.query_one(f"#{PROJECT_TRASH_DELETE_ID}", Button).display)
                    self.assertTrue(project_pane.query_one(f"#{PROJECT_TRASH_RESTORE_ID}", Button).display)

                    restore = project_pane.query_one(f"#{PROJECT_TRASH_RESTORE_ID}", Button)
                    delete_forever = project_pane.query_one(f"#{PROJECT_TRASH_DELETE_ID}", Button)
                    self.assertLess((restore.region.y, restore.region.x), (delete_forever.region.y, delete_forever.region.x))
                    self.assertFalse(restore.region.overlaps(delete_forever.region))
                    self.assertTrue(app.screen.region.contains_region(restore.region))
                    self.assertTrue(app.screen.region.contains_region(delete_forever.region))
                    self.assertEqual(restore.variant, "warning")
                    self.assertEqual(delete_forever.variant, "error")

                    tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                    project_pane.query_one(f"#{PROJECT_TRASH_RESTORE_ID}", Button).press()
                    await pilot.pause()
                    self.assertNotIn(trash_slug, app._trash_id_by_slug)
                    restored_slug = next(
                        restored_slug
                        for restored_slug, restored_document_id in app._document_id_by_slug.items()
                        if restored_document_id == document_id
                    )

                    tree.move_cursor(tree._entry_nodes[restored_slug], animate=False)
                    await _request_and_confirm_file_trash(app, pilot)
                    await pilot.pause()
                    [(trash_slug, _trash_id)] = list(app._trash_id_by_slug.items())
                    trash_info = tree._entry_nodes[trash_slug].data
                    app._sync_project_context_actions(trash_info)
                    tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                    project_pane.query_one(f"#{PROJECT_TRASH_DELETE_ID}", Button).press()
                    await pilot.pause()

                    self.assertIsInstance(app.screen, PermanentDeleteTrashConfirmModal)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_shell_save_needs_a_named_requester_before_persisting(self) -> None:
        self.enterContext(patch.dict(DOCUMENT_FIXTURES))
        projects = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = ShellWorkflowTestApp(FakeBackend(configured=True), projects_base_dir=projects)
        service = self.enterContext(closing(app._engine_adapter.service))
        async with app.run_test() as pilot:
            await pilot.pause()
            document_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
            editor = app.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}")
            db = service._project_store.db
            history = db.get_document_history(document_id)
            requests = db.get_audit_events("action.request.save_document")
            original = app._engine_adapter.read_document(document_id)
            edited = "# Unsaved\n\nA Save approval must name its requester.\n"
            editor.text = edited
            await pilot.pause()

            for arguments in (
                {"confirmed": True}, {},
                {"source": "unspecified", "confirmed": True},
                {"source": " ", "confirmed": True},
                {"source": "UNKNOWN", "confirmed": True},
            ):
                result = await app.dispatch_app_action("save_current_document", **arguments)
                with closing(ExegesisAppService()) as reopened:
                    reopened.open_project(app._project_root)
                    reopened_db = reopened._project_store.db
                    self.assertEqual(
                        (result.status, reopened.open_document(document_id).current_document_content,
                         len(reopened_db.get_audit_events("action.request.save_document"))),
                        ("pending_confirmation", original, len(requests)),
                    )
                    self.assertEqual(reopened_db.get_document_history(document_id), history)
                self.assertEqual(result.card["payload"]["_reviewed_document"], (str(app._project_root), document_id))
                self.assertEqual(result.audit_metadata["source"], "unspecified")
                self.assertEqual(editor.text, edited)
                self.assertIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)

    async def test_shell_holds_unconfirmed_save_and_records_keyboard_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    await app._create_project_document("Drafts")
                    await pilot.pause()

                    [(slug, document_id)] = [
                        (slug, document_id)
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    backing_path = Path(tmp) / "demo-project" / document_id
                    editor = app.query_one(f"#document-editor-{slug}")
                    original = _project_content(app, backing_path)
                    self.assertFalse(app.query_one(f"#{TOP_SAVE_DOCUMENT_ID}", Button).disabled)
                    self.assertTrue(app.query_one(f"#{DOCUMENT_SAVE_BUTTON_ID}", Button).disabled)

                    editor.text = "# Saved\n\nThis should hit disk only after save.\n"
                    await pilot.pause()

                    self.assertEqual(_project_content(app, backing_path), original)
                    self.assertFalse(app.query_one(f"#{TOP_SAVE_DOCUMENT_ID}", Button).disabled)
                    self.assertFalse(app.query_one(f"#{DOCUMENT_SAVE_BUTTON_ID}", Button).disabled)

                    service = app._engine_adapter.service
                    history = service._project_store.db.get_document_history(document_id)
                    workflow = app.query_one(WorkflowPane)
                    provider_request = ToolCallRequest("local_openai", "save_current_document", {"confirmed": True})
                    for source in ("model_tool", "system", "button"):
                        with self.subTest(source=source):
                            if source == "model_tool":
                                pending = await workflow._dispatch_tool_action(
                                    provider_request, conversation_turn_id="synthetic:save",
                                )
                            else:
                                pending = await app.dispatch_app_action("save_current_document", source=source)
                            self.assertEqual(pending.status, "pending_confirmation")
                            self.assertEqual(pending.card["payload"]["_reviewed_document"][1], document_id)
                            self.assertEqual(_project_content(app, backing_path), original)
                            self.assertEqual(service._project_store.db.get_document_history(document_id), history)
                            self.assertIn(slug, app._dirty_document_slugs)

                    await pilot.press("ctrl+s")
                    await pilot.pause()

                    self.assertEqual(_project_content(app, backing_path), "# Saved\n\nThis should hit disk only after save.\n")
                    saved = [event for event in service._audit_log.read_events() if event.name == "action.request.save_document"]
                    self.assertEqual(saved[-1].metadata["source"], "shortcut")
                    self.assertIs(saved[-1].metadata["confirmed"], True)
                    self.assertEqual(saved[-1].metadata["confirmation_source"], "shortcut")
                    self.assertFalse(app.query_one(f"#{TOP_SAVE_DOCUMENT_ID}", Button).disabled)
                    self.assertTrue(app.query_one(f"#{DOCUMENT_SAVE_BUTTON_ID}", Button).disabled)
                    with closing(ExegesisAppService()) as reopened:
                        reopened.open_project(app._project_root)
                        self.assertEqual(reopened.open_document(document_id).current_document_content, editor.text)
                        reopened_db = reopened._project_store.db
                        self.assertEqual(len(reopened_db.get_document_history(document_id)), len(history) + 1)
                        request = reopened_db.get_audit_events("action.request.save_document")[-1]["payload"]
                        self.assertEqual((request["source"], request["confirmation_source"]), ("shortcut", "shortcut"))
                        self.assertIs(request["confirmed"], True)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_shell_saves_document_edits_when_focus_leaves_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    backing_path = Path(tmp) / "demo-project" / "drafts/current_draft.md"
                    service = app._engine_adapter.service
                    service.execution_principal = "researcher"
                    db = service._project_store.db
                    save_count = len(db.get_audit_events("action.request.save_document"))
                    editor = app.query_one("#document-editor-current-draft")
                    editor.text = "# Focus Save\n\nThis should save when leaving the document pane.\n"
                    await pilot.pause()

                    self.assertNotEqual(_project_content(app, backing_path), editor.text)
                    app.action_focus_project()
                    await pilot.pause()

                    self.assertEqual(_project_content(app, backing_path), editor.text)
                    saves = db.get_audit_events("action.request.save_document")[save_count:]
                    self.assertEqual(len(saves), 1)
                    request = saves[0]["payload"]
                    self.assertEqual(request["source"], "autosave")
                    self.assertNotIn("confirmed", request)
                    self.assertNotIn("confirmation_source", request)
                    self.assertFalse(request.get("payload"))
                    hand_edit = db.get_audit_events("document.hand_edited")[-1]["payload"]
                    self.assertEqual(hand_edit["mutation_actor"], "researcher")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_shell_can_create_each_project_document_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    expected_categories = ("Drafts", "Memos", "Summaries", "Transcripts", "Literature")
                    before_create = set(app._document_id_by_slug)
                    for category in expected_categories:
                        await app._create_project_document(category)
                        await pilot.pause()

                    created_ids = [
                        document_id
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    ]
                    self.assertEqual(len(created_ids), len(expected_categories))
                    project_root = Path(tmp) / "demo-project"
                    for document_id in created_ids:
                        self.assertTrue(_project_content_exists(app, project_root / document_id), document_id)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_create_document_keyboard_shortcuts_create_real_documents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    before_create = set(app._document_id_by_slug)
                    for key in ("ctrl+shift+d", "ctrl+shift+m", "ctrl+shift+s", "ctrl+shift+t", "ctrl+shift+l"):
                        await pilot.press(key)
                        await pilot.pause()

                    created_ids = {
                        document_id
                        for slug, document_id in app._document_id_by_slug.items()
                        if slug not in before_create
                    }
                    self.assertEqual(len(created_ids), 5)
                    self.assertTrue(any(document_id.startswith("drafts/") for document_id in created_ids))
                    self.assertTrue(any(document_id.startswith("memos/") for document_id in created_ids))
                    self.assertTrue(any(document_id.startswith("summaries/") for document_id in created_ids))
                    self.assertTrue(any(document_id.startswith("transcripts/") for document_id in created_ids))
                    self.assertTrue(any(document_id.startswith("literature/") for document_id in created_ids))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_default_fixture_documents_are_seeded_as_real_project_documents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    expected = {
                        "current-draft": "drafts/current_draft.md",
                        "project-demo-essay": "memos/fieldwork/round_1/data_memo_1.md",
                        "project-root-memo": "memos/root_memo_example.md",
                        "project-longform-essay": "summaries/summary_1.md",
                        "project-notebook": (
                            "transcripts/interviews/2026/participant_1/"
                            "transcript_1_participant_1_5_1_26.md"
                        ),
                        "project-root-transcript": "transcripts/transcript_root_example.md",
                        "project-lit-review": "literature/literature_reviews/leadership/article_1_last_first_title.md",
                        "project-root-literature": "literature/article_root_example.md",
                    }
                    self.assertEqual({slug: app._document_id_by_slug[slug] for slug in expected}, expected)
                    self.assertTrue(all(_project_content_exists(app, project_root / document_id) for document_id in expected.values()))
                    project_tree = app.query_one("#project-browser")
                    folder_keys = set(project_tree._folder_nodes)
                    self.assertIn(("Memos", "fieldwork"), folder_keys)
                    self.assertIn(("Memos", "fieldwork/round_1"), folder_keys)
                    self.assertIn(("Transcripts", "interviews/2026/participant_1"), folder_keys)
                    self.assertIn(("Literature", "literature_reviews/leadership"), folder_keys)

                    editor = app.query_one("#document-editor-current-draft")
                    editor.text = "# Seeded Draft\n\nAutosaved from the original fixture.\n"
                    await pilot.pause()
                    await app.action_save_current_document()
                    await pilot.pause()

                    self.assertEqual(
                        _project_content(app, project_root / "drafts/current_draft.md"),
                        "# Seeded Draft\n\nAutosaved from the original fixture.\n",
                    )
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_default_project_reset_helper_reseeds_server_start_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                project_root = Path(tmp) / "demo-project"
                generated_summary = project_root / "summaries/current_draft_short_summary_99.md"
                generated_draft = project_root / "drafts/working_draft_99.md"
                stale_retrieval_blob = project_root / ".retrieval/doc_blobs/summaries/current_draft_short_summary_99.md.enc"
                generated_summary.parent.mkdir(parents=True, exist_ok=True)
                generated_draft.parent.mkdir(parents=True, exist_ok=True)
                stale_retrieval_blob.parent.mkdir(parents=True, exist_ok=True)
                generated_summary.write_text("# Generated summary clutter\n", encoding="utf-8")
                generated_draft.write_text("# Generated draft clutter\n", encoding="utf-8")
                stale_retrieval_blob.write_text("stale encrypted blob", encoding="utf-8")

                reset_default_demo_project()
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    self.assertFalse(generated_summary.exists())
                    self.assertFalse(generated_draft.exists())
                    self.assertFalse(stale_retrieval_blob.exists())
                    self.assertNotIn("summaries/current_draft_short_summary_99.md", set(app._document_id_by_slug.values()))
                    self.assertNotIn("drafts/working_draft_99.md", set(app._document_id_by_slug.values()))
                    self.assertEqual(app._document_id_by_slug["project-longform-essay"], "summaries/summary_1.md")
                    from exegesis_textual.services.project_fixtures import default_project_fixture_content
                    self.assertEqual(_project_content(app, project_root / "summaries/summary_1.md"),
                                     default_project_fixture_content("project-longform-essay"))
                    self.assertFalse((project_root / "summaries/summary_1.md").exists())
                    self.assertFalse((project_root / ".retrieval/retrieval_v1.key").exists())
                    self.assertTrue((project_root / ".exegesis_trust.db.enc").is_file())
                    self.assertTrue((project_root / ".exegesis_trust.envelopes.json").is_file())
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_new_project_creates_minimal_current_draft_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    app._handle_new_project_result("Methodology Notes")
                    await pilot.pause()

                    project_root = Path(tmp) / "methodology-notes"
                    self.assertEqual(app._current_project_name, "Methodology Notes")
                    self.assertEqual(app._document_id_by_slug, {"current-draft": "drafts/current_draft.md"})
                    self.assertTrue(_project_content_exists(app, project_root / "drafts" / "current_draft.md"))
                    self.assertFalse(_project_content_exists(app, project_root / DEMO_MEMO_DOCUMENT_ID))
                    self.assertIn("Welcome to your Exegesis project", _project_content(app, project_root / "drafts" / "current_draft.md"))
                    manifest = project_root / ".exegesis" / "project.json"
                    self.assertIn('"name": "Methodology Notes"', manifest.read_text(encoding="utf-8"))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_new_project_clears_prior_document_tabs_and_basket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    document_pane = app.query_one(DocumentPane)
                    basket_pane = app.query_one(BasketPane)

                    await document_pane.open_document("project-demo-essay", focus=False)
                    app._add_document_slug_to_basket("project-demo-essay")
                    await pilot.pause()

                    self.assertIn("project-demo-essay", document_pane._open_tabs)
                    self.assertTrue(basket_pane.entries)
                    self.assertTrue(app._engine_adapter.state.basket.items)

                    app._handle_new_project_result("Fresh Project")
                    for _ in range(4):
                        await pilot.pause()

                    self.assertEqual(document_pane._open_tabs, [CURRENT_DRAFT_SLUG])
                    self.assertEqual(document_pane.active_document.slug, CURRENT_DRAFT_SLUG)
                    self.assertEqual(basket_pane.entries, {})
                    self.assertEqual(app._engine_adapter.state.basket.items, [])
                    self.assertIn(
                        "Welcome to your Exegesis project",
                        DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content,
                    )
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_empty_default_projects_directory_creates_demo_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
            try:
                with patch("exegesis_textual.layout.shell.textual_projects_dir", return_value=Path(tmp)):
                    app = ShellWorkflowTestApp(FakeBackend(configured=True), projects_base_dir=Path(tmp))
                    async with app.run_test() as pilot:
                        await pilot.pause()

                        project_root = Path(tmp) / "demo-project"
                        self.assertEqual(app._current_project_name, "Demo Project")
                        self.assertEqual(app._project_root, project_root)
                        self.assertIn("current-draft", app._document_id_by_slug)
                        self.assertTrue(_project_content_exists(app, project_root / "drafts" / "current_draft.md"))
                        self.assertTrue(_project_content_exists(app, project_root / DEMO_MEMO_DOCUMENT_ID))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_active_project_rename_moves_folder_and_updates_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    app._handle_new_project_result("Field Project")
                    await pilot.pause()
                    old_root = Path(tmp) / "field-project"
                    self.assertTrue(old_root.exists())

                    app._handle_active_project_rename_result("Renamed Field Project")
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()

                    new_root = Path(tmp) / "renamed-field-project"
                    self.assertFalse(old_root.exists())
                    self.assertTrue(new_root.exists())
                    self.assertEqual(app._current_project_name, "Renamed Field Project")
                    self.assertEqual(app._project_root, new_root)
                    self.assertIn('"name": "Renamed Field Project"', (new_root / ".exegesis" / "project.json").read_text(encoding="utf-8"))
                    self.assertEqual(app.query_one(ProjectPane)._project_name, "Renamed Field Project")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_startup_loads_last_opened_project_when_available(self) -> None:
        await self._assert_remembered_project_startup(
            projects={"field-project": "Field Project", "archive-project": "Archive Project"},
            last_slug="archive-project", developer=False,
        )

    async def test_local_developer_startup_preserves_last_project_and_requires_unlock(self) -> None:
        await self._assert_remembered_project_startup(
            projects={"field-project": "Field Project"}, last_slug="field-project", developer=True,
        )

    async def _assert_remembered_project_startup(self, *, projects: dict[str, str], last_slug: str, developer: bool) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
            os.environ["EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"] = "1" if developer else "0"
            projects_root = Path(tmp) / "projects"
            settings_path = Path(tmp) / "settings.json"
            draft = "drafts/current_draft.md"
            password = "synthetic-startup-project-password"
            envelopes: dict[str, tuple[str, str]] = {}
            for slug, name in projects.items():
                root = projects_root / slug
                store = ProjectStore(root, password=password, initial_display_name=name)
                store.create_document(draft, f"Protected startup draft for {name}.")
                manifest = root / ".exegesis" / "project.json"
                manifest.parent.mkdir(parents=True, exist_ok=True)
                manifest.write_text(json.dumps({"name": name, "slug": slug}), encoding="utf-8")
                envelope = project_envelope_identity(root)
                assert envelope is not None
                envelopes[slug] = envelope
            selected_root, selected_name = projects_root / last_slug, projects[last_slug]
            settings_path.write_text(json.dumps({"last_project_name": selected_name}), encoding="utf-8")
            default_draft_content = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content

            with (
                patch("exegesis_textual.services.projects.textual_settings_path", return_value=settings_path),
                patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore",
                      return_value=ProjectCredentialStore(InMemoryCredentialStore())),
            ):
                app = QualShellApp(workflow_backend=FakeBackend(configured=True), projects_base_dir=projects_root,
                                   document_registry=new_document_registry())
                async with app.run_test(size=(120, 52)) as pilot:
                    await pilot.pause()

                    self.assertEqual(app._current_project_name, selected_name)
                    self.assertEqual(app._project_root, selected_root)
                    self.assertIn(selected_name, app._project_names)
                    self.assertIsInstance(app.screen, ProjectUnlockModal)
                    self.assertFalse(app.screen.creating)
                    self.assertFalse(app._engine_adapter.has_open_project)
                    self.assertFalse(app._project_ready)
                    self.assertFalse((selected_root / draft).exists())
                    self.assertFalse((projects_root / "demo-project").exists())

                    app.screen.query_one("#project-password", Input).value = password
                    self.assertTrue(await pilot.click("#trust-unlock"))
                    await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
                    await pilot.pause()

                    self.assertIs(app.screen, app.default_screen)
                    self.assertTrue(app._project_ready)
                    self.assertEqual(app._current_project_name, selected_name)
                    self.assertEqual(app._project_root, selected_root)
                    self.assertEqual(app._engine_adapter.project_id(), envelopes[last_slug][0])
                    self.assertEqual(app._engine_adapter.read_document(draft), f"Protected startup draft for {selected_name}.")
                    self.assertFalse((selected_root / draft).exists())
                    self.assertEqual({root.name for root in projects_root.iterdir()}, set(projects))
            self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, default_draft_content)
            for slug, envelope in envelopes.items():
                self.assertEqual(project_envelope_identity(projects_root / slug), envelope)

    async def test_startup_does_not_create_a_project_from_a_manifest_without_an_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_LOCAL_DEVELOPER": "0"}):
            os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
            projects_root = Path(tmp) / "projects"
            settings_path = Path(tmp) / "settings.json"
            root = projects_root / "field-project"
            manifest = root / ".exegesis" / "project.json"
            manifest.parent.mkdir(parents=True)
            original = json.dumps({"name": "Field Project", "slug": "field-project"})
            manifest.write_text(original, encoding="utf-8")
            settings_path.write_text(json.dumps({"last_project_name": "Field Project"}), encoding="utf-8")
            credentials = ProjectCredentialStore(InMemoryCredentialStore())

            with (
                patch("exegesis_textual.services.projects.textual_settings_path", return_value=settings_path),
                patch("exegesis_textual.layout.trust_controller.ProjectCredentialStore", return_value=credentials),
                patch.object(credentials, "remembered", wraps=credentials.remembered) as remembered,
            ):
                app = QualShellApp(workflow_backend=FakeBackend(configured=True), projects_base_dir=projects_root)
                with patch.object(app, "_set_status", wraps=app._set_status) as status:
                    async with app.run_test() as pilot:
                        await pilot.pause()

                        self.assertIs(app.screen, app.default_screen)
                        self.assertFalse(app._project_ready)
                        self.assertFalse(app._engine_adapter.has_open_project)
                        status.assert_any_call("The selected project is no longer available. Choose a project again.")
                        remembered.assert_not_called()
            self.assertEqual(manifest.read_text(encoding="utf-8"), original)
            self.assertEqual(set(projects_root.rglob("*")), {root, manifest.parent, manifest})

    async def test_non_developer_blank_start_prompts_for_named_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous_projects = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            previous_dev = os.environ.get("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER")
            os.environ.pop("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER", None)
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = QualShellApp(workflow_backend=FakeBackend(configured=True), projects_base_dir=Path(tmp))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    await pilot.pause()

                    self.assertEqual(app.screen.query_one("#project-name-input", Input).placeholder, "Project name")
                    self.assertFalse((Path(tmp) / "demo-project").exists())
            finally:
                if previous_projects is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous_projects
                if previous_dev is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"] = previous_dev

    async def test_non_developer_blank_start_prompts_model_settings_before_first_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous_projects = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            previous_dev = os.environ.get("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER")
            previous_settings = os.environ.get(TEXTUAL_SETTINGS_PATH_ENV)
            os.environ.pop("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER", None)
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = str(Path(tmp) / "projects")
            os.environ[TEXTUAL_SETTINGS_PATH_ENV] = str(Path(tmp) / "settings.json")
            try:
                backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
                app = QualShellApp(backend, projects_base_dir=Path(tmp) / "projects")
                async with app.run_test(size=(120, 64)) as pilot:
                    await pilot.pause()
                    self.assertEqual(app.screen.title_text, "Data Handling")
                    await pilot.click("#trust-ack")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ModelSettingsModal)
                    await pilot.click("#model-settings-skip")
                    await pilot.pause()
                    self.assertEqual(app.screen.title_text, "Local Search")
                    await pilot.click("#trust-later")
                    await pilot.pause()
                    await pilot.click("#trust-dont_share")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, NewProjectModal)
                    self.assertEqual(list((Path(tmp) / "projects").iterdir()), [])
                    await pilot.click("#project-name-cancel")
                    await pilot.pause()
                    self.assertFalse(app._project_ready)
                    self.assertEqual(list((Path(tmp) / "projects").iterdir()), [])
            finally:
                if previous_projects is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous_projects
                if previous_dev is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"] = previous_dev
                if previous_settings is None:
                    os.environ.pop(TEXTUAL_SETTINGS_PATH_ENV, None)
                else:
                    os.environ[TEXTUAL_SETTINGS_PATH_ENV] = previous_settings

    async def test_open_project_uses_known_projects_from_project_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    app._handle_new_project_result("Field Project")
                    await pilot.pause()
                    app._handle_new_project_result("Archive Project")
                    await pilot.pause()
                    app._handle_open_project_result("Field Project")
                    await pilot.pause()

                    self.assertEqual(app._current_project_name, "Field Project")
                    self.assertEqual(app._project_root, Path(tmp) / "field-project")
                    self.assertIn("Field Project", app._project_names)
                    self.assertIn("Archive Project", app._project_names)

                    app._handle_open_project_result("/tmp/not-an-exegesis-project")
                    await pilot.pause()

                    self.assertEqual(app._current_project_name, "Field Project")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_browser_lists_seeded_demo_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    app._ensure_demo_project_available()
                    app._refresh_project_names()

                    self.assertEqual(app._project_names, ["Demo Project"])
                    self.assertTrue(_project_content_exists(app, Path(tmp) / "demo-project" / "drafts" / "current_draft.md"))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_duplicate_project_names_keep_display_name_with_numbered_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    app._handle_new_project_result("Field Project")
                    await pilot.pause()
                    self.assertEqual(app._current_project_name, "Field Project")
                    self.assertEqual(app._project_root, Path(tmp) / "field-project")

                    app._handle_new_project_result("Field Project")
                    await pilot.pause()
                    self.assertEqual(app._current_project_name, "Field Project")
                    self.assertEqual(app._project_root, Path(tmp) / "field-project-2")
                    self.assertIn('"name": "Field Project"', (Path(tmp) / "field-project-2" / ".exegesis" / "project.json").read_text(encoding="utf-8"))

                    app._handle_open_project_result(("open", "field-project"))
                    await pilot.pause()
                    self.assertEqual(app._project_root, Path(tmp) / "field-project")

                    app._handle_open_project_result(("open", "field-project-2"))
                    await pilot.pause()
                    self.assertEqual(app._current_project_name, "Field Project")
                    self.assertEqual(app._project_root, Path(tmp) / "field-project-2")
                    self.assertIn("Field Project", app._project_names)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_project_title_enter_opens_rename_modal(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            project_header = app.query_one("#project-header", Static)
            project_header.focus()
            await pilot.press("enter")
            await pilot.pause()

            self.assertIsInstance(app.screen, RenameActiveProjectModal)

    async def test_project_rename_form_and_conflict_choices_dispatch_registered_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}):
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                app._handle_new_project_result("Field Project")
                await pilot.pause()
                app._handle_new_project_result("Archive Project")
                await pilot.pause()
                app._handle_open_project_result(("open", "field-project"))
                await pilot.pause()

                active_root = app._project_root
                archive_root = Path(tmp) / "archive-project"
                db = app._engine_adapter.project_store.db
                before = db.get_audit_events("project.renamed")
                request = {"name": "Archive Project", "_reviewed_project": str(active_root)}
                replace_request = {**request, "duplicate_action": "replace"}
                with (
                    patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch,
                    patch.object(app, "_move_active_project_folder", return_value=False) as move,
                ):
                    for choice in (None, ("replace", None), ("rename", "Field Notes")):
                        opened = await app.dispatch_app_action("rename_project", source="palette")
                        self.assertEqual(opened.status, "completed")
                        await pilot.pause()
                        self.assertIsInstance(app.screen, RenameActiveProjectModal)
                        app.screen.dismiss("Archive Project")
                        await pilot.pause()
                        await app.workers.wait_for_complete()
                        await pilot.pause()

                        dispatch.assert_awaited_with("rename_project", request, source="user_ui", confirmed=True)
                        self.assertIsInstance(app.screen, DuplicateProjectModal)
                        calls_before_decision = dispatch.await_count
                        app.screen.dismiss(choice)
                        await pilot.pause()
                        await app.workers.wait_for_complete()
                        await pilot.pause()
                        if choice is None:
                            self.assertEqual(dispatch.await_count, calls_before_decision)
                            move.assert_not_called()
                        elif choice[0] == "replace":
                            action, submitted = dispatch.await_args.args
                            binding = submitted["_reviewed_rename_destination"]
                            self.assertEqual((action, submitted), ("rename_project", {
                                **replace_request, "_reviewed_rename_destination": binding,
                            }))
                            self.assertTrue(app._project_rename_replacement_is_current(archive_root, binding))
                            self.assertEqual(dispatch.await_args.kwargs, {"source": "user_ui", "confirmed": True})
                            self.assertEqual(move.call_args.args[:3], (active_root, archive_root, "Archive Project"))
                            self.assertEqual(move.call_args.kwargs, {"replace_existing": True})
                        else:
                            dispatch.assert_awaited_with("rename_project", {**request, "name": "Field Notes"},
                                                        source="user_ui", confirmed=True)
                            self.assertEqual(move.call_args.args[:3], (active_root, Path(tmp) / "field-notes", "Field Notes"))
                            self.assertEqual(move.call_args.kwargs, {"replace_existing": False})

                    for source, confirmed in (("user_ui", False), ("model_tool", True), ("system", True)):
                        with self.subTest(source=source, confirmed=confirmed):
                            result = await app.dispatch_app_action("rename_project", replace_request,
                                                                   source=source, confirmed=confirmed)
                            self.assertEqual(result.status, "refused")
                    self.assertEqual(move.call_count, 2)
                    self.assertEqual(db.get_audit_events("project.renamed"), before)
                    self.assertEqual(app._project_root, active_root)
                    self.assertTrue(archive_root.exists())

                    await app.dispatch_app_action("rename_project", source="shortcut")
                    await pilot.pause()
                    app.screen.dismiss("FIELD PROJECT")
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    dispatch.assert_awaited_with("rename_project", {**request, "name": "FIELD PROJECT"},
                                                source="user_ui", confirmed=True)
                    self.assertEqual(move.call_count, 2)
                    self.assertEqual(db.get_project_metadata("project_name"), "FIELD PROJECT")
                    after = db.get_audit_events("project.renamed")
                    self.assertEqual(after[:-1], before)
                    self.assertEqual(after[-1]["payload"]["source"], "user_ui")
                    self.assertTrue(after[-1]["payload"]["confirmed"])

    async def test_active_project_rename_duplicate_can_replace_existing_project_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    app._handle_new_project_result("Field Project")
                    await pilot.pause()
                    app._handle_new_project_result("Archive Project")
                    await pilot.pause()
                    app._handle_open_project_result(("open", "field-project"))
                    await pilot.pause()

                    app._handle_active_project_rename_result("Archive Project")
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateProjectModal)
                    self.assertEqual(
                        app.screen.query_one(f"#{PROJECT_DUPLICATE_RENAME_INPUT_ID}", Input).value,
                        "Archive Project",
                    )
                    app.screen.dismiss(("replace", None))
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()

                    self.assertFalse((Path(tmp) / "field-project").exists())
                    self.assertTrue(_project_content_exists(app, Path(tmp) / "archive-project" / "drafts" / "current_draft.md"))
                    self.assertEqual(app._current_project_name, "Archive Project")
                    self.assertEqual(app._project_root, Path(tmp) / "archive-project")
                    self.assertIn(
                        '"name": "Archive Project"',
                        (Path(tmp) / "archive-project" / ".exegesis" / "project.json").read_text(encoding="utf-8"),
                    )
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_active_project_rename_duplicate_can_choose_new_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    app._handle_new_project_result("Field Project")
                    await pilot.pause()
                    app._handle_new_project_result("Archive Project")
                    await pilot.pause()
                    app._handle_open_project_result(("open", "field-project"))
                    await pilot.pause()

                    app._handle_active_project_rename_result("Archive Project")
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateProjectModal)
                    app.screen.dismiss(("rename", "Field Notes"))
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()

                    self.assertFalse((Path(tmp) / "field-project").exists())
                    self.assertTrue((Path(tmp) / "field-notes").exists())
                    self.assertTrue((Path(tmp) / "archive-project").exists())
                    self.assertEqual(app._current_project_name, "Field Notes")
                    self.assertEqual(app._project_root, Path(tmp) / "field-notes")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_browser_refresh_preserves_project_edits_without_demo_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                first_app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with first_app.run_test() as pilot:
                    await pilot.pause()
                    editor = first_app.query_one("#document-editor-current-draft")
                    editor.text = "# Browser Refresh Check\n\nManual testing note: autosave is working.\n"
                    await pilot.pause()
                    await first_app.action_save_current_document()
                    await pilot.pause()

                second_app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with second_app.run_test() as pilot:
                    await pilot.pause()
                    document = second_app.query_one(DocumentPane).active_document
                    self.assertIn("Manual testing note: autosave is working.", document.content)
                    self.assertIn("Manual testing note: autosave is working.", second_app.shell_chat_context()["document_content"])
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_default_fixture_seed_source_survives_project_permanent_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            preserved_fixture = DOCUMENT_FIXTURES.get("project-demo-essay")
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    backing_path = project_root / DEMO_MEMO_DOCUMENT_ID
                    retired = app._engine_adapter.delete_document(DEMO_MEMO_DOCUMENT_ID)
                    app._engine_adapter.permanently_delete_trash_document(retired.id)
                    DOCUMENT_FIXTURES.pop("project-demo-essay", None)
                    app._document_id_by_slug.pop("project-demo-essay", None)

                    app._ensure_default_project_documents()
                    app._map_default_project_documents()

                    self.assertTrue(_project_content_exists(app, backing_path))
                    self.assertIn("project-demo-essay", DOCUMENT_FIXTURES)
                    self.assertEqual(app._document_id_by_slug["project-demo-essay"], DEMO_MEMO_DOCUMENT_ID)
            finally:
                if preserved_fixture is not None:
                    DOCUMENT_FIXTURES["project-demo-essay"] = preserved_fixture
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_plain_import_creates_real_project_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    source = Path(tmp) / "new_import.md"
                    source.write_text("# New Import\n\nUnique import content.\n", encoding="utf-8")

                    await app._import_project_document(source, category="Literature")
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    imported_path = project_root / "literature/new_import.md"
                    self.assertEqual(_project_content(app, imported_path), "# New Import\n\nUnique import content.\n")
                    self.assertIn(
                        "literature/new_import.md",
                        set(app._document_id_by_slug.values()),
                    )
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_import_without_category_defaults_to_memos_even_when_trash_selected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._section_nodes["Trash"], animate=False)
                    self.assertEqual(app._selected_project_category(), DEFAULT_IMPORT_CATEGORY)

                    source = Path(tmp) / "trash_selected_import.md"
                    source.write_text("# Trash Selected Import\n", encoding="utf-8")
                    await app._import_project_document(source)
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    self.assertEqual(
                        _project_content(app, project_root / "memos/trash_selected_import.md"),
                        "# Trash Selected Import\n",
                    )
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_import_handler_uses_dropdown_category_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._section_nodes["Trash"], animate=False)

                    source = Path(tmp) / "dropdown_literature_import.md"
                    source.write_text("# Dropdown Literature Import\n", encoding="utf-8")
                    previous_workers = set(app.workers)
                    app._handle_import_result((str(source), "Literature"))
                    import_workers = [worker for worker in app.workers
                        if worker not in previous_workers and worker.node is app and worker.group == "project-import"]
                    self.assertEqual(len(import_workers), 1)
                    self.assertIs(await asyncio.wait_for(import_workers[0].wait(), timeout=35), True)
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    self.assertEqual(
                        _project_content(app, project_root / "literature/dropdown_literature_import.md"),
                        "# Dropdown Literature Import\n",
                    )
                    self.assertFalse(_project_content_exists(app, project_root / "memos/dropdown_literature_import.md"))
                    target_id = "literature/dropdown_literature_import.md"
                    slugs = [slug for slug, document_id in app._document_id_by_slug.items() if document_id == target_id]
                    self.assertEqual(len(slugs), 1)
                    tree = app.query_one(ProjectBrowserTree)
                    node = tree._entry_nodes[slugs[0]]
                    self.assertIs(node.parent, tree._section_nodes["Literature"])
                    self.assertEqual((node.data.kind, node.data.slug, node.data.note),
                        ("entry", slugs[0], "dropdown_literature_import.md"))
                    active = app.query_one(DocumentPane).active_document
                    self.assertEqual((active.slug, active.location, active.content),
                        (slugs[0], target_id, "# Dropdown Literature Import\n"))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_import_handler_waits_for_real_worker_before_teardown(self) -> None:
        from textual.pilot import Pilot
        from textual.worker import Worker

        target_id = "literature/dropdown_literature_import.md"
        entered, release = asyncio.Event(), asyncio.Event()
        seen = {"worker": None, "reads": 0, "joins": 0, "completed": 0, "shutdowns": 0, "premature": False}
        real_io, real_pause = ShellWorkflowTestApp._trust_io, Pilot.pause
        real_wait, real_shutdown = Worker.wait, ShellWorkflowTestApp._shutdown

        def capture(worker):
            if seen["worker"] is None:
                seen["worker"] = worker
            self.assertIs(seen["worker"], worker)
            return worker

        async def delayed_read(app, function, *args, **kwargs):
            result = await real_io(app, function, *args, **kwargs)
            if (getattr(function, "__self__", None) is app._engine_adapter
                    and getattr(function, "__name__", "") == "read_document" and args == (target_id,)):
                seen["reads"] += 1
                self.assertEqual(seen["reads"], 1)
                self.assertEqual(result, "# Dropdown Literature Import\n")
                self.assertNotIn(target_id, app._document_id_by_slug.values())
                self.assertTrue(app.is_running and app.is_mounted(app.query_one(ProjectBrowserTree)))
                entered.set()
                await asyncio.wait_for(release.wait(), timeout=15)
            return result

        async def pause_at_publication(pilot, delay=None):
            # Make the old method's post-handler pause observe the real commit,
            # while leaving its worker held before tree registration.
            workers = [worker for worker in pilot.app.workers
                if worker.node is pilot.app and worker.group == "project-import"]
            if workers:
                self.assertEqual(len(workers), 1)
                capture(workers[0])
                await asyncio.wait_for(entered.wait(), timeout=15)
            return await real_pause(pilot, delay)

        async def joined(worker):
            if worker.group == "project-import" and isinstance(worker.node, ShellWorkflowTestApp):
                capture(worker)
                seen["joins"] += 1
                self.assertEqual(seen["joins"], 1)
                await asyncio.wait_for(entered.wait(), timeout=15)
                self.assertTrue(worker.is_running and worker.node.is_running)
                release.set()
                result = await real_wait(worker)
                self.assertIs(result, True)
                seen["completed"] += 1
                return result
            return await real_wait(worker)

        async def checked_shutdown(app):
            worker = seen["worker"]
            if worker is not None and worker.node is app:
                seen["shutdowns"] += 1
                if not worker.is_finished:
                    # Settle the real import before pruning, then report only
                    # this specific missing-join boundary as the expected red.
                    seen["premature"] = True
                    release.set()
                    try:
                        self.assertTrue(entered.is_set())
                        self.assertEqual(seen["joins"], 0)
                        self.assertIs(await asyncio.wait_for(real_wait(worker), timeout=35), True)
                    finally:
                        await real_shutdown(app)
                    return
            return await real_shutdown(app)

        with patch.object(ShellWorkflowTestApp, "_trust_io", delayed_read), \
                patch.object(Pilot, "pause", pause_at_publication), \
                patch.object(Worker, "wait", joined), \
                patch.object(ShellWorkflowTestApp, "_shutdown", checked_shutdown):
            try:
                # Exercise the actual handler test, including its storage and UI
                # assertions, rather than a copied import or wait implementation.
                await self.test_import_handler_uses_dropdown_category_payload()
            finally:
                release.set()
                worker = seen["worker"]
                if worker is not None and not worker.is_finished:
                    await asyncio.wait_for(real_wait(worker), timeout=35)
        self.assertFalse(seen["premature"],
            "Import fixture began teardown before joining its real project-import worker")
        self.assertEqual({key: seen[key] for key in ("reads", "joins", "completed", "shutdowns")},
            {"reads": 1, "joins": 1, "completed": 1, "shutdowns": 1})

    async def test_duplicate_import_can_replace_or_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    source = Path(tmp) / "data_memo_1.md"
                    source.write_text("# Replacement\n", encoding="utf-8")
                    original_content = _project_content(app, project_root / DEMO_MEMO_DOCUMENT_ID)

                    await app._import_project_document(source, category="Memos", destination_folder=DEMO_MEMO_FOLDER)
                    await pilot.pause()
                    self.assertEqual(_project_content(app, project_root / DEMO_MEMO_DOCUMENT_ID), original_content)

                    await app._import_project_document(source, category="Memos", destination_folder=DEMO_MEMO_FOLDER, duplicate_action="replace")
                    await pilot.pause()
                    self.assertEqual(_project_content(app, project_root / DEMO_MEMO_DOCUMENT_ID), "# Replacement\n")

                    await app._import_project_document(
                        source,
                        category="Memos",
                        destination_folder=DEMO_MEMO_FOLDER,
                        duplicate_action="rename",
                        duplicate_title="renamed_data_memo.md",
                    )
                    await pilot.pause()
                    self.assertEqual(_project_content(app, project_root / "memos" / DEMO_MEMO_FOLDER / "renamed_data_memo.md"), "# Replacement\n")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_batch_import_can_import_multiple_markdown_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    first = Path(tmp) / "batch_one.md"
                    second = Path(tmp) / "batch_two.md"
                    first.write_text("# Batch One\n", encoding="utf-8")
                    second.write_text("# Batch Two\n", encoding="utf-8")

                    await app._import_project_documents([first, second], category="Literature")
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    self.assertEqual(_project_content(app, project_root / "literature/batch_one.md"), "# Batch One\n")
                    self.assertEqual(_project_content(app, project_root / "literature/batch_two.md"), "# Batch Two\n")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_imports_allow_same_filename_in_different_project_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    first = Path(tmp) / "same.md"
                    second = Path(tmp) / "other" / "same.md"
                    second.parent.mkdir()
                    first.write_text("# First\n", encoding="utf-8")
                    second.write_text("# Second\n", encoding="utf-8")

                    await app._import_project_document(first, category="Memos", destination_folder="folder-a")
                    await app._import_project_document(second, category="Memos", destination_folder="folder-b")
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    self.assertEqual(_project_content(app, project_root / "memos/folder-a/same.md"), "# First\n")
                    self.assertEqual(_project_content(app, project_root / "memos/folder-b/same.md"), "# Second\n")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_imports_allow_same_filename_in_different_categories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    memo_source = Path(tmp) / "same.md"
                    literature_source = Path(tmp) / "sources" / "same.md"
                    literature_source.parent.mkdir()
                    memo_source.write_text("# Memo Same\n", encoding="utf-8")
                    literature_source.write_text("# Literature Same\n", encoding="utf-8")

                    await app._import_project_document(memo_source, category="Memos")
                    await app._import_project_document(literature_source, category="Literature")
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    self.assertEqual(_project_content(app, project_root / "memos/same.md"), "# Memo Same\n")
                    self.assertEqual(_project_content(app, project_root / "literature/same.md"), "# Literature Same\n")
                    self.assertNotIsInstance(app.screen, DuplicateDocumentModal)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_folder_import_modes_flatten_or_preserve_source_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    source_root = Path(tmp) / "Source Pack"
                    nested = source_root / "Nested"
                    nested.mkdir(parents=True)
                    root_file = source_root / "root.md"
                    nested_file = nested / "child.md"
                    root_file.write_text("# Root\n", encoding="utf-8")
                    nested_file.write_text("# Child\n", encoding="utf-8")

                    await app._import_project_documents(
                        [root_file, nested_file],
                        category="Literature",
                        destination_folder="flat-dest",
                        mode="folder_flat",
                        source_root=source_root,
                    )
                    await app._import_project_documents(
                        [root_file, nested_file],
                        category="Literature",
                        destination_folder="tree-dest",
                        mode="folder_tree",
                        source_root=source_root,
                    )
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    self.assertTrue(_project_content_exists(app, project_root / "literature/flat-dest/root.md"))
                    self.assertTrue(_project_content_exists(app, project_root / "literature/flat-dest/child.md"))
                    self.assertTrue(_project_content_exists(app, project_root / "literature/tree-dest/Source Pack/root.md"))
                    self.assertTrue(_project_content_exists(app, project_root / "literature/tree-dest/Source Pack/Nested/child.md"))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_update_item_move_to_duplicate_folder_opens_duplicate_dialog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    first = Path(tmp) / "same.md"
                    second = Path(tmp) / "same-second.md"
                    first.write_text("# First\n", encoding="utf-8")
                    second.write_text("# Second\n", encoding="utf-8")
                    await app._import_project_document(first, category="Memos", destination_folder="folder-a")
                    await app._import_project_document(second, category="Memos", destination_folder="folder-b", duplicate_action="rename", duplicate_title="same.md")
                    await pilot.pause()

                    slug = app._slug_for_document_id("memos/folder-a/same.md")
                    self.assertIsNotNone(slug)
                    app._update_project_item(slug or "", "same.md", "folder-b")
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateDocumentModal)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_update_item_respects_extensionless_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    source = Path(tmp) / "extension-test.md"
                    source.write_text("# Extension Test\n", encoding="utf-8")
                    await app._import_project_document(source, category="Memos")
                    await pilot.pause()

                    slug = app._slug_for_document_id("memos/extension-test.md")
                    self.assertIsNotNone(slug)
                    self.assertTrue(app._update_project_item(slug or "", "extension-test", ""))
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    self.assertTrue(_project_content_exists(app, project_root / "memos/extension-test"))
                    self.assertFalse(_project_content_exists(app, project_root / "memos/extension-test.md"))
                    self.assertEqual(app._document_id_by_slug[slug or ""], "memos/extension-test")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_update_item_extensionless_duplicate_opens_duplicate_dialog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    first = Path(tmp) / "same.md"
                    second = Path(tmp) / "other.md"
                    first.write_text("# First\n", encoding="utf-8")
                    second.write_text("# Second\n", encoding="utf-8")
                    await app._import_project_document(first, category="Memos", destination_folder="folder-a")
                    await app._import_project_document(second, category="Memos", destination_folder="folder-b")
                    await pilot.pause()

                    other_slug = app._slug_for_document_id("memos/folder-b/other.md")
                    self.assertIsNotNone(other_slug)
                    self.assertTrue(app._update_project_item(other_slug or "", "same", "folder-b"))
                    await pilot.pause()
                    self.assertEqual(app._document_id_by_slug[other_slug or ""], "memos/folder-b/same")

                    slug = app._slug_for_document_id("memos/folder-a/same.md")
                    self.assertIsNotNone(slug)
                    app._update_project_item(slug or "", "same", "folder-b")
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateDocumentModal)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_import_modal_shift_click_selects_files_without_checkbox_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "alpha.md").write_text("# Alpha\n", encoding="utf-8")
            (root / "beta.md").write_text("# Beta\n", encoding="utf-8")
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test(size=(120, 50)) as pilot:
                await app.push_screen(ImportMarkdownModal(start_dir=root))
                await pilot.pause()

                option_list = app.screen.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 2))
                await pilot.pause()
                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 3), shift=True)
                await pilot.pause()

                prompts = [str(option_list.get_option_at_index(index).prompt) for index in (1, 2)]
                self.assertEqual(prompts, ["[*] alpha.md", "[*] beta.md"])
                self.assertFalse(any("[ ]" in prompt or "[x]" in prompt for prompt in prompts))
                self.assertIsInstance(app.screen, ImportMarkdownModal)

    async def test_import_modal_shift_click_does_not_restore_deselected_ghosts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "alpha.md").write_text("# Alpha\n", encoding="utf-8")
            (root / "beta.md").write_text("# Beta\n", encoding="utf-8")
            (root / "gamma.md").write_text("# Gamma\n", encoding="utf-8")
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test(size=(120, 50)) as pilot:
                await app.push_screen(ImportMarkdownModal(start_dir=root))
                await pilot.pause()

                option_list = app.screen.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 2))
                await pilot.pause()
                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 3), shift=True)
                await pilot.pause()
                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 3), shift=True)
                await pilot.pause()
                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 4), shift=True)
                await pilot.pause()
                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 2), shift=True)
                await pilot.pause()

                prompts = [str(option_list.get_option_at_index(index).prompt) for index in (1, 2, 3)]
                self.assertEqual(prompts, ["alpha.md", "beta.md", "gamma.md"])
                self.assertEqual(app.screen._selected_paths, set())
                self.assertEqual(app.screen._mouse_single_path, root / "gamma.md")

    async def test_import_modal_mouse_click_selects_single_file_without_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "alpha.md").write_text("# Alpha\n", encoding="utf-8")
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test(size=(120, 50)) as pilot:
                await app.push_screen(ImportMarkdownModal(start_dir=root))
                await pilot.pause()

                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 2))
                await pilot.pause()

                self.assertIsInstance(app.screen, ImportMarkdownModal)
                self.assertEqual(app.screen._selected_paths, set())
                self.assertEqual(app.screen._mouse_single_path, root / "alpha.md")

    async def test_import_modal_mouse_selection_record_selects_without_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "alpha.md").write_text("# Alpha\n", encoding="utf-8")
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test(size=(120, 50)) as pilot:
                await app.push_screen(ImportMarkdownModal(start_dir=root))
                await pilot.pause()

                option_list = app.screen.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
                self.assertIsNone(option_list.highlighted)
                option_list.highlighted = 1
                option = option_list.get_option_at_index(1)
                app.screen.record_option_click(option.id or "", shift=False, prior_option_id=None)
                app.screen.on_option_list_option_selected(OptionList.OptionSelected(option_list, option, 1))
                await pilot.pause()

                self.assertIsInstance(app.screen, ImportMarkdownModal)
                self.assertEqual(app.screen._selected_paths, set())
                self.assertEqual(app.screen._mouse_single_path, root / "alpha.md")

    async def test_import_modal_clicking_folder_navigates_without_importing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            child = root / "child"
            child.mkdir()
            (child / "inside.md").write_text("# Inside\n", encoding="utf-8")
            (root / "alpha.md").write_text("# Alpha\n", encoding="utf-8")
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test(size=(120, 50)) as pilot:
                await app.push_screen(ImportMarkdownModal(start_dir=root))
                await pilot.pause()

                option_list = app.screen.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 3))
                await pilot.pause()

                self.assertIsInstance(app.screen, ImportMarkdownModal)
                self.assertEqual(app.screen._current_dir, child)
                await pilot.pause()
                self.assertIsNone(app.screen.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList).highlighted)

    async def test_import_modal_shift_click_after_folder_open_ignores_auto_highlight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            child = root / "child"
            child.mkdir()
            (child / "alpha.md").write_text("# Alpha\n", encoding="utf-8")
            (child / "beta.md").write_text("# Beta\n", encoding="utf-8")
            (child / "gamma.md").write_text("# Gamma\n", encoding="utf-8")
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test(size=(120, 50)) as pilot:
                await app.push_screen(ImportMarkdownModal(start_dir=root))
                await pilot.pause()

                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 2))
                await pilot.pause()

                option_list = app.screen.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
                await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 4), shift=True)
                await pilot.pause()

                prompts = [str(option_list.get_option_at_index(index).prompt) for index in (1, 2, 3)]
                self.assertEqual(prompts, ["alpha.md", "beta.md", "gamma.md"])
                self.assertEqual(app.screen._selected_paths, set())
                self.assertEqual(app.screen._mouse_single_path, child / "gamma.md")

    async def test_import_modal_marking_file_preserves_scroll_position(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for index in range(30):
                (root / f"file_{index:02}.md").write_text(f"# File {index}\n", encoding="utf-8")
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test(size=(120, 50)) as pilot:
                await app.push_screen(ImportMarkdownModal(start_dir=root))
                await pilot.pause()

                option_list = app.screen.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
                option_list.highlighted = 20
                option_list.scroll_y = 12
                option = option_list.get_option_at_index(20)
                await pilot.press("space")
                await pilot.pause()

                self.assertEqual(option_list.scroll_y, 12)
                self.assertEqual(str(option_list.get_option_at_index(20).prompt), "[*] file_19.md")

    async def test_batch_import_duplicate_skip_continues_remaining_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    duplicate = Path(tmp) / "data_memo_1.md"
                    unique = Path(tmp) / "batch_after_skip.md"
                    duplicate.write_text("# Duplicate Replacement\n", encoding="utf-8")
                    unique.write_text("# Batch After Skip\n", encoding="utf-8")
                    original_content = _project_content(app, project_root / DEMO_MEMO_DOCUMENT_ID)

                    await app._import_project_documents(
                        [duplicate, unique],
                        category="Memos",
                        destination_folder=DEMO_MEMO_FOLDER,
                        duplicate_result=("skip", None),
                    )
                    await pilot.pause()

                    self.assertEqual(_project_content(app, project_root / DEMO_MEMO_DOCUMENT_ID), original_content)
                    self.assertEqual(_project_content(app, project_root / "memos" / DEMO_MEMO_FOLDER / "batch_after_skip.md"), "# Batch After Skip\n")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_batch_import_duplicate_keeps_progress_modal_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    duplicate = Path(tmp) / "data_memo_1.md"
                    unique = Path(tmp) / "batch_after_duplicate.md"
                    duplicate.write_text("# Duplicate Replacement\n", encoding="utf-8")
                    unique.write_text("# Batch After Duplicate\n", encoding="utf-8")
                    progress_modal = ImportProgressModal(total=2, category="Memos")
                    await app.push_screen(progress_modal)
                    await pilot.pause()

                    await app._import_project_documents([duplicate, unique], category="Memos", destination_folder=DEMO_MEMO_FOLDER, progress_modal=progress_modal)
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateDocumentModal)
                    self.assertIn(progress_modal, app.screen_stack)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_bulk_import_handler_shows_progress_before_duplicate_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    duplicate = Path(tmp) / "data_memo_1.md"
                    unique = Path(tmp) / "bulk_handler_after_duplicate.md"
                    duplicate.write_text("# Duplicate Replacement\n", encoding="utf-8")
                    unique.write_text("# Bulk Handler After Duplicate\n", encoding="utf-8")
                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._folder_nodes[("Memos", DEMO_MEMO_FOLDER)], animate=False)

                    app._handle_import_result(((str(duplicate), str(unique)), "Memos"))
                    await pilot.pause()
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateDocumentModal)
                    self.assertTrue(any(isinstance(screen, ImportProgressModal) for screen in app.screen_stack))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_tuple_import_handler_uses_bulk_progress_even_for_one_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    duplicate = Path(tmp) / "data_memo_1.md"
                    duplicate.write_text("# Duplicate Replacement\n", encoding="utf-8")
                    tree = app.query_one(ProjectBrowserTree)
                    tree.move_cursor(tree._folder_nodes[("Memos", DEMO_MEMO_FOLDER)], animate=False)

                    app._handle_import_result(((str(duplicate),), "Memos"))
                    await pilot.pause()
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateDocumentModal)
                    self.assertTrue(any(isinstance(screen, ImportProgressModal) for screen in app.screen_stack))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_batch_import_skips_files_already_in_project_without_duplicate_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    already_imported = project_root / DEMO_MEMO_DOCUMENT_ID
                    before_ids = dict(app._document_id_by_slug)
                    before_content = _project_content(app, already_imported)
                    progress_modal = ImportProgressModal(total=1, category="Memos")
                    await app.push_screen(progress_modal)
                    await pilot.pause()

                    await app._import_project_documents([already_imported], category="Memos", destination_folder=DEMO_MEMO_FOLDER, progress_modal=progress_modal)
                    await pilot.pause()

                    self.assertNotIsInstance(app.screen, DuplicateDocumentModal)
                    self.assertEqual(app._document_id_by_slug, before_ids)
                    self.assertEqual(_project_content(app, already_imported), before_content)
                    self.assertEqual(list((project_root / "memos" / DEMO_MEMO_FOLDER).glob("data_memo_1*.md")), [])
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_single_file_batch_conflict_has_cancel_without_skip_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    duplicate = Path(tmp) / "data_memo_1.md"
                    duplicate.write_text("# Duplicate Replacement\n", encoding="utf-8")
                    await app._import_project_documents([duplicate], category="Memos", destination_folder=DEMO_MEMO_FOLDER)
                    await pilot.pause()
                    self.assertIsInstance(app.screen, DuplicateDocumentModal)
                    self.assertEqual([button.label.plain for button in app.screen.query(Button)], ["Replace", "Rename", "Cancel"])
                    self.assertEqual(app.screen.query_one(f"#{DUPLICATE_CANCEL_ID}", Button).variant, "default")
                    self.assertEqual(app.screen._cancel_result, ("cancel_import", None))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_batch_duplicate_modal_has_skip_file_and_cancel_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    duplicate = Path(tmp) / "data_memo_1.md"
                    unique = Path(tmp) / "cancel_after_duplicate.md"
                    duplicate.write_text("# Duplicate Replacement\n", encoding="utf-8")
                    unique.write_text("# Cancel After Duplicate\n", encoding="utf-8")
                    progress_modal = ImportProgressModal(total=2, category="Memos")
                    await app.push_screen(progress_modal)
                    await pilot.pause()

                    await app._import_project_documents([duplicate, unique], category="Memos", destination_folder=DEMO_MEMO_FOLDER, progress_modal=progress_modal)
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateDocumentModal)
                    self.assertEqual(str(app.screen.query_one(f"#{DUPLICATE_CANCEL_ID}", Button).label), "Skip")
                    self.assertEqual(str(app.screen.query_one(f"#{DUPLICATE_REPLACE_ALL_ID}", Button).label), "Replace all")
                    self.assertEqual(str(app.screen.query_one(f"#{DUPLICATE_SKIP_ALL_IMPORT_ID}", Button).label), "Skip all")
                    self.assertEqual(str(app.screen.query_one(f"#{DUPLICATE_CANCEL_IMPORT_ID}", Button).label), "Cancel")
                    self.assertEqual(app.screen.query_one(f"#{DUPLICATE_CANCEL_IMPORT_ID}", Button).variant, "default")
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_batch_import_cancel_stops_remaining_without_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    first = Path(tmp) / "already_added.md"
                    second = Path(tmp) / "should_not_import.md"
                    first.write_text("# Already Added\n", encoding="utf-8")
                    second.write_text("# Should Not Import\n", encoding="utf-8")
                    project_root = Path(tmp) / "demo-project"
                    progress_modal = ImportProgressModal(total=2, category="Memos")
                    await app.push_screen(progress_modal)
                    await pilot.pause()

                    await app._import_project_documents([first], category="Memos", progress_modal=progress_modal)
                    progress_modal.cancel_requested = True
                    await app._import_project_documents(
                        [first, second],
                        category="Memos",
                        start_index=1,
                        progress_modal=progress_modal,
                        imported_count=1,
                    )
                    await pilot.pause()

                    self.assertEqual(_project_content(app, project_root / "memos/already_added.md"), "# Already Added\n")
                    self.assertFalse(_project_content_exists(app, project_root / "memos/should_not_import.md"))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_batch_progress_skip_colors_commit_boundary_and_stale_click(self) -> None:
        from exegesis_textual.layout.modals import ImportSkipButton
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}):
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test(size=(120, 50)) as pilot:
                await pilot.pause()
                modal = ImportProgressModal(total=3, category="Memos")
                await app.push_screen(modal)
                modal.begin_current_file()
                await pilot.pause()
                skip, cancel = modal.query_one("#import-progress-skip", Button), modal.query_one("#import-progress-cancel", Button)
                self.assertEqual((str(skip.label), skip.variant, str(cancel.label), cancel.variant), ("Skip current", "default", "Cancel remaining", "default"))
                self.assertLessEqual(skip.region.right, cancel.region.x)
                self.assertIs(app.focused, skip)
                await pilot.press("tab")
                self.assertIs(app.focused, cancel)
                stale = ImportSkipButton.Pressed(skip)
                self.assertTrue(modal.begin_commit())
                await pilot.click(skip)
                self.assertTrue(skip.disabled)
                self.assertFalse(modal.skip_current_requested)
                modal.begin_current_file()
                modal.post_message(stale)
                await pilot.pause()
                self.assertFalse(modal.skip_current_requested)
                await pilot.click(skip)
                await pilot.pause()
                self.assertTrue(modal.skip_current_requested)
                self.assertFalse(modal.begin_commit())
                modal.begin_current_file()
                await pilot.click(cancel)
                await pilot.pause()
                self.assertTrue(modal.cancel_requested)
                self.assertTrue(skip.disabled and cancel.disabled)

    async def test_batch_import_skip_current_before_commit_has_no_storage_effects(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}):
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test(size=(120, 50)) as pilot:
                await pilot.pause()
                first, second = Path(tmp).resolve() / "skip_current_alpha.md", Path(tmp).resolve() / "skip_current_beta.md"
                first.write_text("# Skip this source\n", encoding="utf-8")
                second.write_text("# Keep this source\n", encoding="utf-8")
                db = app._engine_adapter.service._project_store.db
                documents, audits, jobs = db.list_documents(), db.get_audit_events(), db.get_indexing_jobs()
                entered, release = asyncio.Event(), asyncio.Event()
                real_io = app._trust_io
                async def pause_read(function, *args, **kwargs):
                    if getattr(function, "__self__", None) == first and getattr(function, "__name__", "") == "read_text":
                        entered.set()
                        await asyncio.wait_for(release.wait(), timeout=15)
                    return await real_io(function, *args, **kwargs)
                with patch.object(app, "_trust_io", side_effect=pause_read), patch.object(app._engine_adapter, "import_markdown_document", wraps=app._engine_adapter.import_markdown_document) as imported:
                    worker = app.run_worker(app._run_bulk_import([first, second], category="Memos"), group="skip-current-test")
                    try:
                        await asyncio.wait_for(entered.wait(), timeout=15)
                        await pilot.pause()
                        self.assertIsInstance(app.screen, ImportProgressModal)
                        self.assertTrue(await pilot.click("#import-progress-skip"))
                        await pilot.pause()
                        self.assertTrue(app.screen.skip_current_requested)
                        release.set()
                        await asyncio.wait_for(worker.wait(), timeout=35)
                        await pilot.pause()
                    finally:
                        release.set()
                    self.assertEqual(imported.call_count, 1)
                    self.assertEqual(imported.call_args.kwargs["source_path"], second)
                self.assertIsNone(db.resolve_active_document_id("memos/skip_current_alpha.md"))
                self.assertTrue(db.resolve_active_document_id("memos/skip_current_beta.md"))
                self.assertEqual(len(db.list_documents()), len(documents) + 1)
                self.assertEqual(len(db.get_audit_events()), len(audits) + 8)
                self.assertEqual(len(db.get_indexing_jobs()), len(jobs) + 1)
                self.assertEqual(len(app._engine_adapter.document_history("memos/skip_current_beta.md")), 1)
                self.assertEqual(first.read_text(), "# Skip this source\n")
                self.assertEqual(second.read_text(), "# Keep this source\n")

    async def test_batch_duplicate_cancel_import_stops_remaining_without_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    duplicate = Path(tmp) / "data_memo_1.md"
                    unique = Path(tmp) / "cancelled_remaining.md"
                    duplicate.write_text("# Duplicate Replacement\n", encoding="utf-8")
                    unique.write_text("# Cancelled Remaining\n", encoding="utf-8")
                    project_root = Path(tmp) / "demo-project"
                    progress_modal = ImportProgressModal(total=2, category="Memos")
                    await app.push_screen(progress_modal)
                    await pilot.pause()

                    app._handle_duplicate_batch_import_result(
                        [duplicate, unique],
                        "Memos",
                        0,
                        ("cancel_import", None),
                        progress_modal,
                        imported_count=0,
                        skipped_count=0,
                    )
                    await pilot.pause()

                    self.assertFalse(_project_content_exists(app, project_root / "memos/cancelled_remaining.md"))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_batch_import_duplicate_replace_and_rename_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    duplicate = Path(tmp) / "data_memo_1.md"
                    duplicate.write_text("# Batch Replacement\n", encoding="utf-8")

                    await app._import_project_documents(
                        [duplicate],
                        category="Memos",
                        destination_folder=DEMO_MEMO_FOLDER,
                        duplicate_result=("replace", None),
                    )
                    await pilot.pause()
                    self.assertEqual(_project_content(app, project_root / DEMO_MEMO_DOCUMENT_ID), "# Batch Replacement\n")

                    await app._import_project_documents(
                        [duplicate],
                        category="Memos",
                        destination_folder=DEMO_MEMO_FOLDER,
                        duplicate_result=("rename", "batch_renamed_memo.md"),
                    )
                    await pilot.pause()
                    self.assertEqual(_project_content(app, project_root / "memos" / DEMO_MEMO_FOLDER / "batch_renamed_memo.md"), "# Batch Replacement\n")
                    renamed_history = app._engine_adapter.document_history(f"memos/{DEMO_MEMO_FOLDER}/batch_renamed_memo.md")
                    self.assertEqual(len(renamed_history), 1)
                    self.assertEqual(renamed_history[0]["metadata"]["actor_kind"], "import")
                    self.assertTrue(renamed_history[0]["authorship"]["envelope_valid"])
                    self.assertFalse(renamed_history[0]["authorship"]["signature_valid"])
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_batch_import_duplicate_replace_all_replaces_later_duplicates_without_reprompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    memo_duplicate = Path(tmp) / "data_memo_1.md"
                    second_duplicate = Path(tmp) / "second_duplicate.md"
                    memo_duplicate.write_text("# Batch Replace All Memo\n", encoding="utf-8")
                    second_duplicate.write_text("# Batch Replace All Second\n", encoding="utf-8")
                    second_target = project_root / "memos" / DEMO_MEMO_FOLDER / "second_duplicate.md"
                    app._engine_adapter.create_document(category="Memos", title="second_duplicate.md", content="# Existing Second Duplicate\n", document_type="memo", relative_path=second_target.relative_to(project_root).as_posix())
                    progress_modal = ImportProgressModal(total=2, category="Memos")
                    await app.push_screen(progress_modal)
                    await pilot.pause()

                    await app._import_project_documents(
                        [memo_duplicate, second_duplicate],
                        category="Memos",
                        destination_folder=DEMO_MEMO_FOLDER,
                        progress_modal=progress_modal,
                    )
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateDocumentModal)
                    app.screen.query_one(f"#{DUPLICATE_REPLACE_ALL_ID}", Button).press()
                    for _ in range(200):
                        await pilot.pause(0.05)
                        if not any(worker.is_running and worker.group == "project-import" for worker in app.workers):
                            break

                    self.assertEqual(_project_content(app, project_root / DEMO_MEMO_DOCUMENT_ID), "# Batch Replace All Memo\n")
                    self.assertEqual(_project_content(app, second_target), "# Batch Replace All Second\n")
                    self.assertNotIsInstance(app.screen, DuplicateDocumentModal)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_batch_import_duplicate_skip_all_skips_later_duplicates_without_reprompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    project_root = Path(tmp) / "demo-project"
                    memo_duplicate = Path(tmp) / "data_memo_1.md"
                    unique = Path(tmp) / "skip_all_unique.md"
                    second_duplicate = Path(tmp) / "second_duplicate.md"
                    memo_duplicate.write_text("# Skip All Memo\n", encoding="utf-8")
                    unique.write_text("# Skip All Unique\n", encoding="utf-8")
                    second_duplicate.write_text("# Skip All Second\n", encoding="utf-8")
                    second_target = project_root / "memos" / DEMO_MEMO_FOLDER / "second_duplicate.md"
                    app._engine_adapter.create_document(category="Memos", title="second_duplicate.md", content="# Existing Second Duplicate\n", document_type="memo", relative_path=second_target.relative_to(project_root).as_posix())
                    original_memo = _project_content(app, project_root / DEMO_MEMO_DOCUMENT_ID)
                    progress_modal = ImportProgressModal(total=3, category="Memos")
                    await app.push_screen(progress_modal)
                    await pilot.pause()

                    await app._import_project_documents(
                        [memo_duplicate, unique, second_duplicate],
                        category="Memos",
                        destination_folder=DEMO_MEMO_FOLDER,
                        progress_modal=progress_modal,
                    )
                    await pilot.pause()

                    self.assertIsInstance(app.screen, DuplicateDocumentModal)
                    app.screen.query_one(f"#{DUPLICATE_SKIP_ALL_IMPORT_ID}", Button).press()
                    for _ in range(200):
                        await pilot.pause(0.05)
                        if not any(worker.is_running and worker.group == "project-import" for worker in app.workers):
                            break

                    self.assertEqual(_project_content(app, project_root / DEMO_MEMO_DOCUMENT_ID), original_memo)
                    self.assertEqual(
                        _project_content(app, project_root / "memos" / DEMO_MEMO_FOLDER / "skip_all_unique.md"),
                        "# Skip All Unique\n",
                    )
                    self.assertEqual(_project_content(app, second_target), "# Existing Second Duplicate\n")
                    self.assertNotIsInstance(app.screen, DuplicateDocumentModal)
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_restore_duplicate_can_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}):
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()

                adapter = app._engine_adapter
                original = adapter.read_document(DEMO_MEMO_DOCUMENT_ID)
                tree = app.query_one(ProjectBrowserTree)
                tree.move_cursor(tree._entry_nodes["project-demo-essay"], animate=False)
                await _request_and_confirm_file_trash(app, pilot)
                [(trash_slug, trash_id)] = list(app._trash_id_by_slug.items())

                occupied_id = f"memos/{DEMO_MEMO_FOLDER}/occupied.md"
                replacement_id = f"memos/{DEMO_MEMO_FOLDER}/replacement.md"
                for document_id in (replacement_id, occupied_id):
                    adapter.create_document(
                        category="Memos", title=Path(document_id).name, content="Keep existing content",
                        document_type="memo", relative_path=document_id,
                    )
                adapter.rename_document(
                    replacement_id, Path(DEMO_MEMO_DOCUMENT_ID).name, confirm=True, source="button"
                )

                tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                await pilot.press("ctrl+shift+r")
                await pilot.pause()
                self.assertIsInstance(app.screen, DuplicateDocumentModal)
                app.screen.query_one(f"#{DUPLICATE_CANCEL_ID}", Button).press()
                await pilot.pause()
                self.assertEqual(app._trash_id_by_slug[trash_slug], trash_id)
                self.assertEqual(adapter.read_document(DEMO_MEMO_DOCUMENT_ID), "Keep existing content")

                await pilot.press("ctrl+shift+r")
                await pilot.pause()
                modal = app.screen
                modal.query_one(f"#{DUPLICATE_RENAME_INPUT_ID}", Input).value = "occupied.md"
                modal.query_one(f"#{DUPLICATE_RENAME_ID}", Button).press()
                await pilot.pause()
                self.assertIs(app.screen, modal)
                self.assertEqual(adapter.read_document(occupied_id), "Keep existing content")
                self.assertEqual(app._trash_id_by_slug[trash_slug], trash_id)

                modal.query_one(f"#{DUPLICATE_RENAME_INPUT_ID}", Input).value = "restored_data_memo.md"
                modal.query_one(f"#{DUPLICATE_RENAME_ID}", Button).press()
                await pilot.pause()
                self.assertEqual(adapter.read_document(DEMO_MEMO_DOCUMENT_ID), "Keep existing content")
                restored_id = f"memos/{DEMO_MEMO_FOLDER}/restored_data_memo.md"
                self.assertEqual(adapter.read_document(restored_id), original)
                self.assertNotIn(trash_slug, app._trash_id_by_slug)
                restored_slug = next(slug for slug, doc_id in app._document_id_by_slug.items() if doc_id == restored_id)
                self.assertEqual(tree._entry_nodes[restored_slug].data.title, "restored_data_memo.md")
                self.assertEqual(DOCUMENT_FIXTURES[restored_slug].title, "restored_data_memo.md")
                [event] = adapter.project_store.db.get_audit_events("action.request.restore_trash_document_as")
                self.assertEqual(event["payload"]["source"], "button")
                self.assertIs(event["payload"]["confirmed"], True)

    async def test_restore_duplicate_replace_requires_the_reviewed_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}):
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                adapter = app._engine_adapter
                original = adapter.read_document(DEMO_MEMO_DOCUMENT_ID)
                tree = app.query_one(ProjectBrowserTree)
                tree.move_cursor(tree._entry_nodes["project-demo-essay"], animate=False)
                await _request_and_confirm_file_trash(app, pilot)
                [(trash_slug, trash_id)] = list(app._trash_id_by_slug.items())
                replacement_id = f"memos/{DEMO_MEMO_FOLDER}/replacement.md"
                adapter.create_document(
                    category="Memos", title=Path(replacement_id).name, content="Reviewed replacement",
                    document_type="memo", relative_path=replacement_id,
                )
                adapter.rename_document(
                    replacement_id, Path(DEMO_MEMO_DOCUMENT_ID).name, confirm=True, source="button"
                )
                tree.move_cursor(tree._entry_nodes[trash_slug], animate=False)
                await pilot.press("ctrl+shift+r")
                await pilot.pause()
                self.assertIsInstance(app.screen, DuplicateDocumentModal)

                store = adapter.project_store
                canonical_id = store.db.resolve_active_document_id(DEMO_MEMO_DOCUMENT_ID)
                adapter.move_document(DEMO_MEMO_DOCUMENT_ID, replacement_id, confirm=True, source="button")
                store.write_document(canonical_id, "Updated after review")
                adapter.move_document(replacement_id, DEMO_MEMO_DOCUMENT_ID, confirm=True, source="button")
                self.assertEqual(store.db.resolve_active_document_id(DEMO_MEMO_DOCUMENT_ID), canonical_id)
                app.screen.query_one(f"#{DUPLICATE_REPLACE_ID}", Button).press()
                await pilot.pause()
                self.assertEqual(app._trash_id_by_slug[trash_slug], trash_id)
                self.assertEqual(adapter.read_document(DEMO_MEMO_DOCUMENT_ID), "Updated after review")
                self.assertEqual([item.id for item in adapter.list_trash_items()], [trash_id])

                await pilot.press("ctrl+shift+r")
                await pilot.pause()
                self.assertIsInstance(app.screen, DuplicateDocumentModal)
                app.screen.query_one(f"#{DUPLICATE_REPLACE_ID}", Button).press()
                await pilot.pause()
                self.assertEqual(adapter.read_document(DEMO_MEMO_DOCUMENT_ID), original)
                self.assertNotIn(trash_slug, app._trash_id_by_slug)
                [replaced] = adapter.list_trash_items()
                self.assertNotEqual(replaced.id, trash_id)
                self.assertEqual(adapter.read_trash_document(replaced.id).content, "Updated after review")
                [event] = adapter.project_store.db.get_audit_events("action.request.restore_trash_document")
                self.assertEqual(event["payload"]["source"], "button")
                self.assertIs(event["payload"]["confirmed"], True)


class ModelSettingsModalTests(unittest.IsolatedAsyncioTestCase):
    class TestHost(App[None]):
        def __init__(self) -> None:
            super().__init__()
            self.requests: list[ModelSettingsModal.TestConnectionRequested] = []

        def on_model_settings_modal_test_connection_requested(
            self, message: ModelSettingsModal.TestConnectionRequested
        ) -> None:
            self.requests.append(message)
            message.stop()

    async def test_save_only_completes_active_model_settings(self) -> None:
        app = App()
        modal = ModelSettingsModal(settings=ModelSettings(), has_api_key=True)
        async with app.run_test() as pilot:
            worker = app.run_worker(app.push_screen_wait(modal))
            await pilot.pause()
            save = modal.query_one(f"#{MODEL_SETTINGS_SAVE_ID}", Button)

            modal.complete_connection_test("Connected.", passed=True)
            await pilot.pause()
            result_dialog = app.screen
            modal.on_button_pressed(Button.Pressed(save))
            self.assertIs(app.screen, result_dialog)
            self.assertFalse(worker.is_finished)

            result_dialog.dismiss("ok")
            modal.on_button_pressed(Button.Pressed(save))
            modal.on_button_pressed(Button.Pressed(save))
            self.assertEqual((await worker.wait())[0], "save")
            self.assertEqual(len(app.screen_stack), 1)

    async def test_model_settings_modal_disables_secure_writes_when_keyring_is_unavailable(self) -> None:
        app = App()
        async with app.run_test() as pilot:
            await app.push_screen(
                ModelSettingsModal(
                    settings=ModelSettings(),
                    has_api_key=False,
                    secure_storage_available=False,
                    secure_storage_message="Secure storage locked.",
                )
            )
            await pilot.pause()

            self.assertTrue(app.screen.query_one(f"#{MODEL_SETTINGS_SAVE_ID}", Button).disabled)
            self.assertTrue(app.screen.query_one(f"#{MODEL_SETTINGS_CLEAR_ID}", Button).disabled)
            status = str(app.screen.query_one(f"#{MODEL_SETTINGS_STATUS_ID}", Static).render())
            self.assertIn("Secure storage locked.", status)

    async def test_model_settings_modal_paste_inserts_api_key_text(self) -> None:
        app = App()
        async with app.run_test() as pilot:
            await app.push_screen(
                ModelSettingsModal(
                    settings=ModelSettings(),
                    has_api_key=False,
                    secure_storage_available=True,
                )
            )
            await pilot.pause()

            api_key_input = app.screen.query_one(f"#{MODEL_SETTINGS_API_KEY_ID}", Input)
            self.assertTrue(api_key_input.has_focus)

            app.screen.on_paste(events.Paste("paste-key"))
            await pilot.pause()

            self.assertEqual(api_key_input.value, "paste-key")

    async def test_model_settings_modal_paste_inserts_local_model_id_text(self) -> None:
        settings = ModelSettings(provider=LOCAL_OPENAI_PROVIDER, endpoint_url="http://127.0.0.1:1234")
        app = App()
        async with app.run_test() as pilot:
            await app.push_screen(
                ModelSettingsModal(
                    settings=settings,
                    has_api_key=False,
                    secure_storage_available=True,
                )
            )
            await pilot.pause()

            model_input = app.screen.query_one(f"#{MODEL_SETTINGS_LOCAL_MODEL_ID}", Input)
            model_input.focus()
            await pilot.pause()
            app.screen.on_paste(events.Paste("gemma-4-31b-it\n"))
            await pilot.pause()

            self.assertEqual(model_input.value, "gemma-4-31b-it")

    async def test_model_settings_modal_test_connection_posts_live_request(self) -> None:
        app = self.TestHost()
        async with app.run_test() as pilot:
            await app.push_screen(
                ModelSettingsModal(
                    settings=ModelSettings(model=MISTRAL_MEDIUM_MODEL, reasoning_effort="high"),
                    has_api_key=False,
                    secure_storage_available=True,
                )
            )
            await pilot.pause()

            app.screen.query_one(f"#{MODEL_SETTINGS_API_KEY_ID}", Input).value = "test-key"
            app.screen.query_one(f"#{MODEL_SETTINGS_TEST_ID}", Button).press()
            await pilot.pause()

            self.assertEqual(len(app.requests), 1)
            self.assertEqual(app.requests[0].api_key, "test-key")
            self.assertEqual(app.requests[0].settings.model, MISTRAL_MEDIUM_MODEL)
            self.assertTrue(app.screen.query_one(f"#{MODEL_SETTINGS_TEST_ID}", Button).disabled)
            status = str(app.screen.query_one(f"#{MODEL_SETTINGS_STATUS_ID}", Static).render())
            self.assertIn("Testing live Mistral connection", status)

            app.requests[0].modal.complete_connection_test("Live Mistral connection succeeded.", passed=True)
            await pilot.pause()
            self.assertEqual(app.screen.title_text, "Connection Test Passed")
            await pilot.click("#trust-ok")
            await pilot.pause()
            self.assertFalse(app.screen.query_one(f"#{MODEL_SETTINGS_TEST_ID}", Button).disabled)

    async def test_model_settings_modal_provider_selection_resets_defaults(self) -> None:
        app = self.TestHost()
        async with app.run_test() as pilot:
            await app.push_screen(
                ModelSettingsModal(
                    settings=ModelSettings(),
                    has_api_key=False,
                    has_api_keys={GOOGLE_PROVIDER: True},
                    secure_storage_available=True,
                )
            )
            await pilot.pause()

            provider_radio = app.screen.query_one("#model-settings-provider-google", RadioButton)
            provider_radio.toggle()
            await pilot.pause()

            model_select = app.screen.query_one(f"#{MODEL_SETTINGS_MODEL_ID}", Select)
            reasoning_select = app.screen.query_one(f"#{MODEL_SETTINGS_REASONING_ID}", Select)
            context_select = app.screen.query_one(f"#{MODEL_SETTINGS_CONTEXT_ID}", Select)
            api_key_input = app.screen.query_one(f"#{MODEL_SETTINGS_API_KEY_ID}", Input)
            api_key_group = app.screen.query_one(f"#{MODEL_SETTINGS_API_KEY_GROUP_ID}")

            self.assertEqual(str(api_key_group.query_one(Static).render()), "API Key")
            self.assertTrue(app.screen.query_one(f"#{MODEL_SETTINGS_STANDARD_FIELDS_ID}").display)
            self.assertFalse(app.screen.query_one(f"#{MODEL_SETTINGS_LOCAL_FIELDS_ID}").display)
            self.assertEqual(model_select.value, "gemini-4-hydrogen")
            self.assertEqual(reasoning_select.value, "high")
            self.assertEqual(context_select.value, CONTEXT_1M_TOKENS)
            self.assertFalse(reasoning_select.disabled)
            self.assertTrue(context_select.disabled)
            self.assertEqual(api_key_input.placeholder, "Stored securely")

            app.screen.query_one(f"#{MODEL_SETTINGS_TEST_ID}", Button).press()
            await pilot.pause()

            self.assertEqual(len(app.requests), 1)
            self.assertEqual(app.requests[0].settings.provider, GOOGLE_PROVIDER)
            self.assertEqual(app.requests[0].settings.model, "gemini-4-hydrogen")
            self.assertEqual(app.requests[0].settings.reasoning_effort, "high")
            self.assertEqual(app.requests[0].settings.context_window_tokens, CONTEXT_1M_TOKENS)

            model_select.value = "gemini-4-carbon"
            await pilot.pause()
            self.assertEqual(reasoning_select.value, "medium")
            self.assertTrue(context_select.disabled)

            app.screen.query_one("#model-settings-provider-openai", RadioButton).toggle()
            await pilot.pause()
            self.assertEqual(model_select.value, "gpt-6.1-sol")
            self.assertEqual(reasoning_select.value, "medium")
            self.assertEqual(context_select.value, 272_000)
            self.assertFalse(context_select.disabled)
            self.assertEqual([(str(label), budget) for label, budget in context_select._options], [
                ("272K", 272_000), ("1M (higher rates above 272K input)", CONTEXT_1M_TOKENS),
            ])

            app.screen.query_one("#model-settings-provider-mistral", RadioButton).toggle()
            await pilot.pause()
            self.assertEqual(model_select.value, DEFAULT_MISTRAL_MODEL)
            self.assertEqual(context_select.value, 256_000)
            model_select.value = "mistral-large-4-0"
            await pilot.pause()
            self.assertEqual(reasoning_select.value, "medium")
            self.assertEqual([(str(label), effort) for label, effort in reasoning_select._options], [
                ("Low", "low"), ("Medium", "medium"), ("High", "high"),
            ])
            self.assertEqual(context_select.value, CONTEXT_1M_TOKENS)
            self.assertTrue(context_select.disabled)

    async def test_model_settings_modal_local_provider_uses_open_fields(self) -> None:
        settings = ModelSettings(
            provider=LOCAL_OPENAI_PROVIDER,
            model="gemma-4-31b-it",
            reasoning_effort="medium",
            context_window_tokens=0,
            endpoint_url="http://127.0.0.1:1234",
        )
        app = self.TestHost()
        async with app.run_test() as pilot:
            await app.push_screen(
                ModelSettingsModal(
                    settings=settings,
                    has_api_key=False,
                    secure_storage_available=False,
                    secure_storage_message="Secure storage locked.",
                )
            )
            await pilot.pause()

            self.assertEqual(app.screen.query_one(f"#{MODEL_SETTINGS_API_KEY_ID}", Input).placeholder, "Optional API key")
            self.assertEqual(app.screen.query_one(f"#{MODEL_SETTINGS_API_KEY_ID}", Input).value, "")
            self.assertFalse(app.screen.query_one(f"#{MODEL_SETTINGS_STANDARD_FIELDS_ID}").display)
            self.assertTrue(app.screen.query_one(f"#{MODEL_SETTINGS_LOCAL_FIELDS_ID}").display)
            self.assertEqual(app.screen.query_one(f"#{MODEL_SETTINGS_LOCAL_ENDPOINT_ID}", Input).value, "http://127.0.0.1:1234")
            self.assertEqual(app.screen.query_one(f"#{MODEL_SETTINGS_LOCAL_MODEL_ID}", Input).value, "gemma-4-31b-it")
            self.assertEqual(app.screen.query_one(f"#{MODEL_SETTINGS_LOCAL_CONTEXT_INPUT_ID}", Input).value, "0")
            context_slider = app.screen.query_one(f"#{MODEL_SETTINGS_LOCAL_CONTEXT_SLIDER_ID}")
            self.assertEqual(context_slider.value, 0)
            slider_render = context_slider.render().plain
            self.assertIn("2K", slider_render)
            self.assertIn("4K", slider_render)
            self.assertIn("8K", slider_render)
            self.assertIn("16K", slider_render)
            self.assertIn("32K", slider_render)
            self.assertIn("64K", slider_render)
            self.assertIn("128K", slider_render)
            self.assertIn("256K", slider_render)
            self.assertIn("512K", slider_render)
            self.assertIn("1M", slider_render)
            self.assertTrue(app.screen.query_one(f"#{MODEL_SETTINGS_MODEL_ID}", Select).display is False)
            self.assertFalse(app.screen.query_one(f"#{MODEL_SETTINGS_SAVE_ID}", Button).disabled)
            self.assertFalse(app.screen.query_one(f"#{MODEL_SETTINGS_TEST_ID}", Button).disabled)

            app.screen.query_one(f"#{MODEL_SETTINGS_TEST_ID}", Button).press()
            await pilot.pause()

            self.assertEqual(len(app.requests), 1)
            self.assertEqual(app.requests[0].settings.provider, LOCAL_OPENAI_PROVIDER)
            self.assertEqual(app.requests[0].settings.model, "gemma-4-31b-it")
            self.assertEqual(app.requests[0].settings.endpoint_url, "http://127.0.0.1:1234")
            self.assertEqual(app.requests[0].settings.context_window_tokens, 0)


class SystemClipboardInputTests(unittest.IsolatedAsyncioTestCase):
    class ClipboardInputApp(App[None]):
        def compose(self) -> ComposeResult:
            yield SystemClipboardInput(value="replace me", id="clipboard-input")

    async def test_ctrl_a_selects_all_while_home_and_legacy_alias_still_work(self) -> None:
        app = self.ClipboardInputApp()
        async with app.run_test() as pilot:
            text_input = app.query_one("#clipboard-input", SystemClipboardInput)
            text_input.focus()
            await pilot.press("end", "ctrl+a")
            self.assertEqual(text_input.selected_text, "replace me")
            await pilot.press("home")
            self.assertEqual(text_input.cursor_position, 0)
            self.assertEqual(text_input.selected_text, "")
            await pilot.press("ctrl+shift+a")
            self.assertEqual(text_input.selected_text, "replace me")
            await pilot.press(*"renamed.md")
            self.assertEqual(text_input.value, "renamed.md")

    async def test_ctrl_a_handles_unicode_empty_password_and_readonly_fields(self) -> None:
        for value, password, read_only in (("na\u00efve \u03b1", False, False), ("", False, False),
                ("synthetic secret", True, False), ("read only", False, True)):
            with self.subTest(password=password, read_only=read_only, empty=not value):
                app = App()
                async with app.run_test() as pilot:
                    field = SystemClipboardInput(value, password=password, read_only=read_only)
                    await app.mount(field)
                    field.focus()
                    await pilot.press("ctrl+a", "ctrl+a")
                    self.assertEqual(field.selected_text, value)
                    self.assertEqual(tuple(sorted(field.selection)), (0, len(value)))
                    self.assertEqual(field.value, value)
                    await pilot.press("z")
                    self.assertEqual(field.value, value if read_only else "z")

    async def test_ctrl_home_starts_document_clears_selection_and_scrolls_without_edits(self) -> None:
        from copy import deepcopy
        from textual.document._document import Selection
        from exegesis_textual.panes.document_pane import SystemClipboardTextArea
        for read_only in (False, True):
            for content in ("", "First line.\nSecond \u03b1 line.\n", "\n".join(f"Line {index}: \u03b1 sample text." for index in range(80))):
                with self.subTest(read_only=read_only, lines=content.count("\n")):
                    app = App()
                    async with app.run_test() as pilot:
                        editor = SystemClipboardTextArea(content, read_only=read_only)
                        editor.styles.height = 8
                        await app.mount(editor)
                        editor.focus()
                        if content and not read_only:
                            editor.move_cursor(editor.document.end)
                            await pilot.press("x", "ctrl+z")
                            await pilot.pause()
                            self.assertEqual(editor.text, content)
                            self.assertTrue(editor.history.redo_stack)
                        for direction in ("caret", "forward", "reverse"):
                            with self.subTest(direction=direction):
                                end = editor.document.end
                                editor.selection = Selection(end, end) if direction == "caret" else Selection((0, 0), end) if direction == "forward" else Selection(end, (0, 0))
                                await pilot.pause()
                                if editor.document.line_count > 10:
                                    editor.scroll_end(animate=False)
                                    await pilot.pause()
                                    self.assertGreater(editor.scroll_offset.y, 0)
                                history = deepcopy((editor.history.undo_stack, editor.history.redo_stack))
                                await pilot.press("ctrl+home")
                                await pilot.pause()
                                self.assertEqual(editor.cursor_location, (0, 0))
                                self.assertEqual((editor.selection.start, editor.selection.end), ((0, 0), (0, 0)))
                                self.assertEqual(editor.selected_text, "")
                                self.assertEqual(editor.scroll_offset.y, 0)
                                self.assertEqual(editor.text, content)
                                self.assertEqual((editor.history.undo_stack, editor.history.redo_stack), history)
                                self.assertIs(app.focused, editor)

    async def test_ctrl_end_ends_document_clears_selection_and_scrolls_without_edits(self) -> None:
        from copy import deepcopy
        from textual.document._document import Selection
        from exegesis_textual.panes.document_pane import SystemClipboardTextArea
        for read_only in (False, True):
            for content in ("", "First line.\nSecond \u03b1 line.\n", "\n".join(f"Line {index}: \u03b1 sample text." for index in range(80))):
                with self.subTest(read_only=read_only, lines=content.count("\n")):
                    app = App()
                    async with app.run_test() as pilot:
                        editor = SystemClipboardTextArea(content, read_only=read_only)
                        editor.styles.height = 8
                        await app.mount(editor)
                        editor.focus()
                        if content and not read_only:
                            editor.move_cursor(editor.document.end)
                            await pilot.press("x", "ctrl+z")
                            await pilot.pause()
                            self.assertEqual(editor.text, content)
                            self.assertTrue(editor.history.redo_stack)
                        for direction in ("caret", "forward", "reverse"):
                            with self.subTest(direction=direction):
                                end = editor.document.end
                                editor.selection = Selection((0, 0), (0, 0)) if direction == "caret" else Selection((0, 0), end) if direction == "forward" else Selection(end, (0, 0))
                                await pilot.pause()
                                editor.scroll_home(animate=False)
                                await pilot.pause()
                                history = deepcopy((editor.history.undo_stack, editor.history.redo_stack))
                                await pilot.press("ctrl+end")
                                await pilot.pause()
                                self.assertEqual(editor.cursor_location, end)
                                self.assertEqual((editor.selection.start, editor.selection.end), (end, end))
                                self.assertEqual(editor.selected_text, "")
                                if editor.document.line_count > 10:
                                    self.assertGreater(editor.scroll_offset.y, 0)
                                    self.assertGreaterEqual(end[0] - editor.scroll_offset.y, 0)
                                    self.assertLess(end[0] - editor.scroll_offset.y, editor.content_size.height)
                                self.assertEqual(editor.text, content)
                                self.assertEqual((editor.history.undo_stack, editor.history.redo_stack), history)
                                self.assertIs(app.focused, editor)

    async def test_ctrl_a_selects_complete_editable_and_readonly_textareas(self) -> None:
        from exegesis_textual.panes.document_pane import SystemClipboardTextArea
        for read_only in (False, True):
            for content in ("First line.\nSecond \u03b1 line.\n", ""):
                with self.subTest(read_only=read_only, empty=not content):
                    app = App()
                    async with app.run_test() as pilot:
                        editor = SystemClipboardTextArea(content, read_only=read_only)
                        await app.mount(editor)
                        editor.focus()
                        if content:
                            editor.move_cursor((1, 4))
                            await pilot.press("home")
                            self.assertEqual(editor.cursor_location, (1, 0))
                            self.assertEqual(editor.selected_text, "")
                            await pilot.press("end", "shift+home")
                            self.assertEqual(editor.selected_text, "Second \u03b1 line.")
                        for key in ("ctrl+a", "ctrl+a", "f7"):
                            await pilot.press(key)
                            self.assertEqual(editor.selected_text, content)
                            self.assertEqual((editor.selection.start, editor.selection.end), ((0, 0), editor.document.end))
                            self.assertEqual(editor.text, content)
                            self.assertEqual(editor.history.undo_stack, [])
                        if read_only:
                            await pilot.press("z", "backspace", "delete")
                            self.assertEqual(editor.text, content)
                        else:
                            await pilot.press("z")
                            self.assertEqual(editor.text, "z")
                            await pilot.press("ctrl+z")
                            self.assertEqual(editor.text, content)

    async def test_ctrl_a_replaces_palette_query_without_executing_command(self) -> None:
        from textual.command import CommandInput
        from exegesis_textual.commands.palette import ExegesisCommandInput, ExegesisCommandPalette
        app = App()
        async with app.run_test() as pilot:
            palette = ExegesisCommandPalette(providers=[])
            await app.push_screen(palette)
            field = palette.query_one(CommandInput)
            self.assertIsInstance(field, ExegesisCommandInput)
            await pilot.click(field)
            await pilot.press(*"Save document")
            await pilot.press("ctrl+a")
            self.assertEqual(field.selected_text, "Save document")
            await pilot.press(*"Focus basket")
            self.assertEqual(field.value, "Focus basket")
            await pilot.press("home")
            self.assertEqual((field.cursor_position, field.selected_text), (0, ""))
            self.assertIs(app.screen, palette)
            self.assertIs(app.focused, field)

    async def test_palette_paste_prefers_current_system_clipboard(self) -> None:
        from textual.command import CommandInput
        from exegesis_textual.commands.palette import ExegesisCommandPalette

        app = App()
        async with app.run_test() as pilot:
            palette = ExegesisCommandPalette(providers=[])
            await app.push_screen(palette)
            field = palette.query_one(CommandInput)
            await pilot.click(field)
            await pilot.press(*"existing query")
            app.copy_to_clipboard("stale app clipboard")
            with patch("exegesis_textual.widgets.clipboard_input.read_system_clipboard",
                       return_value="alpha beta gamma\ncaf\u00e9") as read_clipboard:
                await pilot.press("ctrl+a", "ctrl+v")
            self.assertEqual(field.value, "alpha beta gamma caf\u00e9")
            read_clipboard.assert_called_once_with()
            with patch("exegesis_textual.widgets.clipboard_input.read_system_clipboard", return_value=""):
                await pilot.press("ctrl+a", "ctrl+v")
            self.assertEqual(field.value, "alpha beta gamma caf\u00e9")
            with patch("exegesis_textual.widgets.clipboard_input.read_system_clipboard", return_value=None):
                await pilot.press("ctrl+a", "ctrl+v")
            self.assertEqual(field.value, "stale app clipboard")
            self.assertIs(app.screen, palette)
            self.assertIs(app.focused, field)

    async def test_ctrl_a_replaces_unsent_notebook_prompt_without_submitting(self) -> None:
        from exegesis_textual.layout.styles import SHELL_CSS
        backend = Mock()
        class NotebookApp(App):
            CSS = SHELL_CSS
            def compose(self):
                yield WorkflowPane(backend=backend)
        app = NotebookApp()
        async with app.run_test(size=(120, 40)) as pilot:
            workflow = app.query_one(WorkflowPane)
            before = workflow.project_snapshot()
            backend_calls_before = list(backend.mock_calls)
            field = workflow.query_one("#workflow-composer-input", SystemClipboardInput)
            await pilot.click(field)
            await pilot.press(*"Unsent prompt")
            await pilot.press("ctrl+a")
            self.assertEqual(field.selected_text, "Unsent prompt")
            await pilot.press(*"Replacement prompt")
            self.assertEqual(field.value, "Replacement prompt")
            self.assertEqual(
                workflow.project_snapshot(), {**before, "composer_draft": "Replacement prompt"}
            )
            self.assertEqual(backend.mock_calls, backend_calls_before)
            backend.stream_reply.assert_not_called()
            backend.cancel.assert_not_called()
            self.assertFalse(workflow.active_chat.generating)

    async def test_paste_reads_host_clipboard_and_replaces_selection(self) -> None:
        app = self.ClipboardInputApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            text_input = app.query_one("#clipboard-input", SystemClipboardInput)
            text_input.select_all()

            with patch("exegesis_textual.widgets.clipboard_input.read_system_clipboard", return_value="local-model\n"):
                text_input.action_paste()

            self.assertEqual(text_input.value, "local-model")

    async def test_copy_writes_host_clipboard(self) -> None:
        app = self.ClipboardInputApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            text_input = app.query_one("#clipboard-input", SystemClipboardInput)
            text_input.select_all()

            with patch("exegesis_textual.widgets.clipboard_input.write_system_clipboard") as write_clipboard:
                text_input.action_copy()

            write_clipboard.assert_called_once_with("replace me")


class MistralChatBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self._previous_settings_path = os.environ.get(TEXTUAL_SETTINGS_PATH_ENV)
        self._previous_local_developer = os.environ.get(LOCAL_DEVELOPER_ENV)
        self._settings_tmp = tempfile.TemporaryDirectory()
        self._settings_path = Path(self._settings_tmp.name) / "settings.json"
        os.environ[TEXTUAL_SETTINGS_PATH_ENV] = str(self._settings_path)
        os.environ.pop(LOCAL_DEVELOPER_ENV, None)
        # These are Mistral transport fixtures, not fresh-install default tests.
        save_model_settings(ModelSettings())

    def tearDown(self) -> None:
        if self._previous_settings_path is None:
            os.environ.pop(TEXTUAL_SETTINGS_PATH_ENV, None)
        else:
            os.environ[TEXTUAL_SETTINGS_PATH_ENV] = self._previous_settings_path
        if self._previous_local_developer is None:
            os.environ.pop(LOCAL_DEVELOPER_ENV, None)
        else:
            os.environ[LOCAL_DEVELOPER_ENV] = self._previous_local_developer
        self._settings_tmp.cleanup()

    def test_default_model_constant(self) -> None:
        self.assertEqual(DEFAULT_MISTRAL_MODEL, "mistral-small-latest")

    def test_claude_effort_options_match_api_supported_models(self) -> None:
        deep_efforts = ("low", "medium", "high", "xhigh", "max")
        self.assertEqual(reasoning_options_for_model(CLAUDE_FABLE_MODEL), deep_efforts)
        self.assertEqual(reasoning_options_for_model(CLAUDE_OPUS_MODEL), deep_efforts)
        self.assertEqual(reasoning_options_for_model(CLAUDE_SONNET_MODEL), deep_efforts)
        from exegesis_textual.services.model_settings import MODEL_CATALOG
        self.assertNotIn(CLAUDE_HAIKU_MODEL, MODEL_CATALOG)

    def test_settings_path_uses_test_override(self) -> None:
        self.assertEqual(textual_settings_path(), self._settings_path)

    def test_local_developer_settings_path_uses_codex_folder(self) -> None:
        os.environ.pop(TEXTUAL_SETTINGS_PATH_ENV, None)
        os.environ[LOCAL_DEVELOPER_ENV] = "1"

        settings_path = textual_settings_path(Path("/tmp/repo"))

        self.assertEqual(settings_path, Path("/tmp/repo/.codex/shell/settings.json"))

    def test_model_settings_persist_without_secrets(self) -> None:
        settings = ModelSettings(model=MISTRAL_MEDIUM_MODEL, reasoning_effort="none", settings_prompt_dismissed=True)

        save_model_settings(settings)

        raw = json.loads(self._settings_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["model"]["provider"], "mistral")
        self.assertEqual(raw["model"]["model"], MISTRAL_MEDIUM_MODEL)
        self.assertEqual(raw["model"]["reasoning_effort"], "none")
        self.assertEqual(raw["model"]["context_window_tokens"], CONTEXT_256K_TOKENS)
        self.assertTrue(raw["model"]["settings_prompt_dismissed"])
        self.assertNotIn("api", json.dumps(raw).casefold())
        self.assertEqual(load_model_settings(), settings)

    def test_multi_provider_model_settings_persist_without_secrets(self) -> None:
        settings = ModelSettings(
            provider=GOOGLE_PROVIDER,
            model=GOOGLE_GEMINI_HYDROGEN_MODEL,
            reasoning_effort="high",
            context_window_tokens=CONTEXT_1M_TOKENS,
            settings_prompt_dismissed=True,
        )

        save_model_settings(settings)

        raw = json.loads(self._settings_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["model"]["provider"], GOOGLE_PROVIDER)
        self.assertEqual(raw["model"]["model"], GOOGLE_GEMINI_HYDROGEN_MODEL)
        self.assertEqual(raw["model"]["reasoning_effort"], "high")
        self.assertEqual(raw["model"]["context_window_tokens"], CONTEXT_1M_TOKENS)
        self.assertNotIn("api", json.dumps(raw).casefold())
        self.assertEqual(load_model_settings(), settings)

    def test_local_openai_profile_persists_without_secrets(self) -> None:
        settings = ModelSettings(
            provider=LOCAL_OPENAI_PROVIDER,
            model="gemma-4-31b-it",
            reasoning_effort="medium",
            context_window_tokens=0,
            endpoint_url="localhost:1234",
            profiles={
                LOCAL_OPENAI_PROVIDER: ProviderModelProfile(
                    provider=LOCAL_OPENAI_PROVIDER,
                    model="gemma-4-31b-it",
                    reasoning_effort="medium",
                    context_window_tokens=0,
                    endpoint_url="localhost:1234",
                )
            },
        )

        save_model_settings(settings)

        raw = json.loads(self._settings_path.read_text(encoding="utf-8"))
        local_profile = raw["model"]["profiles"][LOCAL_OPENAI_PROVIDER]
        self.assertEqual(raw["model"]["provider"], LOCAL_OPENAI_PROVIDER)
        self.assertEqual(local_profile["model"], "gemma-4-31b-it")
        self.assertEqual(local_profile["endpoint_url"], "localhost:1234")
        self.assertEqual(local_profile["context_window_tokens"], 0)
        self.assertTrue(load_model_settings().local_endpoint_configured())
        self.assertEqual(normalize_local_openai_base_url("localhost:1234"), "http://localhost:1234/v1")
        self.assertEqual(normalize_local_openai_base_url("http://127.0.0.1:1234/v1"), "http://127.0.0.1:1234/v1")
        self.assertTrue(is_loopback_endpoint("http://127.0.0.1:1234"))
        self.assertFalse(is_loopback_endpoint("http://192.168.1.20:1234"))
        self.assertNotIn("api", json.dumps(raw).casefold())

    def test_retired_model_is_not_selectable(self) -> None:
        from exegesis_textual.services.model_settings import MODEL_CATALOG, normalize_model_settings
        self.assertNotIn(MISTRAL_LARGE_MODEL, MODEL_CATALOG)
        settings = normalize_model_settings({"provider": "mistral", "model": MISTRAL_LARGE_MODEL})
        self.assertEqual(settings.model, DEFAULT_MISTRAL_MODEL)

    def test_in_memory_credential_store_supports_ci(self) -> None:
        store = InMemoryCredentialStore()
        backend = MistralChatBackend(credential_store=store)

        self.assertFalse(backend.is_configured())
        backend.set_api_key(" test-key ")
        self.assertTrue(backend.is_configured())
        self.assertEqual(store.get_secret(MISTRAL_ACCOUNT), "test-key")
        backend.clear_api_key()
        self.assertFalse(backend.is_configured())

    def test_provider_keys_are_stored_per_provider_account(self) -> None:
        store = InMemoryCredentialStore()
        backend = MistralChatBackend(credential_store=store)
        settings = ModelSettings(provider=GOOGLE_PROVIDER, model=GOOGLE_GEMINI_HYDROGEN_MODEL, reasoning_effort="medium")
        backend.save_model_settings(settings)

        self.assertFalse(backend.has_api_key(GOOGLE_PROVIDER))
        backend.set_api_key(" google-key ", GOOGLE_PROVIDER)

        self.assertTrue(backend.has_api_key(GOOGLE_PROVIDER))
        self.assertEqual(store.get_secret(GOOGLE_ACCOUNT), "google-key")
        self.assertFalse(backend.has_api_key("mistral"))
        self.assertTrue(backend.is_configured())

    def test_local_openai_default_key_does_not_look_stored(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())

        self.assertFalse(backend.has_api_key(LOCAL_OPENAI_PROVIDER))
        self.assertEqual(backend._api_key(LOCAL_OPENAI_PROVIDER), "")

        backend.set_api_key(" real-local-key ", LOCAL_OPENAI_PROVIDER)

        self.assertTrue(backend.has_api_key(LOCAL_OPENAI_PROVIDER))
        self.assertEqual(backend._api_key(LOCAL_OPENAI_PROVIDER), "real-local-key")

    def test_local_openai_requires_loopback_endpoint_and_model_to_be_configured(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        backend.save_model_settings(ModelSettings(provider=LOCAL_OPENAI_PROVIDER, endpoint_url="http://127.0.0.1:1234"))

        self.assertFalse(backend.is_configured())

        backend.save_model_settings(
            ModelSettings(provider=LOCAL_OPENAI_PROVIDER, model="local-model", endpoint_url="http://192.168.1.20:1234")
        )

        self.assertFalse(backend.is_configured())

        backend.save_model_settings(
            ModelSettings(provider=LOCAL_OPENAI_PROVIDER, model="local-model", endpoint_url="http://127.0.0.1:1234")
        )

        self.assertTrue(backend.is_configured())

    def test_unavailable_credential_store_has_no_plaintext_fallback(self) -> None:
        backend = MistralChatBackend(credential_store=UnavailableCredentialStore("locked"))

        self.assertFalse(backend.is_configured())
        with self.assertRaises(CredentialStoreError):
            backend.set_api_key("secret")

    def test_keyring_store_uses_expected_service_and_account(self) -> None:
        class FakeKeyring:
            def __init__(self) -> None:
                self.calls: list[tuple[str, str, str | None]] = []
                self.secret = "stored"

            def get_password(self, service: str, account: str) -> str:
                self.calls.append(("get", service, account))
                return self.secret

            def set_password(self, service: str, account: str, secret: str) -> None:
                self.calls.append(("set", service, account))
                self.secret = secret

            def delete_password(self, service: str, account: str) -> None:
                self.calls.append(("delete", service, account))
                self.secret = ""

            def get_keyring(self):
                return self

        from exegesis_textual.services.credentials import KeyringCredentialStore

        fake = FakeKeyring()
        with patch.object(KeyringCredentialStore, "_keyring", return_value=fake):
            store = KeyringCredentialStore()
            self.assertEqual(store.get_secret(MISTRAL_ACCOUNT), "stored")
            store.set_secret(MISTRAL_ACCOUNT, "new-secret")
            store.delete_secret(MISTRAL_ACCOUNT)

        self.assertEqual(fake.calls[0], ("get", KEYRING_SERVICE, MISTRAL_ACCOUNT))
        self.assertEqual(fake.calls[1], ("set", KEYRING_SERVICE, MISTRAL_ACCOUNT))
        self.assertEqual(fake.calls[2], ("get", KEYRING_SERVICE, MISTRAL_ACCOUNT))
        self.assertEqual(fake.calls[3], ("delete", KEYRING_SERVICE, MISTRAL_ACCOUNT))

    def test_keyring_store_reports_fail_backend_as_unavailable(self) -> None:
        class FailBackend:
            pass

        FailBackend.__module__ = "keyring.backends.fail"

        from exegesis_textual.services.credentials import KeyringCredentialStore

        with patch("keyring.get_keyring", return_value=FailBackend()):
            status = KeyringCredentialStore().status()

        self.assertFalse(status.available)
        self.assertEqual(status.backend_name, "keyring.backends.fail.FailBackend")
        self.assertIn("no secure backend", status.error_message)

    def test_keyring_store_reports_plaintext_backend_as_unsupported(self) -> None:
        PlaintextKeyring = type("PlaintextKeyring", (), {"__module__": "keyrings.alt.file"})

        from exegesis_textual.services.credentials import KeyringCredentialStore

        with patch("keyring.get_keyring", return_value=PlaintextKeyring()):
            status = KeyringCredentialStore().status()

        self.assertFalse(status.available)
        self.assertEqual(status.backend_name, "keyrings.alt.file.PlaintextKeyring")
        self.assertIn("Plaintext fallback is disabled", status.error_message)

    def test_live_connection_test_uses_stream_and_selected_reasoning(self) -> None:
        from test_byok_sdk_contract import sdk_case
        result, calls = asyncio.run(sdk_case("mistral", model=MISTRAL_MEDIUM_MODEL, connection=True))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(calls[0]["model"], MISTRAL_MEDIUM_MODEL)
        self.assertEqual(calls[0]["reasoning_effort"], "high")
        self.assertTrue(calls[0]["stream"])
        self.assertEqual(calls[0]["max_tokens"], 2048)

    def test_live_connection_test_uses_unsaved_api_key_without_storing_it(self) -> None:
        store = InMemoryCredentialStore({MISTRAL_ACCOUNT: "stored-synthetic"})
        backend = MistralChatBackend(store)
        from unittest.mock import AsyncMock
        with patch.object(backend, "_connection_reply", new_callable=AsyncMock, return_value="OK") as reply:
            result = asyncio.run(backend.test_connection(ModelSettings(), "unsaved-synthetic"))
        self.assertTrue(result.ok)
        self.assertEqual(reply.call_args.args[1], "unsaved-synthetic")
        self.assertEqual(store.get_secret(MISTRAL_ACCOUNT), "stored-synthetic")

    def test_google_connection_test_posts_live_generate_content_request(self) -> None:
        from test_byok_sdk_contract import sdk_case
        result, calls = asyncio.run(sdk_case("google", connection=True))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("temperature", calls[0]["generationConfig"])
        self.assertNotIn("topP", calls[0]["generationConfig"])

    def test_google_connection_test_distinguishes_generation_quota_from_bad_configuration(self) -> None:
        from test_byok_sdk_contract import sdk_case
        result, calls = asyncio.run(sdk_case("google", connection=True, http_status=429))
        self.assertFalse(result.ok)
        self.assertIn("rate limit", result.message)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("key and model are configured", result.message)

    def test_claude_connection_test_uses_sdk_messages_stream(self) -> None:
        from test_byok_sdk_contract import sdk_case
        result, calls = asyncio.run(sdk_case("claude", model=CLAUDE_SONNET_MODEL, connection=True))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(calls[0]["model"], CLAUDE_SONNET_MODEL)
        self.assertEqual(calls[0]["thinking"]["type"], "adaptive")
        self.assertEqual(calls[0]["thinking"]["display"], "summarized")
        self.assertEqual(calls[0]["output_config"], {"effort": "high"})
        self.assertNotIn("temperature", calls[0])

    def test_openai_connection_rate_limit_uses_settings_error_copy(self) -> None:
        from test_byok_sdk_contract import sdk_case
        result, _ = asyncio.run(sdk_case("openai", connection=True, http_status=429))
        self.assertFalse(result.ok)
        self.assertIn("The provider rate limit was reached", result.message)
        self.assertNotIn("Reduce basket context", result.message)

    def test_google_stream_reply_uses_sdk_streaming(self) -> None:
        from test_byok_sdk_contract import sdk_case
        events, calls = asyncio.run(sdk_case("google", tool=True))
        self.assertEqual(events[-1].kind, "tool_call")
        self.assertEqual(events[-1].tool_call.tool_name, "show_context_status")
        self.assertEqual(events[-1].tool_call.arguments, {})
        self.assertTrue(events[-1].replay_content["_exegesis_native"])
        self.assertIn("tools", calls[0])

    def test_openai_stream_reply_uses_selected_provider_and_responses_api(self) -> None:
        from test_byok_sdk_contract import sdk_case
        events, calls = asyncio.run(sdk_case("openai", model="gpt-6.1-sol", effort="high"))
        self.assertEqual(events[-1].kind, "assistant_done")
        self.assertEqual(calls[0]["model"], "gpt-6.1-sol")
        self.assertEqual(calls[0]["reasoning"], {"effort": "high", "summary": "auto"})
        self.assertFalse(calls[0]["store"])
        self.assertIn("reasoning.encrypted_content", calls[0]["include"])

    def test_openai_stream_waits_for_completed_tool_call_arguments(self) -> None:
        from test_byok_sdk_contract import sdk_case
        events, calls = asyncio.run(sdk_case("openai", tool=True))
        self.assertEqual(events[-1].kind, "tool_call")
        self.assertEqual(events[-1].tool_call.tool_name, "show_context_status")
        self.assertEqual(events[-1].tool_call.arguments, {})
        self.assertTrue(events[-1].replay_content["_exegesis_native"])
        self.assertIn("tools", calls[0])

    def test_local_openai_stream_splits_reasoning_tags_from_answer_text(self) -> None:
        settings = ModelSettings(
            provider=LOCAL_OPENAI_PROVIDER,
            model="gemma-4-31b-it",
            reasoning_effort="medium",
            context_window_tokens=262_144,
            endpoint_url="http://127.0.0.1:1234",
            profiles={
                LOCAL_OPENAI_PROVIDER: ProviderModelProfile(
                    provider=LOCAL_OPENAI_PROVIDER,
                    model="gemma-4-31b-it",
                    reasoning_effort="medium",
                    context_window_tokens=262_144,
                    endpoint_url="http://127.0.0.1:1234",
                )
            },
        )
        save_model_settings(settings)
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        calls: list[dict[str, object]] = []
        clients: list[dict[str, object]] = []

        class FakeDelta:
            def __init__(self, content: str) -> None:
                self.content = content
                self.tool_calls = None

        class FakeChoice:
            def __init__(self, content: str) -> None:
                self.delta = FakeDelta(content)

        class FakeChunk:
            def __init__(self, content: str) -> None:
                self.choices = [FakeChoice(content)]

        class FakeChatStream:
            def __aiter__(self):
                self._chunks = iter(
                    [
                        FakeChunk("Answer before <thi"),
                        FakeChunk("nk>hidden thought</thi"),
                        FakeChunk("nk> final answer"),
                    ]
                )
                return self

            async def __anext__(self):
                try:
                    return next(self._chunks)
                except StopIteration:
                    raise StopAsyncIteration

        class FakeCompletions:
            async def create(self, **kwargs):
                calls.append(kwargs)
                return FakeChatStream()

        class FakeChat:
            def __init__(self) -> None:
                self.completions = FakeCompletions()

        class FakeAsyncOpenAI:
            def __init__(self, **kwargs):
                clients.append(kwargs)
                self.chat = FakeChat()

        async def collect() -> list[ChatEvent]:
            with patch.object(backend, "_load_system_prompt", return_value="system"), patch.object(
                __import__("openai"), "AsyncOpenAI", FakeAsyncOpenAI
            ):
                return [
                    event
                    async for event in backend.stream_reply(
                        "chat-main",
                        [ChatMessage("user", "Hello")],
                        self._context(),
                    )
                ]

        events = asyncio.run(collect())

        self.assertEqual([event.kind for event in events], ["assistant_delta", "reasoning_delta", "assistant_delta", "assistant_done"])
        self.assertEqual(events[0].text, "Answer before ")
        self.assertEqual(events[1].text, "hidden thought")
        self.assertEqual(events[2].text, " final answer")
        self.assertEqual(clients[0]["api_key"], "")
        self.assertEqual(clients[0]["base_url"], "http://127.0.0.1:1234/v1")
        self.assertEqual(calls[0]["model"], "gemma-4-31b-it")
        self.assertEqual(calls[0]["extra_body"], {"reasoning_effort": "medium"})

    def test_local_openai_requests_one_action_and_refuses_multiple_returned_calls(self) -> None:
        import httpx

        settings = ModelSettings(provider=LOCAL_OPENAI_PROVIDER, model="gemma-4-31b-it",
                                 endpoint_url="http://127.0.0.1:1234")
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        requests = []
        tools = tuple(spec for spec in provider_tool_specs() if spec.name in {"compact_chat", "save_transcript"})

        def respond(request):
            requests.append(json.loads(request.content))
            tool_calls = [
                {"index": index, "id": f"action-{index}", "type": "function",
                 "function": {"name": name, "arguments": "{}"}}
                for index, name in enumerate(("compact_chat", "save_transcript")[:len(requests)])
            ]
            chunk = {"id": "chat", "object": "chat.completion.chunk", "created": 1, "model": settings.model,
                     "choices": [{"index": 0, "delta": {"tool_calls": tool_calls}, "finish_reason": "tool_calls"}]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        async def collect():
            with patch("openai.DefaultAsyncHttpxClient",
                       side_effect=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond))):
                return [[event async for event in backend._stream_local_openai(
                    chat_slug="main", settings=settings, api_key="", system_prompt="",
                    messages=[{"role": "user", "content": "Compact this Notebook chat and keep the full transcript in the project."}],
                    tools=tools,
                )] for _ in range(2)]

        single, multiple = asyncio.run(collect())
        self.assertTrue(all(payload.get("parallel_tool_calls") is False for payload in requests))
        self.assertEqual([event.kind for event in single], ["tool_call"])
        self.assertEqual(single[0].tool_call.action_id, "compact_chat")
        self.assertEqual([event.kind for event in multiple], ["error"])
        self.assertIn("multiple actions", multiple[0].error)

    def test_claude_stream_reply_emits_tool_call_event(self) -> None:
        from test_byok_sdk_contract import sdk_case
        events, calls = asyncio.run(sdk_case("claude", tool=True))
        self.assertEqual(events[-1].kind, "tool_call")
        self.assertEqual(events[-1].tool_call.tool_name, "show_context_status")
        self.assertEqual(events[-1].tool_call.arguments, {})
        self.assertTrue(events[-1].replay_content["_exegesis_native"])
        self.assertIn("tools", calls[0])

    def test_live_connection_test_refuses_retired_model(self) -> None:
        backend = MistralChatBackend(InMemoryCredentialStore({MISTRAL_ACCOUNT: "synthetic"}))
        with patch.object(backend, "_get_client") as client:
            result = asyncio.run(backend.test_connection(ModelSettings(model=MISTRAL_LARGE_MODEL)))
        self.assertFalse(result.ok)
        self.assertIn("retired", result.message)
        client.assert_not_called()

    def test_live_connection_test_formats_provider_errors(self) -> None:
        from test_byok_sdk_contract import sdk_case
        result, _ = asyncio.run(sdk_case("mistral", connection=True, http_status=429))
        self.assertFalse(result.ok)
        self.assertIn("The provider rate limit was reached.", result.message)
        self.assertNotIn("Mistral", result.message)
        self.assertNotIn("body:", result.message)

    def test_live_connection_test_formats_auth_errors(self) -> None:
        class UnauthorizedChat:
            async def complete_async(self, **_kwargs):
                raise RuntimeError('Status 401 Body: {"detail":"Unauthorized"}')

        class UnauthorizedClient:
            chat = UnauthorizedChat()

        backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))

        async def test_connection():
            with patch.object(backend, "_get_client", return_value=UnauthorizedClient()):
                return await backend.test_connection(ModelSettings())

        result = asyncio.run(test_connection())

        self.assertFalse(result.ok)
        self.assertIn("The provider rejected this API key", result.message)
        self.assertNotIn("Mistral", result.message)
        self.assertNotIn("Status 401", result.message)
        self.assertNotIn('{"detail"', result.message)

    def test_connection_errors_are_provider_neutral_and_do_not_echo_provider_details(self) -> None:
        from exegesis_textual.workflow.provider_streams import ProviderReplyError

        backend = MistralChatBackend(InMemoryCredentialStore())
        scenarios = (
            (RuntimeError("401 invalid_api_key with raw-private-detail"), "rejected this API key"),
            (RuntimeError('400 INVALID_ARGUMENT {"reason":"API_KEY_INVALID","metadata":"raw-private-detail"}'), "rejected this API key"),
            (RuntimeError("429 insufficient_quota with raw-private-detail"), "billing limit"),
            (RuntimeError("429 rate_limit_exceeded with raw-private-detail"), "rate limit was reached"),
            (RuntimeError("400 context_length_exceeded with raw-private-detail"), "exceeded the context window"),
            (RuntimeError("404 model_not_found with raw-private-detail"), "rejected the selected model"),
            (ProviderReplyError("OpenAI did not complete a response with raw-private-detail"), "did not complete the connection test"),
            (RuntimeError("500 with raw-private-detail"), "Check the network"),
        )
        for error, guidance in scenarios:
            with self.subTest(guidance=guidance):
                messages = {backend._format_provider_error(error, provider=provider, for_connection=True)
                            for provider in ("openai", "mistral", "claude", "google", "local_openai")}
                self.assertEqual(len(messages), 1)
                message = messages.pop()
                self.assertIn(guidance, message)
                for detail in ("OpenAI", "Mistral", "Claude", "Google", "raw-private-detail"):
                    self.assertNotIn(detail, message)

    def test_small_and_medium_send_reasoning_effort(self) -> None:
        context = self._context()
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))
        save_model_settings(ModelSettings(model=MISTRAL_MEDIUM_MODEL, reasoning_effort="high"))
        client = _RecordingMistralClient([_fake_stream_event([{"type": "text", "text": "hello"}], finish_reason="stop")])

        async def collect() -> list[ChatEvent]:
            with patch.object(backend, "_load_system_prompt", return_value="system"), patch.object(
                backend, "_get_client", return_value=client
            ):
                return [
                    event
                    async for event in backend.stream_reply(
                        "chat-main",
                        [ChatMessage("user", "Hello")],
                        context,
                    )
                ]

        events = asyncio.run(collect())

        self.assertEqual(client.calls[0]["model"], MISTRAL_MEDIUM_MODEL)
        self.assertEqual(client.calls[0]["reasoning_effort"], "high")
        self.assertEqual([event.kind for event in events], ["assistant_delta", "assistant_done"])

    def test_retired_model_cannot_be_dispatched(self) -> None:
        backend = MistralChatBackend(InMemoryCredentialStore())
        with self.assertRaisesRegex(RuntimeError, "retired"):
            backend._validate_model_settings(ModelSettings(model=MISTRAL_LARGE_MODEL))

    def test_chat_mode_sends_registry_tools_to_mistral(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))
        client = _RecordingMistralClient([_fake_stream_event([{"type": "text", "text": "hello"}], finish_reason="stop")])
        tools = provider_tool_specs()

        async def collect() -> None:
            with patch.object(backend, "_load_system_prompt", return_value="system"), patch.object(
                backend, "_get_client", return_value=client
            ):
                async for _event in backend.stream_reply(
                    "chat-main",
                    [ChatMessage("user", "Search the project")],
                    self._context(),
                    tools=tools,
                ):
                    pass

        asyncio.run(collect())

        self.assertEqual(client.calls[0]["tool_choice"], "auto")
        self.assertFalse(client.calls[0]["parallel_tool_calls"])
        tool_names = [tool["function"]["name"] for tool in client.calls[0]["tools"]]
        self.assertIn("search_documents", tool_names)
        self.assertIn("add_document_to_basket", tool_names)

    def test_mistral_tool_call_is_emitted_as_tool_event(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))
        tool_call = {
            "id": "call-search",
            "type": "function",
            "function": {"name": "search_documents", "arguments": '{"query": "leadership"}'},
        }
        client = _RecordingMistralClient([_fake_stream_event(None, finish_reason="tool_calls", tool_calls=[tool_call])])

        async def collect() -> list[ChatEvent]:
            with patch.object(backend, "_load_system_prompt", return_value="system"), patch.object(
                backend, "_get_client", return_value=client
            ):
                return [
                    event
                    async for event in backend.stream_reply(
                        "chat-main",
                        [ChatMessage("user", "Find leadership")],
                        self._context(),
                        tools=provider_tool_specs(),
                    )
                ]

        events = asyncio.run(collect())

        self.assertEqual([event.kind for event in events], ["tool_call"])
        self.assertEqual(events[0].tool_call.tool_name, "search_documents")
        self.assertEqual(events[0].tool_call.arguments, {"query": "leadership"})

    def test_mistral_prose_modes_explicitly_disable_tools(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))
        client = _RecordingMistralClient([_fake_stream_event([{"type": "text", "text": "Hello."}], finish_reason="stop")])

        async def collect(mode: str) -> list[ChatEvent]:
            with patch.object(backend, "_load_system_prompt", return_value="system"), patch.object(
                backend, "_get_client", return_value=client,
            ):
                return [event async for event in backend.stream_reply(
                    "chat-main", [ChatMessage("user", "Write prose.")], self._context(),
                    request_mode=mode, tools=provider_tool_specs(),
                )]

        for mode in ("draft", "rewrite", "summary"):
            with self.subTest(mode=mode):
                events = asyncio.run(collect(mode))
                self.assertEqual([event.kind for event in events], ["assistant_delta", "assistant_done"])
                self.assertEqual(client.calls[-1]["tool_choice"], "none")
                self.assertNotIn("tools", client.calls[-1])

    def test_mistral_confirmed_draft_excludes_the_routing_exchange(self) -> None:
        from exegesis_textual.services.model_settings import MISTRAL_SMALL_MODEL

        backend = MistralChatBackend(InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))
        save_model_settings(ModelSettings(model=MISTRAL_SMALL_MODEL, reasoning_effort="high"))
        client = _RecordingMistralClient([_fake_stream_event("Proposed text.", finish_reason="stop")])
        instruction = ChatMessage("user", "Propose the abstract at the cursor.")
        tool_call = {
            "id": "Call12345",
            "type": "function",
            "function": {"name": "draft_into_document", "arguments": "{}"},
        }
        earlier_messages = [
            ChatMessage("user", "What should the abstract cover?"),
            ChatMessage("assistant", "The experiment and its outcome."),
        ]
        history = [
            *earlier_messages,
            instruction,
            ChatMessage("assistant", "", provider_content={"role": "assistant", "tool_calls": [tool_call]}),
            ChatMessage(
                "tool", "Local action details.",
                provider_content={
                    "role": "tool", "name": "draft_into_document", "tool_call_id": "Call12345",
                    "content": "Local action details.",
                },
                remote_content="The action was approved.",
            ),
        ]

        async def collect(mode: str, messages: list[ChatMessage]) -> list[ChatEvent]:
            with patch.object(backend, "_load_system_prompt", return_value="system"), patch.object(
                backend, "_get_client", return_value=client,
            ):
                return [
                    event async for event in backend.stream_reply(
                        "chat-main", messages, self._context(), request_mode=mode, tools=provider_tool_specs(),
                    )
                ]

        events = asyncio.run(collect("draft", [*history, ChatMessage("assistant", "", streaming=True)]))
        self.assertEqual([event.kind for event in events], ["assistant_delta", "assistant_done"])
        request = client.calls[-1]
        self.assertEqual(request["tool_choice"], "none")
        self.assertNotIn("tools", request)
        self.assertEqual(request["messages"][2:], [
            {"role": message.role, "content": message.content}
            for message in [*earlier_messages, instruction]
        ])

        asyncio.run(collect("rewrite", history))
        assistant, tool, user = client.calls[-1]["messages"][-3:]
        self.assertEqual(assistant["tool_calls"], [tool_call])
        self.assertEqual(tool["tool_call_id"], "Call12345")
        self.assertEqual(tool["content"], "The action was approved.")
        self.assertEqual(user, {"role": "user", "content": instruction.content})

        asyncio.run(collect("chat", history))
        self.assertEqual(client.calls[-1]["messages"][-1]["role"], "tool")
        asyncio.run(collect("draft", [*history, ChatMessage("user", "Use the updated instruction.")]))
        self.assertEqual(client.calls[-1]["messages"][-2]["role"], "tool")
        self.assertEqual(client.calls[-1]["messages"][-1]["content"], "Use the updated instruction.")
        self.assertEqual([message for message in history if message.role == "user"], [earlier_messages[0], instruction])

    def test_reasoning_chunks_are_emitted_separately_from_answer_text(self) -> None:
        from test_byok_sdk_contract import sdk_case
        events, _ = asyncio.run(sdk_case("mistral"))
        self.assertEqual([event.kind for event in events], ["reasoning_delta", "assistant_delta", "assistant_done"])
        content = events[-1].replay_content["_exegesis_native"]["content"]
        self.assertEqual(content[0]["signature"], "opaque-signature")
        self.assertTrue(content[0]["closed"])
        self.assertEqual(content[1]["text"], "OK")

    def test_build_messages_replays_full_mistral_reasoning_for_assistant_turns(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))
        replay = [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "visible"}]

        payload = backend._build_messages(
            "system",
            [ChatMessage("user", "Hello"), ChatMessage("assistant", "visible", provider_content=replay)],
            self._context(),
            "chat",
        )

        self.assertEqual(payload[-1]["role"], "assistant")
        self.assertEqual(payload[-1]["content"], replay)

    def test_provider_tool_replay_uses_flattened_tool_call_metadata(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))
        messages = [
            ChatMessage("user", "Find leadership"),
            ChatMessage(
                "assistant",
                "",
                provider_content={
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-search",
                            "type": "function",
                            "function": {"name": "search_documents", "arguments": '{"query": "leadership"}'},
                        }
                    ],
                },
            ),
            ChatMessage(
                "tool",
                "Completed: Search found.",
                provider_content={
                    "role": "tool",
                    "name": "search_documents",
                    "content": "Completed: Search found.",
                    "tool_call_id": "call-search",
                },
            ),
        ]
        payload = backend._build_messages("system", messages, self._context(), "chat")
        _system, conversation = backend._provider_system_and_messages("system", payload)

        local_messages = backend._local_openai_messages(payload)
        self.assertEqual(local_messages[-2]["tool_calls"][0]["id"], "call-search")
        self.assertEqual(local_messages[-2]["tool_calls"][0]["function"]["name"], "search_documents")
        self.assertEqual(local_messages[-1]["tool_call_id"], "call-search")

        claude_messages = backend._claude_messages(conversation)
        self.assertEqual(claude_messages[-2]["content"][0]["id"], "call-search")
        self.assertEqual(claude_messages[-2]["content"][0]["name"], "search_documents")
        self.assertEqual(claude_messages[-1]["content"][0]["tool_use_id"], "call-search")

        google_contents = backend._google_contents(conversation)
        self.assertEqual(google_contents[-2]["parts"][0]["functionCall"]["name"], "search_documents")
        self.assertEqual(google_contents[-1]["parts"][0]["functionResponse"]["name"], "search_documents")

        openai_input = backend._openai_responses_input(conversation)
        self.assertEqual(openai_input[-2]["call_id"], "call-search")
        self.assertEqual(openai_input[-2]["name"], "search_documents")
        self.assertEqual(openai_input[-1]["call_id"], "call-search")

    def test_mistral_reasoning_replay_is_normalized_for_next_turn(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))

        parsed = backend._parse_content(
            [
                {"type": "thinking", "thinking": "hidden reasoning"},
                {"type": "text", "text": "visible answer"},
            ]
        )

        self.assertEqual(parsed.reasoning, "hidden reasoning")
        self.assertEqual(parsed.text, "visible answer")
        self.assertEqual(
            parsed.replay_parts,
            (
                {"type": "thinking", "thinking": [{"type": "text", "text": "hidden reasoning"}]},
                {"type": "text", "text": "visible answer"},
            ),
        )

    def test_mistral_streamed_answer_text_replays_as_text_chunk(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))

        parsed = backend._parse_content("visible answer")

        self.assertEqual(parsed.reasoning, "")
        self.assertEqual(parsed.text, "visible answer")
        self.assertEqual(parsed.replay_parts, ({"type": "text", "text": "visible answer"},))

    def test_rate_limit_error_is_formatted_without_raw_provider_json(self) -> None:
        class RateLimitedChat:
            async def stream_async(self, **_kwargs):
                raise RuntimeError(
                    'status_code: 429 body: {"message":"rate limit exceeded","type":"rate_limit","retry_after":60}'
                )

        class RateLimitedClient:
            chat = RateLimitedChat()

        async def collect_errors() -> list[ChatEvent]:
            backend = MistralChatBackend(credential_store=InMemoryCredentialStore({MISTRAL_ACCOUNT: "key"}))
            with patch.object(backend, "_load_system_prompt", return_value="system"), patch.object(
                backend, "_get_client", return_value=RateLimitedClient()
            ):
                return [
                    event
                    async for event in backend.stream_reply(
                        "chat-main",
                        [ChatMessage("user", "Hello")],
                        self._context(),
                    )
                ]

        events = asyncio.run(collect_errors())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "error")
        self.assertIn("Mistral rate limit reached", events[0].error)
        self.assertIn("about 1 minute", events[0].error)
        self.assertNotIn("status_code", events[0].error)
        self.assertNotIn('{"message"', events[0].error)

    def test_non_rate_limit_provider_error_is_redacted(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        detail = RuntimeError('status_code: 500 body: {"api_key":"secret-key","prompt":"raw prompt text"}')
        for provider in ("openai", "mistral", "claude", "google", "local_openai"):
            with self.subTest(provider=provider):
                self.assertEqual(backend._format_provider_error(detail, provider=provider),
                                 "The response did not finish. Please try again.")

    def test_unexpected_notebook_stream_error_is_provider_neutral_and_redacted(self) -> None:
        from types import SimpleNamespace

        fail = Mock()
        host = SimpleNamespace(
            _backend_model_identity=Mock(return_value=("openai", "test-model")),
            _stream_backend_reply=Mock(side_effect=RuntimeError("private-transport-detail")),
            _fail_chat_stream=fail,
            call_later=Mock(),
        )
        slug = "qa-unexpected-stream"
        host._chats = {slug: SimpleNamespace(messages=[])}
        asyncio.run(WorkflowPane._stream_reply(host, slug, 1, "chat", None))
        host.call_later.assert_called_once_with(fail, slug, 1, "The response did not finish. Please try again.")

    def test_auth_provider_error_tells_user_to_replace_key_without_raw_json(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        error = backend._format_provider_error(RuntimeError('status_code: 401 body: {"detail":"Unauthorized"}'))

        self.assertIn("Mistral rejected this API key", error)
        self.assertNotIn("status_code", error)
        self.assertNotIn("Unauthorized", error)
        self.assertNotIn('{"detail"', error)

    def test_system_prompt_override_is_ignored_outside_local_developer_mode(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        with tempfile.TemporaryDirectory() as tmpdir:
            prompt_path = Path(tmpdir) / "prompt.md"
            prompt_path.write_text("Unsafe override prompt", encoding="utf-8")
            previous_prompt = os.environ.get("EXEGESIS_SYSTEM_PROMPT_PATH")
            os.environ["EXEGESIS_SYSTEM_PROMPT_PATH"] = str(prompt_path)
            os.environ.pop(LOCAL_DEVELOPER_ENV, None)
            try:
                self.assertEqual(backend._system_prompt_path(), DEFAULT_SYSTEM_PROMPT_PATH)
            finally:
                if previous_prompt is None:
                    os.environ.pop("EXEGESIS_SYSTEM_PROMPT_PATH", None)
                else:
                    os.environ["EXEGESIS_SYSTEM_PROMPT_PATH"] = previous_prompt

    def test_loads_system_prompt_from_file(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        with tempfile.TemporaryDirectory() as tmpdir:
            prompt_path = Path(tmpdir) / "prompt.md"
            prompt_path.write_text("System prompt", encoding="utf-8")
            previous_prompt = os.environ.get("EXEGESIS_SYSTEM_PROMPT_PATH")
            os.environ["EXEGESIS_SYSTEM_PROMPT_PATH"] = str(prompt_path)
            os.environ[LOCAL_DEVELOPER_ENV] = "1"
            try:
                self.assertEqual(backend._load_system_prompt(), "System prompt")
            finally:
                if previous_prompt is None:
                    os.environ.pop("EXEGESIS_SYSTEM_PROMPT_PATH", None)
                else:
                    os.environ["EXEGESIS_SYSTEM_PROMPT_PATH"] = previous_prompt

    def test_missing_prompt_file_raises_clear_error(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        previous_prompt = os.environ.get("EXEGESIS_SYSTEM_PROMPT_PATH")
        os.environ["EXEGESIS_SYSTEM_PROMPT_PATH"] = str(DEFAULT_SYSTEM_PROMPT_PATH.parent / "missing.md")
        os.environ[LOCAL_DEVELOPER_ENV] = "1"
        try:
            with self.assertRaisesRegex(RuntimeError, "System prompt is unavailable"):
                backend._load_system_prompt()
        finally:
            if previous_prompt is None:
                os.environ.pop("EXEGESIS_SYSTEM_PROMPT_PATH", None)
            else:
                os.environ["EXEGESIS_SYSTEM_PROMPT_PATH"] = previous_prompt

    def test_rewrite_messages_include_selected_text_and_scope_guard(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        context = ShellChatContext(
            project_name="Test Project",
            document_title="current_draft.md",
            document_type="draft",
            document_content="# Draft\n\nKeep this context.",
            confidentiality_mode="online",
            basket_context="",
            selected_text="Only this sentence should change.",
            selection_start=9,
            selection_end=42,
        )
        payload = backend._build_messages(
            "Base system prompt",
            [ChatMessage("user", "Make it sharper.")],
            context,
            "rewrite",
        )
        joined = "\n\n".join(str(message["content"]) for message in payload)
        self.assertIn("<selected_text>\nOnly this sentence should change.\n</selected_text>", joined)
        self.assertIn("Character range: 9-42", joined)
        self.assertIn("Do not rewrite or summarize the whole document", joined)

    def test_transcript_content_is_not_sent_as_current_document_context(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        context = ShellChatContext(
            project_name="Test Project",
            document_title="Transcript 1",
            document_type="transcript",
            document_content="Sensitive full transcript text should stay out.",
            confidentiality_mode="online",
            basket_context="",
            selected_text="Sensitive selected transcript text.",
        )
        payload = backend._build_messages("Base system prompt", [ChatMessage("user", "Summarize it.")], context, "chat")
        joined = "\n\n".join(str(message["content"]) for message in payload)
        self.assertNotIn("Sensitive full transcript text should stay out.", joined)
        self.assertNotIn("Sensitive selected transcript text.", joined)
        self.assertIn(
            "<current_document>\n"
            "[Transcript metadata only. The full transcript text is intentionally withheld because this is a "
            "non-confidential model mode. Do not claim to know, summarize, quote, analyze, or answer questions about "
            "the transcript content. Transcript excerpts and selections are also withheld. "
            "Anonymize and save derived text in a memo or summary before cloud use.]\n"
            "</current_document>",
            joined,
        )
        self.assertIn("Transcript context policy: full transcript text is not available", joined)
        self.assertIn("start the response by saying the full transcript is withheld in non-confidential mode", joined)
        self.assertIn("Do not ask how you can assist with the transcript", joined)
        self.assertIn("Ask how you can assist with the project", joined)
        self.assertNotIn("<current_document>\n(empty document)\n</current_document>", joined)
        draft = backend._build_messages("Base", [], replace(context, draft_insert_at=0), "draft")
        self.assertNotIn(context.document_content, draft[1]["content"])
        self.assertNotIn("<insertion_point />", draft[1]["content"])

    def test_draft_marks_the_cursor_without_altering_other_modes(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        document = "# Paper\n\n## Abstract\n\nExisting body."
        offset = document.index("Existing")
        context = ShellChatContext("Project", "Draft", "draft", document, "local-confidential", "", draft_insert_at=offset)
        draft = backend._build_messages("Base", [], context, "draft")[1]["content"]
        self.assertIn("## Abstract\n\n<insertion_point />Existing body.", draft)
        self.assertIn("- Abstract\n", draft)
        self.assertIn("preserve all text around it", draft)
        self.assertIn("Treat existing document text as context. Do not copy it into the insertion", draft)
        for mode in ("chat", "rewrite", "summary"):
            instruction = backend._build_messages("Base", [], context, mode)[1]["content"]
            self.assertIn(document, instruction)
            self.assertNotIn("<insertion_point />", instruction)

    def test_confidential_project_sends_transcript_content_as_current_document_context(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        context = ShellChatContext(
            project_name="Test Project",
            document_title="Transcript 1",
            document_type="transcript",
            document_content="Sensitive full transcript text can be used locally.",
            confidentiality_mode="local-confidential",
            basket_context="",
        )

        payload = backend._build_messages("Base system prompt", [ChatMessage("user", "Summarize it.")], context, "chat")
        joined = "\n\n".join(str(message["content"]) for message in payload)

        self.assertIn("Sensitive full transcript text can be used locally.", joined)
        self.assertNotIn("Transcript metadata only", joined)
        self.assertNotIn("full transcript text is intentionally withheld", joined)

    def test_notebook_prompt_labels_withheld_transcript_context(self) -> None:
        workflow = WorkflowPane(FakeBackend(configured=True))
        context = ShellChatContext(
            project_name="Test Project",
            document_title="Transcript 1",
            document_type="transcript",
            document_content="Sensitive full transcript text should stay out.",
            confidentiality_mode="online",
            basket_context="",
        )

        prompt = workflow._shell_context_prompt_text(context, "chat")

        self.assertNotIn("Sensitive full transcript text should stay out.", prompt)
        self.assertIn("Transcript metadata only", prompt)
        self.assertIn("Mode: chat", prompt)
        self.assertNotIn("Mistral", prompt)

    def test_notebook_fallback_prompt_text_matches_provider_context_message(self) -> None:
        workflow = WorkflowPane(FakeBackend(configured=True))
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        base = ShellChatContext(
            project_name="Test Project",
            document_title="Draft 1",
            document_type="draft",
            document_content="# Draft 1\n\n## Findings\n\nExisting body.",
            confidentiality_mode="online",
            basket_context="",
        )
        contexts = (
            base,
            replace(base, selected_text="Existing body.", selection_start=24, selection_end=38),
            replace(base, basket_context="Basket note."),
            replace(base, draft_insert_at=10),
            replace(base, document_type="transcript", selected_text="Sensitive line."),
        )
        for context in contexts:
            for mode in ("chat", "draft", "rewrite", "summary"):
                with self.subTest(mode=mode, context=context):
                    expected = backend._build_messages("Base", [], context, mode)[1]["content"]
                    self.assertEqual(workflow._shell_context_prompt_text(context, mode), expected)
        self.assertNotIn("<selected_text>", workflow._shell_context_prompt_text(base, "chat"))

    def test_workflow_panes_keep_separate_chat_state(self) -> None:
        first = WorkflowPane(FakeBackend(configured=True))
        second = WorkflowPane(FakeBackend(configured=True))

        first.active_chat.history_entries.append(HistoryTextEntry("user", "Only in the first pane"))
        first.active_chat.title = "Renamed in the first pane"

        self.assertIsNot(first.chats[PRIMARY_CHAT_SLUG], second.chats[PRIMARY_CHAT_SLUG])
        self.assertEqual(second.active_chat.history_entries, [])
        self.assertEqual(second.active_chat.title, "Main Chat")
        with self.assertRaises(TypeError):
            first.chats["chat-99"] = second.active_chat  # type: ignore[index]

    def test_build_messages_lists_available_document_sections_for_tool_targeting(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        context = ShellChatContext(
            project_name="Test Project",
            document_title="current_draft.md",
            document_type="draft",
            document_content="# Paper\n\n## Abstract\n\nExisting abstract.\n\n## Introduction\n\nIntro body.",
            confidentiality_mode="online",
            basket_context="",
        )

        payload = backend._build_messages("Base system prompt", [ChatMessage("user", "Write an abstract.")], context, "chat")
        joined = "\n\n".join(str(message["content"]) for message in payload)

        self.assertIn("Available document sections:", joined)
        self.assertIn("- Paper", joined)
        self.assertIn("- Abstract", joined)
        self.assertIn("- Introduction", joined)
        self.assertIn("set insert_after_heading", joined)
        self.assertIn("Leave insert_after_heading unset for the cursor or insertion point.", joined)
        self.assertIn("call the matching available tool", joined)
        self.assertIn("send an action request instead of returning the proposed text in chat", joined)
        self.assertGreater(joined.index("Notebook action inference"), joined.index("Mode: chat"))
        self.assertIn("Answer questions about content already supplied in the conversation, editor, or basket in chat.", joined)
        self.assertIn("use save_current_document to save the existing edits", joined)
        self.assertIn("write pending changes to disk", joined)
        self.assertIn("use rewrite_selection. Pass the user's requested edit as instruction.", joined)
        self.assertIn("Leave target_heading and section_heading unset for a selection.", joined)
        self.assertIn("use save_summary with the requested length", joined)
        self.assertIn("Use create_summary for a new, empty summary file.", joined)
        self.assertIn("transcript (create_transcript), or literature (create_literature)", joined)
        selection = replace(context, selected_text="Existing abstract.")
        selection_payload = backend._build_messages("Base system prompt", [ChatMessage("user", "Replace the highlighted text.")], selection, "chat")
        local_messages = backend._local_openai_messages(selection_payload)
        self.assertEqual([message["role"] for message in local_messages], ["system", "user"])
        self.assertIn("Base system prompt", local_messages[0]["content"])
        self.assertIn("<selected_text>\nExisting abstract.\n</selected_text>", local_messages[0]["content"])
        self.assertIn("The editor supplies the selection to the tool.", local_messages[0]["content"])
        basket = replace(context, basket_context="source_title=Note.md\ncontent:\nThe marker records the save check.")
        basket_payload = backend._build_messages("Base system prompt", [ChatMessage("user", "What does the note say?")], basket, "chat")
        local_system_prompt = backend._local_openai_messages(basket_payload)[0]["content"]
        self.assertIn("<basket>\nsource_title=Note.md\ncontent:\nThe marker records the save check.\n</basket>", local_system_prompt)
        self.assertIn("When asked about a basket item, answer directly from that content.", local_system_prompt)
        follow_up = backend._build_messages("Base system prompt", [], context, "chat", allow_tools=False)
        self.assertIn("Do not call a tool.", follow_up[1]["content"])
        self.assertNotIn("Notebook action inference", follow_up[1]["content"])

    def test_build_messages_routes_version_and_authorship_questions_to_document_history(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        question = ChatMessage("user", "Read the open file’s saved versions and tell me which model generated it.")
        prompt = backend._build_messages("Base", [question], self._context(), "chat")[1]["content"]

        self.assertRegex(prompt, r"saved versions, authorship, or which model produced.*use document_history")
        answer_prompt = backend._build_messages("Base", [question], self._context(), "chat", allow_tools=False)[1]["content"]
        self.assertNotIn("use document_history", answer_prompt)

    def _context(self) -> ShellChatContext:
        return ShellChatContext(
            project_name="Demo",
            document_title="current_draft.md",
            document_type="draft",
            document_content="Draft text.",
            confidentiality_mode="online",
            basket_context="",
        )


class _RecordingMistralStream:
    def __init__(self, events: list[object]) -> None:
        self._events = events
        self.response = Mock()
        self.response.aclose = Mock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def __aiter__(self):
        self._iter = iter(self._events)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


class _RecordingMistralChat:
    def __init__(self, events: list[object]) -> None:
        self._events = events
        self.calls: list[dict[str, object]] = []
        self.complete_calls: list[dict[str, object]] = []

    async def stream_async(self, **kwargs):
        self.calls.append(kwargs)
        return _RecordingMistralStream(self._events)

    async def complete_async(self, **kwargs):
        self.complete_calls.append(kwargs)
        return Mock()


class _RecordingMistralClient:
    def __init__(self, events: list[object]) -> None:
        self.chat = _RecordingMistralChat(events)

    @property
    def calls(self) -> list[dict[str, object]]:
        return self.chat.calls

    @property
    def complete_calls(self) -> list[dict[str, object]]:
        return self.chat.complete_calls


def _fake_stream_event(content: object, *, finish_reason: str | None = None, tool_calls: object | None = None):
    delta = Mock()
    delta.content = content
    delta.tool_calls = tool_calls
    choice = Mock()
    choice.delta = delta
    choice.finish_reason = finish_reason
    choice.message = None
    data = Mock()
    data.choices = [choice]
    event = Mock()
    event.data = data
    return event


class WorkflowPaneChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.enterContext(patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(root / "settings.json"),
            "EXEGESIS_TEXTUAL_PROJECTS_DIR": str(root / "projects"),
        }))

    def test_load_notebook_recovers_identical_duplicate_tabs_without_writing(self) -> None:
        from exegesis_engine.api.notebook_metadata import load_shared_notebook
        from exegesis_textual.services.notebook_state import encode

        row = {"slug": "chat-04", "title": "Chat 4", "messages": encode([ChatMessage("user", "Keep this history.")])}
        snapshot = {"version": 1, "active_slug": "chat-04", "chats": [row, dict(row)]}
        database = Mock()
        database.get_project_metadata.return_value = snapshot

        self.assertEqual(load_shared_notebook(database, prefer_confidential=True), {**snapshot, "chats": [row]})
        self.assertEqual(len(snapshot["chats"]), 2)
        database.set_project_metadata.assert_not_called()

        snapshot["chats"][1]["title"] = "A different chat"
        with self.assertRaisesRegex(ValueError, "Saved chat identities are invalid"):
            load_shared_notebook(database, prefer_confidential=True)
        database.set_project_metadata.assert_not_called()

    async def test_prose_generation_refuses_raw_or_structured_tool_calls(self) -> None:
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        context = ShellChatContext("QA", "draft.md", "draft", "# Abstract", "local-confidential", "")
        for mode in ("draft", "rewrite", "summary"):
            for response in (
                [ChatEvent(kind="assistant_delta", text="<|tool_"),
                 ChatEvent(kind="assistant_delta", text="call>call:draft_into_document{}<tool_call|>"),
                 ChatEvent(kind="assistant_done")],
                [ChatEvent(kind="tool_call")],
                [ChatEvent(kind="assistant_delta", text="Ordinary prose with `<tool_call>` markup."),
                 ChatEvent(kind="assistant_done")],
            ):
                async def stream(*args, **kwargs):
                    for event in response:
                        yield event

                with patch.object(backend, "_stream_reply_with_settings", stream):
                    events = [event async for event in backend.stream_reply("qa", [], context, request_mode=mode)]
                if len(response) == 2:
                    self.assertEqual([event.kind for event in events], ["assistant_delta", "assistant_done"])
                    self.assertEqual(events[0].text, response[0].text)
                else:
                    self.assertEqual([event.kind for event in events], ["error"])
                    self.assertIn("No changes were made", events[0].error)

    async def test_restored_local_replay_uses_the_same_provider_estimate_for_meter_and_guard(self) -> None:
        from exegesis_textual.services.notebook_state import encode
        from exegesis_textual.workflow.provider_streams import local_stream_replay

        settings = ModelSettings(provider=LOCAL_OPENAI_PROVIDER, model="synthetic-gemma",
                                 context_window_tokens=32_768, endpoint_url="http://127.0.0.1:8888/v1")
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        chunk = {"id": "synthetic", "choices": [{"delta": {"reasoning_content": "ARCHIVED " * 100}}]}
        replay = local_stream_replay(settings, [chunk] * 200, "Ready.")
        self.assertGreater(len(json.dumps(replay)), 4 * 32_768)
        messages = [ChatMessage("user", "Say ready."), ChatMessage("assistant", "Ready.", provider_content=replay),
                    ChatMessage("user", "Repeat.")]
        snapshot = {"version": 1, "chats": [{"slug": PRIMARY_CHAT_SLUG, "messages": encode(messages)}]}
        app = WorkflowTestApp(backend)
        sent = []

        async def local_stream(**kwargs):
            sent.append(backend._local_openai_chat_kwargs(
                settings, kwargs["messages"], kwargs["tools"], max_tokens=4096, stream=True))
            yield ChatEvent(kind="assistant_done")

        with patch.object(backend, "model_settings", return_value=settings), patch.object(
            backend, "_stream_local_openai", local_stream
        ):
            async with app.run_test() as pilot:
                workflow = app.query_one(WorkflowPane)
                await workflow.reset_for_project(snapshot)
                await pilot.pause()
                chat = workflow.active_chat
                self.assertEqual(chat.messages[1].provider_content, replay)
                context = workflow._shell_context()
                tools = provider_tool_specs()
                events = [event async for event in backend.stream_reply(chat.slug, chat.messages, context, tools=tools)]
                self.assertEqual(events[-1].kind, "assistant_done")
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0]["messages"][-2], {"role": "assistant", "content": "Ready."})
                self.assertIn("tools", sent[0])
                self.assertNotIn("ARCHIVED", str(sent[0]))
                wire_size = len(json.dumps(sent[0], ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                self.assertIn(f"~{(wire_size + 3) // 4:,} / 28,672 tokens", workflow.border_subtitle)
                chat.messages.append(ChatMessage("user", "actual input " * 10_000))
                workflow.refresh_context_meter()
                expected, limit = backend.estimate_context(chat.messages, context, "chat", tools)
                events = [event async for event in backend.stream_reply(chat.slug, chat.messages, context, tools=tools)]
                self.assertEqual(events[-1].kind, "error")
                self.assertIn(f"~{expected:,} / {limit:,} input tokens", events[-1].error)
                self.assertIn(f"~{expected:,} / {limit:,} tokens", workflow.border_subtitle)
                self.assertEqual(len(sent), 1)

    async def test_local_context_advisories_use_the_triggering_input_allowance(self) -> None:
        from exegesis_textual.workflow.workflow_pane import CompactionPromptCard

        prompt = ("Please explain these notes. " + "A neutral observation. " * 256).strip()
        cases = (
            ("early", "This chat is getting long. You can compact soon, start a new chat, or keep going."),
            ("provider_error", "This chat is getting long. You can compact soon, start a new chat, or keep going."),
            ("strong", "This chat is close to the context limit. You can compact now, start a new chat, or keep going."),
            ("full", "Estimated context is full. You may compact or start a new chat, but Exegesis will keep trying until the model refuses the request."),
        )
        for band, reason in cases:
            with self.subTest(band=band):
                settings = ModelSettings(provider=LOCAL_OPENAI_PROVIDER, model="synthetic-advisory",
                                         context_window_tokens=32_768, endpoint_url="http://127.0.0.1:8888/v1")
                backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
                app = WorkflowTestApp(backend)
                release = asyncio.Event()
                sent = []

                async def local_stream(**kwargs):
                    sent.append(kwargs)
                    await release.wait()
                    if band == "provider_error":
                        yield ChatEvent(kind="error", error="Context length exceeded.")
                    else:
                        yield ChatEvent(kind="assistant_delta", text="Ready.")
                        yield ChatEvent(kind="assistant_done")

                with patch.object(backend, "model_settings", side_effect=lambda: settings), patch.object(
                    backend, "_stream_local_openai", local_stream
                ):
                    async with app.run_test() as pilot:
                        workflow = app.query_one(WorkflowPane)
                        chat = workflow.active_chat
                        context = workflow._shell_context()
                        tools = provider_tool_specs()
                        messages = [ChatMessage("user", prompt)]
                        used, _ = backend.estimate_context(messages, context, "chat", tools)
                        fixed, _ = backend.estimate_context([], context, "chat", tools)
                        capacity = {"early": used * 5 // 4, "provider_error": used * 5 // 4, "strong": used * 20 // 19, "full": used - 1}[band]
                        settings = replace(settings, context_window_tokens=capacity + 4096)
                        self.assertEqual(backend.estimate_context(messages, context, "chat", tools), (used, capacity))
                        self.assertLess(fixed, capacity)
                        self.assertLess(used, settings.context_window_tokens)
                        composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                        composer.value = prompt
                        try:
                            workflow.send_active_message()
                            await pilot.pause()
                            entries = [entry for entry in chat.history_entries if isinstance(entry, HistoryCompactionPromptEntry)]
                            self.assertEqual(entries, [HistoryCompactionPromptEntry(used, capacity, reason)])
                            cards = list(workflow.query(CompactionPromptCard))
                            self.assertEqual(len(cards), 1)
                            self.assertIs(cards[0]._entry, entries[0])
                            usage = f"{used / capacity * 100:.0f}% context used (~{used:,} / {capacity:,} tokens)"
                            self.assertEqual(str(cards[0].query_one(".workflow-card-meta", Static).content), usage)
                            self.assertEqual(workflow.border_subtitle, usage)
                        finally:
                            release.set()
                        await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)
                        await pilot.pause()
                        self.assertFalse(chat.generating)
                        if band == "full":
                            self.assertGreater(used, capacity)
                            self.assertEqual(sent, [])
                            self.assertIn(f"~{used:,} / {capacity:,} input tokens (4,096 reserved for the response)", workflow._status_message)
                        elif band == "provider_error":
                            self.assertEqual(len(sent), 1)
                            entries = [entry for entry in chat.history_entries if isinstance(entry, HistoryCompactionPromptEntry)]
                            self.assertEqual(entries, [HistoryCompactionPromptEntry(
                                used, capacity, "The model reported that this chat is out of context. Compact to continue or start a new chat.")])
                            card = workflow.query_one(CompactionPromptCard)
                            self.assertIs(card._entry, entries[0])
                            self.assertEqual(str(card.query_one(".workflow-card-meta", Static).content), usage)
                            self.assertEqual(workflow.border_subtitle, usage)
                            self.assertEqual(chat.messages, messages)
                        else:
                            self.assertEqual(len(sent), 1)
                            self.assertEqual(chat.messages[-1].content, "Ready.")

    async def test_compaction_prompt_preserves_fallback_and_explicit_unknown_capacity(self) -> None:
        from exegesis_textual.workflow.workflow_pane import CompactionPromptCard

        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            workflow = app.query_one(WorkflowPane)
            with patch.object(workflow, "_context_window_tokens", return_value=16_384):
                workflow._show_compaction_prompt(workflow.active_chat, 12_288, "Fallback capacity.")
                await pilot.pause()
                card = workflow.query_one(CompactionPromptCard)
                self.assertEqual(card._entry.token_capacity, 16_384)
                self.assertEqual(str(card.query_one(".workflow-card-meta", Static).content),
                                 "75% context used (~12,288 / 16,384 tokens)")
                workflow._show_compaction_prompt(workflow.active_chat, 12_288, "Unknown capacity.", token_capacity=0)
                await pilot.pause()
                cards = list(workflow.query(CompactionPromptCard))
                self.assertEqual(len(cards), 1)
                self.assertEqual(cards[0]._entry.token_capacity, 0)
                self.assertEqual(str(cards[0].query_one(".workflow-card-meta", Static).content),
                                 "context used (~12,288 tokens / unknown limit)")

    async def test_notebook_bands_share_boxed_card_edges(self) -> None:
        from exegesis_textual.layout.styles import SHELL_CSS

        class StyledWorkflowTestApp(WorkflowTestApp):
            CSS = SHELL_CSS

        for width in (95, 150):
            with self.subTest(width=width):
                app = StyledWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test(size=(width, 38)) as pilot:
                    workflow = app.query_one(WorkflowPane)
                    workflow.active_chat.history_entries = [
                        HistoryTextEntry("user", "\n\n".join(["Filler to force a scrollbar."] * 35)),
                        HistoryReasoningEntry("Synthetic reasoning"),
                        HistoryStatusEntry("Synthetic error", error_title="Request Failed"),
                        HistorySearchEntry("synthetic", []),
                        HistoryActionResultEntry("search_documents", "Search", "failed", "Synthetic action failure"),
                    ]
                    workflow._render_chat(workflow.active_chat.slug)
                    await pilot.pause()
                    box = workflow.query_one(SearchResultsCard).region
                    bands = [workflow.query_one(".workflow-reasoning-card"), *workflow.query(".workflow-notebook-error")]
                    self.assertEqual(len(bands), 3)
                    self.assertEqual([(band.region.x, band.region.right) for band in bands],
                                     [(box.x, box.right)] * len(bands))
                    history = workflow._history_for_slug(workflow.active_chat.slug)
                    self.assertTrue(history.show_vertical_scrollbar)
                    left_gap = box.x - history.content_region.x
                    right_gap = history.vertical_scrollbar.region.x - box.right
                    self.assertGreater(left_gap, 0)
                    self.assertEqual(left_gap, right_gap)
                    entries = list(history.children)
                    self.assertTrue(all(second.region.y - first.region.bottom >= 1
                                        for first, second in zip(entries, entries[1:])))
                    self.assertEqual(bands[0].region.height, 3)
                    self.assertEqual(bands[1].region.height, 2)

    async def test_conflict_rename_missing_name_stays_editable_then_emits_corrected_payload(self) -> None:
        entry = HistoryActionRequestEntry("update_selected_project_item", "Update item", "Choose a different name.",
            payload={"document": "memos/source.md", "title": "occupied.md"}, input_name="duplicate_title",
            options=({"label": "Rename", "payload": {"duplicate_action": "rename"}},))
        class CardHost(App[None]):
            def __init__(self):
                super().__init__()
                self.confirmations = []
            def compose(self) -> ComposeResult:
                yield ActionRequestCard(entry)
            def on_action_request_card_confirm_requested(self, message):
                self.confirmations.append(message.entry)
        app = CardHost()
        async with app.run_test(size=(100, 30)) as pilot:
            field = app.query_one("#action-request-input", Input)
            await pilot.click(field)
            await pilot.press("space")
            await pilot.click("#action-request-option-0")
            await pilot.pause()
            card = app.query_one(ActionRequestCard)
            self.assertTrue(card._input_error)
            body = card.query_one(".workflow-card-body", Static).content
            self.assertEqual(body.plain, "Invalid Name\nEnter an alternate file name.")
            self.assertEqual(body.spans[0].style, f"bold {app.get_css_variables()['error']}")
            self.assertIs(app.focused, field)
            self.assertEqual(app.confirmations, [])
            await pilot.press(*"corrected.md")
            await pilot.pause()
            self.assertFalse(card._input_error)
            self.assertEqual(str(card.query_one(".workflow-card-body", Static).render()), entry.message)
            await pilot.click("#action-request-option-0")
            await pilot.pause()
            self.assertEqual(len(app.confirmations), 1)
            self.assertEqual(app.confirmations[0].payload, {**entry.payload, "duplicate_action": "rename", "duplicate_title": "corrected.md"})
            self.assertEqual(entry.payload, {"document": "memos/source.md", "title": "occupied.md"})

    async def test_project_conflict_validation_names_project_and_remains_correctable(self) -> None:
        entry = HistoryActionRequestEntry("rename_project", "Rename project", "QA Existing Project already exists.",
            payload={"name": "QA Existing Project"}, input_name="duplicate_name", input_placeholder="Alternate project name",
            options=({"label": "Rename", "payload": {"duplicate_action": "rename"}},))
        class CardHost(App[None]):
            def __init__(self):
                super().__init__()
                self.confirmations = []
            def compose(self) -> ComposeResult:
                yield ActionRequestCard(entry)
            def on_action_request_card_confirm_requested(self, message):
                self.confirmations.append(message.entry)
        app = CardHost()
        async with app.run_test(size=(100, 35)) as pilot:
            card = app.query_one(ActionRequestCard)
            field = card.query_one("#action-request-input", Input)
            for value in ("", " ", ""):
                field.value = value
                await pilot.pause(0.05)
                self.assertTrue(await pilot.click("#action-request-option-0"))
                for _ in range(20):
                    await pilot.pause(0.05)
                    if card._input_error and app.focused is field:
                        break
                body = card.query_one(".workflow-card-body", Static).content
                self.assertEqual(body.plain, "Invalid Name\nEnter an alternate project name.")
                self.assertEqual(body.spans[0].style, f"bold {app.get_css_variables()['error']}")
                self.assertIs(app.focused, field)
                self.assertTrue(card._input_error)
                self.assertEqual(app.confirmations, [])
            field.value = "QA Alternate Project"
            await pilot.pause(0.05)
            self.assertFalse(card._input_error)
            self.assertEqual(str(card.query_one(".workflow-card-body", Static).render()), entry.message)
            self.assertTrue(await pilot.click("#action-request-option-0"))
            await pilot.pause(0.05)
            self.assertEqual(len(app.confirmations), 1)
            self.assertEqual(app.confirmations[0].payload, {**entry.payload, "duplicate_action": "rename", "duplicate_name": "QA Alternate Project"})
            self.assertEqual(entry.payload, {"name": "QA Existing Project"})

    async def test_predefined_action_request_input_has_balanced_vertical_gaps(self) -> None:
        from exegesis_textual.layout.styles import SHELL_CSS
        entry = HistoryActionRequestEntry("update_selected_project_item", "Update item", "Choose a different name.",
            payload={"document": "memos/source.md", "title": "occupied.md"}, input_name="duplicate_title",
            input_placeholder="Alternate file name", options=tuple({"label": label, "payload": {}} for label in ("Replace", "Rename", "Cancel")))
        class CardHost(App[None]):
            CSS = SHELL_CSS
            def compose(self) -> ComposeResult:
                yield ActionRequestCard(entry)
        app = CardHost()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            card = app.query_one(ActionRequestCard)
            description = card.query_one(".workflow-card-body", Static)
            field = card.query_one("#action-request-input", Input)
            actions = card.query_one(".workflow-history-card-actions")
            self.assertFalse(list(card.query(".workflow-card-meta")))
            self.assertEqual(field.region.y - description.region.bottom, 1)
            self.assertEqual(actions.region.y - field.region.bottom, 1)
            self.assertEqual(field.styles.margin.bottom, 1)
            self.assertEqual(entry.payload, {"document": "memos/source.md", "title": "occupied.md"})

    def test_notebook_speaker_label_is_exegesis_without_changing_assistant_role(self) -> None:
        from exegesis_textual.workflow.workflow_pane import HistoryMarkdownEntry, _display_chat_role

        entry = HistoryTextEntry("assistant", "answer")
        card = HistoryMarkdownEntry(entry)
        self.assertEqual(card._role_label, "Exegesis:")
        self.assertEqual(entry.role, "assistant")
        self.assertEqual(_display_chat_role("assistant"), "Exegesis")
        self.assertEqual(_display_chat_role("user"), "User")
        self.assertEqual(_display_chat_role("system"), "System")

    async def test_missing_key_keeps_model_actions_clickable(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test() as pilot:
            await pilot.pause()
            send = app.query_one(f"#{WORKFLOW_SEND_ID}", Button)
            draft = app.query_one(f"#{WORKFLOW_DRAFT_ID}", Button)
            rewrite = app.query_one(f"#{WORKFLOW_REWRITE_SELECTION_ID}", Button)
            search = app.query_one(f"#{WORKFLOW_SEARCH_ID}", Button)
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            self.assertFalse(send.disabled)
            self.assertFalse(draft.disabled)
            self.assertFalse(rewrite.disabled)
            self.assertFalse(composer.disabled)
            self.assertFalse(search.disabled)

    async def test_send_streams_into_active_chat(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Say hello"
            workflow = app.query_one(WorkflowPane)
            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            transcript = workflow.active_chat.messages[-1].content
            self.assertEqual(transcript, "hello world")
            self.assertFalse(workflow.active_chat.generating)
            self.assertEqual(app._backend.last_mode, "chat")
            self.assertEqual(app._backend.last_context.document_type, "draft")
            rendered_text_entries = [
                (entry.role, entry.content) for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryTextEntry)
            ]
            self.assertEqual(rendered_text_entries[-2:], [("user", "Say hello"), ("assistant", "hello world")])

    async def test_composer_up_down_recalls_sent_message_history(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            workflow = app.query_one(WorkflowPane)

            composer.value = "First message"
            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            composer.value = "Second message"
            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()

            composer.value = "unsent draft"
            composer.focus()
            await pilot.press("up")
            self.assertEqual(composer.value, "Second message")
            await pilot.press("up")
            self.assertEqual(composer.value, "First message")
            await pilot.press("down")
            self.assertEqual(composer.value, "Second message")
            await pilot.press("down")
            self.assertEqual(composer.value, "unsent draft")

    async def test_composer_history_is_per_chat(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            workflow = app.query_one(WorkflowPane)

            composer.value = "Main chat message"
            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await workflow.new_chat()
            await pilot.pause()

            composer.value = "secondary draft"
            composer.focus()
            await pilot.press("up")

            self.assertEqual(composer.value, "secondary draft")

    async def test_send_shows_thinking_card_without_provider_reasoning_deltas(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Say hello"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()

            reasoning_entries = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryReasoningEntry)]
            self.assertEqual(len(reasoning_entries), 1)
            self.assertEqual(reasoning_entries[0].content, "")
            self.assertFalse(reasoning_entries[0].streaming)
            card_text = "\n".join(str(widget.render()) for widget in workflow.query_one(".workflow-reasoning-card").query(Static))
            self.assertIn("Thinking complete", card_text)
            self.assertIn("Click to reveal reasoning trace.", card_text)
            self.assertIn("No provider-exposed thinking text", workflow._rendered_history_text(workflow.active_chat))

    async def test_send_finalizes_when_backend_stream_omits_done_event(self) -> None:
        app = WorkflowTestApp(NoDoneBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Say hello"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            self.assertEqual(workflow.active_chat.messages[-1].content, "completed without explicit done")
            self.assertFalse(workflow.active_chat.generating)
            self.assertFalse(app.query_one(f"#{WORKFLOW_SEND_ID}", Button).disabled)
            self.assertFalse(app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).disabled)

    async def test_normal_chat_can_auto_run_read_only_search_tool(self) -> None:
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="search_documents",
            arguments={"query": "leadership"},
            raw_call_id="call-search",
        )
        backend = ToolCallBackend(tool_call, follow_up="I found matching context.")
        app = WorkflowActionDispatchTestApp(backend)

        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Search for the exact word leadership"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            self.assertEqual(app.dispatched_actions[0][0], "search_documents")
            self.assertEqual(app.dispatched_actions[0][1], {"query": "leadership", "exact_only": True})
            self.assertEqual(app.dispatched_actions[0][2], "model_tool")
            self.assertIsNotNone(backend.seen_tools[0])
            self.assertIsNone(backend.seen_tools[1])
            entries = workflow.active_chat.history_entries
            self.assertFalse(any(isinstance(entry, HistoryActionResultEntry) for entry in entries))
            self.assertTrue(any(isinstance(entry, HistorySearchEntry) for entry in entries))
            self.assertIn("I found matching context.", workflow.active_chat.messages[-1].content)
            transcript = workflow._rendered_history_text(workflow.active_chat)
            self.assertIn('### Search: "leadership"', transcript)
            self.assertNotIn("raw_provider", transcript)

    async def test_non_search_read_only_result_renders_without_later_user_refresh(self) -> None:
        from exegesis_textual.workflow.workflow_pane import ActionResultCard, HistoryTextEntry
        tool = ToolCallRequest(provider="mistral", tool_name="show_context_status", arguments={}, raw_call_id="call-context-status")
        class AfterInitialRenderBackend(ToolCallBackend):
            def __init__(self):
                super().__init__(tool, follow_up="Hidden provider acknowledgement.")
                self.entered, self.release = asyncio.Event(), asyncio.Event()

            async def stream_reply(self, *args, **kwargs):
                if self.calls == 0:
                    self.entered.set()
                    await self.release.wait()
                async for event in super().stream_reply(*args, **kwargs):
                    yield event

        backend = AfterInitialRenderBackend()
        app = WorkflowActionDispatchTestApp(backend)
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Show the current context status"
            workflow.send_active_message()
            await asyncio.wait_for(backend.entered.wait(), timeout=2)
            await pilot.pause()
            self.assertTrue(workflow._history_for_slug(workflow.active_chat.slug).children)
            self.assertFalse(list(workflow.query(ActionResultCard)))
            backend.release.set()
            for _ in range(100):
                await pilot.pause(0.01)
                if not workflow.active_chat.generating and list(workflow.query(ActionResultCard)):
                    break
            cards = list(workflow.query(ActionResultCard))
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]._entry.action_id, "show_context_status")
            self.assertEqual(cards[0]._entry.status, "completed")
            self.assertEqual([(row[0], row[2]) for row in app.dispatched_actions], [("show_context_status", "model_tool")])
            self.assertEqual(len(backend.seen_tools), 2)
            self.assertIsNone(backend.seen_tools[1])
            self.assertIn("Hidden provider acknowledgement.", workflow.active_chat.messages[-1].content)
            self.assertFalse(any(isinstance(entry, HistoryTextEntry) and entry.role == "assistant" and entry.visible for entry in workflow.active_chat.history_entries))

    async def test_tool_follow_up_reasoning_and_text_are_transcript_only(self) -> None:
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="search_documents",
            arguments={"query": "leadership"},
            raw_call_id="call-search",
        )
        app = WorkflowActionDispatchTestApp(ToolCallWithReasoningFollowUpBackend(tool_call))

        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Find leadership examples"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            history = workflow._history_for_slug(workflow.active_chat.slug)
            rendered_sources = [widget.source_entry for widget in history.children if hasattr(widget, "source_entry")]
            self.assertFalse(any(isinstance(entry, HistoryReasoningEntry) for entry in rendered_sources))
            self.assertFalse(
                any(
                    isinstance(entry, HistoryTextEntry)
                    and entry.role == "assistant"
                    and "Tool follow-up answer" in entry.content
                    for entry in rendered_sources
                )
            )
            transcript = workflow._rendered_history_text(workflow.active_chat)
            self.assertIn("### Reasoning Trace", transcript)
            self.assertIn("tool follow-up thinking", transcript)
            self.assertIn("**Exegesis:**\n\nTool follow-up answer.", transcript)

    async def test_proposal_tool_call_waits_for_confirmation_without_success_card(self) -> None:
        prompt = "Could the open document get a proposed abstract for my review?"
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="draft_into_document",
            arguments={"instruction": "Draft an abstract.", "insert_after_heading": "Abstract"},
            raw_call_id="call-draft",
        )
        app = WorkflowActionDispatchTestApp(ToolCallBackend(tool_call))

        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = prompt
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            self.assertEqual(app.dispatched_actions[-1][0], "draft_into_document")
            self.assertEqual(app.dispatched_actions[-1][2:], ("model_tool", False))
            requests = [
                entry
                for entry in workflow.active_chat.history_entries
                if isinstance(entry, HistoryActionRequestEntry)
            ]
            self.assertEqual([entry.action_id for entry in requests], ["draft_into_document"])
            self.assertFalse(any(isinstance(entry, HistoryActionResultEntry) for entry in workflow.active_chat.history_entries))
            visible_user_entries = [
                entry
                for entry in workflow.active_chat.history_entries
                if isinstance(entry, HistoryTextEntry) and entry.role == "user" and entry.visible
            ]
            self.assertEqual([entry.content for entry in visible_user_entries], [prompt])
            self.assertEqual(workflow.active_chat.command_history, [prompt])

    async def test_tool_call_discards_streamed_preamble_text_before_action(self) -> None:
        prompt = "Could the open document get a proposed abstract for my review?"
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="draft_into_document",
            arguments={"instruction": "Draft an abstract.", "insert_after_heading": "Abstract"},
            raw_call_id="call-draft",
        )
        app = WorkflowActionDispatchTestApp(ToolCallWithPreambleBackend(tool_call))

        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = prompt
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            self.assertEqual(app.dispatched_actions[-1][0], "draft_into_document")
            self.assertFalse(
                any(
                    "more detailed prompt" in message.content
                    for message in workflow.active_chat.messages
                    if message.role == "assistant"
                )
            )
            self.assertFalse(
                any(
                    isinstance(entry, HistoryTextEntry)
                    and entry.role == "assistant"
                    and "more detailed prompt" in entry.content
                    for entry in workflow.active_chat.history_entries
                )
            )
            visible_user_entries = [
                entry
                for entry in workflow.active_chat.history_entries
                if isinstance(entry, HistoryTextEntry) and entry.role == "user" and entry.visible
            ]
            self.assertEqual([entry.content for entry in visible_user_entries], [prompt])

    async def test_model_tool_uses_explicit_editor_and_rename_arguments(self) -> None:
        cases = (
            (
                'Please rename "Before.md" to "After.md" and move it into Drafts/Review.',
                "update_selected_project_item",
                {"document": "Before.md", "title": "Before.md", "folder": "Drafts/Review", "duplicate_title": "Other.md"},
                {"document": "Before.md", "title": "After.md", "folder": "Drafts/Review"},
            ),
            (
                'Move and rename "memos/review/Before.md" to "memos/Occupied.md".',
                "update_selected_project_item",
                {"document": "memos/Occupied.md", "title": "Before.md", "folder": "review", "duplicate_title": "Other.md"},
                {"document": "memos/review/Before.md", "title": "Occupied.md", "folder": ""},
            ),
            (
                "Could you put one original sentence at my cursor for review?",
                "draft_into_document",
                {"instruction": "An original sentence.", "insert_after_heading": "Introduction"},
                {"instruction": "Could you put one original sentence at my cursor for review?"},
            ),
            (
                "Could you propose replacing the highlighted sentence with one concise sentence?",
                "rewrite_selection",
                {"instruction": "A concise sentence.", "target_heading": "Introduction"},
                {"instruction": "Could you propose replacing the highlighted sentence with one concise sentence?"},
            ),
        )
        for prompt, action, arguments, expected in cases:
            with self.subTest(action=action):
                call = ToolCallRequest(provider="local-openai", tool_name=action, arguments=arguments)
                app = WorkflowActionDispatchTestApp(ToolCallWithPreambleBackend(call))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = prompt
                    app.query_one(WorkflowPane).send_active_message()
                    await pilot.pause()
                    self.assertEqual(app.dispatched_actions, [(action, expected, "model_tool", False)])

    async def test_tool_call_hides_streamed_preamble_while_dispatching(self) -> None:
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="search_documents",
            arguments={"query": "leadership"},
            raw_call_id="call-search",
        )
        app = SlowWorkflowActionDispatchTestApp(ToolCallWithPreambleBackend(tool_call))

        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Find leadership examples"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await asyncio.wait_for(app.dispatch_started.wait(), timeout=2)
            await pilot.pause()
            history = workflow._history_for_slug(workflow.active_chat.slug)
            rendered_sources = [widget.source_entry for widget in history.children if hasattr(widget, "source_entry")]

            self.assertFalse(
                any(
                    isinstance(entry, HistoryTextEntry)
                    and "more detailed prompt" in entry.content
                    for entry in rendered_sources
                )
            )
            self.assertFalse(any(isinstance(entry, HistoryReasoningEntry) for entry in rendered_sources))

            app.dispatch_release.set()
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(app.dispatched_actions[0][0], "search_documents")

    async def test_tool_call_preamble_stays_hidden_before_tool_arrives(self) -> None:
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="search_documents",
            arguments={"query": "leadership"},
            raw_call_id="call-search",
        )
        backend = DelayedToolCallWithPreambleBackend(tool_call)
        app = WorkflowActionDispatchTestApp(backend)

        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Find leadership examples"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await asyncio.wait_for(backend.preamble_sent.wait(), timeout=2)
            await pilot.pause()
            history = workflow._history_for_slug(workflow.active_chat.slug)
            rendered_sources = [widget.source_entry for widget in history.children if hasattr(widget, "source_entry")]

            self.assertFalse(
                any(
                    isinstance(entry, HistoryTextEntry)
                    and "more detailed prompt" in entry.content
                    for entry in rendered_sources
                )
            )

            backend.release_tool_call.set()
            for _ in range(12):
                await pilot.pause()
                if not workflow.active_chat.generating:
                    break
            self.assertEqual(app.dispatched_actions[0][0], "search_documents")

    async def test_follow_up_ignores_recursive_tool_call_from_provider(self) -> None:
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="search_documents",
            arguments={"query": "leadership"},
            raw_call_id="call-search",
        )
        app = WorkflowActionDispatchTestApp(ToolCallWithPreambleBackend(tool_call))

        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Find leadership examples"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            for _ in range(12):
                await pilot.pause()
                if not workflow.active_chat.generating:
                    break

            self.assertFalse(workflow.active_chat.generating)
            self.assertEqual([action[0] for action in app.dispatched_actions], ["search_documents"])
            self.assertEqual(
                sum(isinstance(entry, HistoryActionResultEntry) for entry in workflow.active_chat.history_entries),
                0,
            )
            self.assertEqual(
                sum(isinstance(entry, HistorySearchEntry) for entry in workflow.active_chat.history_entries),
                1,
            )
            history = workflow._history_for_slug(workflow.active_chat.slug)
            rendered_sources = [widget.source_entry for widget in history.children if hasattr(widget, "source_entry")]
            self.assertFalse(
                any(
                    isinstance(entry, HistoryTextEntry)
                    and "more detailed prompt" in entry.content
                    for entry in rendered_sources
                )
            )

    def test_action_result_card_uses_description_without_status_prefix(self) -> None:
        card = ActionResultCard(HistoryActionResultEntry("rename_project", "Rename project", "completed", "Renamed project."))
        widgets = list(card.compose())
        body = widgets[1]

        self.assertEqual(str(body.render()), "Renamed project.")
        self.assertTrue(body.has_class("workflow-action-result-body"))

    async def test_context_status_card_uses_two_labelled_lines_without_completion_prefix(self) -> None:
        data = {"context_available": "3.7% context used (~9,532 / 256,000 tokens)", "document_title": "chapter [draft].md", "document_type": "draft", "_raw": "internal-only"}
        message = "Context status: 3.7% context used (~9,532 / 256,000 tokens). Active document: chapter [draft].md."
        entry = HistoryActionResultEntry("show_context_status", "Show context status", "completed", message, dict(data))
        widgets = list(ActionResultCard(entry).compose())
        self.assertEqual(len(widgets), 2)
        expected = "Context Status: 3.7% context used (~9,532 / 256,000 tokens)\nActive Document: chapter [draft].md"
        self.assertEqual(str(widgets[1].content), expected)
        self.assertEqual(entry.data, data)
        self.assertEqual(entry.message, message)
        self.assertTrue(widgets[1].has_class("workflow-action-result-body"))
        class CardHost(App[None]):
            def compose(self) -> ComposeResult:
                yield ActionResultCard(entry)
        async with CardHost().run_test() as pilot:
            await pilot.pause()
            body = pilot.app.query_one(".workflow-action-result-body", Static)
            self.assertEqual(str(body.render()), expected)
            text = body.content
            self.assertEqual([(text.plain[span.start:span.end], span.style) for span in text.spans], [("Context Status: ", "bold"), ("Active Document: ", "bold")])

    def test_context_status_failures_keep_the_status_and_missing_fields_use_message(self) -> None:
        data = {"context_available": "0% context used", "document_title": "current_draft.md"}
        for status in ("refused", "failed", "pending_confirmation"):
            with self.subTest(status=status):
                entry = HistoryActionResultEntry("show_context_status", "Show context status", status, "Context unavailable.", data)
                widgets = list(ActionResultCard(entry).compose())
                self.assertEqual(str(widgets[1].render()), "Context unavailable.")
                self.assertEqual(str(widgets[0].render()), "Operation Failed" if status == "failed" else "Operation Denied" if status == "refused" else "Show context status")
        for incomplete in ({}, {"context_available": None, "document_title": "draft.md"}, {"context_available": "0%", "document_title": 123}):
            with self.subTest(data=incomplete):
                entry = HistoryActionResultEntry("show_context_status", "Show context status", "completed", "Context available.", incomplete)
                self.assertEqual(str(list(ActionResultCard(entry).compose())[1].content), "Context available.")

    def test_every_action_result_renders_only_summary_and_description_preserving_data(self) -> None:
        from copy import deepcopy
        from exegesis_textual.actions.registry import app_action_specs
        data = {"document_slug": "memo-internal-07", "location": "memos/nested/visible_memo.md",
                "project_name": "QA Project", "version_id": "version-01", "count": 0, "verified": False,
                "results": [{"document": "memos/source.md"}], "_raw": "internal-only", "nested": {"keep": True}}
        for spec in app_action_specs(include_local_developer=True):
            for status in ("completed", "refused", "failed", "pending_confirmation"):
                with self.subTest(action=spec.id, status=status):
                    entry = HistoryActionResultEntry(spec.id, spec.label, status, "Result.", deepcopy(data))
                    card = ActionResultCard(entry)
                    widgets = list(card.compose())
                    self.assertEqual(len(widgets), 2)
                    self.assertTrue(widgets[0].has_class("workflow-card-title"))
                    self.assertEqual(str(widgets[0].render()), "Operation Failed" if status == "failed" else "Operation Denied" if status == "refused" else spec.label)
                    expected = "Result."
                    rendered = str(widgets[1].content) if spec.id == "show_context_status" and status == "completed" else str(widgets[1].render())
                    self.assertEqual(rendered, expected)
                    self.assertTrue(widgets[1].has_class("workflow-action-result-body"))
                    self.assertFalse(any(widget.has_class("workflow-card-meta") for widget in widgets))
                    self.assertEqual(entry.data, data)
                    self.assertEqual(entry.status, status)
                    self.assertEqual(entry.message, "Result.")
        entry = HistoryActionResultEntry("open_document", "Open", "completed", "Opened.", {"document_slug": "memo-internal-07"})
        self.assertEqual(len(list(ActionResultCard(entry).compose())), 2)
        self.assertEqual(entry.data, {"document_slug": "memo-internal-07"})

    async def test_mounted_action_cards_omit_metadata_and_preserve_payloads(self) -> None:
        from copy import deepcopy
        data = {"project_name": "QA Project", "location": "memos/QA.md", "document_slug": "internal-id", "results": ["one"]}
        entries = [HistoryActionResultEntry("rename_project", "Rename project", status, "Result.", deepcopy(data))
                   for status in ("completed", "refused", "failed")]
        pending = HistoryActionRequestEntry("rename_project", "Rename project", "Please confirm the name.", payload={"name": "QA Project"})
        class CardHost(App[None]):
            def compose(self) -> ComposeResult:
                for entry in entries:
                    yield ActionResultCard(entry)
                yield ActionRequestCard(pending)
        app = CardHost()
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.pause(0.05)
            for card in app.query(ActionResultCard):
                self.assertFalse(list(card.query(".workflow-card-meta")))
                self.assertEqual(len(list(card.children)), 2)
                self.assertEqual(card._entry.data, data)
            self.assertEqual(len(list(app.query(ActionResultCard))), 3)
            self.assertFalse(list(app.query_one(ActionRequestCard).query(".workflow-card-meta")))
            self.assertFalse(app.query_one("#action-request-confirm", Button).disabled)
            self.assertFalse(app.query_one("#action-request-cancel", Button).disabled)
        self.assertTrue(all(entry.data == data for entry in entries))
        self.assertEqual(pending.payload, {"name": "QA Project"})

    async def test_memo_confirmation_shows_supplied_body_and_trash_target(self) -> None:
        entries = (
            HistoryActionRequestEntry(
                "create_memo", "New memo", "Exegesis will create Live Tools Continuation 1113.",
                payload={"title": "Live Tools Continuation 1113", "content": "This is a disposable QA memo."},
            ),
            HistoryActionRequestEntry(
                "move_document_to_trash", "Move document to trash", "Exegesis will move Live Tools Continuation 1113.md to the project trash.",
                payload={"document": "Live Tools Continuation 1113.md"},
            ),
        )
        class CardHost(App[None]):
            def compose(self) -> ComposeResult:
                for entry in entries:
                    yield ActionRequestCard(entry)
        async with CardHost().run_test(size=(100, 35)) as pilot:
            await pilot.pause()
            memo_card, trash_card = list(pilot.app.query(ActionRequestCard))
            memo_details = [str(widget.render()) for widget in memo_card.query(".workflow-card-body")]
            trash_details = [str(widget.render()) for widget in trash_card.query(".workflow-card-body")]
            self.assertEqual(memo_details, ["Exegesis will create Live Tools Continuation 1113.", "This is a disposable QA memo."])
            self.assertEqual(trash_details, ["Exegesis will move Live Tools Continuation 1113.md to the project trash."])

    async def test_project_rename_conflict_omits_redundant_name_but_keeps_target_and_controls(self) -> None:
        from copy import deepcopy
        payload = {"name": "QA Existing Project"}
        options = ({"label": "Rename", "payload": {"duplicate_action": "rename"}},
                   {"label": "Cancel", "payload": {"duplicate_action": "cancel"}})
        entry = HistoryActionRequestEntry("rename_project", "Rename project", "QA Existing Project already exists. Choose another name.",
            payload=deepcopy(payload), options=deepcopy(options), input_name="duplicate_name", input_placeholder="Alternate project name")
        initial = HistoryActionRequestEntry("rename_project", "Rename project", "Please confirm the project rename.", payload=dict(payload))
        self.assertEqual(initial.payload, payload)
        class CardHost(App[None]):
            def __init__(self):
                super().__init__()
                self.requests = []
            def compose(self) -> ComposeResult:
                yield ActionRequestCard(entry)
            def on_action_request_card_confirm_requested(self, message):
                self.requests.append(message.entry)
        app = CardHost()
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.pause(0.05)
            card = app.query_one(ActionRequestCard)
            self.assertFalse(list(card.query(".workflow-card-meta")))
            self.assertEqual(str(card.query_one(".workflow-card-body", Static).render()), entry.message)
            self.assertEqual([button.label.plain for button in card.query(Button)], ["Rename", "Cancel"])
            field = card.query_one("#action-request-input", Input)
            self.assertEqual(field.placeholder, "Alternate project name")
            field.value = "QA Alternate Project"
            self.assertTrue(await pilot.click("#action-request-option-0"))
            await pilot.pause(0.05)
            self.assertEqual(len(app.requests), 1)
            self.assertEqual(app.requests[0].payload, {**payload, "duplicate_action": "rename", "duplicate_name": "QA Alternate Project"})
            self.assertEqual(entry.payload, payload)
            self.assertEqual(entry.options, options)

    async def test_all_action_request_cards_omit_details_preserving_payloads_and_controls(self) -> None:
        from copy import deepcopy
        from exegesis_textual.actions.registry import app_action_specs
        payload = {"name": "QA Project", "document": "internal-document-id", "folder": "nested", "title": "QA.md",
                   "_raw": "internal-only", "note": None, "count": 0, "verified": False, "nested": {"keep": True}}
        options = ({"label": "Rename", "payload": {"duplicate_action": "rename"}}, {"label": "Cancel", "payload": {"duplicate_action": "cancel"}})
        entries = [HistoryActionRequestEntry(spec.id, spec.label, "Please review this request.", payload=deepcopy(payload),
                   options=deepcopy(options) if conflict else (), input_name="duplicate_title" if conflict else None,
                   input_placeholder="Alternate name") for spec in app_action_specs(include_local_developer=True) for conflict in (False, True)]
        class CardHost(App[None]):
            def compose(self) -> ComposeResult:
                for entry in entries:
                    yield ActionRequestCard(entry)
        app = CardHost()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause(0.05)
            cards = list(app.query(ActionRequestCard))
            self.assertEqual(len(cards), len(entries))
            for entry, card in zip(entries, cards):
                with self.subTest(action=entry.action_id, conflict=bool(entry.options)):
                    self.assertFalse(list(card.query(".workflow-card-meta")))
                    self.assertEqual(str(card.query_one(".workflow-card-title", Static).render()), entry.label)
                    self.assertEqual(str(card.query_one(".workflow-card-body", Static).render()), entry.message)
                    from exegesis_textual.workflow.status import action_confirmation_label
                    self.assertEqual([b.label.plain for b in card.query(Button)], ["Rename", "Cancel"] if entry.options else [action_confirmation_label(entry.action_id), "Cancel"])
                    for button in card.query(Button):
                        self.assertLessEqual(button.label.cell_length, button.content_region.width)
                    self.assertEqual(len(list(card.query(Input))), 1 if entry.options else 0)
                    self.assertEqual(entry.payload, payload)
                    self.assertEqual(entry.options, options if entry.input_name else ())

    def test_restore_result_keeps_internal_trash_reference_out_of_visible_summary(self) -> None:
        from exegesis_textual.workflow.workflow_pane import ActionResultCard, HistoryActionResultEntry
        entry = HistoryActionResultEntry("restore_trash_item", "Restore trash item", "completed", "Restore completed.", {"trash_slug": "trash-01"})
        self.assertEqual(len(list(ActionResultCard(entry).compose())), 2)
        self.assertEqual(entry.data, {"trash_slug": "trash-01"})

    def test_action_result_omits_details_without_changing_data(self) -> None:
        data = {"document": "memos/QA.md", "version_id": "MixedCASE-id", "count": 0, "verified": False}
        entry = HistoryActionResultEntry("update_selected_project_item", "Update item", "completed", "Updated.", data=dict(data))
        self.assertEqual(len(list(ActionResultCard(entry).compose())), 2)
        self.assertEqual(entry.data, data)

    async def test_confirm_required_tool_call_renders_action_request(self) -> None:
        native_turn = [
            {"type": "thinking", "thinking": "choose the requested tool", "signature": "opaque-signature"},
            {"type": "tool_use", "id": "call-basket", "name": "add_document_to_basket", "input": {}},
        ]
        tool_call = ToolCallRequest(
            provider="claude",
            tool_name="add_document_to_basket",
            arguments={},
            raw_call_id="call-basket",
            raw_provider_content={"_exegesis_replay": {"_exegesis_provider": "claude", "_exegesis_native": {"content": native_turn}}},
        )
        app = WorkflowActionDispatchTestApp(ToolCallBackend(tool_call))

        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Add this document to the basket"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            request_entries = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryActionRequestEntry)]
            self.assertEqual(len(request_entries), 1)
            self.assertEqual(request_entries[0].action_id, "add_document_to_basket")
            self.assertIsNotNone(workflow.query_one("#action-request-confirm", Button))

            await workflow.on_action_request_card_confirm_requested(ActionRequestCard.ConfirmRequested(ActionRequestCard(request_entries[0]), request_entries[0]))
            self.assertEqual(app.dispatched_actions[-1], ("add_document_to_basket", {}, "model_tool", True))
            self.assertTrue(any(isinstance(entry, HistoryActionResultEntry) for entry in workflow.active_chat.history_entries))
            from exegesis_textual.services.notebook_state import decode, encode
            backend = MistralChatBackend(InMemoryCredentialStore())
            conversation = decode(encode(workflow.active_chat.messages))
            conversation.append(ChatMessage("user", "What does the document say?"))
            payload = backend._claude_messages([{"role": m.role, "content": m.content, "provider_content": m.provider_content} for m in conversation])
            self.assertEqual(payload[-3:], [
                {"role": "assistant", "content": native_turn},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call-basket",
                    "content": "Completed: add_document_to_basket completed."}]},
                {"role": "user", "content": "What does the document say?"},
            ])

    async def test_refused_confirm_required_tool_call_renders_action_result(self) -> None:
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="add_document_to_basket",
            arguments={"document": "Transcript"},
            raw_call_id="call-transcript",
        )
        app = WorkflowActionDispatchTestApp(ToolCallBackend(tool_call))

        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Add the transcript to the basket"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            self.assertFalse(
                any(isinstance(entry, HistoryActionRequestEntry) for entry in workflow.active_chat.history_entries)
            )
            result_entries = [
                entry
                for entry in workflow.active_chat.history_entries
                if isinstance(entry, HistoryActionResultEntry)
            ]
            self.assertEqual(len(result_entries), 1)
            self.assertEqual(result_entries[0].action_id, "add_document_to_basket")
            self.assertEqual(result_entries[0].status, "refused")
            self.assertEqual(result_entries[0].message,
                "Transcripts and transcript excerpts require a confidential local model. "
                "Anonymize and save excerpts in a memo or summary first.")

    async def test_confirm_required_file_conflict_tool_call_renders_card_options(self) -> None:
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="update_selected_project_item",
            arguments={"document": "Data Memo 1", "title": "data_memo_1.md", "folder": "memos"},
            raw_call_id="call-update",
        )
        app = WorkflowActionDispatchTestApp(ToolCallBackend(tool_call))

        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Rename Data Memo 1"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            request_entries = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryActionRequestEntry)]
            self.assertEqual(len(request_entries), 1)
            self.assertEqual(request_entries[0].action_id, "update_selected_project_item")
            self.assertEqual([option["label"] for option in request_entries[0].options], ["Replace", "Rename", "Cancel"])
            self.assertEqual(request_entries[0].input_name, "duplicate_title")

            renamed_entry = replace(
                request_entries[0],
                payload={**request_entries[0].payload, "duplicate_action": "rename", "duplicate_title": "renamed_memo.md"},
            )
            await workflow.on_action_request_card_confirm_requested(ActionRequestCard.ConfirmRequested(ActionRequestCard(renamed_entry), renamed_entry))
            self.assertEqual(
                app.dispatched_actions[-1],
                (
                    "update_selected_project_item",
                    {
                        "document": "Data Memo 1",
                        "title": "data_memo_1.md",
                        "folder": "memos",
                        "duplicate_action": "rename",
                        "duplicate_title": "renamed_memo.md",
                    },
                    "model_tool",
                    True,
                ),
            )
            self.assertFalse(any(isinstance(entry, HistoryActionRequestEntry) for entry in workflow.active_chat.history_entries))
            self.assertTrue(any(isinstance(entry, HistoryActionResultEntry) for entry in workflow.active_chat.history_entries))

            dispatch_count = len(app.dispatched_actions)
            await workflow.on_action_request_card_confirm_requested(ActionRequestCard.ConfirmRequested(ActionRequestCard(renamed_entry), renamed_entry))
            self.assertEqual(len(app.dispatched_actions), dispatch_count)
            self.assertFalse(any(isinstance(entry, HistoryActionRequestEntry) for entry in workflow.active_chat.history_entries))

    async def test_system_only_tool_call_is_refused_without_dispatch(self) -> None:
        tool_call = ToolCallRequest(provider="mistral", tool_name="model_settings", arguments={}, raw_call_id="call-settings")
        app = WorkflowActionDispatchTestApp(ToolCallBackend(tool_call))

        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Open model settings"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            self.assertEqual(app.dispatched_actions, [])
            results = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryActionResultEntry)]
            self.assertEqual(results[-1].status, "refused")
            self.assertEqual(results[-1].message, "Please use the app controls to configure models and providers.")

    async def test_reasoning_trace_renders_separately_from_assistant_answer(self) -> None:
        app = WorkflowTestApp(ReasoningBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Explain your answer"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()

            entries = workflow.active_chat.history_entries
            self.assertTrue(any(isinstance(entry, HistoryReasoningEntry) for entry in entries))
            self.assertEqual(workflow.active_chat.messages[-1].content, "answer")
            self.assertEqual(
                workflow.active_chat.messages[-1].provider_content,
                [{"type": "thinking", "thinking": "reasoning "}, {"type": "text", "text": "answer"}],
            )
            card_text = "\n".join(str(widget.render()) for widget in workflow.query_one(".workflow-reasoning-card").query(Static))
            self.assertIn("Thinking complete", card_text)
            self.assertIn("Click to reveal reasoning trace.", card_text)
            transcript = workflow._rendered_history_text(workflow.active_chat)
            self.assertIn("### Reasoning Trace", transcript)
            self.assertIn("reasoning", transcript)
            self.assertIn("**Exegesis:**\n\nanswer", transcript)

    async def test_send_warns_immediately_when_active_transcript_is_withheld(self) -> None:
        app = WorkflowTranscriptTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "What can you do with this transcript?"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()

            rendered_entries = [
                entry
                for entry in workflow.active_chat.history_entries
                if isinstance(entry, (HistoryTextEntry, HistoryStatusEntry))
            ][-2:]
            self.assertEqual([type(entry) for entry in rendered_entries], [HistoryTextEntry, HistoryStatusEntry])
            self.assertEqual(rendered_entries[1].content, NON_CONFIDENTIAL_TRANSCRIPT_WARNING)
            self.assertIsNone(app._backend.last_context)

    async def test_transcript_history_is_denied_before_any_backend_or_dispatch(self) -> None:
        app = WorkflowTranscriptTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Please read the history of this transcript."
            counter = workflow._request_counter
            with patch.object(app._backend, "stream_reply", side_effect=AssertionError("History is withheld")) as stream, patch.object(app, "dispatch_app_action", create=True) as dispatch:
                workflow.send_active_message()
                for _ in range(40):
                    await pilot.pause(0.05)
                    visible = "\n".join(str(w.content) for w in workflow._history_for_slug(workflow.active_chat.slug).query(Static))
                    if "Operation Denied" in visible:
                        break
                stream.assert_not_called()
                dispatch.assert_not_called()
            self.assertIn("Operation Denied", visible)
            self.assertIn(NON_CONFIDENTIAL_TRANSCRIPT_WARNING.partition(": ")[2], visible)
            self.assertNotIn("Sensitive transcript text should stay withheld.", visible)
            self.assertEqual(workflow.active_chat.messages, [])
            self.assertEqual(workflow._request_counter, counter)
            self.assertFalse(workflow.active_chat.generating)

    async def test_search_prompt_while_transcript_open_does_not_trigger_withheld_warning(self) -> None:
        tool_call = ToolCallRequest(
            provider="mistral",
            tool_name="search_documents",
            arguments={"query": "leadership"},
            raw_call_id="call-search",
        )
        app = WorkflowTranscriptActionDispatchTestApp(ToolCallBackend(tool_call))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Find references to leadership"
            workflow = app.query_one(WorkflowPane)

            workflow.send_active_message()
            for _ in range(12):
                await pilot.pause()
                if not workflow.active_chat.generating:
                    break

            self.assertEqual(app.dispatched_actions[0][0], "search_documents")
            self.assertFalse(
                any(
                    isinstance(entry, HistoryStatusEntry)
                    and entry.content == NON_CONFIDENTIAL_TRANSCRIPT_WARNING
                    for entry in workflow.active_chat.history_entries
                )
            )
            self.assertTrue(any(isinstance(entry, HistorySearchEntry) for entry in workflow.active_chat.history_entries))

    async def test_notebook_display_order_is_chronological_with_latest_at_bottom(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            original_entries = list(workflow.active_chat.history_entries)
            try:
                workflow.active_chat.history_entries = [
                    HistoryTextEntry("user", "Older question"),
                    HistoryTextEntry("assistant", "Older answer"),
                    HistoryStatusEntry("Middle status"),
                    HistoryTextEntry("user", "Newest question"),
                    HistoryTextEntry("assistant", "Newest answer"),
                ]
                workflow._render_chat(workflow.active_chat.slug)
                await pilot.pause()

                history = workflow._history_for_slug(workflow.active_chat.slug)
                rendered = [widget for widget in history.children if hasattr(widget, "source_entry")]

                self.assertEqual(
                    [
                        (entry.role, entry.content) if isinstance(entry, HistoryTextEntry) else ("status", entry.content)
                        for entry in (widget.source_entry for widget in rendered)
                    ],
                    [
                        ("user", "Older question"),
                        ("assistant", "Older answer"),
                        ("status", "Middle status"),
                        ("user", "Newest question"),
                        ("assistant", "Newest answer"),
                    ],
                )
            finally:
                workflow.active_chat.history_entries = original_entries

    async def test_notebook_context_counter_tracks_editor_selection_and_clear(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(180, 60)) as pilot:
            await pilot.pause()
            pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
            editor = pane._editor_for_slug(pane.active_document.slug)
            text, dirty, basket = editor.text, set(app._dirty_document_slugs), list(app._engine_adapter.state.basket.items)
            self.assertTrue(await pilot.click(editor))
            await pilot.press("home")
            await pilot.pause()
            before = workflow._estimated_used_tokens(workflow.active_chat)
            await pilot.press(*(["shift+right"] * 20))
            await pilot.pause()
            self.assertEqual(editor.selected_text, text[:20])
            self.assertGreater(workflow._estimated_used_tokens(workflow.active_chat), before)
            self.assertEqual(workflow.active_chat.context_available, workflow._context_available_text(workflow.active_chat))
            self.assertEqual(workflow.border_subtitle, workflow.active_chat.context_available)
            self.assertIs(app.focused, editor)
            await pilot.press("home")
            await pilot.pause()
            self.assertEqual(editor.selected_text, "")
            self.assertEqual(workflow._estimated_used_tokens(workflow.active_chat), before)
            self.assertEqual(workflow.active_chat.context_available, workflow._context_available_text(workflow.active_chat))
            self.assertEqual(workflow.border_subtitle, workflow.active_chat.context_available)
            await pilot.press(*(["shift+right"] * 20))
            await pilot.pause()
            self.assertTrue(editor.selected_text)
            await pilot.press("ctrl+home")
            await pilot.pause()
            self.assertEqual(editor.cursor_location, (0, 0))
            self.assertEqual(editor.selected_text, "")
            self.assertEqual(workflow._estimated_used_tokens(workflow.active_chat), before)
            self.assertEqual(workflow.active_chat.context_available, workflow._context_available_text(workflow.active_chat))
            self.assertEqual(workflow.border_subtitle, workflow.active_chat.context_available)
            await pilot.press(*(["shift+right"] * 20))
            await pilot.pause()
            self.assertTrue(editor.selected_text)
            await pilot.press("ctrl+end")
            await pilot.pause()
            self.assertEqual(editor.cursor_location, editor.document.end)
            self.assertEqual(editor.selected_text, "")
            self.assertEqual(workflow._estimated_used_tokens(workflow.active_chat), before)
            self.assertEqual(workflow.active_chat.context_available, workflow._context_available_text(workflow.active_chat))
            self.assertEqual(workflow.border_subtitle, workflow.active_chat.context_available)
            self.assertEqual((editor.text, set(app._dirty_document_slugs), app._engine_adapter.state.basket.items), (text, dirty, basket))

    async def test_notebook_context_meter_ignores_inactive_and_unrelated_selection_events(self) -> None:
        from textual.document._document import Selection
        from textual.widgets import TextArea
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(180, 60)) as pilot:
            await pilot.pause()
            pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
            inactive = pane._editor_for_slug(pane.active_document.slug)
            await pane.open_document("project-demo-essay", focus=False)
            other = TextArea("Unrelated notes.", id="qa-unrelated-selection")
            await app.mount(other)
            await pilot.pause()
            workflow.refresh_context_meter()
            before = app.shell_chat_context(), workflow.active_chat.context_available
            with patch.object(app, "_refresh_notebook_context_meter") as refresh:
                inactive.selection = Selection((0, 0), (0, 3))
                other.selection = Selection((0, 0), (0, 3))
                await pilot.pause()
                refresh.assert_not_called()
            self.assertEqual((app.shell_chat_context(), workflow.active_chat.context_available), before)

    async def test_notebook_context_counter_uses_selected_model_window(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            self.assertIn("context used", workflow.border_subtitle or "")
            self.assertIn("/ 256,000 tokens", workflow.border_subtitle or "")
            self.assertNotIn("/ 128,000 tokens", workflow.border_subtitle or "")
            self.assertNotEqual(workflow.border_subtitle, "0% context used (~0 / 256,000 tokens)")

    async def test_notebook_context_counter_includes_current_document_and_basket(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            used_with_context = workflow._estimated_used_tokens(workflow.active_chat)

        class EmptyContextApp(WorkflowTestApp):
            def shell_chat_context(self) -> dict[str, str]:
                context = super().shell_chat_context()
                context["document_content"] = ""
                context["basket_context"] = ""
                return context

        empty_app = EmptyContextApp(FakeBackend(configured=True))
        async with empty_app.run_test() as pilot:
            await pilot.pause()
            empty_workflow = empty_app.query_one(WorkflowPane)
            used_without_context = empty_workflow._estimated_used_tokens(empty_workflow.active_chat)

        self.assertGreater(used_with_context, used_without_context)

    async def test_notebook_context_counter_refreshes_when_file_added_to_basket(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            before_text = workflow.active_chat.context_available
            before_tokens = workflow._estimated_used_tokens(workflow.active_chat)

            self.assertTrue(app._add_document_slug_to_basket("project-demo-essay"))
            await pilot.pause()

            after_tokens = workflow._estimated_used_tokens(workflow.active_chat)
            self.assertGreater(after_tokens, before_tokens)
            self.assertNotEqual(workflow.active_chat.context_available, before_text)
            self.assertEqual(workflow.border_subtitle, workflow.active_chat.context_available)

    async def test_uncompactable_fixed_context_blocks_send_without_compaction_loop(self) -> None:
        app = WorkflowHugeFixedContextApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Try to use too many basket files."

            workflow.send_active_message()
            await pilot.pause()

            self.assertIsNone(app._backend.last_mode)
            self.assertEqual(composer.value, "Try to use too many basket files.")
            rendered = workflow._rendered_history_text(workflow.active_chat)
            self.assertIn("Request Not Sent: Context Too Large\n\n~", rendered)
            self.assertNotIn("Fixed context:", rendered)
            self.assertIn("Compaction only reduces notebook chat history", rendered)
            self.assertNotIn("Compact to Continue", rendered)
            status_entries = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryStatusEntry)]
            self.assertEqual(len(status_entries), 1)
            self.assertIn("Compaction only reduces notebook chat history.\n\nPlease remove", status_entries[0].content)
            from exegesis_textual.workflow.workflow_pane import HistoryMarkdownEntry
            from rich.text import Text
            card = workflow.query_one(HistoryMarkdownEntry)
            text = card.query_one(".workflow-history-status-content", Static).content
            self.assertIsInstance(text, Text)
            self.assertEqual(text.plain, status_entries[0].content)
            self.assertTrue(any(span.start == 0 and span.end == len("Request Not Sent: Context Too Large") and span.style == f"bold {app.get_css_variables()['error']}" for span in text.spans))
            self.assertEqual(workflow.query_one("#workflow-status", Static).content.plain, "Context too large: reduce basket")
            self.assertIn("remove basket items", workflow._status_message)

    async def test_provider_rate_limit_renders_as_notebook_status_alert(self) -> None:
        app = WorkflowTestApp(RateLimitBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Try a rate-limited request"

            workflow.send_active_message()
            await pilot.pause()

            rendered = workflow._rendered_history_text(workflow.active_chat)
            self.assertIn("Mistral rate limit reached", rendered)
            self.assertIn("Try again in about 1 minute", rendered)
            self.assertNotIn("status_code", rendered)
            self.assertNotIn('{"message"', rendered)
            status_entries = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryStatusEntry)]
            self.assertTrue(any("Mistral rate limit reached" in entry.content for entry in status_entries))
            self.assertEqual(workflow._status_message.splitlines()[0], "Mistral rate limit reached.")

    async def test_draft_button_streams_draft_mode(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Draft a stronger opening"
            app.query_one(WorkflowPane).draft_into_document()
            await pilot.pause()
            self.assertEqual(app._backend.last_mode, "draft")
            self.assertIn("Seed context", app._backend.last_context.basket_context)

    async def test_chat_write_intent_without_the_shell_dispatcher_does_not_generate(self) -> None:
        # A draft read from Notebook text is reviewed on the shell's approval card; without the shell
        # there is no card, so nothing is generated (test_notebook_inferred_generation_approval covers the card).
        app = WorkflowDraftTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Write an abstract"

            app.query_one(WorkflowPane).send_active_message()
            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            self.assertIsNone(app._backend.last_mode)
            self.assertFalse(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))
            [result] = [entry for entry in app.query_one(WorkflowPane).active_chat.history_entries
                        if isinstance(entry, HistoryActionResultEntry)]
            self.assertEqual((result.action_id, result.status, result.message),
                             ("draft_into_document", "failed", "The shell action dispatcher is unavailable."))

    async def test_chat_cursor_proposal_dispatches_draft_at_cursor(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            pane = app.query_one(DocumentPane)
            original = pane.active_document.content
            pane.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}", TextArea).move_cursor((0, 2))
            composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "At my cursor in the open memo, I would like a proposal containing one new sentence. Let me review it first."

            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                workflow.send_active_message()
                await pilot.pause()
                await pilot.pause()
                # A draft read from Notebook text asks first; nothing is generated before Confirm.
                self.assertEqual([(call.args[0], call.kwargs["source"]) for call in dispatch.await_args_list],
                                 [("draft_into_document", "user_ui")])
            self.assertIsNone(app._backend.last_mode)
            workflow.query_one(ActionRequestCard).query_one("#action-request-confirm", Button).press()
            for _ in range(5):
                await pilot.pause()

            self.assertEqual(app._backend.last_mode, "draft")
            self.assertEqual(app._backend.last_context.draft_insert_at, 2)
            self.assertEqual(pane.active_document.content, original)
            self.assertTrue(pane.has_pending_preview(CURRENT_DRAFT_SLUG))

    async def test_native_cursor_draft_reuses_the_original_notebook_instruction(self) -> None:
        prompt = "The notes need a fresh abstract at the current cursor. Could I review it first?"
        backend = ToolCallBackend(
            ToolCallRequest("mistral", "draft_into_document", {"instruction": prompt}),
            follow_up="Proposed abstract.",
        )
        app = ShellWorkflowTestApp(backend)
        async with app.run_test(size=(130, 46)) as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = prompt
            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()

            self.assertEqual(backend.calls, 1)
            workflow.query_one("#action-request-confirm", Button).press()
            await pilot.pause()
            await pilot.pause()
            self.assertEqual(backend.calls, 2)
            self.assertEqual(backend.last_mode, "draft")
            self.assertTrue(backend.seen_tools[0])
            self.assertIsNone(backend.seen_tools[1])
            instructions = [message.content for message in workflow.active_chat.messages if message.role == "user"]
            self.assertEqual(instructions, [prompt])

    async def test_chat_selection_edit_intent_routes_to_rewrite_mode(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Make the selected abstract shorter while keeping its meaning."
                pane = app.query_one(DocumentPane)
                pane.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}", TextArea).selection = Selection((0, 0), (0, 5))

                workflow = app.query_one(WorkflowPane)
                with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                    workflow.send_active_message()
                    await pilot.pause()
                    await pilot.pause()
                    await pilot.pause()
                    # A rewrite read from Notebook text asks first; nothing is generated before Confirm.
                    self.assertEqual([(call.args[0], call.kwargs["source"]) for call in dispatch.await_args_list],
                                     [("rewrite_selection", "user_ui")])
                self.assertIsNone(app._backend.last_mode)
                workflow.query_one(ActionRequestCard).query_one("#action-request-confirm", Button).press()
                for _ in range(5):
                    await pilot.pause()

                self.assertEqual(app._backend.last_mode, "rewrite")
                self.assertIsNotNone(app._backend.last_context)
                self.assertEqual(app._backend.last_context.selected_text, DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content[:5])
                self.assertEqual(app._backend.last_context.selection_start, 0)
                self.assertEqual(app._backend.last_context.selection_end, 5)
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_general_writing_question_stays_chat_mode(self) -> None:
        app = WorkflowDraftTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "How should I write an abstract?"

            app.query_one(WorkflowPane).send_active_message()
            await pilot.pause()
            await pilot.pause()

            self.assertEqual(app._backend.last_mode, "chat")

    async def test_writing_pending_edits_to_disk_stays_chat_mode(self) -> None:
        app = WorkflowDraftTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Please write the pending changes in the current Opus Lifecycle QA memo to disk at its existing location."

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()

            self.assertEqual(app._backend.last_mode, "chat")
            self.assertFalse(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))

    async def test_adding_selected_text_from_draft_to_basket_uses_the_notebook_tool(self) -> None:
        tool_call = ToolCallRequest(
            provider="claude",
            tool_name="add_excerpt_to_basket",
            arguments={},
            raw_call_id="call-draft-excerpt",
        )
        backend = ToolCallBackend(tool_call)
        app = ShellWorkflowTestApp(backend)
        async with app.run_test() as pilot:
            content = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
            excerpt = content.splitlines()[0].removeprefix("# ").strip()
            start = content.index(excerpt)
            pane = app.query_one(DocumentPane)
            await pane.open_document_with_selection(CURRENT_DRAFT_SLUG, (start, start + len(excerpt)), focus=False)
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = (
                "Please add only the highlighted marker from the open creek draft as a source excerpt for this chat. "
                "Show me the app’s confirmation with the exact selection."
            )

            workflow.send_active_message()
            await pilot.pause()
            await pilot.pause()

            self.assertEqual(backend.last_mode, "chat")
            self.assertFalse(pane.has_pending_preview(CURRENT_DRAFT_SLUG))
            [request] = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryActionRequestEntry)]
            self.assertEqual(request.action_id, "add_excerpt_to_basket")
            self.assertFalse(app._engine_adapter.state.basket.items)

            await workflow.on_action_request_card_confirm_requested(
                ActionRequestCard.ConfirmRequested(ActionRequestCard(request), request)
            )
            [item] = app._engine_adapter.state.basket.items
            self.assertEqual(item.item_type, "excerpt")
            self.assertEqual(item.payload["source_document_slug"], CURRENT_DRAFT_SLUG)
            self.assertEqual(item.payload["selected_text"], excerpt)
            self.assertEqual(
                workflow._infer_chat_model_action("Add just the selected marker text from the current draft to my basket as an excerpt."),
                ("chat", None),
            )
            self.assertEqual(
                workflow._infer_chat_model_action("Add a paragraph to the draft using notes I added to my basket."),
                ("draft", None),
            )
            self.assertEqual(
                workflow._infer_chat_model_action("Add a paragraph to the draft using the selected marker as a source excerpt."),
                ("draft", None),
            )

    def test_explicit_editor_proposal_intents(self) -> None:
        self.assertTrue(WorkflowPane._prompt_requests_active_document_draft(
            "Could you propose inserting one original sentence at my current insertion point?"
        ))
        self.assertTrue(WorkflowPane._prompt_requests_selection_rewrite(
            "For the text I highlighted, could I see only its main point as a document change proposal?"
        ))
        self.assertFalse(WorkflowPane._prompt_requests_selection_rewrite(
            "Could you explain the main point of the text I highlighted?"
        ))

    async def test_search_result_click_reselects_each_matching_document_range(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            current_text = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
            notebook_text = DOCUMENT_FIXTURES["project-notebook"].content
            current_query = next(
                phrase
                for phrase in ("current", "draft", "paper", "abstract")
                if phrase.casefold() in current_text.casefold()
            )
            notebook_query = next(
                phrase
                for phrase in ("search results", "source context", "generated text", "interview")
                if phrase.casefold() in notebook_text.casefold()
            )
            current_start = current_text.casefold().find(current_query)
            notebook_start = notebook_text.casefold().find(notebook_query)
            self.assertGreaterEqual(current_start, 0)
            self.assertGreaterEqual(notebook_start, 0)

            for slug, title, query, start in (
                (CURRENT_DRAFT_SLUG, "current_draft.md", current_query, current_start),
                ("project-notebook", "Data Memo 1", notebook_query, notebook_start),
                (CURRENT_DRAFT_SLUG, "current_draft.md", current_query, current_start),
            ):
                await app.on_workflow_pane_search_result_selected(
                    WorkflowPane.SearchResultSelected(
                        app.query_one(WorkflowPane),
                        slug,
                        title,
                        (start, start + len(query)),
                    )
                )
                await pilot.pause()
                await pilot.pause()
                document_pane = app.query_one(DocumentPane)
                self.assertEqual(document_pane.active_document.slug, slug)
                self.assertEqual(document_pane.selected_text.casefold(), query)

    async def test_search_button_adds_search_history_entry(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=False))
        app.shell_search_documents = lambda query: [
            {
                "document_slug": CURRENT_DRAFT_SLUG,
                "title": "current_draft.md",
                "document_type": "draft",
                "snippet": f"Result for {query}",
                "token_count": 12,
                "location": "current_draft.md",
                "match_range": (0, len(query)),
            }
        ]
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "anchor"
            app.query_one(WorkflowPane).search_documents()
            await pilot.pause()
            self.assertIsInstance(app.query_one(WorkflowPane).active_chat.history_entries[-1], HistorySearchEntry)
            self.assertFalse(app.query_one("#workflow-send", Button).disabled)
            self.assertFalse(app.query_one("#workflow-search", Button).disabled)
            self.assertEqual(app.query_one("#workflow-close-chat", Button).label.plain, "Close chat")

    async def test_failed_local_search_restores_composer_controls(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test() as pilot:
            workflow = app.query_one(WorkflowPane)
            app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "anchor"
            with patch.object(workflow, "_search_documents", side_effect=RuntimeError("Synthetic local fault")):
                workflow.search_documents()
                await pilot.pause()
            self.assertFalse(workflow.active_chat.generating)
            self.assertFalse(app.query_one("#workflow-send", Button).disabled)
            self.assertFalse(app.query_one("#workflow-search", Button).disabled)
            self.assertEqual(app.query_one("#workflow-close-chat", Button).label.plain, "Close chat")

    async def test_shell_search_documents_returns_all_document_matches_with_snippets(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                pane = app.query_one(DocumentPane)
                await pane.open_document(CURRENT_DRAFT_SLUG, focus=False)
                pane._editor_for_slug(CURRENT_DRAFT_SLUG).load_text("alpha one\nbeta\nalpha two\nalpha three\n")
                await pilot.pause()
                self.assertIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)
                self.assertTrue(app._save_dirty_documents({CURRENT_DRAFT_SLUG}))
                result = next(
                    item
                    for item in await QualShellApp.shell_search_documents(app, "alpha")
                    if item["document_slug"] == CURRENT_DRAFT_SLUG
                )

                self.assertIsNone(result["match_range"])
                self.assertTrue(result["source_version_id"])
                self.assertTrue(result["result_fingerprint"])
                self.assertEqual([match["match_range"] for match in result["matches"]], [(0, 5), (15, 20), (25, 30)])
                self.assertTrue(result["snippet"])
                self.assertTrue(all(match["snippet"] for match in result["matches"]))
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_search_result_arrows_select_previous_and_next_match_instances(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=False))
        search_entry = HistorySearchEntry(
            query="alpha",
            results=[
                SearchResultItem(
                    document_slug=CURRENT_DRAFT_SLUG,
                    title="current_draft.md",
                    document_type="draft",
                    snippet="alpha one",
                    token_count=12,
                    location="current_draft.md",
                    match_range=(0, 5),
                    matches=(
                        SearchResultMatch("alpha one", (0, 5)),
                        SearchResultMatch("alpha two", (15, 20)),
                        SearchResultMatch("alpha three", (25, 30)),
                    ),
                ),
                SearchResultItem(
                    document_slug="project-notebook",
                    title="Data Memo 1",
                    document_type="memo",
                    snippet="memo alpha",
                    token_count=8,
                    location="memos/data_memo_1.md",
                    match_range=(2, 7),
                    matches=(SearchResultMatch("memo alpha", (2, 7)),),
                )
            ],
        )
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            workflow.chats[PRIMARY_CHAT_SLUG].history_entries.append(search_entry)
            workflow._render_chat(PRIMARY_CHAT_SLUG)
            await pilot.pause()

            app.query_one("#search-result-next-1", Static).card.select_result(0, "next")
            await pilot.pause()
            message = app.messages[-1]
            self.assertIsInstance(message, WorkflowPane.SearchResultSelected)
            self.assertEqual(message.match_range, (15, 20))
            self.assertEqual(str(app.query_one("#search-result-snippet-1", Static).render()), "alpha two")
            self.assertEqual(str(app.query_one("#search-result-count-1", Static).render()), "2/3")

            app.query_one("#search-result-prev-1", Static).card.select_result(0, "prev")
            await pilot.pause()
            message = app.messages[-1]
            self.assertIsInstance(message, WorkflowPane.SearchResultSelected)
            self.assertEqual(message.match_range, (0, 5))
            self.assertEqual(str(app.query_one("#search-result-snippet-1", Static).render()), "alpha one")

            app.query_one("#search-result-next-1", Static).card.select_result(0, "next")
            await pilot.pause()
            self.assertEqual(app.messages[-1].match_range, (15, 20))

            app.query_one("#search-result-2", Static).card.select_result(1, "open")
            await pilot.pause()
            self.assertEqual(app.messages[-1].match_range, (2, 7))

            workflow._render_chat(PRIMARY_CHAT_SLUG)
            await pilot.pause()

            app.query_one("#search-result-1", Static).card.select_result(0, "open")
            await pilot.pause()
            self.assertEqual(app.messages[-1].match_range, (15, 20))
            self.assertEqual(str(app.query_one("#search-result-count-1", Static).render()), "2/3")

    async def test_search_result_add_button_requests_basket_document_for_result(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=False))
        search_entry = HistorySearchEntry(
            query="alpha",
            results=[
                SearchResultItem(
                    document_slug=CURRENT_DRAFT_SLUG,
                    title="current_draft.md",
                    document_type="draft",
                    snippet="alpha one",
                    token_count=12,
                    location="current_draft.md",
                    match_range=(0, 5),
                    matches=(
                        SearchResultMatch("alpha one", (0, 5)),
                        SearchResultMatch("alpha two", (15, 20)),
                    ),
                )
            ],
        )
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            workflow.chats[PRIMARY_CHAT_SLUG].history_entries.append(search_entry)
            workflow._render_chat(PRIMARY_CHAT_SLUG)
            await pilot.pause()

            add_control = app.query_one("#search-result-add-1", Static)
            self.assertEqual(str(add_control.render()), "Add document to basket")
            app.query_one("#search-result-next-1", Static).card.select_result(0, "next")
            await pilot.pause()
            add_control.card.select_result(0, "basket")
            await pilot.pause()

            message = app.messages[-1]
            self.assertIsInstance(message, WorkflowPane.SearchResultAddToBasketRequested)
            self.assertEqual(message.document_slug, CURRENT_DRAFT_SLUG)
            self.assertEqual(message.document_title, "current_draft.md")
            self.assertEqual(message.document_type, "draft")
            self.assertEqual(search_entry.selected_match_indices[CURRENT_DRAFT_SLUG], 1)

    async def test_single_match_search_result_hides_navigation_arrows(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=False))
        search_entry = (
            HistorySearchEntry(
                query="alpha",
                results=[
                    SearchResultItem(
                        document_slug=CURRENT_DRAFT_SLUG,
                        title="current_draft.md",
                        document_type="draft",
                        snippet="alpha one",
                        token_count=12,
                        location="current_draft.md",
                        match_range=(0, 5),
                        matches=(SearchResultMatch("alpha one", (0, 5)),),
                    )
                ],
            )
        )
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            workflow.chats[PRIMARY_CHAT_SLUG].history_entries.append(search_entry)
            workflow._render_chat(PRIMARY_CHAT_SLUG)
            await pilot.pause()

            self.assertIsNotNone(app.query_one("#search-result-1", Static))
            with self.assertRaises(Exception):
                app.query_one("#search-result-next-1", Button)

    async def test_search_result_without_backend_snippet_gets_visible_fallback_excerpt(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=False))
        app.shell_search_documents = lambda query: [
            {
                "document_slug": CURRENT_DRAFT_SLUG,
                "title": "current_draft.md",
                "document_type": "draft",
                "token_count": 12,
                "location": "current_draft.md",
                "match_range": (0, len(query)),
            }
        ]
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "anchor"
            app.query_one(WorkflowPane).search_documents()
            await pilot.pause()
            entry = app.query_one(WorkflowPane).active_chat.history_entries[-1]
            self.assertIsInstance(entry, HistorySearchEntry)
            self.assertEqual(str(app.query_one("#search-result-snippet-1", Static).content), "No passage preview available.")

    def test_search_result_document_type_display_is_title_cased(self) -> None:
        self.assertEqual(_display_document_type("draft"), "Draft")
        self.assertEqual(_display_document_type("field_note"), "Field Note")
        self.assertEqual(_display_document_type("source-transcript"), "Source Transcript")

    async def test_inspector_summary_button_saves_summary_document(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.pause(0.1)
            inspector = app.query_one(InspectorPane)
            inspector.post_message(InspectorPane.SummaryRequested(inspector, "short", 100))
            await pilot.pause()
            await pilot.pause()
            created = [slug for slug in DOCUMENT_FIXTURES if slug not in before and slug.startswith("summary-short")]
            self.assertEqual(len(created), 1)
            fixture = DOCUMENT_FIXTURES[created[0]]
            self.assertEqual(fixture.document_type, "summary")
            self.assertIn("Rewritten section.", fixture.content)
            self.assertEqual(app._backend.last_mode, "summary")
        for slug in set(DOCUMENT_FIXTURES) - before:
            DOCUMENT_FIXTURES.pop(slug, None)


class DocumentInsertionTests(unittest.TestCase):
    def test_generated_draft_text_removes_duplicate_existing_heading_prefixes(self) -> None:
        document_text = "# Existing Title\n\n## Abstract\n\nOriginal body."
        generated_text = "Existing Title\n\nAbstract\n\nThis is the body section."

        cleaned = clean_generated_draft_text(document_text, generated_text)

        self.assertEqual(cleaned, "This is the body section.")

    def test_generated_draft_text_removes_bold_duplicate_heading_prefixes(self) -> None:
        document_text = "# Existing Title\n\n## Abstract\n\nOriginal body."
        generated_text = "**Abstract**\n\nThis is the body section."

        cleaned = clean_generated_draft_text(document_text, generated_text)

        self.assertEqual(cleaned, "This is the body section.")

    def test_generated_draft_text_removes_duplicate_heading_with_colon(self) -> None:
        document_text = "# Existing Title\n\n## Findings\n\nOriginal body."
        generated_text = "Findings:\n\nThis is the body section."

        cleaned = clean_generated_draft_text(document_text, generated_text)

        self.assertEqual(cleaned, "This is the body section.")

    def test_generated_draft_text_removes_tool_proposal_scaffolding(self) -> None:
        document_text = "# Existing Title\n\n## Abstract\n\nOriginal body."
        generated_text = "\n".join(
            [
                "Draft Proposal",
                "Instruction: Draft an abstract for the current document.",
                "Insertion point: after Abstract",
                "",
                "Proposed draft",
                "Existing Title",
                "",
                "Abstract",
                "",
                "This is the body section.",
            ]
        )

        cleaned = clean_generated_draft_text(document_text, generated_text)

        self.assertEqual(cleaned, "This is the body section.")

    def test_generated_draft_text_removes_markdown_preamble_fence_and_duplicate_header(self) -> None:
        document_text = "# Existing Title\n\n## Abstract\n\nOriginal body."
        generated_text = "\n".join(
            [
                "Here is the draft in Markdown:",
                "",
                "```markdown",
                "## Abstract",
                "",
                "This is the body section.",
                "```",
            ]
        )

        cleaned = clean_generated_draft_text(document_text, generated_text)

        self.assertEqual(cleaned, "This is the body section.")

    def test_draft_preview_block_shows_only_the_proposed_draft(self) -> None:
        preview = PendingRewritePreview(
            patch_id="draft-test",
            document_slug=CURRENT_DRAFT_SLUG,
            target_range=(11, 11),
            original_text="",
            proposed_text="This is the proposed paragraph.",
            instruction_text="Write an abstract.",
            source_chat_slug="chat-main",
        )

        rendered = render_review_document_text("Hello world", preview)

        self.assertIn("┌─ Draft Proposal", rendered)
        self.assertIn("\nHello worldThis is the proposed paragraph.\n", rendered)
        self.assertIn("└─ End Draft Proposal", rendered)
        self.assertNotIn("Instruction:", rendered)
        self.assertNotIn("Insertion point", rendered)
        self.assertNotIn("Proposed draft", rendered)

    def test_revision_preview_block_marks_original_and_proposed_lines(self) -> None:
        preview = PendingRewritePreview(
            patch_id="patch-test",
            document_slug=CURRENT_DRAFT_SLUG,
            target_range=(0, 8),
            original_text="Old line",
            proposed_text="New line",
            instruction_text="Revise it.",
            source_chat_slug="chat-main",
        )

        rendered = render_review_document_text("Old line\n\nRest", preview)

        self.assertIn("┌─ Revision Proposal", rendered)
        self.assertIn("│ Original", rendered)
        self.assertIn("│ Original\nOld line\n", rendered)
        self.assertIn("│ Proposed", rendered)
        self.assertIn("│ Proposed\nNew line\n", rendered)
        self.assertNotIn("Instruction:", rendered)
        self.assertIn("└─ End Revision Proposal", rendered)

    def test_rich_preview_block_preserves_applied_blank_lines_around_proposal(self) -> None:
        document_text = "# Paper\n\n## Abstract\n\n## Introduction\n\nIntro body."
        start = document_text.index("## Abstract") + len("## Abstract\n")
        end = document_text.index("## Introduction")
        preview = PendingRewritePreview(
            patch_id="draft-test",
            document_slug=CURRENT_DRAFT_SLUG,
            target_range=(start, end),
            original_text=document_text[start:end],
            proposed_text="This is the proposed abstract.",
            instruction_text="Write an abstract.",
            source_chat_slug="chat-main",
            block_insert=True,
        )

        rendered = render_review_document_rich(document_text, preview).plain

        self.assertIn("## Abstract\n\n┌─ Draft Proposal\nThis is the proposed abstract.\n", rendered)
        self.assertIn("└─ End Draft Proposal\n\n## Introduction", rendered)

    def test_rich_preview_colors_both_markers_without_changing_diff_highlights(self) -> None:
        for patch_id, label in (("draft-test", "Draft Proposal"), ("patch-test", "Revision Proposal")):
            with self.subTest(label=label):
                preview = PendingRewritePreview(
                    patch_id=patch_id, document_slug=CURRENT_DRAFT_SLUG, target_range=(0, 8),
                    original_text="Old line", proposed_text="New line", instruction_text="Revise it.",
                    source_chat_slug="chat-main",
                )
                rendered = render_review_document_rich("Old line\n\nRest", preview)
                spans = [(rendered.plain[span.start:span.end].rstrip("\n"), Style.parse(str(span.style)))
                         for span in rendered.spans]
                self.assertIn((f"┌─ {label}", Style.parse("bold #ff5f5f")), spans)
                self.assertIn((f"└─ End {label}", Style.parse("bold #ff5f5f")), spans)
                self.assertIn(("New line", Style.parse("white on #7f1d1d")), spans)
                if patch_id == "patch-test":
                    self.assertIn(("│ Original", Style.parse("bold #5fd787")), spans)
                    self.assertIn(("Old line", Style.parse("white on #14532d")), spans)
                    self.assertIn(("│ Proposed", Style.parse("bold #ff5f5f")), spans)
                else:
                    self.assertNotIn("Old line", rendered.plain)

    def test_replace_selection(self) -> None:
        self.assertEqual(
            insert_generated_text_at_range("Hello world", "New text", (6, 11)),
            "Hello New text",
        )

    def test_insert_at_cursor(self) -> None:
        self.assertEqual(
            insert_generated_text_at_range("Hello world", "bright ", (6, 6)),
            "Hello bright world",
        )

    def test_append_when_no_target_range(self) -> None:
        self.assertEqual(
            insert_generated_text_at_range("Hello world", "New paragraph", None),
            "Hello world\n\nNew paragraph",
        )

    def test_block_insert_preserves_markdown_section_spacing(self) -> None:
        content = "# Paper\n\n## Abstract\n\n## Introduction\n\nIntro body."
        start = content.index("## Abstract") + len("## Abstract\n")
        end = content.index("## Introduction")

        self.assertEqual(
            insert_generated_text_at_range(content, "Abstract body.", (start, end), block_insert=True),
            "# Paper\n\n## Abstract\n\nAbstract body.\n\n## Introduction\n\nIntro body.",
        )

    def test_insert_location_targets_replaced_selection(self) -> None:
        self.assertEqual(
            generated_text_insert_location("Hello world", "New text", (6, 11)),
            (0, 6),
        )

    def test_insert_location_targets_cursor_insert(self) -> None:
        self.assertEqual(
            generated_text_insert_location("Hello world", "bright ", (6, 6)),
            (0, 6),
        )

    def test_insert_location_targets_append_fallback(self) -> None:
        self.assertEqual(
            generated_text_insert_location("Hello world", "New paragraph", None),
            (2, 0),
        )


class WorkflowPaneDraftInsertionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.enterContext(patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(root / "settings.json"),
            "EXEGESIS_TEXTUAL_PROJECTS_DIR": str(root / "projects"),
        }))

    async def test_draft_creates_review_card_before_apply(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = WorkflowDraftTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Add a new paragraph"
                app.query_one(WorkflowPane).draft_into_document()
                await pilot.pause()
                workflow = app.query_one(WorkflowPane)
                await pilot.pause()
                document_pane = app.query_one(DocumentPane)
                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, original)
                self.assertTrue(document_pane.has_pending_preview(CURRENT_DRAFT_SLUG))
                self.assertFalse(
                    any(
                        isinstance(entry, HistoryTextEntry) and entry.role == "assistant" and "Drafted paragraph." in entry.content
                        for entry in workflow.active_chat.history_entries
                    )
                )
                draft_cards = [
                    entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)
                ]
                self.assertEqual(len(draft_cards), 1)
                self.assertTrue(draft_cards[0].patch_id.startswith("draft-"))
                self.assertEqual(draft_cards[0].proposed_text, "Drafted paragraph.")
                self.assertIsNotNone(workflow.query_one("#rewrite-apply", Button))
                self.assertIsNotNone(workflow.query_one("#rewrite-reject", Button))

                rejected = document_pane.reject_pending_rewrite(draft_cards[0].patch_id)
                self.assertIsNotNone(rejected)
                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, original)
                self.assertEqual(document_pane.query_one("#document-editor-current-draft", TextArea).text, original)

                composer.value = "Add a new paragraph again"
                workflow.draft_into_document()
                await pilot.pause()
                await pilot.pause()
                second_card = [
                    entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)
                ][-1]
                applied = document_pane.apply_pending_rewrite(second_card.patch_id)
                self.assertIsNotNone(applied)
                self.assertIn("Drafted paragraph.", DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content)
                selection = document_pane.current_selection_snapshot()
                self.assertIsNotNone(selection)
                self.assertEqual(selection.selected_text, "Drafted paragraph.")
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_pending_draft_feedback_updates_review_card(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            backend = SequencedDraftBackend(["First draft proposal.", "Revised draft proposal."])
            app = ShellWorkflowTestApp(backend)
            self.addCleanup(app._engine_adapter.service.close)
            async with app.run_test(size=(160, 64)) as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                workflow = app.query_one(WorkflowPane)
                document_pane = app.query_one(DocumentPane)

                composer.value = "Draft a body section"
                workflow.draft_into_document()
                await pilot.pause()
                await pilot.pause()

                first_cards = [
                    entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)
                ]
                self.assertEqual(len(first_cards), 1)
                self.assertEqual(first_cards[0].proposed_text, "First draft proposal.")
                self.assertTrue(document_pane.has_pending_preview(CURRENT_DRAFT_SLUG))

                composer.value = "Make it more concrete and keep it shorter"
                with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                    self.assertTrue(await pilot.click(f"#{WORKFLOW_SEND_ID}"))
                    await pilot.pause()
                    await pilot.pause()
                # Typed feedback is held on an approval card; Confirm regenerates it as the person's request.
                [request] = dispatch.await_args_list
                self.assertEqual(request.args[:2], ("draft_into_document", {
                    "_proposal_feedback_patch_id": first_cards[0].patch_id,
                    "instruction": "Make it more concrete and keep it shorter",
                }))
                self.assertEqual((request.kwargs["source"], request.kwargs["confirmed"]), ("user_ui", False))
                self.assertEqual(len(backend.prompts), 1)
                workflow.query_one(ActionRequestCard).query_one("#action-request-confirm", Button).press()
                for _ in range(4):
                    await pilot.pause()

                revised_cards = [
                    entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)
                ]
                self.assertEqual(len(revised_cards), 1)
                self.assertEqual(revised_cards[0].proposed_text, "Revised draft proposal.")
                self.assertEqual(revised_cards[0].instruction_text, "Make it more concrete and keep it shorter")
                self.assertTrue(document_pane.has_pending_preview(CURRENT_DRAFT_SLUG))
                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, original)
                self.assertFalse(
                    any(
                        isinstance(entry, HistoryTextEntry)
                        and entry.role == "assistant"
                        and "Revised draft proposal." in entry.content
                        for entry in workflow.active_chat.history_entries
                    )
                )
                self.assertIn("Current pending draft proposal:\nFirst draft proposal.", backend.prompts[-1])
                self.assertIn("User feedback:\nMake it more concrete and keep it shorter", backend.prompts[-1])
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_draft_can_target_existing_heading_instead_of_cursor(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        target_document = "# Paper\n\n## Abstract\n\nExisting body PKQA1113.\n\n## Introduction\n\nIntro body."
        try:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = target_document
            backend = SequencedDraftBackend(["Abstract\n\nTargeted abstract body."])
            app = WorkflowDraftTestApp(backend)
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                workflow = app.query_one(WorkflowPane)
                document_pane = app.query_one(DocumentPane)
                start = target_document.index("## Abstract") + len("## Abstract\n")
                composer.value = "Draft me an abstract in the current document"
                self.assertEqual(workflow._draft_target_range_from_prompt(composer.value), (start, start))
                with patch.object(app, "_document_section_body_range", QualShellApp._document_section_body_range, create=True):
                    self.assertEqual(QualShellApp._draft_target_range_from_payload(
                        app, {"insert_after_heading": "Abstract"}), (start, start))
                workflow.draft_into_document()
                await pilot.pause()
                await pilot.pause()

                cards = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)]
                self.assertEqual(len(cards), 1)
                self.assertEqual(cards[0].proposed_text, "Targeted abstract body.")
                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, target_document)

                applied = document_pane.apply_pending_rewrite(cards[0].patch_id)
                self.assertIsNotNone(applied)
                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content,
                    "# Paper\n\n## Abstract\n\nTargeted abstract body.\n\nExisting body PKQA1113.\n\n## Introduction\n\nIntro body.")
                selection = document_pane.current_selection_snapshot()
                self.assertIsNotNone(selection)
                self.assertEqual(selection.selected_text, "Targeted abstract body.")
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_rewrite_creates_review_card_and_pending_preview(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Tighten this opening"
                app.query_one(WorkflowPane).rewrite_selection()
                await pilot.pause()
                self.assertEqual(app._backend.last_mode, "rewrite")
                self.assertEqual(app._backend.last_context.selected_text, DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content[:5])
                self.assertEqual(app._backend.last_context.selection_start, 0)
                self.assertEqual(app._backend.last_context.selection_end, 5)
                self.assertTrue(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))
                rewrite_cards = [
                    entry for entry in app.query_one(WorkflowPane).active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)
                ]
                self.assertEqual(len(rewrite_cards), 1)
                app.on_workflow_pane_patch_decision_requested(
                    WorkflowPane.PatchDecisionRequested(app.query_one(WorkflowPane), rewrite_cards[0].patch_id, "apply")
                )
                await pilot.pause()
                self.assertIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_model_rewrite_can_target_heading_without_manual_selection(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        target_document = "# Paper\n\n## Abstract\n\nOld abstract.\n\n## Introduction\n\nIntro body."
        try:
            backend = SequencedRewriteBackend(["Updated abstract."])
            app = ShellWorkflowTestApp(backend)
            async with app.run_test() as pilot:
                await pilot.pause()
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = target_document
                app._dirty_document_slugs.add(CURRENT_DRAFT_SLUG)
                result = await app.dispatch_app_action(
                    "rewrite_selection",
                    {"instruction": "Rewrite the abstract", "target_heading": "Abstract"},
                    source="model_tool",
                )
                await pilot.pause()
                await pilot.pause()

                self.assertEqual(result.status, "pending_confirmation")
                workflow = app.query_one(WorkflowPane)
                entry = workflow._action_request_entry_from_result(
                    result, fallback_action_id="rewrite_selection", fallback_label="Rewrite",
                    fallback_payload={}, conversation_turn_id=None,
                )
                workflow.active_chat.history_entries.append(entry)
                workflow._render_chat(workflow.active_chat.slug)
                await pilot.pause()
                workflow.query_one("#action-request-confirm", Button).press()
                await pilot.pause()
                await pilot.pause()
                self.assertEqual(backend.last_mode, "rewrite")
                self.assertEqual(backend.last_context.selected_text.strip(), "Old abstract.")
                start = target_document.index("## Abstract") + len("## Abstract\n")
                end = target_document.index("## Introduction")
                self.assertEqual(backend.last_context.selection_start, start)
                self.assertEqual(backend.last_context.selection_end, end)

                workflow = app.query_one(WorkflowPane)
                cards = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)]
                self.assertEqual(len(cards), 1)
                self.assertEqual(cards[0].target_range, (start, end))
                self.assertTrue(cards[0].block_insert)
                self.assertEqual(cards[0].proposed_text, "Updated abstract.")

                applied = app.query_one(DocumentPane).apply_pending_rewrite(cards[0].patch_id)
                self.assertIsNotNone(applied)
                self.assertIn("## Abstract\n\nUpdated abstract.\n\n## Introduction", DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content)
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_model_proposal_tool_buttons_gate_generation_on_the_reviewed_target(self) -> None:
        class ProposalToolBackend(FakeBackend):
            def __init__(self, action):
                super().__init__()
                self.action = action
                self.modes = []

            async def stream_reply(self, chat_slug, messages, shell_context, request_mode="chat", tools=None):
                self.modes.append(request_mode)
                if request_mode == "chat":
                    yield ChatEvent(kind="tool_call", tool_call=ToolCallRequest(
                        "mistral", self.action, {"instruction": "One new sentence", "confirmed": True},
                    ))
                    return
                async for event in super().stream_reply(chat_slug, messages, shell_context, request_mode, tools):
                    yield event

        for action, mode in (("draft_into_document", "draft"), ("rewrite_selection", "rewrite")):
            with self.subTest(action=action):
                backend = ProposalToolBackend(action)
                projects = Path(self.enterContext(tempfile.TemporaryDirectory()))
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=projects)
                async with app.run_test(size=(130, 46)) as pilot:
                    await pilot.pause()
                    pane = app.query_one(DocumentPane)
                    workflow = app.query_one(WorkflowPane)
                    composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    document_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
                    other_id = app._document_id_by_slug["project-demo-essay"]
                    db = app._engine_adapter.service._project_store.db
                    before = {key: db.get_document_history(key) for key in (document_id, other_id)}
                    action_name = "register_draft_proposal" if mode == "draft" else "revise_selection"
                    audit_name = f"action.request.{action_name}"

                    async def request_card():
                        await pane.open_document_with_selection(CURRENT_DRAFT_SLUG, (0, 5), focus=False)
                        composer.value = "Please use the available tool"
                        workflow.send_active_message()
                        await pilot.pause()
                        await pilot.pause()
                        card = workflow.query_one(ActionRequestCard)
                        self.assertIn(pane.active_document.title, card._confirmation_body())
                        self.assertIn("One new sentence", card._confirmation_body())
                        self.assertNotIn("confirmed", card._entry.payload)
                        self.assertNotIn(mode, backend.modes)
                        self.assertFalse(db.get_audit_events(audit_name))
                        self.assertEqual(db.get_proposals_for_document(document_id), [])
                        self.assertEqual(db.get_proposals_for_document(other_id), [])
                        self.assertEqual({key: db.get_document_history(key) for key in before}, before)
                        self.assertFalse(pane.has_pending_preview(CURRENT_DRAFT_SLUG))

                    unbound = await app.dispatch_app_action(
                        action, {"instruction": "One new sentence"}, source="model_tool", confirmed=True,
                    )
                    self.assertEqual(unbound.status, "failed")
                    await request_card()
                    workflow.query_one("#action-request-cancel", Button).scroll_visible(animate=False)
                    await pilot.pause()
                    self.assertTrue(await pilot.click("#action-request-cancel"))
                    await pilot.pause()
                    self.assertEqual(backend.modes, ["chat"])
                    self.assertFalse(workflow.query(ActionRequestCard))

                    await request_card()
                    await pane.open_document("project-demo-essay", focus=False)
                    workflow.query_one("#action-request-confirm", Button).press()
                    await pilot.pause()
                    self.assertEqual(backend.modes, ["chat", "chat"])
                    self.assertIn("reviewed proposal target changed", workflow._status_message)
                    self.assertFalse(pane.has_pending_preview(CURRENT_DRAFT_SLUG))
                    self.assertFalse(pane.has_pending_preview("project-demo-essay"))

                    await request_card()
                    workflow.query_one("#action-request-confirm", Button).press()
                    await pilot.pause()
                    await pilot.pause()
                    self.assertEqual(backend.modes, ["chat", "chat", "chat", mode])
                    self.assertTrue(pane.has_pending_preview(CURRENT_DRAFT_SLUG))
                    self.assertFalse(pane.has_pending_preview("project-demo-essay"))
                    preview = pane.pending_preview_for(CURRENT_DRAFT_SLUG)
                    self.assertEqual(preview.target_range, (0, 5))
                    proposal_id = preview.patch_id
                    self.assertEqual(backend.last_context.selection_start, 0)
                    self.assertEqual(backend.last_context.selection_end, 5)
                    self.assertEqual({key: db.get_document_history(key) for key in before}, before)

                reopened = ExegesisAppService()
                try:
                    reopened.open_project(app._project_root)
                    saved = reopened._project_store.db
                    [request] = saved.get_audit_events(audit_name)
                    self.assertEqual(request["payload"]["source"], "model_tool")
                    self.assertIs(request["payload"]["confirmed"], True)
                    self.assertEqual(request["payload"]["confirmation_source"], "user_ui")
                    [proposal] = saved.get_proposals_for_document(document_id)
                    self.assertEqual(proposal["proposal_id"], proposal_id)
                    self.assertEqual(proposal["status"], "pending")
                    self.assertEqual((proposal["affected_start_char"], proposal["affected_end_char"]), (0, 5))
                    self.assertTrue(reopened.verify_model_run_link(proposal["model_run_id"]))
                    self.assertEqual(saved.get_proposals_for_document(other_id), [])
                    self.assertEqual({key: saved.get_document_history(key) for key in before}, before)
                    if mode == "rewrite":
                        [nested] = saved.get_audit_events("action.request.register_draft_proposal")
                        self.assertEqual(nested["payload"]["source"], "model_tool")
                        self.assertIs(nested["payload"]["confirmed"], True)
                        self.assertEqual(nested["payload"]["request_id"], request["payload"]["request_id"])
                finally:
                    reopened.close()

    async def test_pending_rewrite_feedback_updates_review_card(self) -> None:
        original_before_app = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            backend = SequencedRewriteBackend(["First rewrite proposal.", "Revised rewrite proposal."])
            app = ShellWorkflowTestApp(backend)
            self.addCleanup(app._engine_adapter.service.close)
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                workflow = app.query_one(WorkflowPane)
                document_pane = app.query_one(DocumentPane)
                loaded_original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content

                composer.value = "Tighten this opening"
                workflow.rewrite_selection()
                await pilot.pause()
                await pilot.pause()

                first_cards = [
                    entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)
                ]
                self.assertEqual(len(first_cards), 1)
                self.assertEqual(first_cards[0].proposed_text, "First rewrite proposal.")
                self.assertEqual(first_cards[0].document_slug, CURRENT_DRAFT_SLUG)
                self.assertEqual(first_cards[0].target_range, (0, 5))
                self.assertTrue(document_pane.has_pending_preview(CURRENT_DRAFT_SLUG))
                self.assertFalse(
                    any(
                        isinstance(entry, HistoryTextEntry)
                        and entry.role == "assistant"
                        and "First rewrite proposal." in entry.content
                        for entry in workflow.active_chat.history_entries
                    )
                )

                composer.value = "Make it sharper"
                composer.focus()
                with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                    await pilot.press("enter")
                    await pilot.pause()
                    await pilot.pause()
                # Typed feedback is held on an approval card; Confirm regenerates it as the person's request.
                [request] = dispatch.await_args_list
                self.assertEqual(request.args[:2], ("rewrite_selection", {
                    "_proposal_feedback_patch_id": first_cards[0].patch_id, "instruction": "Make it sharper",
                }))
                self.assertEqual((request.kwargs["source"], request.kwargs["confirmed"]), ("user_ui", False))
                self.assertEqual(len(backend.prompts), 1)
                workflow.query_one(ActionRequestCard).query_one("#action-request-confirm", Button).press()
                for _ in range(4):
                    await pilot.pause()

                revised_cards = [
                    entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)
                ]
                self.assertEqual(len(revised_cards), 1)
                self.assertEqual(revised_cards[0].proposed_text, "Revised rewrite proposal.")
                self.assertEqual(revised_cards[0].instruction_text, "Make it sharper")
                self.assertEqual(revised_cards[0].document_slug, CURRENT_DRAFT_SLUG)
                self.assertEqual(revised_cards[0].target_range, (0, 5))
                self.assertTrue(document_pane.has_pending_preview(CURRENT_DRAFT_SLUG))
                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, loaded_original)
                self.assertFalse(
                    any(
                        isinstance(entry, HistoryTextEntry)
                        and entry.role == "assistant"
                        and "Revised rewrite proposal." in entry.content
                        for entry in workflow.active_chat.history_entries
                    )
                )
                self.assertIn("Current pending rewrite proposal:\nFirst rewrite proposal.", backend.prompts[-1])
                self.assertIn("User feedback:\nMake it sharper", backend.prompts[-1])

                composer.value = "Keep this feedback in the composer"
                with patch.object(backend, "stream_reply", wraps=backend.stream_reply) as stream:
                    stale = await app.dispatch_app_action(
                        "rewrite_selection",
                        {"_proposal_feedback_patch_id": first_cards[0].patch_id},
                        source="button",
                    )
                    unsupported = await app.dispatch_app_action(
                        "rewrite_selection",
                        {"_proposal_feedback_patch_id": revised_cards[0].patch_id},
                        source="system",
                        confirmed=True,
                    )
                    self.assertEqual(stale.status, "refused")
                    self.assertEqual(unsupported.status, "refused")
                    await pilot.pause()
                    stream.assert_not_called()
                self.assertEqual(composer.value, "Keep this feedback in the composer")
                self.assertEqual(document_pane.pending_preview_for().patch_id, revised_cards[0].patch_id)
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original_before_app


class ShellWorkflowShortcutTests(unittest.IsolatedAsyncioTestCase):
    async def test_remote_notebook_wire_omits_source_labels_and_preserves_allowed_prose(self) -> None:
        from test_byok_sdk_contract import sdk_case

        title = "SaffronActiveLabel.md"
        editor_text = "Permitted memo prose from the open editor."
        basket_text = "Permitted excerpt containing a line that looks like a header.\nsource_title=quoted prose"
        app = ShellWorkflowTestApp(FakeBackend())
        self.addCleanup(app._engine_adapter.service.close)
        project_label = "IndigoProjectLabel"
        basket_label = "JuniperBasketLabel"
        basket_slug = "memos/CobaltBasketPath.md"
        entry = BasketEntry("example", "excerpt", "Excerpt", basket_label, basket_slug, "memo", "", (), basket_text)
        async with app.run_test() as pilot:
            await pilot.pause()
            app._current_project_name = project_label
            app.query_one(BasketPane).add_entry(entry)
            active = app.query_one(DocumentPane).active_document
            with (
                patch.object(active, "title", title),
                patch.object(active, "content", editor_text),
                patch.object(app, "_current_project_is_confidential", return_value=False),
            ):
                context = app.query_one(WorkflowPane)._shell_context()
        self.assertEqual(context.document_title, title)
        self.assertIn(basket_label, context.basket_context)
        self.assertIn(basket_slug, context.basket_context)

        for provider, mode in (("openai", "chat"), ("mistral", "draft"), ("claude", "rewrite"), ("google", "chat")):
            with self.subTest(provider=provider, mode=mode):
                async def request(backend):
                    return [event async for event in backend.stream_reply(
                        "synthetic-wire", [ChatMessage("user", "Keep my requested prose.")], context, request_mode=mode,
                    )]

                events, payloads = await sdk_case(provider, run_request=request)
                self.assertEqual(events[-1].kind, "assistant_done", events[-1].error)
                [payload] = payloads
                wire = json.dumps(payload)
                for private in (project_label, title, basket_label, basket_slug):
                    self.assertNotIn(private, wire)
                self.assertIn(editor_text, wire)
                self.assertIn("source_title=quoted prose", wire)
                self.assertIn("Keep my requested prose.", wire)

    async def test_remote_inspector_summary_wire_withholds_reviewed_title(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        from exegesis_textual.services.model_run_observer import ModelRunObserver
        from test_byok_sdk_contract import sdk_case

        title = "JuniperInspectedLabel.md"
        excerpt = "Permitted summary passage from the reviewed source."
        backend = FakeBackend()
        app = ShellWorkflowTestApp(backend, projects_base_dir=Path(self.enterContext(tempfile.TemporaryDirectory())))
        app._engine_adapter.service.close()
        app._engine_adapter = ShellEngineAdapter(ExegesisAppService(confidentiality_profile="standard"), trusted_ui_boundary=True)
        self.addCleanup(app._engine_adapter.service.close)
        app._engine_adapter.open_project(app._project_root)
        async with app.run_test() as pilot:
            await pilot.pause()
            item = BasketEntry("summary-proof", "excerpt", "Excerpt", title, None, "memo", "", (), excerpt)
            app._show_basket_subject(item)
            source = app._summary_source()
            self.assertEqual(source.title, title)
            initial_documents = set(app._document_id_by_slug.values())

            async def request(provider_backend):
                provider_backend.request_observer = ModelRunObserver(app)
                with (
                    patch.object(backend, "stream_reply", provider_backend.stream_reply),
                    patch.object(project_controller, "load_model_settings", return_value=provider_backend.model_settings()),
                ):
                    return await app.dispatch_app_action("save_summary", {"length": "short"}, source="button")

            result, payloads = await sdk_case("openai", run_request=request)
            self.assertEqual(result.status, "completed", result.message)
            [payload] = payloads
            [saved] = set(app._document_id_by_slug.values()) - initial_documents
            self.assertIn("JuniperInspectedLabel", saved)
            self.assertEqual(app._engine_adapter.read_document(saved), "OK")
            wire = json.dumps(payload)
            self.assertIn(excerpt, wire)
            self.assertIn("aiming for 100 words", wire)
            self.assertNotIn(title, wire)

    async def test_focus_shortcuts_and_function_key_aliases_use_registered_actions(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test(size=(160, 72)) as pilot:
            await pilot.pause()
            tree = app.query_one(ProjectBrowserTree)
            pane = app.query_one(DocumentPane)
            pane.focus_editor()
            await pilot.pause()
            editor = app.focused
            self.assertIsInstance(editor, TextArea)
            original_text = editor.text
            self.assertEqual(app.query_one("#shell-footer-project", Button).label.plain, "Ctrl+Shift+P Project")
            self.assertEqual(app.query_one("#shell-footer-document", Button).label.plain, "Ctrl+Shift+O Document")
            await pilot.resize_terminal(90, 30)
            await pilot.pause()
            footer = app.query_one("#shell-footer-bar")
            buttons = list(footer.query(Button))
            for index, button in enumerate(buttons):
                with self.subTest(control=button.id):
                    self.assertTrue(footer.content_region.contains_region(button.region))
                    self.assertTrue(button.parent.content_region.contains_region(button.region))
                    self.assertGreaterEqual(button.content_region.width, button.label.cell_length)
                    self.assertFalse(any(button.region.overlaps(other.region) for other in buttons[index + 1:]))
            await pilot.resize_terminal(160, 72)
            await pilot.pause()
            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                for key, action, expected in (
                    ("ctrl+shift+p", "focus_project", tree),
                    ("ctrl+shift+o", "focus_document", editor),
                    ("f1", "focus_project", tree),
                    ("f2", "focus_document", editor),
                ):
                    with self.subTest(key=key):
                        dispatch.reset_mock()
                        await pilot.press(key)
                        await pilot.pause()
                        dispatch.assert_awaited_once_with(action, source="shortcut")
                        self.assertIs(app.focused, expected)
                        self.assertEqual(editor.text, original_text)

    async def test_nonconfidential_transcript_excerpt_refused_at_actions_summary_and_context(self) -> None:
        from exegesis_textual.layout.modals import TranscriptWarningModal
        backend = FakeBackend()
        app = ShellWorkflowTestApp(backend)
        app._current_project_is_confidential = lambda: False
        async with app.run_test(size=(160, 72)) as pilot:
            await pilot.pause()
            pane = app.query_one(DocumentPane)
            content = DOCUMENT_FIXTURES["project-notebook"].content
            start = content.index("Interview fragments")
            await pane.open_document_with_selection("project-notebook", (start, start + len("Interview fragments")), focus=False)
            await pilot.pause()
            self.assertFalse(app._current_project_is_confidential(), "This regression requires non-confidential model settings")
            self.assertTrue(pane.active_document.is_transcript, "This regression requires an active transcript")
            self.assertIsNotNone(pane.current_selection_snapshot(), "This regression requires an active excerpt selection")
            for action in ("add_excerpt_to_basket", "add_document_to_basket"):
                for confirmed in (False, True):
                    result = await app.dispatch_app_action(action, {"source_document": "project-notebook", "quote": "Interview fragments"}, source="model_tool", confirmed=confirmed)
                    self.assertEqual(result.status, "failed" if confirmed else "refused", {"action": action, "confirmed": confirmed,
                        "resolved": app._find_project_document_slug("project-notebook"), "active": pane.active_document.slug})
                    self.assertFalse(result.card)
                    self.assertEqual(app._engine_adapter.state.basket.items, [])
            with patch.object(app._engine_adapter, "add_excerpt_to_basket", side_effect=AssertionError("Denied excerpt must not reach adapter")) as add:
                self.assertTrue(await pilot.click("#document-add-excerpt"))
                await pilot.pause()
                self.assertIsInstance(app.screen, TranscriptWarningModal)
                add.assert_not_called()
                self.assertTrue(await pilot.click("#transcript-warning-dismiss"))
                await pilot.pause()
            entry = BasketEntry("legacy-transcript", "excerpt", "Excerpt", "Transcript", "project-notebook", "transcript", "", (), "Withheld source text")
            app.query_one(BasketPane).add_entry(entry)
            app._show_basket_subject(entry)
            await pilot.pause()
            self.assertFalse(app.query_one("#inspector-summary-actions").display)
            await app._save_summary_from_inspector("short", 100, app._summary_source())
            self.assertIsNone(backend.last_context)
            self.assertEqual(app._serialize_basket_context(), "")
            context = app._shell_chat_context_model()
            self.assertEqual(context.document_content, "")
            self.assertEqual(context.selected_text, "")
            self.assertIsNone(context.selection_start)
            self.assertIsNone(context.selection_end)

    async def test_notebook_summary_confirmation_keeps_the_reviewed_source_after_switching_tabs(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
            await pane.open_document(CURRENT_DRAFT_SLUG, focus=False)
            title = pane.active_document.title
            pending = await app.dispatch_app_action("save_summary", {"length": "short"}, source="model_tool")
            self.assertEqual(pending.status, "pending_confirmation")
            entry = workflow._action_request_entry_from_result(
                pending, fallback_action_id="save_summary", fallback_label="Save summary", fallback_payload={},
                conversation_turn_id=None,
            )
            workflow.active_chat.history_entries.append(entry)
            workflow._render_chat(workflow.active_chat.slug)
            await pilot.pause()
            card = workflow.query_one(ActionRequestCard)
            self.assertIn(f"Exegesis will generate a short summary of {title} and save it to Summaries.",
                          [str(node.render()) for node in card.query(".workflow-card-body")])
            await pane.open_document("project-demo-essay", focus=False)
            with patch.object(app, "_save_summary_from_inspector", new_callable=AsyncMock,
                              return_value=AppActionResult("completed", "Saved.")) as generate:
                result = await workflow._dispatch_confirmed_action_request(entry)
                self.assertEqual(result.status, "completed")
                size, words, source = generate.await_args.args
                self.assertEqual((size, words, source.title), ("short", 100, title))

    async def test_top_summary_button_keeps_named_confirmation_after_reopen(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        self.enterContext(patch.dict(DOCUMENT_FIXTURES))
        app = ShellWorkflowTestApp(
            FakeBackend(configured=True),
            projects_base_dir=Path(self.enterContext(tempfile.TemporaryDirectory())),
        )
        async with app.run_test(size=(130, 46)) as pilot:
            await pilot.pause()
            pane = app.query_one(DocumentPane)
            await pane.open_document(CURRENT_DRAFT_SLUG, focus=False)
            db = app._engine_adapter.service._project_store.db
            initial_requests = db.get_audit_events("action.request.create_document")
            initial_ids = set(app._document_id_by_slug.values())
            source_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
            source_history = db.get_document_history(source_id)
            self.assertTrue(await pilot.click(f"#{TOP_SAVE_SHORT_SUMMARY_ID}"))
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            [summary_id] = set(app._document_id_by_slug.values()) - initial_ids

        reopened = ShellEngineAdapter()
        self.addCleanup(reopened.service.close)
        reopened.open_project(app._project_root)
        self.assertIn("Rewritten section.", reopened.read_document(summary_id))
        stored = reopened.service._project_store.db
        [version] = reopened.document_history(summary_id)
        self.assertTrue(stored.verify_causal_envelope(version["metadata"]["event_id"]))
        self.assertEqual(stored.get_document_history(source_id), source_history)
        [request] = [event for event in stored.get_audit_events("action.request.create_document")
                     if event not in initial_requests]
        self.assertIs(request["payload"]["confirmed"], True)
        self.assertEqual(request["payload"]["source"], "button")
        self.assertEqual(request["payload"]["confirmation_source"], "button")

    async def test_summary_basket_and_create_keep_unnamed_or_declined_commands_pending(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        self.enterContext(patch.dict(DOCUMENT_FIXTURES))
        backend = FakeBackend(configured=True)
        app = ShellWorkflowTestApp(
            backend, projects_base_dir=Path(self.enterContext(tempfile.TemporaryDirectory())),
        )
        async with app.run_test() as pilot:
            await pilot.pause()
            db = app._engine_adapter.service._project_store.db
            documents = db.list_documents()
            source_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
            source_history = db.get_document_history(source_id)
            basket = db.get_manual_basket_snapshot()
            create_requests = db.get_audit_events("action.request.create_document")
            basket_requests = db.get_audit_events("action.request.add_basket_item")
            for action_id, payload in (
                ("save_summary", {"length": "short"}),
                ("save_short_summary", {}),
                ("save_medium_summary", {}),
                ("save_long_summary", {}),
                ("add_document_to_basket", {"document": CURRENT_DRAFT_SLUG}),
                ("add_excerpt_to_basket", {"document": CURRENT_DRAFT_SLUG}),
                ("create_draft", {}),
                ("create_memo", {"title": "Synthetic declined memo.md"}),
                ("create_summary", {}),
                ("create_transcript", {}),
                ("create_literature", {}),
            ):
                for consent, expected_source in (
                    ({"confirmed": True}, "unspecified"),
                    ({"source": "button", "confirmed": False}, "button"),
                ):
                    with self.subTest(action=action_id, consent=consent):
                        result = await app.dispatch_app_action(action_id, payload, **consent)
                        self.assertEqual(result.status, "pending_confirmation")
                        self.assertEqual(result.audit_metadata["source"], expected_source)
            await pilot.pause()
            self.assertIsNone(backend.last_mode)

        reopened = ShellEngineAdapter()
        self.addCleanup(reopened.service.close)
        reopened.open_project(app._project_root)
        stored = reopened.service._project_store.db
        self.assertEqual(stored.list_documents(), documents)
        self.assertEqual(stored.get_document_history(source_id), source_history)
        self.assertEqual(stored.get_manual_basket_snapshot(), basket)
        self.assertEqual(stored.get_audit_events("action.request.create_document"), create_requests)
        self.assertEqual(stored.get_audit_events("action.request.add_basket_item"), basket_requests)

    async def test_notebook_summary_persists_model_requester_and_human_confirmation(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter
        from exegesis_textual.services.model_run_observer import ModelRunObserver

        self.enterContext(patch.dict(DOCUMENT_FIXTURES, {CURRENT_DRAFT_SLUG: replace(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG])}))
        backend = FakeBackend()
        app = ShellWorkflowTestApp(backend, projects_base_dir=Path(self.enterContext(tempfile.TemporaryDirectory())))
        model_backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        model_backend.request_observer = ModelRunObserver(app)
        settings = ModelSettings(
            provider=LOCAL_OPENAI_PROVIDER, model="synthetic-local", endpoint_url="http://127.0.0.1:1234",
        )
        output = "Summary from the reviewed source."
        sources = []

        async def reply(chat_slug, messages, context, request_mode, tools, settings):
            self.assertEqual(request_mode, "summary")
            sources.append(context.document_content)
            yield ChatEvent(kind="assistant_delta", text=output)
            yield ChatEvent(kind="assistant_done", replay_content={"model": "synthetic-summary-model"})

        with patch.object(backend, "stream_reply", model_backend.stream_reply), \
                patch.object(project_controller, "load_model_settings", return_value=settings), \
                patch.object(model_backend, "model_settings", return_value=settings), \
                patch.object(model_backend, "_stream_reply_with_settings", reply):
            async with app.run_test(size=(130, 46)) as pilot:
                await pilot.pause()
                pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
                await pane.open_document(CURRENT_DRAFT_SLUG, focus=False)
                reviewed_content = "Synthetic review source for a short summary."
                pane._editor_for_slug(CURRENT_DRAFT_SLUG).load_text(reviewed_content)
                await pilot.pause()
                await app.action_save_current_document()
                await pilot.pause()
                db = app._engine_adapter.service._project_store.db
                initial_requests = db.get_audit_events("action.request.create_document")
                initial_ids = set(app._document_id_by_slug.values())
                untouched_id = app._document_id_by_slug["project-demo-essay"]
                untouched_history = db.get_document_history(untouched_id)

                async def render_request():
                    pending = await app.dispatch_app_action("save_summary", {"length": "short"}, source="model_tool")
                    self.assertEqual(pending.status, "pending_confirmation")
                    entry = workflow._action_request_entry_from_result(
                        pending, fallback_action_id="save_summary", fallback_label="Save summary", fallback_payload={},
                        conversation_turn_id=None,
                    )
                    workflow.active_chat.history_entries.append(entry)
                    workflow._render_chat(workflow.active_chat.slug)
                    await pilot.pause()
                    return workflow.query_one(ActionRequestCard)

                card = await render_request()
                self.assertEqual(sources, [])
                card.query_one("#action-request-cancel", Button).press()
                await pilot.pause()
                self.assertFalse(workflow.query(ActionRequestCard))
                self.assertEqual(sources, [])
                self.assertEqual(db.get_audit_events("action.request.create_document"), initial_requests)

                card = await render_request()
                await pane.open_document("project-demo-essay", focus=False)
                card.query_one("#action-request-confirm", Button).press()
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()
                result = workflow.active_chat.history_entries[-1]
                self.assertEqual(result.status, "completed", result.message)
                self.assertEqual(sources, [reviewed_content])
                [summary_id] = set(app._document_id_by_slug.values()) - initial_ids

        reopened = ShellEngineAdapter()
        self.addCleanup(reopened.service.close)
        reopened.open_project(app._project_root)
        self.assertEqual(reopened.read_document(summary_id), output)
        [version] = reopened.document_history(summary_id)
        self.assertEqual(version["authorship"]["producing_model_id"], "synthetic-summary-model")
        reopened_db = reopened.service._project_store.db
        self.assertEqual(reopened_db.get_document_history(untouched_id), untouched_history)
        [request] = [event for event in reopened_db.get_audit_events("action.request.create_document")
                     if event not in initial_requests]
        self.assertIs(request["payload"]["confirmed"], True)
        self.assertEqual(request["payload"]["confirmation_source"], "user_ui")
        self.assertEqual(request["payload"]["source"], "model_tool")

    async def test_summary_uses_the_approved_filename_when_the_requested_name_is_taken(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            pane = app.query_one(DocumentPane)
            source = app._summary_source()
            slug = app._next_dynamic_slug("summary-short")
            filename = f"{source.title.removesuffix('.md')}_short_summary_{slug.split('-')[-1]}.md"
            existing = app._engine_adapter.create_document(
                category="Summaries", title=filename, content="Existing summary.", document_type="summary",
            )
            with patch.object(app.query_one(ProjectBrowserTree), "add_dynamic_entry",
                              wraps=app.query_one(ProjectBrowserTree).add_dynamic_entry) as add_entry:
                worker = app._request_summary("short", 100, source)
                assert worker is not None
                await pilot.pause()
                expected = "approved-summary-name.md"
                app.screen.query_one(f"#{DUPLICATE_RENAME_INPUT_ID}", Input).value = expected
                app.screen.query_one(f"#{DUPLICATE_RENAME_ID}", Button).press()
                result = await worker.wait()
                self.assertEqual(result.status, "completed")
                created = pane.active_document
                self.assertEqual((created.title, add_entry.call_args.kwargs["title"]), (expected, expected))
                self.assertEqual(Path(created.location).name, expected)
                self.assertEqual(app._engine_adapter.read_document(existing.id), "Existing summary.")

    async def test_summary_prompt_prefers_source_fidelity_to_target_length(self) -> None:
        backend = FakeBackend()
        app = ShellWorkflowTestApp(backend)
        async with app.run_test() as pilot:
            await pilot.pause()
            with patch.object(backend, "stream_reply", wraps=backend.stream_reply) as stream:
                result = await app._save_summary_from_inspector("short", 100, app._summary_source())
            self.assertEqual(result.status, "completed")
            prompt = stream.call_args.args[1][0].content
            self.assertIn("aiming for 100 words when the source supports it", prompt)
            self.assertIn("Use only claims supported by the source text", prompt)
            self.assertIn("Preserve its figures, qualifications, and limitations", prompt)
            self.assertIn("Use fewer words when needed", prompt)

    async def test_inspector_excerpt_summary_uses_only_captured_passage(self) -> None:
        from dataclasses import replace
        before = set(DOCUMENT_FIXTURES)
        backend = FakeBackend()
        app = ShellWorkflowTestApp(backend)
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                app._serialize_basket_context = lambda _entries: "Other full source content must not be summarized."
                original_context = app._shell_chat_context_model
                app._shell_chat_context_model = lambda: replace(original_context(), basket_contains_transcript=True)
                for kind, confidential in (("memo", False), ("summary", False), ("transcript", True)):
                    with self.subTest(kind=kind), patch.object(app, "_current_project_is_confidential", return_value=confidential):
                        text = "Captured passage only. " * 200
                        app._show_basket_subject(BasketEntry("captured", "excerpt", "Excerpt", "source.md", None, kind, "", (), text))
                        await pilot.pause()
                        self.assertTrue(app.query_one("#inspector-summary-actions").display)
                        self.assertLessEqual(len(str(app.query_one(f"#{INSPECTOR_EXCERPT_TEXT_ID}", Static).content)), 480)
                        source = app._summary_source()
                        self.assertTrue(source.is_excerpt)
                        await app._save_summary_from_inspector("short", 100, source)
                        await pilot.pause()
                        self.assertEqual(backend.last_context.document_content, text)
                        self.assertEqual(backend.last_context.basket_context, "")
                        self.assertFalse(backend.last_context.basket_contains_transcript)
                        self.assertEqual(backend.last_context.selected_text, "")
                        self.assertEqual(backend.last_context.document_type, kind)
                created = [slug for slug in set(DOCUMENT_FIXTURES) - before if slug.startswith("summary-short")]
                self.assertEqual(len(created), 3)
                self.assertTrue(all("_excerpt_" in DOCUMENT_FIXTURES[slug].title for slug in created))
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_inspector_document_and_basket_summary_controls_cover_all_types(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend())
        async with app.run_test() as pilot:
            await pilot.pause()
            fixture = app.query_one(DocumentPane).active_document
            for kind in ("draft", "memo", "literature", "summary", "transcript"):
                for confidential in (False, True):
                    with self.subTest(kind=kind, confidential=confidential), patch.object(app, "_current_project_is_confidential", return_value=confidential):
                        app._show_document_subject(replace(fixture, document_type=kind, is_transcript=kind == "transcript"))
                        await pilot.pause()
                        expected = kind != "transcript" or confidential
                        self.assertEqual(app.query_one("#inspector-summary-actions").display, expected)
                        self.assertEqual(app.query_one("#inspector-save-short-summary", Button).disabled, not expected)
                        app._show_basket_subject(BasketEntry("test", "document", "Document", "selected.md", None, kind, "", (), "Synthetic source."))
                        await pilot.pause()
                        self.assertEqual(app.query_one("#inspector-summary-actions").display, expected)
                        self.assertFalse(app.query_one("#inspector-document-history", Button).disabled)
            app.query_one(DocumentPane).set_document_view_status(fixture.slug, "source_deleted")
            app._show_document_subject(fixture)
            self.assertFalse(app.query_one("#inspector-summary-actions").display)
            self.assertFalse(app._summary_source().available)
            await pilot.pause()

    async def test_inspector_basket_summary_uses_selected_source_not_open_editor(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        backend = FakeBackend()
        app = ShellWorkflowTestApp(backend)
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                original = app.query_one(DocumentPane).active_document
                for kind, confidential in (("memo", False), ("summary", False), ("transcript", True)):
                    with self.subTest(kind=kind), patch.object(app, "_current_project_is_confidential", return_value=confidential):
                        title, content = f"selected-{kind}.md", f"Synthetic {kind} snapshot, not editor text."
                        app._show_basket_subject(BasketEntry("test", "document", "Document", title, None, kind, "", (), content))
                        source = app._summary_source()
                        await app._save_summary_from_inspector("short", 100, source)
                        await pilot.pause()
                        self.assertEqual(backend.last_mode, "summary")
                        self.assertEqual(backend.last_context.document_title, title)
                        self.assertEqual(backend.last_context.document_type, kind)
                        self.assertEqual(backend.last_context.document_content, content)
                        self.assertEqual(backend.last_context.selected_text, "")
                        self.assertIsNone(backend.last_context.selection_start)
                        self.assertEqual(DOCUMENT_FIXTURES[original.slug].content, original.content)
                self.assertEqual(len([slug for slug in DOCUMENT_FIXTURES if slug not in before and slug.startswith("summary-short")]), 3)
                app._show_basket_subject(BasketEntry("test", "document", "Document", "denied.md", None, "transcript", "", (), "Withheld transcript."))
                last_context = backend.last_context
                with patch.object(app, "_current_project_is_confidential", return_value=False):
                    await app._save_summary_from_inspector("short", 100, app._summary_source())
                self.assertIs(backend.last_context, last_context)
                for source_status in ("trashed", "source_deleted"):
                    app._show_basket_subject(BasketEntry("test", "document", "Document", "removed.md", None, "memo", "", (), "Retained memo.", source_status=source_status))
                    self.assertFalse(app.query_one("#inspector-summary-actions").display)
                    await app._save_summary_from_inspector("short", 100, app._summary_source())
                    self.assertIs(backend.last_context, last_context)
                    await pilot.pause()
                await pilot.pause()
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    def setUp(self) -> None:
        self._previous_projects_dir = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
        self._previous_local_developer = os.environ.get("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER")
        self._projects_tmp = tempfile.TemporaryDirectory()
        settings = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(Path(settings) / "settings.json"),
        }))
        os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = self._projects_tmp.name
        os.environ["EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"] = "1"

    def tearDown(self) -> None:
        if self._previous_projects_dir is None:
            os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
        else:
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = self._previous_projects_dir
        if self._previous_local_developer is None:
            os.environ.pop("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER", None)
        else:
            os.environ["EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"] = self._previous_local_developer
        self._projects_tmp.cleanup()

    def test_palette_includes_summary_shortcuts(self) -> None:
        commands = {(command.key, command.label) for command in default_palette_commands()}
        self.assertIn(("palette", "New Project"), commands)
        self.assertIn(("palette", "Project Browser"), commands)
        self.assertIn(("palette", "Change projects directory"), commands)
        self.assertIn(("palette", "Model Settings"), commands)
        self.assertIn(("ctrl+shift+1", "Save Short Summary"), commands)
        self.assertIn(("ctrl+shift+2", "Save Medium Summary"), commands)
        self.assertIn(("ctrl+shift+3", "Save Long Summary"), commands)
        self.assertIn(("ctrl+shift+e", "Add excerpt"), commands)
        self.assertIn(("ctrl+shift+t", "New transcript"), commands)
        self.assertIn(("ctrl+shift+g", "Draft"), commands)
        self.assertIn(("ctrl+shift+w", "Rewrite"), commands)
        self.assertIn(("shift+enter", "Accept proposal"), commands)
        self.assertIn(("escape", "Reject proposal"), commands)
        self.assertIn(("ctrl+shift+x", "Save transcript"), commands)
        self.assertIn(("ctrl+shift+v", "Compact chat"), commands)
        self.assertIn(("ctrl+shift+u", "Update item"), commands)
        self.assertIn(("ctrl+r", "Restart Exegesis"), commands)

    async def test_system_palette_keeps_screenshot_but_omits_duplicate_quit_and_theme(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            names = {command.title for command in app.get_system_commands(app.screen)}
            self.assertNotIn("Quit", names)
            self.assertIn("Screenshot", names)
            self.assertNotIn("Theme", names)

    async def test_basket_default_height_keeps_editor_and_notebook_fractions(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            self.assertEqual(app.query_one("#basket-pane").styles.height.value, 15)
            self.assertEqual(app.query_one("#basket-pane").styles.min_height.value, 8)
            self.assertEqual(app.query_one("#document-pane").styles.height.value, 2)
            self.assertEqual(app.query_one("#workflow-pane").styles.height.value, 1.4)
            self.assertEqual(app.query_one("#workflow-pane").styles.min_height.value, 12)

    def test_palette_omits_restart_outside_local_developer_mode(self) -> None:
        os.environ.pop("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER", None)
        commands = {(command.key, command.label) for command in default_palette_commands()}

        self.assertIn(("palette", "New Project"), commands)
        self.assertIn(("palette", "Project Browser"), commands)
        self.assertNotIn(("ctrl+r", "Restart Exegesis"), commands)

    def test_palette_commands_are_wired_to_shell_actions(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        self.assertIn(ExegesisCommandProvider, app.COMMANDS)
        for command in default_palette_commands():
            with self.subTest(command=command.label):
                if command.action_id:
                    from exegesis_textual.actions.registry import get_app_action_spec
                    self.assertIsNotNone(get_app_action_spec(command.action_id, include_local_developer=True))
                    self.assertTrue(callable(app.dispatch_app_action))
                else:
                    self.assertTrue(callable(getattr(app, f"action_{command.action}", None)))

    def test_shell_command_shortcuts_are_priority_bindings(self) -> None:
        bindings = {(binding.key, binding.action): binding.priority for binding in ShellWorkflowTestApp.BINDINGS}
        expected_priority = {
            ("ctrl+p", "show_palette"),
            ("ctrl+r", "restart_exegesis"),
            ("ctrl+s", "save_current_document"),
            ("ctrl+shift+e", "add_excerpt_to_basket"),
            ("ctrl+shift+b", "add_file_to_basket"),
            ("ctrl+shift+d", "create_draft"),
            ("ctrl+shift+m", "create_memo"),
            ("ctrl+shift+s", "create_summary"),
            ("ctrl+shift+t", "create_transcript"),
            ("ctrl+shift+l", "create_literature"),
            ("ctrl+shift+f", "create_folder"),
            ("ctrl+shift+u", "update_selected_project_item"),
            ("ctrl+shift+i", "import_document"),
            ("ctrl+shift+r", "restore_selected_trash_item"),
            ("ctrl+shift+delete", "permanently_delete_selected_trash_item"),
            ("ctrl+shift+backspace", "permanently_delete_selected_trash_item"),
            ("ctrl+shift+1", "save_short_summary"),
            ("ctrl+shift+2", "save_medium_summary"),
            ("ctrl+shift+3", "save_long_summary"),
            ("ctrl+enter", "terminal_search"),
            ("ctrl+shift+g", "terminal_draft"),
            ("ctrl+shift+w", "terminal_rewrite"),
            ("shift+enter", "terminal_accept_proposal"),
            ("escape", "terminal_reject_proposal"),
            ("ctrl+shift+n", "terminal_new_chat"),
            ("ctrl+shift+x", "terminal_save"),
            ("ctrl+shift+v", "terminal_compact"),
        }
        for key_action in expected_priority:
            with self.subTest(binding=key_action):
                self.assertTrue(bindings.get(key_action))
        self.assertNotIn(("palette", "new_project"), bindings)
        self.assertNotIn(("palette", "open_project_browser"), bindings)
        self.assertNotIn(("palette", "change_projects_directory"), bindings)

    async def test_shell_omits_internal_header_but_keeps_footer_palette_and_restart(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual(len(app.query(Header)), 0)
            footer_button_ids = [
                button.id
                for button in app.query("#shell-footer-actions Button")
            ]
            self.assertEqual(footer_button_ids, [FOOTER_RESTART_ID, FOOTER_RESET_ID, FOOTER_PALETTE_ID, FOOTER_LOCK_ID, FOOTER_QUIT_ID])
            positions = [app.query_one(f"#{identifier}").region.x for identifier in footer_button_ids]
            self.assertEqual(positions, sorted(positions))
            self.assertEqual(app.query_one(f"#{FOOTER_PALETTE_ID}", Button).label.plain, "Ctrl+P Palette")
            self.assertEqual(app.query_one(f"#{FOOTER_QUIT_ID}", Button).label.plain, "Ctrl+Q Quit")
            self.assertEqual(app.query_one(f"#{FOOTER_RESTART_ID}", Button).label.plain, "Ctrl+R Restart")

    async def test_shell_omits_restart_footer_outside_local_developer_mode(self) -> None:
        os.environ.pop("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER", None)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()

            self.assertEqual(len(app.query(f"#{FOOTER_RESTART_ID}")), 0)
            footer_button_ids = [
                button.id
                for button in app.query("#shell-footer-actions Button")
            ]
            self.assertEqual(footer_button_ids, [FOOTER_PALETTE_ID, FOOTER_LOCK_ID, FOOTER_QUIT_ID])
            positions = [app.query_one(f"#{identifier}").region.x for identifier in footer_button_ids]
            self.assertEqual(positions, sorted(positions))
            self.assertEqual(app.query_one(f"#{FOOTER_QUIT_ID}", Button).label.plain, "Ctrl+Q Quit")
            self.assertEqual(app.query_one(f"#{FOOTER_PALETTE_ID}", Button).label.plain, "Ctrl+P Palette")

    async def test_project_top_actions_use_stacked_full_width_button_chrome(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(180, 54)) as pilot:
            await pilot.pause()
            new_project = app.query_one("#project-new-project", Button)
            project_browser = app.query_one("#project-open-project", Button)
            project_header = app.query_one("#project-header", Static)

            self.assertEqual(new_project.styles.width.value, 100)
            self.assertEqual(project_browser.styles.width.value, 100)
            self.assertEqual(new_project.region.height, 1)
            self.assertEqual(project_browser.region.height, 1)
            self.assertEqual(project_browser.label.plain, "Project Browser")
            self.assertEqual(project_header.styles.height.value, 3)
            self.assertEqual(project_header.styles.min_height.value, 3)
            self.assertEqual(project_header.styles.width.value, 1)
            self.assertEqual(project_header.styles.content_align_horizontal, "center")
            self.assertEqual(project_header.styles.content_align_vertical, "middle")
            self.assertEqual(project_header.styles.border.left[0], "")
            self.assertEqual(project_header.styles.border.right[0], "")
            project_header.focus()
            await pilot.pause()
            self.assertEqual(str(project_header.styles.background), "Color(0, 255, 0)")
            self.assertEqual(str(project_header.styles.color), "Color(18, 18, 18)")

    async def test_new_project_modal_has_one_create_action(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(140, 50)) as pilot:
            await app.push_screen(NewProjectModal())
            await pilot.pause()

            modal = app.screen.query_one("#project-name-modal")
            create = app.screen.query_one("#project-name-create", Button)
            cancel = app.screen.query_one("#project-name-cancel", Button)

            self.assertEqual(modal.styles.width.value, 86)
            self.assertEqual(create.styles.width.value, 20)
            self.assertEqual(cancel.styles.width.value, 16)
            self.assertFalse(list(app.screen.query("#project-name-create-confidential")))
            self.assertEqual(cancel.label.plain, "Cancel")

    async def test_project_browser_modal_uses_tall_project_list(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        projects = [ProjectRecord(f"Project {index}", f"project-{index}") for index in range(1, 12)]
        async with app.run_test() as pilot:
            await app.push_screen(OpenProjectModal(projects))
            await pilot.pause()

            modal = app.screen.query_one("#project-picker-modal")
            options = app.screen.query_one(f"#{PROJECT_PICKER_OPTIONS_ID}", OptionList)
            self.assertEqual(modal.styles.height.value, 28)
            self.assertEqual(options.styles.height.value, 1)

    async def test_duplicate_modal_rename_input_allows_backspace(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await app.push_screen(DuplicateDocumentModal("memo_01.md", "memos/memo_01.md"))
            await pilot.pause()

            rename_input = app.screen.query_one(f"#{DUPLICATE_RENAME_INPUT_ID}", Input)
            self.assertTrue(rename_input.has_focus)
            await pilot.press("backspace")
            await pilot.pause()

            self.assertEqual(rename_input.value, "memo_01.m")

    async def test_rename_modals_space_buttons_below_input(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await app.push_screen(RenameActiveProjectModal("Field Project"))
            await pilot.pause()
            active_input = app.screen.query_one(f"#{PROJECT_RENAME_ACTIVE_INPUT_ID}", Input)
            self.assertEqual(active_input.styles.margin.bottom, 1)
            buttons = list(app.screen.query(".project-modal-actions Button"))
            self.assertEqual([button.label.plain for button in buttons], ["Rename", "Cancel"])
            self.assertEqual([button.region.height for button in buttons], [3, 3])

    async def test_notebook_snapshot_restores_unsent_text_without_submitting_it(self) -> None:
        from exegesis_engine.api.notebook_metadata import load_shared_notebook
        from exegesis_textual.services.notebook_state import storage_snapshot
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(180, 80)) as pilot:
            pane = app.query_one(WorkflowPane)
            composer = pane.query_one("#workflow-composer-input", Input)
            composer.value = "An unsent Unicode draft: café."
            snapshot = storage_snapshot(pane.project_snapshot())
            self.assertEqual(snapshot["composer_draft"], composer.value)
            await pane.reset_for_project(snapshot)
            self.assertEqual(composer.value, "An unsent Unicode draft: café.")
            self.assertFalse(pane.active_chat.generating)
            self.assertEqual(pane.active_chat.messages, [])
            database = Mock()
            database.get_project_metadata.return_value = {**snapshot, "composer_draft": 42}
            with self.assertRaisesRegex(ValueError, "unsent text"):
                load_shared_notebook(database, prefer_confidential=False)
            legacy = {k: v for k, v in snapshot.items() if k != "composer_draft"}
            database.get_project_metadata.return_value = legacy
            self.assertEqual(load_shared_notebook(database, prefer_confidential=False).get("composer_draft", ""), "")
            await pane.reset_for_project(legacy)
            self.assertEqual(composer.value, "")

    async def test_projects_directory_modal_can_create_and_select_new_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await app.push_screen(SelectProjectsDirectoryModal(Path(tmp)))
                await pilot.pause()

                self.assertEqual(app.screen.query_one("#projects-directory-select", Button).variant, "primary")
                self.assertEqual(app.screen.query_one(f"#{PROJECTS_DIRECTORY_CREATE_FOLDER_ID}", Button).variant, "warning")
                folder_input = app.screen.query_one(f"#{PROJECTS_DIRECTORY_NEW_FOLDER_INPUT_ID}", Input)
                folder_input.value = "new project home"
                app.screen.query_one(f"#{PROJECTS_DIRECTORY_CREATE_FOLDER_ID}", Button).press()
                await pilot.pause()

                expected = Path(tmp) / "new project home"
                self.assertTrue(expected.exists())
                self.assertEqual(app.screen._current_dir, expected.resolve())
                self.assertEqual(str(app.screen.query_one(f"#{PROJECTS_DIRECTORY_PATH_ID}", Static).render()), str(expected.resolve()))

    async def test_change_projects_directory_confirmation_cancel_preserves_current_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = str(Path(tmp) / "initial-projects")
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    await pilot.pause()

                    original_root, original_adapter = app._project_root, app._engine_adapter
                    original_project_id = original_adapter.service._project_store.db.get_project_id()
                    selected = Path(tmp) / "selected-projects"
                    with patch("exegesis_textual.layout.project_controller.save_textual_projects_dir") as save_projects_dir:
                        app._handle_projects_directory_result(selected)
                        deadline = asyncio.get_running_loop().time() + 15
                        while getattr(app.screen, "title_text", None) != "Move All Projects":
                            self.assertLess(asyncio.get_running_loop().time(), deadline)
                            await pilot.pause(0.05)
                        await pilot.click("#trust-cancel")
                        await app._projects_relocation_worker.wait()

                    self.assertEqual(app._projects_base_dir, original_root.parent)
                    self.assertEqual(app._project_root, original_root)
                    self.assertIs(app._engine_adapter, original_adapter)
                    self.assertEqual(original_adapter.service._project_store.db.get_project_id(), original_project_id)
                    self.assertFalse(selected.exists())
                    self.assertTrue(_project_content_exists(app, original_root / "drafts" / "current_draft.md"))
                    save_projects_dir.assert_not_called()
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_basket_delete_key_removes_selected_item(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.action_add_file_to_basket()
            await pilot.pause()

            basket = app.query_one(BasketPane)
            document_list = basket.query_one(f"#{BASKET_DOCUMENTS_LIST_ID}", OptionList)
            document_list.focus()
            document_list.highlighted = 0
            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                await pilot.press("delete")
                await pilot.pause()
                dispatch.assert_awaited_once_with("remove_basket_item", source="shortcut")

            self.assertEqual(basket.entries, {})
            self.assertEqual(app._engine_adapter.state.basket.items, [])
            workflow = app.query_one(WorkflowPane)
            self.assertEqual(workflow.active_chat.context_available, workflow._context_available_text(workflow.active_chat))

            active = app.query_one(DocumentPane).active_document
            self.assertEqual(app._inspector_summary_source.document_slug, active.slug)
            self.assertEqual(app._summary_source().content, active.content)
            self.assertTrue(app.query_one("#inspector-summary-actions").display)
            self.assertTrue(document_list.has_focus)

    async def test_basket_delete_button_dispatches_and_model_cannot_remove(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.action_add_file_to_basket()
            await pilot.pause()

            basket = app.query_one(BasketPane)
            document_list = basket.query_one(f"#{BASKET_DOCUMENTS_LIST_ID}", OptionList)
            document_list.highlighted = 0
            [item] = app._engine_adapter.state.basket.items
            self.assertNotIn("remove_basket_item", {tool.name for tool in provider_tool_specs()})
            refused = await app.dispatch_app_action("remove_basket_item", source="model_tool", confirmed=True)
            self.assertEqual(refused.status, "refused")
            self.assertIn(item.id, basket.entries)
            self.assertEqual(app._engine_adapter.state.basket.items, [item])

            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                self.assertTrue(await pilot.click(f"#{TOP_DELETE_ID}"))
                await pilot.pause()
                dispatch.assert_awaited_once_with("remove_basket_item", source="button")

            self.assertEqual(basket.entries, {})
            self.assertEqual(app._engine_adapter.state.basket.items, [])

    async def test_basket_removal_inspects_open_document_not_removed_or_remaining_items(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.action_add_file_to_basket()
            await app.query_one(DocumentPane).open_document("project-demo-essay")
            await pilot.pause()
            await app.action_add_file_to_basket()
            await app.query_one(DocumentPane).open_document("project-longform-essay")
            await pilot.pause()
            active = app.query_one(DocumentPane).active_document
            basket = app.query_one(BasketPane)
            document_list = basket.query_one(f"#{BASKET_DOCUMENTS_LIST_ID}", OptionList)
            self.assertEqual(len(basket.entries), 2)
            for remaining in (1, 0):
                document_list.focus()
                document_list.highlighted = 0
                await pilot.press("delete")
                await pilot.pause()
                self.assertEqual(len(basket.entries), remaining)
                self.assertEqual(app.query_one(DocumentPane).active_document.slug, active.slug)
                self.assertEqual(app._inspector_summary_source.document_slug, active.slug)
                self.assertEqual(app._summary_source().document_type, "summary")
                self.assertEqual(app._summary_source().content, active.content)
                self.assertTrue(app.query_one("#inspector-summary-actions").display)
                self.assertFalse(app.query_one("#inspector-document-history", Button).disabled)
                self.assertTrue(document_list.has_focus)

    async def test_restart_action_saves_dirty_documents_and_exits_for_launcher(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test():
            app._save_dirty_documents = Mock(return_value=True)  # type: ignore[method-assign]
            with patch.object(app, "exit") as exit_app, patch.object(app, "run_worker") as worker:
                app.action_restart_exegesis()
                exit_app.assert_not_called()
                await worker.call_args.args[0]
                app._save_dirty_documents.assert_called_once()
                exit_app.assert_called_once_with(result="restart")

    async def test_native_palette_provider_finds_actions_by_search_text(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            provider = ExegesisCommandProvider(app.screen)
            hits = [hit async for hit in provider.search("save document")]
            labels = {hit.text for hit in hits}
            self.assertIn("Save document", labels)
            self.assertTrue(hasattr(app, "action_save_current_document"))

    async def test_new_folder_modal_names_category_instead_of_category_root(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(140, 50)) as pilot:
            await app.push_screen(NewProjectFolderModal("Memos", ""))
            await pilot.pause()

            subtitle = str(app.screen.query_one("#project-modal-subtitle", Static).render())
            self.assertEqual(subtitle, "Create a folder in Memos")
            self.assertNotIn("category root", subtitle)
            self.assertNotIn("Memos: Memos", subtitle)
            field = app.screen.query_one("#project-folder-input", Input)
            instructions = app.screen.query_one("#project-modal-subtitle", Static)
            create = app.screen.query_one("#project-folder-create", Button)
            self.assertEqual(field.region.y - instructions.region.bottom, 1)
            self.assertEqual(field.region.y - instructions.region.bottom, create.region.y - field.region.bottom)

            await app.pop_screen()
            await app.push_screen(NewProjectFolderModal("Memos", "fieldwork/round_1"))
            await pilot.pause()
            subtitle = str(app.screen.query_one("#project-modal-subtitle", Static).render())
            self.assertEqual(subtitle, "Create a folder in Memos: fieldwork/round_1")
            field = app.screen.query_one("#project-folder-input", Input)
            instructions = app.screen.query_one("#project-modal-subtitle", Static)
            create = app.screen.query_one("#project-folder-create", Button)
            self.assertEqual(field.region.y - instructions.region.bottom, 1)
            self.assertEqual(field.region.y - instructions.region.bottom, create.region.y - field.region.bottom)

    async def test_update_item_modal_uses_folder_picker_and_single_click_cancel(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        results: list[tuple[str, str] | None] = []
        async with app.run_test(size=(140, 50)) as pilot:
            await app.push_screen(
                UpdateProjectItemModal("memo.md", "Memos", "folder-a", ("folder-a", "folder-b/nested")),
                callback=results.append,
            )
            await pilot.pause()

            picker = app.screen.query_one(UpdateFolderPickerTree)
            self.assertEqual(picker.selected_folder, "folder-a")
            picker.select_folder("folder-b/nested")
            await picker.run_action("select_cursor")
            await pilot.pause()

            self.assertIn(
                "folder-b/nested",
                str(app.screen.query_one(f"#{PROJECT_UPDATE_SELECTED_FOLDER_ID}", Static).render()),
            )
            self.assertEqual(str(app.screen.query_one(f"#{PROJECT_UPDATE_CONFIRM_ID}", Button).label), "Update Item")
            self.assertEqual(str(app.screen.query_one(f"#{PROJECT_UPDATE_CANCEL_ID}", Button).label), "Cancel")
            await pilot.click(f"#{PROJECT_UPDATE_CANCEL_ID}")
            await pilot.pause()

            self.assertEqual(results, [None])
            self.assertEqual(app.screen.id, "_default")

    async def test_update_item_modal_confirm_returns_selected_folder(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        results: list[tuple[str, str] | None] = []
        async with app.run_test(size=(140, 50)) as pilot:
            await app.push_screen(
                UpdateProjectItemModal("memo.md", "Memos", "", ("folder-a", "folder-b/nested")),
                callback=results.append,
            )
            await pilot.pause()

            picker = app.screen.query_one(UpdateFolderPickerTree)
            picker.select_folder("folder-b/nested")
            await picker.run_action("select_cursor")
            await pilot.pause()
            app.screen.query_one(f"#{PROJECT_UPDATE_TITLE_INPUT_ID}", Input).value = "updated.md"
            await pilot.click(f"#{PROJECT_UPDATE_CONFIRM_ID}")
            await pilot.pause()

            self.assertEqual(results, [("updated.md", "folder-b/nested")])

    async def test_top_short_summary_button_saves_summary_document(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.click(f"#{TOP_SAVE_SHORT_SUMMARY_ID}")
                await pilot.pause()
                await pilot.pause()
                created = [slug for slug in DOCUMENT_FIXTURES if slug not in before and slug.startswith("summary-short")]
                self.assertEqual(len(created), 1)
                self.assertEqual(DOCUMENT_FIXTURES[created[0]].document_type, "summary")
                self.assertEqual(app._backend.last_mode, "summary")
                summary_id = app._document_id_by_slug[created[0]]
                self.assertTrue(_project_content_exists(app, Path(self._projects_tmp.name) / "demo-project" / summary_id))
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_summary_generation_shows_progress_modal_until_complete(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        backend = SlowSummaryBackend()
        app = ShellWorkflowTestApp(backend)
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.click(f"#{TOP_SAVE_SHORT_SUMMARY_ID}")
                await asyncio.wait_for(backend.started.wait(), timeout=1)
                await pilot.pause()

                self.assertIsNotNone(app.screen.query_one(f"#{SUMMARY_PROGRESS_MODAL_ID}"))

                backend.release.set()
                await pilot.pause()
                await pilot.pause()

                created = [slug for slug in DOCUMENT_FIXTURES if slug not in before and slug.startswith("summary-short")]
                self.assertEqual(len(created), 1)
                self.assertEqual(DOCUMENT_FIXTURES[created[0]].document_type, "summary")
                with self.assertRaises(Exception):
                    app.screen.query_one(f"#{SUMMARY_PROGRESS_MODAL_ID}")
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_summary_generation_cancel_discards_partial_summary(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        backend = SlowSummaryBackend()
        app = ShellWorkflowTestApp(backend)
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.click(f"#{TOP_SAVE_SHORT_SUMMARY_ID}")
                await asyncio.wait_for(backend.started.wait(), timeout=1)
                await pilot.pause()

                await pilot.click(f"#{SUMMARY_PROGRESS_CANCEL_ID}")
                await pilot.pause()

                self.assertEqual(backend.cancelled_chats, ["inspector-summary-short"])
                backend.release.set()
                await pilot.pause()
                await pilot.pause()

                created = [slug for slug in DOCUMENT_FIXTURES if slug not in before and slug.startswith("summary-short")]
                self.assertEqual(created, [])
                with self.assertRaises(Exception):
                    app.screen.query_one(f"#{SUMMARY_PROGRESS_MODAL_ID}")
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_top_terminal_search_button_routes_to_search(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "anchor"
            await pilot.click(f"#{TOP_TERMINAL_SEARCH_ID}")
            await pilot.pause()
            self.assertIsInstance(app.query_one(WorkflowPane).active_chat.history_entries[-1], HistorySearchEntry)

    async def test_notebook_search_shortcut_dispatches_the_composer_query(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=False))
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test() as pilot:
            await pilot.pause()
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "anchor"
            composer.focus()
            with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                await pilot.press("ctrl+enter")
                await pilot.pause()
            dispatch.assert_awaited_once_with("search_documents", source="shortcut")
            entry = app.query_one(WorkflowPane).active_chat.history_entries[-1]
            self.assertIsInstance(entry, HistorySearchEntry)
            self.assertEqual(entry.query, "anchor")
            self.assertTrue(entry.results)
            self.assertEqual(composer.value, "")

    async def test_top_terminal_draft_button_routes_to_workflow(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Draft a sharper paragraph"
                await pilot.click(f"#{TOP_TERMINAL_DRAFT_ID}")
                await pilot.pause()
                self.assertEqual(app._backend.last_mode, "draft")
                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, original)
                draft_cards = [
                    entry for entry in app.query_one(WorkflowPane).active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)
                ]
                self.assertEqual(len(draft_cards), 1)
                self.assertTrue(draft_cards[0].patch_id.startswith("draft-"))
                self.assertTrue(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))
                document_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
                self.assertEqual(app._engine_adapter.read_document(document_id), original)
                app.on_workflow_pane_patch_decision_requested(
                    WorkflowPane.PatchDecisionRequested(app.query_one(WorkflowPane), draft_cards[0].patch_id, "apply")
                )
                await pilot.pause()
                self.assertIn("Drafted paragraph.", DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content)
                self.assertEqual(app._engine_adapter.read_document(document_id), DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content)
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_top_notebook_proposal_buttons_are_visible(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test(size=(120, 52)) as pilot:
            await pilot.pause()

            notebook_row = app.query_one(f"#{COMMAND_BAR_NOTEBOOK_ID}")
            notebook_controls = list(notebook_row.query(Button))
            self.assertEqual(len(notebook_controls), 3)
            self.assertEqual(notebook_row.region.height, 1)
            self.assertLessEqual(abs((notebook_controls[0].region.x - notebook_row.content_region.x)
                                    - (notebook_row.content_region.right - notebook_controls[-1].region.right)), 1)
            for button in [*notebook_controls, app.query_one(f"#{TOP_TERMINAL_ACCEPT_ID}", Button),
                           app.query_one(f"#{TOP_TERMINAL_REJECT_ID}", Button)]:
                with self.subTest(control=button.id):
                    self.assertTrue(button.display and button.visible and button.is_attached)
                    self.assertEqual(button.region.height, 1)
                    self.assertTrue(button.parent.content_region.contains_region(button.region))
                    self.assertTrue(app.screen.region.contains_region(button.region))
                    self.assertGreaterEqual(button.content_region.width, button.label.cell_length)
            self.assertEqual(app.query_one(f"#{TOP_TERMINAL_ACCEPT_ID}", Button).label.plain, "Shift+Enter Accept")
            self.assertEqual(app.query_one(f"#{TOP_TERMINAL_REJECT_ID}", Button).label.plain, "Esc Reject")
            self.assertEqual(app.query_one(f"#{TOP_TERMINAL_NEW_CHAT_ID}", Button).label.plain, "Ctrl+Shift+N New Chat")

    async def test_shift_enter_accepts_active_notebook_proposal(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Draft a sharper paragraph"
                app.query_one(WorkflowPane).draft_into_document()
                await pilot.pause()
                await pilot.pause()

                self.assertTrue(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))

                await pilot.press("shift+enter")
                await pilot.pause()
                await pilot.pause()

                self.assertIn("Drafted paragraph.", DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content)
                self.assertFalse(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))
                document_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
                self.assertEqual(app._engine_adapter.read_document(document_id), DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content)
                selection = app.query_one(DocumentPane).current_selection_snapshot()
                self.assertIsNotNone(selection)
                self.assertEqual(selection.selected_text, "Drafted paragraph.")
                self.assertEqual(getattr(app.focused, "id", None), WORKFLOW_COMPOSER_INPUT_ID)
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_shift_enter_accepts_active_notebook_proposal_from_document_focus(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Draft a sharper paragraph"
                app.query_one(WorkflowPane).draft_into_document()
                await pilot.pause()
                await pilot.pause()

                self.assertTrue(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))
                app.query_one(DocumentPane).focus_editor()
                await pilot.pause()

                await pilot.press("shift+enter")
                await pilot.pause()

                self.assertIn("Drafted paragraph.", DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content)
                self.assertFalse(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_escape_rejects_active_notebook_proposal(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Draft a sharper paragraph"
                app.query_one(WorkflowPane).draft_into_document()
                await pilot.pause()
                await pilot.pause()

                self.assertTrue(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))

                await pilot.press("escape")
                await pilot.pause()

                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, original)
                self.assertFalse(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))
                self.assertNotIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_escape_rejects_active_notebook_proposal_from_card_focus(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        try:
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Draft a sharper paragraph"
                app.query_one(WorkflowPane).draft_into_document()
                await pilot.pause()
                await pilot.pause()

                self.assertTrue(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))
                app.query_one("#rewrite-apply", Button).focus()
                await pilot.pause()

                await pilot.press("escape")
                await pilot.pause()

                self.assertEqual(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content, original)
                self.assertFalse(app.query_one(DocumentPane).has_pending_preview(CURRENT_DRAFT_SLUG))
        finally:
            DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_shift_enter_confirms_active_action_request_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=False))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    created = await app.dispatch_app_action(
                        "create_memo",
                        {"title": "Shortcut Delete Memo"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(created.status, "completed")

                    workflow = app.query_one(WorkflowPane)
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Delete Shortcut Delete Memo."
                    workflow.send_active_message()
                    await pilot.pause()
                    self.assertTrue(any(isinstance(entry, HistoryActionRequestEntry) for entry in workflow.active_chat.history_entries))

                    await pilot.press("shift+enter")
                    for _ in range(6):
                        await pilot.pause()
                        if app._trash_id_by_slug:
                            break

                    self.assertEqual(len(app._trash_id_by_slug), 1)
                    self.assertFalse(any(isinstance(entry, HistoryActionRequestEntry) for entry in workflow.active_chat.history_entries))
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_escape_cancels_active_action_request_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                app = ShellWorkflowTestApp(FakeBackend(configured=False))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    created = await app.dispatch_app_action(
                        "create_memo",
                        {"title": "Shortcut Cancel Memo"},
                        source="model_tool",
                        confirmed=True,
                    )
                    await pilot.pause()
                    self.assertEqual(created.status, "completed")

                    workflow = app.query_one(WorkflowPane)
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Delete Shortcut Cancel Memo."
                    workflow.send_active_message()
                    await pilot.pause()
                    self.assertTrue(any(isinstance(entry, HistoryActionRequestEntry) for entry in workflow.active_chat.history_entries))

                    await pilot.press("escape")
                    await pilot.pause()

                    self.assertFalse(app._trash_id_by_slug)
                    self.assertFalse(any(isinstance(entry, HistoryActionRequestEntry) for entry in workflow.active_chat.history_entries))
                    self.assertTrue(
                        any(
                            isinstance(entry, HistoryActionResultEntry)
                            and entry.action_id == "move_document_to_trash"
                            and entry.status == "refused"
                            for entry in workflow.active_chat.history_entries
                        )
                    )
            finally:
                if previous is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous

    async def test_top_terminal_new_chat_button_creates_chat(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            self.assertEqual(len(app.query_one(WorkflowPane)._open_tabs), 1)
            await pilot.click(f"#{TOP_TERMINAL_NEW_CHAT_ID}")
            await pilot.pause()
            self.assertEqual(len(app.query_one(WorkflowPane)._open_tabs), 2)

    async def test_new_chats_skip_restored_chat_ids_after_a_gap(self) -> None:
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test():
            workflow = app.query_one(WorkflowPane)
            await workflow.reset_for_project({"version": 1, "chats": [{"slug": "chat-03", "title": "Restored chat"}]})
            restored = workflow.chats["chat-03"]

            for slug in ("chat-02", "chat-04"):
                await workflow.new_chat()
                self.assertEqual(workflow.active_chat.slug, slug)

            self.assertIs(workflow.chats["chat-03"], restored)
            self.assertIn("chat-03", workflow._open_tabs)

    async def test_terminal_new_chat_shortcut_creates_chat(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            self.assertEqual(len(workflow._open_tabs), 1)

            await pilot.press("ctrl+shift+n")
            await pilot.pause()

            self.assertEqual(len(workflow._open_tabs), 2)

    async def test_ctrl_w_closes_chat_when_notebook_has_focus(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            await workflow.new_chat()
            await pilot.pause()
            self.assertEqual(len(workflow._open_tabs), 2)

            workflow.focus_editor()
            await pilot.pause()
            await pilot.press("ctrl+w")
            await pilot.pause()

            self.assertEqual(len(workflow._open_tabs), 1)
            self.assertEqual(workflow.active_chat.slug, "chat-main")

    async def test_model_close_chat_action_closes_secondary_chat_only(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            await workflow.new_chat()
            await pilot.pause()

            result = await app.dispatch_app_action("close_chat", {}, source="model_tool", confirmed=True)
            await pilot.pause()

            self.assertEqual(result.status, "completed")
            self.assertEqual(len(workflow._open_tabs), 1)
            self.assertEqual(workflow.active_chat.slug, "chat-main")

            main_result = await app.dispatch_app_action("close_chat", {}, source="model_tool", confirmed=True)

            self.assertEqual(main_result.status, "refused")
            self.assertEqual(len(workflow._open_tabs), 1)
            self.assertEqual(workflow.active_chat.slug, "chat-main")

    async def test_close_chat_action_card_does_not_append_result_to_main_chat(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            secondary = await workflow.new_chat()
            request = HistoryActionRequestEntry(
                "close_chat",
                "Close chat",
                "Close chat requires confirmation before Exegesis changes project state.",
            )
            secondary.history_entries.append(request)
            await pilot.pause()

            await workflow.on_action_request_card_confirm_requested(ActionRequestCard.ConfirmRequested(ActionRequestCard(request), request))
            await pilot.pause()

            self.assertEqual(workflow.active_chat.slug, "chat-main")
            self.assertFalse(any(isinstance(entry, HistoryActionResultEntry) for entry in workflow.active_chat.history_entries))
            self.assertTrue(any(isinstance(entry, HistoryActionResultEntry) for entry in secondary.history_entries))

    async def test_save_transcript_requires_a_named_requester_and_preserves_decline(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        self.enterContext(patch.dict(DOCUMENT_FIXTURES))
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test() as pilot:
            await pilot.pause()
            adapter = app._engine_adapter
            draft_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
            draft = adapter.read_document(draft_id)
            draft_history = adapter.document_history(draft_id)
            item_ids = {item.id for item in adapter.list_project_items()}
            db = adapter.service._project_store.db
            create_requests = db.get_audit_events("action.request.create_document")

            for arguments in ({"confirmed": True}, {}, {"source": "button", "confirmed": False}):
                with self.subTest(arguments=arguments):
                    result = await app.dispatch_app_action("save_transcript", **arguments)
                    new_item_ids = {item.id for item in adapter.list_project_items()} - item_ids
                    self.assertEqual((result.status, new_item_ids), ("pending_confirmation", set()))

        reopened = ShellEngineAdapter()
        self.addCleanup(reopened.service.close)
        reopened.open_project(app._project_root)
        self.assertEqual({item.id for item in reopened.list_project_items()}, item_ids)
        self.assertEqual(reopened.read_document(draft_id), draft)
        self.assertEqual(reopened.document_history(draft_id), draft_history)
        self.assertEqual(reopened.service._project_store.db.get_audit_events("action.request.create_document"), create_requests)

    def _assert_notebook_archive_confirmation(self, reopened, archive_id: str, source: str) -> None:
        db = reopened.service._project_store.db
        [version] = reopened.document_history(archive_id)
        event_id = version["metadata"]["event_id"]
        self.assertTrue(db.verify_causal_envelope(event_id))
        [observation] = [
            row["payload"] for row in db.get_audit_events("document.created")
            if row["payload"].get("canonical_mutation_event_id") == event_id
        ]
        request_id = observation["request_id"]
        [request] = [
            row["payload"] for row in db.get_audit_events("action.request.create_document")
            if row["payload"].get("request_id") == request_id
        ]
        [response] = [
            row["payload"] for row in db.get_audit_events("action.response.create_document")
            if row["payload"].get("request_id") == request_id
        ]
        self.assertIs(request["confirmed"], True)
        self.assertEqual((request["source"], request["confirmation_source"], response["source"], response["status"]),
                         (source, source, source, "completed"))

    async def test_top_terminal_save_button_saves_transcript(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Say hello"
                app.query_one(WorkflowPane).send_active_message()
                await pilot.pause()
                draft_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
                draft_editor = app.query_one(f"#document-editor-{CURRENT_DRAFT_SLUG}", TextArea)
                save_requests = app._engine_adapter.service._project_store.db.get_audit_events("action.request.save_document")
                draft_editor.text = "# Unsaved synthetic edit\n\nPersist this through ordinary editor autosave.\n"
                await pilot.pause()
                self.assertIn(CURRENT_DRAFT_SLUG, app._dirty_document_slugs)
                with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                    app.query_one(f"#{TOP_TERMINAL_SAVE_ID}", Button).press()
                    await pilot.pause()
                dispatch.assert_awaited_once_with("save_transcript", source="button")

                self.assertIn("transcript-chat-main", DOCUMENT_FIXTURES)
                project_transcripts = [
                    slug
                    for slug in DOCUMENT_FIXTURES
                    if slug not in before and slug.startswith("transcript-") and slug != "transcript-chat-main"
                ]
                self.assertEqual(len(project_transcripts), 1)
                transcript_slug = project_transcripts[0]
                transcript_id = app._document_id_by_slug[transcript_slug]
                transcript_path = Path(self._projects_tmp.name) / "demo-project" / transcript_id
                self.assertTrue(_project_content_exists(app, transcript_path))
                transcript_text = _project_content(app, transcript_path)
                self.assertTrue(transcript_text.startswith("# Main Chat\n\n- Source: chat-main\n"))
                self.assertIn("- Status: Live notebook chat with retrieval, basket, provider, and harness wiring.", transcript_text)
                self.assertIn("**User:**\n\nSay hello", transcript_text)
                self.assertIn("**Exegesis:**\n\nhello world", transcript_text)
                self.assertNotIn("**assistant**", transcript_text)
                self.assertNotIn("shell-only", transcript_text)
                self.assertNotIn("no retrieval", transcript_text)

            reopened = ShellEngineAdapter()
            self.addCleanup(reopened.service.close)
            reopened.open_project(app._project_root)
            self.assertEqual(reopened.read_document(transcript_id), transcript_text)
            self.assertTrue(reopened.is_notebook_transcript(transcript_id))
            self.assertEqual(reopened.read_document(draft_id), draft_editor.text)
            [autosave] = [
                row["payload"] for row in reopened.service._project_store.db.get_audit_events("action.request.save_document")
                if row not in save_requests
            ]
            self.assertEqual(autosave["source"], "autosave")
            self.assertNotIn("confirmation_source", autosave)
            self._assert_notebook_archive_confirmation(reopened, transcript_id, "button")
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_save_transcript_shortcut_and_palette_keep_named_manual_authority(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        self.enterContext(patch.dict(DOCUMENT_FIXTURES))
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        self.addCleanup(app._engine_adapter.service.close)
        archives = {}
        async with app.run_test() as pilot:
            await pilot.pause()
            adapter = app._engine_adapter
            workflow = app.query_one(WorkflowPane)
            item_ids = {item.id for item in adapter.list_project_items()}
            for source in ("shortcut", "palette"):
                # Each route saves a fresh transcript; duplicate destinations require a separate decision.
                await workflow.new_chat()
                await pilot.pause()
                with self.subTest(source=source), patch.object(
                    app, "dispatch_app_action", wraps=app.dispatch_app_action
                ) as dispatch:
                    if source == "shortcut":
                        await pilot.press("ctrl+shift+x")
                    else:
                        [hit] = [
                            hit async for hit in ExegesisCommandProvider(app.screen).search("Save transcript")
                            if hit.text == "Save transcript"
                        ]
                        hit.command()
                    await pilot.pause()
                    dispatch.assert_awaited_once_with("save_transcript", source=source)
                    current_ids = {item.id for item in adapter.list_project_items()}
                    [transcript_id] = current_ids - item_ids
                    self.assertTrue(adapter.is_notebook_transcript(transcript_id))
                    archives[transcript_id] = source
                    item_ids = current_ids

        reopened = ShellEngineAdapter()
        self.addCleanup(reopened.service.close)
        reopened.open_project(app._project_root)
        for transcript_id, source in archives.items():
            with self.subTest(reopened_source=source):
                self.assertTrue(reopened.is_notebook_transcript(transcript_id))
                self._assert_notebook_archive_confirmation(reopened, transcript_id, source)

    async def test_compact_chat_requires_a_named_requester_and_preserves_decline(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        self.enterContext(patch.dict(DOCUMENT_FIXTURES))
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        self.addCleanup(app._engine_adapter.service.close)
        async with app.run_test() as pilot:
            await pilot.pause()
            adapter = app._engine_adapter
            draft_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
            draft = adapter.read_document(draft_id)
            draft_history = adapter.document_history(draft_id)
            item_ids = {item.id for item in adapter.list_project_items()}
            create_requests = adapter.service._project_store.db.get_audit_events("action.request.create_document")
            workflow = app.query_one(WorkflowPane)

            for arguments in ({"confirmed": True}, {}, {"source": "button", "confirmed": False}):
                with self.subTest(arguments=arguments):
                    chat = await workflow.new_chat()
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Keep this Notebook turn in the active chat."
                    workflow.send_active_message()
                    await pilot.pause()
                    history = tuple(chat.history_entries)
                    messages = tuple(chat.messages)
                    result = await app.dispatch_app_action("compact_chat", **arguments)
                    await pilot.pause()
                    new_item_ids = {item.id for item in adapter.list_project_items()} - item_ids
                    self.assertEqual((result.status, new_item_ids), ("pending_confirmation", set()))
                    self.assertEqual(tuple(chat.history_entries), history)
                    self.assertEqual(tuple(chat.messages), messages)

        reopened = ShellEngineAdapter()
        self.addCleanup(reopened.service.close)
        reopened.open_project(app._project_root)
        self.assertEqual({item.id for item in reopened.list_project_items()}, item_ids)
        self.assertEqual(reopened.read_document(draft_id), draft)
        self.assertEqual(reopened.document_history(draft_id), draft_history)
        self.assertEqual(reopened.service._project_store.db.get_audit_events("action.request.create_document"), create_requests)

    async def test_notebook_compact_button_saves_full_transcript_in_compacted_conversations(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Say hello before compacting"
                app.query_one(WorkflowPane).send_active_message()
                await pilot.pause()

                with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                    app.query_one(WorkflowPane).query_one(f"#{WORKFLOW_COMPACT_CHAT_ID}", Button).press()
                    await pilot.pause()
                dispatch.assert_awaited_once_with("compact_chat", source="button")

                compacted_slugs = [
                    slug
                    for slug in DOCUMENT_FIXTURES
                    if slug not in before
                    and slug.startswith("transcript-")
                    and "Compacted Conversations" in app._document_id_by_slug.get(slug, "")
                ]
                self.assertEqual(len(compacted_slugs), 1)
                compacted_slug = compacted_slugs[0]
                compacted_id = app._document_id_by_slug[compacted_slug]
                self.assertTrue(compacted_id.startswith("transcripts/Compacted Conversations/"))
                transcript_path = Path(self._projects_tmp.name) / "demo-project" / compacted_id
                self.assertTrue(_project_content_exists(app, transcript_path))
                self.assertIn("Say hello before compacting", _project_content(app, transcript_path))

                history = app.query_one(WorkflowPane).active_chat.history_entries
                self.assertTrue(any(isinstance(entry, HistoryCompactionEntry) for entry in history))
                self.assertIn("using compacted notebook context", app.query_one(WorkflowPane).active_chat.status_note)

            reopened = ShellEngineAdapter()
            self.addCleanup(reopened.service.close)
            reopened.open_project(app._project_root)
            self.assertIn("Say hello before compacting", reopened.read_document(compacted_id))
            self.assertTrue(reopened.is_notebook_transcript(compacted_id))
            self._assert_notebook_archive_confirmation(reopened, compacted_id, "button")
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_compact_chat_shortcut_and_palette_keep_named_manual_authority(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        self.enterContext(patch.dict(DOCUMENT_FIXTURES))
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        self.addCleanup(app._engine_adapter.service.close)
        archives = {}
        async with app.run_test() as pilot:
            await pilot.pause()
            adapter = app._engine_adapter
            item_ids = {item.id for item in adapter.list_project_items()}
            workflow = app.query_one(WorkflowPane)
            for source in ("shortcut", "palette"):
                with self.subTest(source=source):
                    chat = await workflow.new_chat()
                    prompt = f"Retain the {source} transcript."
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = prompt
                    workflow.send_active_message()
                    await pilot.pause()
                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        if source == "shortcut":
                            await pilot.press("ctrl+shift+v")
                        else:
                            [hit] = [hit async for hit in ExegesisCommandProvider(app.screen).search("Compact chat")
                                     if hit.text == "Compact chat"]
                            hit.command()
                        await pilot.pause()
                    dispatch.assert_awaited_once_with("compact_chat", source=source)
                    current_ids = {item.id for item in adapter.list_project_items()}
                    [archive_id] = current_ids - item_ids
                    self.assertTrue(archive_id.startswith("transcripts/Compacted Conversations/"))
                    [entry] = [entry for entry in chat.history_entries if isinstance(entry, HistoryCompactionEntry)]
                    self.assertEqual(entry.transcript_location, archive_id)
                    archives[archive_id] = (source, prompt)
                    item_ids = current_ids

        reopened = ShellEngineAdapter()
        self.addCleanup(reopened.service.close)
        reopened.open_project(app._project_root)
        for archive_id, (source, prompt) in archives.items():
            with self.subTest(reopened_source=source):
                self.assertIn(prompt, reopened.read_document(archive_id))
                self.assertTrue(reopened.is_notebook_transcript(archive_id))
                self._assert_notebook_archive_confirmation(reopened, archive_id, source)

    async def test_notebook_model_compaction_confirms_and_writes_one_full_archive(self) -> None:
        await self._check_confirmed_notebook_model_compaction(fail_search_refresh=False)

    async def test_notebook_model_compaction_succeeds_if_search_refresh_fails(self) -> None:
        await self._check_confirmed_notebook_model_compaction(fail_search_refresh=True)

    async def _check_confirmed_notebook_model_compaction(self, *, fail_search_refresh: bool) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend())
        projection_calls = []
        try:
            async with app.run_test(size=(140, 65)) as pilot:
                workflow = app.query_one(WorkflowPane)
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Say hello before compacting."
                workflow.send_active_message()
                await pilot.pause()
                seeded = set(DOCUMENT_FIXTURES)
                service = app._engine_adapter.service
                db = service._project_store.db
                principal = db.local_human_mutation_metadata()["author_principal_id"]
                initial_requests = db.get_audit_events("action.request.create_document")
                initial_responses = db.get_audit_events("action.response.create_document")
                workflow._backend = ToolCallBackend(ToolCallRequest("openai", "compact_chat", {}))
                composer.value = "Compact this Notebook chat and keep the full transcript in the project."
                workflow.send_active_message()
                await pilot.pause()
                card = workflow.query_one(ActionRequestCard)
                self.assertIn(f"Exegesis will compact {workflow.active_chat.title} and save its full transcript to Compacted Conversations.",
                              str(card.query_one(".workflow-card-body").render()))
                self.assertEqual(set(DOCUMENT_FIXTURES), seeded)
                chat = workflow.active_chat
                chat.history_entries.insert(1, HistoryReasoningEntry("Archive-only reasoning. " * 100))
                original_tokens = workflow._estimated_used_tokens(chat)
                raw_transcript = workflow._transcript_markdown(chat)
                def refresh(item, content):
                    responses = [row["payload"] for row in db.get_audit_events("action.response.create_document")
                                 if row not in initial_responses]
                    projection_calls.append((item.id, db.current_transaction_mode(), [row["status"] for row in responses]))
                    if fail_search_refresh:
                        raise OSError("Synthetic search projection failure")
                    return original_index(item, content)

                original_index = service._index_document_item
                with patch.object(service, "_index_document_item", side_effect=refresh):
                    card.query_one("#action-request-confirm", Button).press()
                    for _ in range(30):
                        await pilot.pause(0.1)
                        if set(DOCUMENT_FIXTURES) - seeded:
                            break
                added = set(DOCUMENT_FIXTURES) - seeded
                self.assertIsInstance(chat.history_entries[-1], HistoryActionResultEntry)
                self.assertEqual(chat.history_entries[-1].status, "completed", chat.history_entries[-1].message)
                self.assertEqual(len(added), 1)
                archive_id = app._document_id_by_slug[added.pop()]
                self.assertTrue(archive_id.startswith("transcripts/Compacted Conversations/"))
                self.assertEqual(projection_calls, [(archive_id, None, ["completed"])])
                self.assertEqual(app._engine_adapter.read_document(archive_id), raw_transcript)
                [entry] = [item for item in chat.history_entries if isinstance(item, HistoryCompactionEntry)]
                self.assertEqual(entry.original_tokens, original_tokens)
                self.assertEqual(entry.compacted_tokens, workflow._estimated_used_tokens(chat))
                self.assertLess(entry.compacted_tokens, original_tokens)
                self.assertFalse(any("Archive-only reasoning" in message.content for message in chat.messages))

            reopened = ShellEngineAdapter()
            self.addCleanup(reopened.service.close)
            reopened.open_project(app._project_root)
            self.assertEqual(reopened.read_document(archive_id), raw_transcript)
            self.assertTrue(reopened.is_notebook_transcript(archive_id))
            self.assertIn(archive_id, reopened.service._retrieval_service._load_doc_meta())
            [version] = reopened.document_history(archive_id)
            db = reopened.service._project_store.db
            event_id = version["metadata"]["event_id"]
            self.assertTrue(db.verify_causal_envelope(event_id))
            self.assertIsNone(version["authorship"]["model_run_id"])
            _, envelope = db.get_audit_event_payload(event_id)
            self.assertEqual(envelope.get("content_origin_actor"), "system")
            self.assertEqual(envelope.get("initiated_by"), "model")
            self.assertEqual(envelope.get("decision_actor"), principal)
            self.assertTrue(any(
                job["payload"].get("document_version_id") == version["version_id"]
                for job in db.get_indexing_jobs(include_source_text=False)
            ))
            [request] = [row["payload"] for row in db.get_audit_events("action.request.create_document")
                         if row not in initial_requests]
            self.assertEqual(request["source"], "model_tool")
            self.assertEqual(envelope["contributed_metadata"]["request_id"], request["request_id"])
            self.assertEqual(envelope["contributed_metadata"]["action_id"], "compact_chat")
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_notebook_reviewed_archive_discards_staged_marker_on_failure_and_retries(self) -> None:
        await self._check_reviewed_archive_failure_and_retry("marker")

    async def test_notebook_reviewed_archive_discards_image_on_failed_replacement(self) -> None:
        await self._check_reviewed_archive_failure_and_retry("before_replace")

    async def test_notebook_reviewed_archive_restores_image_on_failed_publication(self) -> None:
        await self._check_reviewed_archive_failure_and_retry("after_replace")

    async def test_notebook_reviewed_archive_discards_staged_create_response(self) -> None:
        await self._check_reviewed_archive_failure_and_retry("response_store")

    async def test_notebook_reviewed_archive_removes_partially_recorded_response_mirror(self) -> None:
        await self._check_reviewed_archive_failure_and_retry("response_mirror")

    async def _check_reviewed_archive_failure_and_retry(self, failure: str) -> None:
        from exegesis_engine.storage import sqlite_store
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        self.enterContext(patch.dict(DOCUMENT_FIXTURES))
        app = ShellWorkflowTestApp(FakeBackend())
        service = app._engine_adapter.service
        db = service._project_store.db
        marker_prefix = service._NOTEBOOK_TRANSCRIPT_METADATA_PREFIX
        original_record = db._record_project_metadata
        original_publish = sqlite_store._atomic_write_bytes
        original_audit_store = db.log_audit_event
        original_audit_mirror = service._audit_log.record
        marker_writes = []
        publication_faults = []
        recovery_images = []
        response_faults = []

        def record_marker(conn, key, value, value_str, timestamp):
            if not key.startswith(marker_prefix):
                original_record(conn, key, value, value_str, timestamp)
                return
            last_row = conn.execute("SELECT coalesce(max(rowid), 0) FROM audit_provenance").fetchone()[0]
            original_record(conn, key, value, value_str, timestamp)
            self.assertTrue(db.get_project_metadata(key))
            [(event_id,)] = conn.execute(
                "SELECT event_id FROM audit_provenance "
                "WHERE event_type = 'project.metadata_updated' AND rowid > ?", (last_row,),
            ).fetchall()
            archive_label = db.get_document_label(key.removeprefix(marker_prefix))
            self.assertIsNotNone(archive_label)
            marker_writes.append((key, event_id, archive_label))
            if failure == "marker":
                raise RuntimeError("Synthetic transcript marker write failure")

        def fail_publication(path, data):
            if path == db._db_path and marker_writes:
                if not publication_faults:
                    publication_faults.append(path.read_bytes())
                    if failure == "after_replace":
                        original_publish(path, data)
                    raise OSError("Synthetic archive image publication failure")
                recovery_images.append(data)
            original_publish(path, data)

        def fail_response_store(*, event_id, event_type, payload, **kwargs):
            original_audit_store(event_id=event_id, event_type=event_type, payload=payload, **kwargs)
            if event_type == "action.response.create_document" and payload.get("status") == "completed":
                response_faults.append(event_id)
                raise OSError("Synthetic encrypted Create response failure")

        def fail_response_mirror(*, name, metadata, **kwargs):
            event = original_audit_mirror(name=name, metadata=metadata, **kwargs)
            if name == "action.response.create_document" and metadata["status"] == "completed":
                response_faults.append(event.event_id)
                raise OSError("Synthetic Create response mirror failure after append")
            return event

        async with app.run_test(size=(140, 65)) as pilot:
            workflow = app.query_one(WorkflowPane)
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Preserve this Notebook chat if archiving fails."
            workflow.send_active_message()
            await pilot.pause()
            chat = workflow.active_chat
            initial_items = {item.id for item in service.list_project_items()}
            initial_projection = list(service.state.project.project_items)
            initial_writes = db.get_audit_events("document.written")
            initial_jobs = db.get_indexing_jobs(include_source_text=False)
            initial_requests = db.get_audit_events("action.request.create_document")
            for should_fail in (True, False):
                workflow._backend = ToolCallBackend(ToolCallRequest("openai", "compact_chat", {}))
                composer.value = "Compact this Notebook chat and archive its full transcript."
                workflow.send_active_message()
                await pilot.pause()
                with ExitStack() as faults:
                    if should_fail:
                        faults.enter_context(patch.object(db, "_record_project_metadata", side_effect=record_marker))
                        if failure in {"before_replace", "after_replace"}:
                            faults.enter_context(patch.object(sqlite_store, "_atomic_write_bytes", side_effect=fail_publication))
                        elif failure == "response_store":
                            faults.enter_context(patch.object(db, "log_audit_event", side_effect=fail_response_store))
                        elif failure == "response_mirror":
                            faults.enter_context(patch.object(service._audit_log, "record", side_effect=fail_response_mirror))
                    workflow.query_one(ActionRequestCard).query_one("#action-request-confirm", Button).press()
                    await pilot.pause()
                result = chat.history_entries[-1]
                self.assertIsInstance(result, HistoryActionResultEntry)
                if not should_fail:
                    self.assertEqual(result.status, "completed", result.message)
                    continue

                self.assertIn(result.status, {"failed", "refused"})
                self.assertFalse(any(isinstance(entry, HistoryCompactionEntry) for entry in chat.history_entries))
                [(key, marker_event_id, archive_label)] = marker_writes
                if failure == "after_replace":
                    self.assertEqual(recovery_images[0], publication_faults[0])
                elif failure == "before_replace":
                    self.assertNotIn(publication_faults[0], recovery_images)
                elif failure.startswith("response_"):
                    self.assertEqual(len(response_faults), 1)
                search_metadata = service._retrieval_service._load_doc_meta()
                reopened = ShellEngineAdapter()
                self.addCleanup(reopened.service.close)
                reopened.open_project(app._project_root)
                reopened_db = reopened.service._project_store.db
                self.assertEqual({item.id for item in reopened.list_project_items()}, initial_items)
                self.assertEqual(service.state.project.project_items, initial_projection)
                self.assertNotIn(archive_label, search_metadata)
                document_id = key.removeprefix(marker_prefix)
                self.assertFalse(reopened.is_notebook_transcript(document_id))
                self.assertIsNone(reopened_db.get_project_metadata(key))
                marker_events = reopened_db.get_audit_events("project.metadata_updated")
                self.assertNotIn(marker_event_id, {row["event_id"] for row in marker_events})
                self.assertEqual(reopened_db.get_audit_events("document.written"), initial_writes)
                self.assertEqual(reopened_db.get_indexing_jobs(include_source_text=False), initial_jobs)
                [request] = [
                    row["payload"] for row in reopened_db.get_audit_events("action.request.create_document")
                    if row not in initial_requests
                ]
                request_id = request["request_id"]
                self.assertEqual(request["source"], "model_tool")
                failure_receipt = (
                    ("action.response.create_document", "status", "failed") if failure == "marker"
                    else ("workflow.create_document.failed", "terminal_outcome", "failed")
                )
                for audit_name, field, status in (
                    ("action.request.create_document", "source", "model_tool"),
                    ("action.audit_reserved.create_document", "status", "audit_reserved"),
                    failure_receipt,
                ):
                    [stored] = [
                        row["payload"] for row in reopened_db.get_audit_events(audit_name)
                        if row["payload"].get("request_id") == request_id
                    ]
                    [mirrored] = [
                        event.metadata for event in reopened.service._audit_log.read_events(name_filter=audit_name)
                        if event.metadata.get("request_id") == request_id
                    ]
                    self.assertEqual(stored[field], status)
                    self.assertEqual(mirrored[field], status)
                if failure != "marker":
                    self.assertFalse(any(
                        row["payload"].get("request_id") == request_id
                        for row in reopened_db.get_audit_events("action.response.create_document")
                    ))
                    self.assertFalse(any(
                        event.metadata.get("request_id") == request_id
                        for event in reopened.service._audit_log.read_events(name_filter="action.response.create_document")
                    ))
                for audit_name in ("document.created", "workflow.provenance_captured",
                                   "workflow.create_document.rollback_failed"):
                    self.assertFalse(any(
                        row["payload"].get("request_id") == request_id
                        for row in reopened_db.get_audit_events(audit_name)
                    ))
                    self.assertFalse(any(
                        event.metadata.get("request_id") == request_id
                        for event in reopened.service._audit_log.read_events(name_filter=audit_name)
                    ))
                reopened.service.close()

            [archive] = {item.id for item in service.list_project_items()} - initial_items

        reopened.open_project(app._project_root)
        self.assertTrue(reopened.is_notebook_transcript(archive))
        [version] = reopened.document_history(archive)
        reopened_db = reopened.service._project_store.db
        event_id = version["metadata"]["event_id"]
        self.assertTrue(reopened_db.verify_causal_envelope(event_id))
        _, envelope = reopened_db.get_audit_event_payload(event_id)
        self.assertEqual(envelope["initiated_by"], "model")
        self.assertNotEqual(envelope["contributed_metadata"]["request_id"], request_id)
        self.assertEqual(sum(isinstance(entry, HistoryCompactionEntry) for entry in chat.history_entries), 1)

    async def test_notebook_model_compaction_refuses_stale_authenticated_project(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        self.enterContext(patch.dict(DOCUMENT_FIXTURES))
        app = ShellWorkflowTestApp(FakeBackend())
        replacement = ShellEngineAdapter(trusted_ui_boundary=True)
        self.addCleanup(replacement.service.close)
        replacement_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        password = "synthetic-archive-replacement"
        replacement.open_project(replacement_root, password=password)
        replacement_id = replacement.project_id()
        replacement_db = replacement.service._project_store.db
        replacement_before = replacement_db.get_audit_events("action.request.create_document")
        replacement_items = {item.id for item in replacement.list_project_items()}
        async with app.run_test(size=(140, 65)) as pilot:
            workflow = app.query_one(WorkflowPane)
            chat = workflow.active_chat
            composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Retain this synthetic Notebook context if compaction is refused."
            workflow.send_active_message()
            await pilot.pause()
            reviewed_root = app._project_root
            reviewed_db = app._engine_adapter.service._project_store.db
            reviewed_before = reviewed_db.get_audit_events("action.request.create_document")
            self.assertNotEqual(replacement_id, app._engine_adapter.project_id())
            initial_ids = set(app._document_id_by_slug.values())
            workflow._backend = ToolCallBackend(ToolCallRequest("openai", "compact_chat", {}))
            composer.value = "Compact this chat and save its archive."
            workflow.send_active_message()
            await pilot.pause()
            card = workflow.query_one(ActionRequestCard)
            # Keep the reviewed UI path and chat while the backing authenticated project has changed.
            with patch.object(app, "_engine_adapter", replacement):
                self.assertEqual(app._project_root, reviewed_root)
                self.assertIs(workflow.active_chat, chat)
                card.query_one("#action-request-confirm", Button).press()
                await pilot.pause()
            result = chat.history_entries[-1]
            self.assertIsInstance(result, HistoryActionResultEntry)
            self.assertEqual(result.action_id, "compact_chat")
            reviewed_unchanged = reviewed_db.get_audit_events("action.request.create_document") == reviewed_before
            ui_unchanged = set(app._document_id_by_slug.values()) == initial_ids
        replacement.service.close()
        replacement.open_project(replacement_root, password=password)
        self.assertEqual(replacement.project_id(), replacement_id)
        replacement_db = replacement.service._project_store.db
        self.maxDiff = None
        self.assertEqual(
            {
                "refused": result.status in {"refused", "failed"},
                "ui_unchanged": ui_unchanged,
                "reviewed_create_requests_unchanged": reviewed_unchanged,
                "replacement_create_requests_unchanged": (
                    replacement_db.get_audit_events("action.request.create_document") == replacement_before
                ),
                "replacement_items_unchanged": {item.id for item in replacement.list_project_items()} == replacement_items,
                "not_compacted": not any(isinstance(item, HistoryCompactionEntry) for item in chat.history_entries),
            },
            dict.fromkeys(("refused", "ui_unchanged", "reviewed_create_requests_unchanged",
                           "replacement_create_requests_unchanged", "replacement_items_unchanged", "not_compacted"), True),
        )
        self.assertTrue(any("Retain this synthetic Notebook context" in message.content for message in chat.messages))

    async def test_inspector_restores_saved_notebook_not_tree_selection_or_stale_sources(self):
        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        try:
            async with app.run_test(size=(140, 65)) as pilot:
                await pilot.pause()
                workflow = app.query_one(WorkflowPane)
                main = workflow.active_chat
                workflow.save_active_transcript()
                await pilot.pause()
                slug = next(s for s, identifier in app._document_id_by_slug.items() if identifier == main.transcript_location)
                document_id = app._document_id_by_slug[slug]
                self.assertTrue(app._engine_adapter.is_notebook_transcript(document_id))
                app._show_document_subject(DOCUMENT_FIXTURES[slug])
                await pilot.pause()
                button = app.query_one("#inspector-restore-chat", Button)
                self.assertTrue(button.display)
                with patch.object(app._workflow_backend, "stream_reply", side_effect=AssertionError("Restore must be offline")):
                    await pilot.click(button)
                    await pilot.pause()
                self.assertIsNot(workflow.active_chat, main)
                self.assertTrue(workflow.active_chat.messages[-1].local_only)
                self.assertFalse(button.display)
                app._show_subject("Unrelated", "", ())
                tabs = len(workflow._open_tabs)
                app.on_inspector_pane_restore_chat_requested(InspectorPane.RestoreChatRequested(slug))
                await pilot.pause()
                self.assertEqual(len(workflow._open_tabs), tabs)
                app._engine_adapter.open_project(app._project_root)
                self.assertTrue(app._engine_adapter.is_notebook_transcript(document_id))
                renamed = app._engine_adapter.rename_document(document_id, "Renamed notebook.md")
                self.assertTrue(app._engine_adapter.is_notebook_transcript(renamed.id))
                app._document_id_by_slug[slug] = renamed.id
                app._engine_adapter.delete_document(renamed.id)
                self.assertFalse(app._is_saved_notebook_conversation_slug(slug))
                for candidate, fixture in DOCUMENT_FIXTURES.items():
                    if candidate in app._document_id_by_slug and candidate != slug:
                        self.assertFalse(app._is_saved_notebook_conversation_slug(candidate))
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_restore_on_compacted_conversation_transcript_starts_new_chat(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Preserve this raw conversation"
                app.query_one(WorkflowPane).send_active_message()
                await pilot.pause()
                with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                    await pilot.press("ctrl+shift+v")
                    await pilot.pause()
                dispatch.assert_awaited_once_with("compact_chat", source="shortcut")

                compacted_slug = next(
                    slug
                    for slug in DOCUMENT_FIXTURES
                    if slug not in before and "Compacted Conversations" in app._document_id_by_slug.get(slug, "")
                )
                workflow = app.query_one(WorkflowPane)
                before_tabs = len(workflow._open_tabs)
                tree = app.query_one(ProjectBrowserTree)
                tree.move_cursor(tree._entry_nodes[compacted_slug], animate=False)
                await pilot.pause()

                await app.action_restore_selected_trash_item()
                await pilot.pause()

                self.assertEqual(len(workflow._open_tabs), before_tabs + 1)
                self.assertTrue(workflow.active_chat.title.startswith("Restored:"))
                from textual.widgets import TabbedContent
                self.assertEqual(workflow.query_one(TabbedContent).get_tab(workflow.active_chat.slug).label.plain, workflow.active_chat.title)
                rendered = workflow._rendered_history_text(workflow.active_chat)
                self.assertIn("Preserve this raw conversation", rendered)
                from exegesis_textual.layout.modals import TranscriptWarningModal
                self.assertTrue(workflow.active_chat.messages[-1].local_only)
                self.assertIn("Preserve this raw conversation", workflow.active_chat.messages[-1].content)
                from exegesis_textual.services.notebook_state import encode, decode
                self.assertTrue(decode(encode(workflow.active_chat.messages))[-1].local_only)
                from dataclasses import replace
                external = replace(workflow._shell_context(None), confidentiality_mode="non-confidential")
                with patch.object(workflow, "_shell_context", return_value=external), \
                     patch.object(app._workflow_backend, "stream_reply", side_effect=AssertionError("Cloud restore must be denied")) as stream:
                    composer.value = "Continue"
                    workflow.send_active_message()
                    await pilot.pause()
                    self.assertEqual(stream.call_count, 0)
                    self.assertIsInstance(app.screen, TranscriptWarningModal)
                    app.screen.dismiss()
                    await pilot.pause()
                workflow.compact_active_chat()
                await pilot.pause()
                self.assertTrue(workflow.active_chat.messages[0].local_only)
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_restored_history_backend_denies_external_routes_before_credentials(self) -> None:
        from exegesis_textual.services.credentials import InMemoryCredentialStore
        from exegesis_textual.services.model_settings import ModelSettings, DEFAULT_MISTRAL_MODEL
        from exegesis_textual.workflow.mistral_chat import MistralChatBackend, ChatMessage, ShellChatContext
        backend = MistralChatBackend(credential_store=InMemoryCredentialStore())
        context = ShellChatContext("QA", "Draft", "draft", "", "non-confidential", "")
        message = ChatMessage("user", "PRIVATE_RESTORED_SENTINEL", local_only=True)
        settings = [ModelSettings(provider="mistral", model=DEFAULT_MISTRAL_MODEL),
                    ModelSettings(provider="local_openai", model="qa-model", endpoint_url="http://192.168.1.2:1234")]
        with patch.object(backend, "_api_key", side_effect=AssertionError("No credential access before denial")):
            for profile in settings:
                events = [event async for event in backend._stream_reply_with_settings("qa", [message], context, "chat", None, profile)]
                self.assertEqual(events[0].kind, "error")
                self.assertIn("No request was sent", events[0].error)

        payloads = []
        async def local_stream(**kwargs):
            payloads.append(kwargs["messages"])
            yield ChatEvent(kind="assistant_delta", text="Local continuation")
        from dataclasses import replace
        with patch.object(backend, "_api_key", return_value="local"), patch.object(backend, "_stream_local_openai", local_stream):
            events = [event async for event in backend._stream_reply_with_settings(
                "qa", [message], replace(context, confidentiality_mode="local-confidential"), "chat", None,
                ModelSettings(provider="local_openai", model="qa-model", endpoint_url="http://127.0.0.1:1234"))]
        self.assertEqual(events[-1].text, "Local continuation")
        self.assertEqual(len(payloads), 1)
        self.assertIn("PRIVATE_RESTORED_SENTINEL", str(payloads[0]))
        self.assertNotIn("local_only", str(payloads[0]))
    async def test_context_early_threshold_shows_compaction_choice_card_but_still_sends(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                workflow = app.query_one(WorkflowPane)
                workflow.active_chat.history_entries.extend(
                    [
                        HistoryStatusEntry("Older planning turn."),
                        HistoryStatusEntry("Older revision turn."),
                    ]
                )
                workflow._estimated_used_tokens = lambda _chat: 197_000  # type: ignore[method-assign]
                composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Continue after early compaction warning"

                workflow.send_active_message()
                await pilot.pause()

                self.assertEqual(app._backend.last_mode, "chat")
                self.assertTrue(any(isinstance(entry, HistoryCompactionPromptEntry) for entry in workflow.active_chat.history_entries))
                self.assertFalse(any("Compacted Conversations" in app._document_id_by_slug.get(slug, "") for slug in set(DOCUMENT_FIXTURES) - before))
                rendered = workflow._rendered_history_text(workflow.active_chat)
                self.assertIn("getting long", rendered)
                self.assertIn("Compact to Continue", rendered)
                self.assertIn("Start New Chat", rendered)
                self.assertTrue(workflow.query_one("#compaction-compact", Button).has_class("compact-action-warning"))
                self.assertTrue(workflow.query_one("#compaction-new-chat", Button).has_class("compact-action-primary"))
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_context_strong_threshold_shows_compaction_choice_card_but_still_sends(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                workflow = app.query_one(WorkflowPane)
                workflow.active_chat.history_entries.extend(
                    [
                        HistoryStatusEntry("Older planning turn."),
                        HistoryStatusEntry("Older revision turn."),
                    ]
                )
                workflow._estimated_used_tokens = lambda _chat: 236_000  # type: ignore[method-assign]
                composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Continue after compaction"

                workflow.send_active_message()
                await pilot.pause()

                self.assertEqual(app._backend.last_mode, "chat")
                self.assertTrue(any(isinstance(entry, HistoryCompactionPromptEntry) for entry in workflow.active_chat.history_entries))
                self.assertFalse(any("Compacted Conversations" in app._document_id_by_slug.get(slug, "") for slug in set(DOCUMENT_FIXTURES) - before))
                rendered = workflow._rendered_history_text(workflow.active_chat)
                self.assertIn("Compact to Continue", rendered)
                self.assertIn("Start New Chat", rendered)
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_compaction_prompt_compact_button_saves_transcript(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                workflow = app.query_one(WorkflowPane)
                workflow.active_chat.history_entries.extend(
                    [HistoryStatusEntry("Older planning turn."), HistoryStatusEntry("Older revision turn.")]
                )
                workflow._estimated_used_tokens = lambda _chat: 236_000  # type: ignore[method-assign]
                composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Continue after compaction"
                workflow.send_active_message()
                await pilot.pause()

                prompt = next(entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryCompactionPromptEntry))
                await workflow.on_compaction_prompt_card_compact_requested(type("Msg", (), {"card": object()})())  # type: ignore[arg-type]
                await pilot.pause()

                self.assertNotIn(prompt, workflow.active_chat.history_entries)
                self.assertTrue(any(isinstance(entry, HistoryCompactionEntry) for entry in workflow.active_chat.history_entries))
                compacted_slugs = [
                    slug
                    for slug in DOCUMENT_FIXTURES
                    if slug not in before and "Compacted Conversations" in app._document_id_by_slug.get(slug, "")
                ]
                self.assertEqual(len(compacted_slugs), 1)
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_compaction_prompt_new_chat_button_starts_new_chat_without_compacting(self) -> None:
        before = set(DOCUMENT_FIXTURES)
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        try:
            async with app.run_test() as pilot:
                await pilot.pause()
                workflow = app.query_one(WorkflowPane)
                workflow.active_chat.history_entries.extend(
                    [HistoryStatusEntry("Older planning turn."), HistoryStatusEntry("Older revision turn.")]
                )
                workflow._estimated_used_tokens = lambda _chat: 236_000  # type: ignore[method-assign]
                composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                composer.value = "Start a fresh chat instead"
                workflow.send_active_message()
                await pilot.pause()
                before_tabs = len(workflow._open_tabs)

                await workflow.on_compaction_prompt_card_new_chat_requested(type("Msg", (), {"card": object()})())  # type: ignore[arg-type]
                await pilot.pause()

                self.assertEqual(len(workflow._open_tabs), before_tabs + 1)
                self.assertFalse(any("Compacted Conversations" in app._document_id_by_slug.get(slug, "") for slug in set(DOCUMENT_FIXTURES) - before))
        finally:
            for slug in set(DOCUMENT_FIXTURES) - before:
                DOCUMENT_FIXTURES.pop(slug, None)

    async def test_queued_workflow_activation_ignores_unmounted_panes(self) -> None:
        from exegesis_textual.workflow.workflow_pane import WORKFLOW_TABBED_CONTENT_ID

        for pane_type in (WorkflowPane, InspectorPane):
            with self.subTest(pane=pane_type.__name__):
                app = ShellWorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test(size=(140, 65)) as pilot:
                    await pilot.pause()
                    tabs = app.query_one(f"#{WORKFLOW_TABBED_CONTENT_ID}", TabbedContent)
                    activation = TabbedContent.TabActivated(tabs, tabs.get_tab(tabs.active))
                    app._item_update_context = "project"
                    app.on_tabbed_content_tab_activated(activation)
                    self.assertEqual(app._item_update_context, "notebook")

                    await app.query_one(pane_type).remove()
                    app._item_update_context = "project"
                    app.on_tabbed_content_tab_activated(activation)
                    self.assertEqual(app._item_update_context, "project")

    async def test_blank_chat_request_does_not_repeat_previous_compaction(self) -> None:
        app = ShellWorkflowTestApp(ToolCallBackend(ToolCallRequest("openai", "compact_chat", {})))
        async with app.run_test(size=(140, 65)) as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            original = workflow.active_chat
            original.messages = [ChatMessage("system", "Earlier conversation: User: Compact this chat.")]
            before_tabs = list(workflow._open_tabs)
            documents = dict(app._document_id_by_slug)
            composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "Start a new blank Notebook chat. Leave this conversation available."
            workflow.send_active_message()
            await pilot.pause()
            card = workflow.query_one(ActionRequestCard)
            self.assertEqual(card._entry.action_id, "start_new_chat_from_compaction")
            self.assertEqual(list(workflow._open_tabs), before_tabs)
            card.query_one("#action-request-confirm", Button).press()
            for _ in range(30):
                await pilot.pause(0.1)
                if workflow.active_chat is not original:
                    break
            self.assertEqual(list(workflow._open_tabs), [*before_tabs, workflow.active_chat.slug])
            self.assertEqual(workflow.active_chat.messages, [])
            self.assertEqual(workflow.active_chat.history_entries, [])
            self.assertTrue(original.messages)
            self.assertEqual(app._document_id_by_slug, documents)

    async def test_full_estimated_context_warns_but_still_sends(self) -> None:
        app = ShellWorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            workflow._estimated_used_tokens = lambda _chat: 262_144  # type: ignore[method-assign]
            composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "This should not send"

            workflow.send_active_message()
            await pilot.pause()

            self.assertEqual(app._backend.last_mode, "chat")
            rendered = workflow._rendered_history_text(workflow.active_chat)
            self.assertIn("Compact to Continue", rendered)
            self.assertIn("Start New Chat", rendered)
            self.assertIn("hello world", rendered)

    async def test_model_context_error_forces_compaction_choice(self) -> None:
        app = ShellWorkflowTestApp(ContextLimitBackend(configured=True))
        async with app.run_test() as pilot:
            await pilot.pause()
            workflow = app.query_one(WorkflowPane)
            composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
            composer.value = "This should hit provider context limits"

            workflow.send_active_message()
            await pilot.pause()

            self.assertEqual(app._backend.last_mode, "chat")
            rendered = workflow._rendered_history_text(workflow.active_chat)
            self.assertIn("context length exceeded", rendered)
            self.assertIn("Compact to Continue", rendered)
            self.assertIn("Start New Chat", rendered)
            self.assertIn("Model reported context limit", workflow._status_message)


class TextualDurableTrustSubstrateTests(unittest.IsolatedAsyncioTestCase):
    async def _present_draft_decision(self, app, pilot, text):
        workflow = app.query_one(WorkflowPane)
        app.on_workflow_pane_draft_requested(WorkflowPane.DraftRequested(
            workflow, generated_text=text, instruction_text="Draft a short paragraph",
            chat_slug=workflow.active_chat.slug, request_target=app.shell_prepare_draft(),
        ))
        await pilot.pause()
        preview = app.query_one(DocumentPane).pending_preview_for(CURRENT_DRAFT_SLUG)
        self.assertIsNotNone(preview)
        card = workflow.query_one(RewriteReviewHistoryCard)
        return preview, card

    async def test_generated_draft_click_requires_rendered_candidate_and_refuses_stale_card(self) -> None:
        from exegesis_textual.engine_adapter import ShellEngineAdapter

        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        self.addCleanup(setattr, DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG], "content", original)
        with tempfile.TemporaryDirectory() as tmp:
            app = ShellWorkflowTestApp(FakeBackend(configured=True), projects_base_dir=Path(tmp), use_real_rewrite=True)
            async with app.run_test(size=(160, 64)) as pilot:
                await pilot.pause()
                service = app._engine_adapter.service
                pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
                doc_id = app._document_id_by_slug[CURRENT_DRAFT_SLUG]
                before = service.read_document_content(doc_id)
                with (
                    patch.object(app, "shell_history_rendered", new=AsyncMock()),
                    patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch,
                    patch.object(service, "reject_patch", wraps=service.reject_patch) as reject,
                ):
                    preview, card = await self._present_draft_decision(app, pilot, "Synthetic draft proposal.")
                    self.assertTrue(await pilot.click("#rewrite-reject"))
                    await pilot.pause()
                    self.assertTrue(reject.call_args.kwargs.get("from_generated_card"))
                    self.assertEqual(reject.call_args.args, (preview.patch_id,))
                    payload = dispatch.await_args.args[1]
                    self.assertEqual(dispatch.await_args.kwargs, {"source": "button", "confirmed": True})
                    self.assertEqual(service.get_proposal(preview.patch_id)["status"], "pending")
                    self.assertIs(pane.pending_preview_for(CURRENT_DRAFT_SLUG), preview)
                    self.assertEqual(service.read_document_content(doc_id), before)
                    self.assertIn("could not be completed", workflow._status_message)
                    for source, confirmed in (("model_tool", True), ("button", False)):
                        refused = await app.dispatch_app_action("reject_proposal", payload, source=source, confirmed=confirmed)
                        self.assertEqual(refused.status, "refused")
                    reject.assert_called_once()

                [entry] = [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)]
                missing = replace(entry, patch_id="absent-workflow-card")
                trust_io = app._trust_io

                async def acknowledge_then_switch(function, *args):
                    await trust_io(function, *args)
                    app._engine_adapter = ShellEngineAdapter(trusted_ui_boundary=True)

                with (
                    patch.object(app, "_engine_adapter", app._engine_adapter),
                    patch.object(app, "_trust_io", new=acknowledge_then_switch),
                    patch.object(service, "has_workflow_card", wraps=service.has_workflow_card) as has_card,
                    patch.object(
                        service, "acknowledge_generated_a2ui_surface_rendered",
                        wraps=service.acknowledge_generated_a2ui_surface_rendered,
                    ) as acknowledge,
                ):
                    await app.shell_history_rendered([missing, entry])
                    self.assertEqual(has_card.call_count, 2)
                    has_card.assert_any_call(missing.patch_id)
                    has_card.assert_any_call(entry.patch_id)
                    acknowledge.assert_called_once_with(preview.patch_id)
                    self.assertNotIn(preview.patch_id, app._rendered_candidates)
                    self.assertIsNone(app._last_candidate_id)

                db = service._project_store.db
                requests = db.get_audit_events("action.request.acknowledge_generated_a2ui_surface_rendered")
                self.assertEqual(len(requests), 1)
                with db._connect_readonly() as conn:
                    usage = conn.execute("SELECT usage_outcome FROM a2ui_candidates WHERE candidate_id = ?", (preview.patch_id,)).fetchone()
                self.assertEqual(usage, ("rendered",))
                await app.shell_history_rendered([missing, entry])
                self.assertNotIn(missing.patch_id, app._rendered_candidates)
                self.assertIn(preview.patch_id, app._rendered_candidates)
                self.assertEqual(app._last_candidate_id, preview.patch_id)
                self.assertTrue(await pilot.click("#rewrite-reject"))
                await pilot.pause()
                self.assertEqual(service.get_proposal(preview.patch_id)["status"], "rejected")
                with service._project_store.db._connect() as conn:
                    usage = conn.execute("SELECT usage_outcome FROM a2ui_candidates WHERE candidate_id = ?", (preview.patch_id,)).fetchone()
                self.assertEqual(usage, ("acted_on:reject_patch",))
                current, _ = await self._present_draft_decision(app, pilot, "A distinct pending draft.")
                self.assertFalse(card.is_attached)
                refused = await app.dispatch_app_action("reject_proposal", payload, source="button", confirmed=True)
                self.assertEqual(refused.status, "refused")
                self.assertEqual(service.get_proposal(current.patch_id)["status"], "pending")
                self.assertIs(pane.pending_preview_for(CURRENT_DRAFT_SLUG), current)
                self.assertEqual(service.read_document_content(doc_id), before)

    async def test_ordinary_proposal_controls_can_decide_without_rendered_candidate(self) -> None:
        original = replace(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG])
        self.addCleanup(DOCUMENT_FIXTURES.__setitem__, CURRENT_DRAFT_SLUG, original)
        with tempfile.TemporaryDirectory() as tmp:
            app = ShellWorkflowTestApp(FakeBackend(configured=True), projects_base_dir=Path(tmp), use_real_rewrite=True)
            async with app.run_test(size=(160, 64)) as pilot:
                await pilot.pause()
                service = app._engine_adapter.service
                with (
                    patch.object(app, "shell_history_rendered", new=AsyncMock()),
                    patch.object(app, "shell_generated_ui_completed", new=AsyncMock()) as promotion,
                ):
                    for route, source, action in (
                        ("shift+enter", "shortcut", "accept_proposal"),
                        ("escape", "shortcut", "reject_proposal"),
                        ("button", "button", "reject_proposal"),
                        ("palette", "palette", "reject_proposal"),
                    ):
                        with self.subTest(route=route):
                            preview, _ = await self._present_draft_decision(app, pilot, f"Synthetic draft for {route}.")
                            self.assertNotIn(preview.patch_id, app._rendered_candidates)
                            audit_name = "action.request.reject_patch"
                            store = service._project_store.db
                            before = len(store.get_audit_events(audit_name))
                            with (
                                patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch,
                                patch.object(service, "reject_patch", wraps=service.reject_patch) as reject,
                            ):
                                if source == "shortcut":
                                    await pilot.press(route)
                                elif route == "button":
                                    self.assertTrue(await pilot.click(f"#{TOP_TERMINAL_REJECT_ID}"))
                                else:
                                    [hit] = [hit async for hit in ExegesisCommandProvider(app.screen).search("Reject proposal")
                                             if hit.text == "Reject proposal"]
                                    hit.command()
                                await pilot.pause()
                                dispatch.assert_awaited_once()
                                self.assertEqual(dispatch.await_args.args, (action,))
                                self.assertEqual(dispatch.await_args.kwargs["source"], source)
                                self.assertIs(dispatch.await_args.kwargs.get("confirmed", False), action == "accept_proposal")
                            rejected = action == "reject_proposal"
                            self.assertEqual(service.get_proposal(preview.patch_id)["status"], "rejected" if rejected else "accepted")
                            self.assertIsNone(app.query_one(DocumentPane).pending_preview_for(CURRENT_DRAFT_SLUG))
                            requests = store.get_audit_events(audit_name)[before:]
                            if rejected:
                                reject.assert_called_once_with(
                                    preview.patch_id, confirm=True, persist=False, source=source,
                                    metadata=None, from_generated_card=False,
                                )
                                [request] = requests
                                self.assertEqual(request["payload"]["source"], source)
                                self.assertEqual(request["payload"]["confirmation_source"], source)
                            else:
                                reject.assert_not_called()
                                self.assertEqual(requests, [])
                    promotion.assert_not_called()

    async def test_draft_apply_with_another_open_document_keeps_target_and_provenance(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}), patch.object(
            project_controller, "PROJECT_ENTRIES", [entry for entry in project_controller.PROJECT_ENTRIES if entry.slug in {CURRENT_DRAFT_SLUG, "project-root-memo"}]
        ), patch.object(project_controller, "default_project_fixture_content", return_value="Target baseline.\n"):
            try:
                backend = DraftProvenanceBackend(["Generated abstract."])
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                async with app.run_test(size=(160, 64)) as pilot:
                    await pilot.pause()
                    pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
                    await pane.open_document("project-root-memo", focus=False)
                    await pane.open_document(CURRENT_DRAFT_SLUG, focus=False)
                    await pilot.pause()
                    other = DOCUMENT_FIXTURES["project-root-memo"].content
                    other_id = app._document_id_by_slug["project-root-memo"]
                    service = app._engine_adapter.service
                    history = service._project_store.get_document_history(other_id)
                    composer = workflow.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Write an abstract"
                    composer.focus()
                    workflow.draft_into_document()
                    deadline = asyncio.get_running_loop().time() + 20
                    while pane.pending_preview_for(CURRENT_DRAFT_SLUG) is None:
                        self.assertLess(asyncio.get_running_loop().time(), deadline)
                        await pilot.pause(0.05)
                    preview = pane.pending_preview_for(CURRENT_DRAFT_SLUG)
                    while preview.patch_id not in app._rendered_candidates:
                        self.assertLess(asyncio.get_running_loop().time(), deadline, "Proposal must finish its real render acknowledgment before Apply")
                        await pilot.pause(0.05)
                    composer.focus()
                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        await pilot.press("shift+enter")
                        await pilot.pause()
                        while service.get_proposal(preview.patch_id)["status"] == "pending":
                            self.assertLess(asyncio.get_running_loop().time(), deadline, workflow._status_message)
                            await pilot.pause(0.05)
                    self.assertTrue(any(call.args == ("accept_proposal",) for call in dispatch.await_args_list))
                    self.assertEqual(pane.query_one(TabbedContent).active, CURRENT_DRAFT_SLUG)
                    self.assertEqual(pane.active_document.slug, CURRENT_DRAFT_SLUG)
                    self.assertEqual(DOCUMENT_FIXTURES["project-root-memo"].content, other)
                    self.assertEqual(service._project_store.get_document_history(other_id), history)
                    self.assertEqual(service.get_proposal(preview.patch_id)["status"], "accepted")
                    self.assertTrue(service.verify_proposal_link(preview.patch_id))
                    self.assertIn("Generated abstract.", pane.active_document.content)
            finally:
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.enterContext(patch.dict(os.environ, {
            "EXEGESIS_TEXTUAL_SETTINGS_PATH": str(root / "settings.json"),
            "EXEGESIS_TEXTUAL_PROJECTS_DIR": str(root / "projects"),
        }))
        self._previous_local_developer = os.environ.get("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER")
        os.environ["EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"] = "1"

    def tearDown(self) -> None:
        if self._previous_local_developer is None:
            os.environ.pop("EXEGESIS_TEXTUAL_LOCAL_DEVELOPER", None)
        else:
            os.environ["EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"] = self._previous_local_developer

    async def test_rewrite_unsaved_equal_length_text_has_durable_original(self) -> None:
        await self._assert_rewrite_snapshot("equal")

    async def test_rewrite_unsaved_appended_text_has_durable_original(self) -> None:
        await self._assert_rewrite_snapshot("append")

    async def test_rewrite_saved_edit_during_generation_is_discarded(self) -> None:
        await self._assert_rewrite_snapshot("saved")

    async def test_rewrite_saved_then_restored_version_is_discarded(self) -> None:
        await self._assert_rewrite_snapshot("restored")

    async def test_rewrite_unsaved_edit_during_generation_is_discarded(self) -> None:
        await self._assert_rewrite_snapshot("unsaved")

    async def test_rewrite_save_failure_does_not_start_generation(self) -> None:
        await self._assert_rewrite_snapshot("save_failure")

    async def test_rewrite_button_prepares_against_the_opened_document_snapshot(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        seed = "Seed. Original text."
        prompt = "Rewrite the opening"
        for matches in (True, False):
            with (
                self.subTest(matches=matches),
                tempfile.TemporaryDirectory() as tmp,
                patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}),
                patch.object(project_controller, "PROJECT_ENTRIES", [
                    entry for entry in project_controller.PROJECT_ENTRIES
                    if entry.slug in {CURRENT_DRAFT_SLUG, "project-root-memo"}
                ]),
                patch.object(project_controller, "default_project_fixture_content", return_value=seed),
            ):
                backend = DraftProvenanceBackend(["Replacement text."])
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                try:
                    async with app.run_test(size=(160, 64)) as pilot:
                        await pilot.pause()
                        service = app._engine_adapter.service
                        pane = app.query_one(DocumentPane)
                        workflow = app.query_one(WorkflowPane)
                        composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                        slug = pane.active_document.slug
                        document_id = app._document_id_by_slug[slug]
                        db = service._project_store.db
                        histories = {doc: db.get_exact_document_history(doc) for doc in app._document_id_by_slug.values()}
                        self.assertEqual(len(histories), 2)
                        self.assertTrue(all(histories.values()))
                        saved_version = histories[document_id][0]["version_id"]
                        open_document = service.open_document
                        prepare = app.shell_prepare_rewrite

                        def open_snapshot(target_id):
                            opened = open_document(target_id)
                            self.assertEqual(opened.current_document_content, seed)
                            self.assertEqual(opened.last_saved_version_id, saved_version)
                            return opened if matches else replace(opened, current_document_content="Different document text.")

                        def prepare_with_snapshot(target):
                            with patch.object(service, "open_document", side_effect=open_snapshot) as open_for_prepare:
                                try:
                                    return prepare(target)
                                finally:
                                    open_for_prepare.assert_called_once_with(document_id)

                        editor = pane.query_one(f"#document-editor-{slug}", TextArea)
                        editor.selection = Selection((0, 0), (0, 5))
                        composer.value = prompt
                        with (
                            patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch,
                            patch.object(app, "shell_prepare_rewrite", side_effect=prepare_with_snapshot),
                            patch.object(backend, "stream_reply", wraps=backend.stream_reply) as stream,
                        ):
                            self.assertTrue(await pilot.click(f"#{TOP_TERMINAL_REWRITE_ID}"))
                            dispatch.assert_awaited_once_with("rewrite_selection", source="button")
                            await pilot.pause()
                            preview = pane.pending_preview_for(slug)
                            if matches:
                                stream.assert_called_once()
                                self.assertIsNotNone(preview)
                                self.assertEqual(preview.original_text, "Seed.")
                                self.assertEqual(backend.last_context.selected_text, "Seed.")
                                proposal = service.get_proposal(preview.patch_id)
                                self.assertEqual(proposal["base_version_id"], saved_version)
                                self.assertEqual((proposal["affected_start_char"], proposal["affected_end_char"]), (0, 5))
                                self.assertTrue(service.verify_proposal_link(preview.patch_id))
                            else:
                                self.assertEqual(workflow._status_message, "Rewrite could not start: The document is out of sync. Save it and retry.")
                                self.assertEqual(composer.value, prompt)
                                stream.assert_not_called()
                                self.assertIsNone(preview)
                                self.assertFalse(service.get_pending_patches())
                                self.assertFalse(db.get_proposals_for_document(document_id))
                            for doc, history in histories.items():
                                self.assertEqual(db.get_exact_document_history(doc), history)
                finally:
                    app._engine_adapter.service.close()
                    DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_rewrite_button_validates_the_opened_document_snapshot_after_generation(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        seed = "Seed. Original text."
        for mismatch in (None, "background", "document", "text", "version", "registration", "dirty_registration"):
            background = mismatch == "background"
            matched = mismatch is None or background
            with (
                self.subTest(mismatch=mismatch),
                tempfile.TemporaryDirectory() as tmp,
                patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}),
                patch.object(project_controller, "PROJECT_ENTRIES", [
                    entry for entry in project_controller.PROJECT_ENTRIES
                    if entry.slug in {CURRENT_DRAFT_SLUG, "project-root-memo"}
                ]),
                patch.object(project_controller, "default_project_fixture_content", return_value=seed),
            ):
                backend = DraftProvenanceBackend(["Replacement text."])
                started = asyncio.Event()
                release = asyncio.Event()
                stream_reply = backend.stream_reply

                async def delayed_reply(*args, **kwargs):
                    started.set()
                    await release.wait()
                    async for event in stream_reply(*args, **kwargs):
                        yield event

                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                try:
                    async with app.run_test(size=(160, 64)) as pilot:
                        await pilot.pause()
                        service = app._engine_adapter.service
                        pane = app.query_one(DocumentPane)
                        workflow = app.query_one(WorkflowPane)
                        slug = pane.active_document.slug
                        document_id = app._document_id_by_slug[slug]
                        sibling_id = app._document_id_by_slug["project-root-memo"]
                        db = service._project_store.db
                        histories = {doc: db.get_exact_document_history(doc) for doc in (document_id, sibling_id)}
                        saved_version = histories[document_id][0]["version_id"]
                        sibling_version = histories[sibling_id][0]["version_id"]
                        self.assertNotEqual(saved_version, sibling_version)

                        editor = pane.query_one(f"#document-editor-{slug}", TextArea)
                        editor.selection = Selection((0, 0), (0, 5))
                        app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Rewrite the opening"
                        with (
                            patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch,
                            patch.object(backend, "stream_reply", side_effect=delayed_reply),
                        ):
                            self.assertTrue(await pilot.click(f"#{TOP_TERMINAL_REWRITE_ID}"))
                            dispatch.assert_awaited_once_with("rewrite_selection", source="button")
                            await asyncio.wait_for(started.wait(), timeout=5)
                        target = workflow.active_chat.active_rewrite_target
                        self.assertEqual((target.document_id, target.document_version_id, target.target_range), (document_id, saved_version, (0, 5)))
                        self.assertIsNone(pane.pending_preview_for(slug))
                        registration_failed = mismatch in {"registration", "dirty_registration"}
                        if mismatch == "dirty_registration":
                            service.update_document_content(seed + " unsaved")
                            service.update_document_content(seed)
                        elif background:
                            navigation = await app.dispatch_app_action(
                                "open_document", source="button", payload={"document": "project-root-memo"},
                            )
                            self.assertEqual(navigation.status, "completed")
                            await pilot.pause()
                            self.assertEqual(pane.active_document.slug, "project-root-memo")
                            sibling_editor = pane.query_one("#document-editor-project-root-memo", TextArea)
                            sibling_editor.selection = Selection((0, 6), (0, 14))
                            service.open_document(sibling_id)
                        elif not matched:
                            service.open_document(sibling_id)
                        service.set_document_selection(start=6, end=14)
                        before = service.state.document.snapshot()
                        prior_open = service.state.project.open_document_id
                        project_root = app._project_root
                        open_document = service.open_document
                        validate = app._validate_rewrite_target

                        def open_snapshot(target_id):
                            opened = open_document(target_id)
                            self.assertEqual(opened.current_document_content, seed)
                            self.assertEqual(opened.last_saved_version_id, saved_version)
                            if mismatch == "document":
                                return replace(opened, current_document_id=sibling_id)
                            if mismatch == "text":
                                return replace(opened, current_document_content="Different document text.")
                            if mismatch == "version":
                                return replace(opened, last_saved_version_id=sibling_version)
                            return opened

                        def validate_with_snapshot(request_target):
                            with patch.object(service, "open_document", side_effect=open_snapshot) as validation_open:
                                try:
                                    validate(request_target)
                                finally:
                                    validation_open.assert_called_once_with(document_id)

                        with (
                            patch.object(app, "_validate_rewrite_target", side_effect=validate_with_snapshot) as validate_target,
                            patch.object(app._rewrite_adapter, "set_selection", wraps=app._rewrite_adapter.set_selection) as stage_selection,
                            patch.object(db, "record_model_run", wraps=db.record_model_run) as record_run,
                            patch.object(
                                service, "_register_draft_proposal_locked",
                                wraps=service._register_draft_proposal_locked,
                                side_effect=OSError("Proposal storage unavailable") if registration_failed else None,
                            ) as register_proposal,
                        ):
                            release.set()
                            await pilot.pause()
                            await pilot.pause()
                            validate_target.assert_called_once_with(target)
                            preview = pane.pending_preview_for(slug)
                            if matched:
                                stage_selection.assert_called_once()
                                register_proposal.assert_called_once()
                                record_run.assert_called_once()
                                self.assertIsNotNone(preview)
                                self.assertEqual(preview.target_range, target.target_range)
                                self.assertEqual(preview.original_text, "Seed.")
                                self.assertEqual(service.state.document.snapshot(), before)
                                self.assertEqual(service.state.project.open_document_id, prior_open)
                                if background:
                                    self.assertEqual(pane.active_document.slug, "project-root-memo")
                                    self.assertEqual(sibling_editor.selection, Selection((0, 6), (0, 14)))
                                    self.assertIsNone(pane.pending_preview_for("project-root-memo"))
                                proposal = service.get_proposal(preview.patch_id)
                                self.assertEqual(proposal["base_version_id"], saved_version)
                                self.assertTrue(service.verify_proposal_link(preview.patch_id))
                                self.assertTrue(service.verify_model_run_link(proposal["model_run_id"]))
                            else:
                                if registration_failed:
                                    self.assertEqual(workflow._status_message, "Rewrite discarded: Proposal storage unavailable")
                                    stage_selection.assert_called_once()
                                    register_proposal.assert_called_once()
                                else:
                                    self.assertEqual(workflow._status_message, "Rewrite discarded: The document version changed during generation. Request a new rewrite.")
                                    stage_selection.assert_not_called()
                                    register_proposal.assert_not_called()
                                record_run.assert_not_called()
                                self.assertIsNone(preview)
                                self.assertFalse(workflow.has_patch_review())
                                self.assertFalse(service.get_pending_patches())
                                self.assertFalse(db.get_proposals_for_document(document_id))
                                self.assertEqual(service.state.document.snapshot(), before)
                                self.assertEqual(service.state.project.open_document_id, prior_open)
                            for doc, history in histories.items():
                                self.assertEqual(db.get_exact_document_history(doc), history)
                            self.assertEqual(backend.response_ids, ["resp-draft-001"])
                    service.close()
                    with closing(ExegesisAppService()) as reopened:
                        reopened.open_project(project_root)
                        for doc, history in histories.items():
                            self.assertEqual(reopened._project_store.db.get_exact_document_history(doc), history)
                        if matched:
                            self.assertTrue(reopened.verify_proposal_link(preview.patch_id))
                            self.assertTrue(reopened.verify_model_run_link(proposal["model_run_id"]))
                        else:
                            self.assertFalse(reopened._project_store.db.get_proposals_for_document(document_id))
                finally:
                    release.set()
                    app._engine_adapter.service.close()
                    DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_rewrite_can_be_reviewed_after_target_tab_closes_during_generation(self) -> None:
        class DelayedBackend(DraftProvenanceBackend):
            def __init__(self) -> None:
                super().__init__(["Model replacement."])
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def stream_reply(self, *args, **kwargs):
                self.started.set()
                await self.release.wait()
                async for event in super().stream_reply(*args, **kwargs):
                    yield event

        target_slug = CURRENT_DRAFT_SLUG
        other_slug = "project-root-memo"
        self.enterContext(patch.dict(DOCUMENT_FIXTURES, {
            slug: replace(fixture)
            for slug, fixture in DOCUMENT_FIXTURES.items()
            if slug in {target_slug, other_slug}
        }))
        for decision in ("reopen", "apply", "reject"):
            with (
                self.subTest(decision=decision),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(project_controller, "PROJECT_ENTRIES", [
                    entry for entry in project_controller.PROJECT_ENTRIES
                    if entry.slug in {target_slug, other_slug}
                ]),
                patch.object(project_controller, "default_project_fixture_content", return_value="Seed. Original text."),
            ):
                backend = DelayedBackend()
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                with closing(app._engine_adapter.service) as service:
                    async with app.run_test(size=(160, 64)) as pilot:
                        await pilot.pause()
                        pane = app.query_one(DocumentPane)
                        workflow = app.query_one(WorkflowPane)
                        target_id = app._document_id_by_slug[target_slug]
                        other_id = app._document_id_by_slug[other_slug]
                        db = service._project_store.db
                        history = db.get_exact_document_history(target_id)
                        other_history = db.get_exact_document_history(other_id)
                        target_selector = f"#document-editor-{target_slug}"
                        for slug in (other_slug, target_slug):
                            opened = await app.dispatch_app_action(
                                "open_document", {"document": slug}, source="button",
                            )
                            self.assertEqual(opened.status, "completed")
                            await pilot.pause()
                        pane.query_one(target_selector, TextArea).selection = Selection((0, 0), (0, 5))
                        app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Rewrite the opening"
                        self.assertTrue(await pilot.click(f"#{TOP_TERMINAL_REWRITE_ID}"))
                        await asyncio.wait_for(backend.started.wait(), timeout=5)

                        try:
                            self.assertTrue(await pilot.click("#document-close-tab"))
                            await pilot.pause()
                            self.assertFalse(pane.query(target_selector))
                            self.assertEqual(pane.active_document.slug, other_slug)
                            other_editor = pane.query_one(f"#document-editor-{other_slug}", TextArea)
                            selection = Selection((0, 6), (0, 14))
                            other_editor.selection = selection
                            service.open_document(other_id)
                            service.set_document_selection(start=6, end=14)
                            other_editor_state = service.state.document.snapshot()
                        finally:
                            backend.release.set()
                        await pilot.pause()

                        preview = pane.pending_preview_for(target_slug)
                        self.assertIsNotNone(preview)
                        patch_id = preview.patch_id
                        self.assertTrue(service.verify_proposal_link(patch_id))
                        self.assertTrue(workflow.has_patch_review())
                        self.assertFalse(pane.query(target_selector))
                        self.assertEqual(pane.active_document.slug, other_slug)
                        self.assertEqual(other_editor.selection, selection)
                        self.assertEqual(service.state.document.snapshot(), other_editor_state)

                        if decision == "reopen":
                            opened = await app.dispatch_app_action(
                                "open_document", {"document": target_slug}, source="button",
                            )
                            self.assertEqual(opened.status, "completed")
                            await pilot.pause()
                            self.assertEqual(pane.active_document.slug, target_slug)
                            self.assertFalse(pane.query_one(target_selector, TextArea).display)
                            self.assertIs(pane.pending_preview_for(target_slug), preview)
                        else:
                            deadline = asyncio.get_running_loop().time() + 20
                            while patch_id not in app._rendered_candidates:
                                self.assertLess(asyncio.get_running_loop().time(), deadline, workflow._status_message)
                                await pilot.pause(0.05)
                            button_id = TOP_TERMINAL_ACCEPT_ID if decision == "apply" else TOP_TERMINAL_REJECT_ID
                            self.assertTrue(await pilot.click(f"#{button_id}"))
                            await pilot.pause()
                            self.assertIsNone(pane.pending_preview_for(target_slug))
                            self.assertFalse(workflow.has_patch_review())
                            self.assertFalse(pane.query(target_selector))
                            self.assertEqual(pane.active_document.slug, other_slug)
                            self.assertEqual(other_editor.selection, selection)
                            self.assertEqual(service.state.document.snapshot(), other_editor_state)

                with closing(ExegesisAppService()) as reopened:
                    reopened.open_project(app._project_root)
                    proposal = reopened.get_proposal(patch_id)
                    self.assertEqual(proposal["base_version_id"], history[0]["version_id"])
                    self.assertTrue(reopened.verify_proposal_link(patch_id))
                    self.assertTrue(reopened.verify_model_run_link(proposal["model_run_id"]))
                    db = reopened._project_store.db
                    target_history = db.get_exact_document_history(target_id)
                    self.assertEqual(db.get_exact_document_history(other_id), other_history)
                    if decision == "apply":
                        self.assertEqual(proposal["status"], "accepted")
                        self.assertEqual(target_history[1:], history)
                        version = target_history[0]
                        self.assertEqual(proposal["resulting_version_id"], version["version_id"])
                        self.assertEqual(version["content"], "Model replacement. Original text.")
                        [write] = [event for event in db.get_audit_events("document.written")
                                   if event["payload"]["version_id"] == version["version_id"]]
                        self.assertTrue(db.verify_document_mutation_signature(write["event_id"]))
                    else:
                        self.assertEqual(proposal["status"], "rejected" if decision == "reject" else "pending")
                        self.assertEqual(target_history, history)

    async def test_rewrite_copied_project_switch_is_discarded(self) -> None:
        await self._assert_rewrite_snapshot("project")

    async def test_rewrite_remapped_document_is_discarded(self) -> None:
        await self._assert_rewrite_snapshot("document")

    async def _assert_rewrite_snapshot(self, scenario: str) -> None:
        class DelayedBackend(DraftProvenanceBackend):
            def __init__(self) -> None:
                super().__init__(["Replacement text."])
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def stream_reply(self, *args, **kwargs):
                self.started.set()
                await self.release.wait()
                async for event in super().stream_reply(*args, **kwargs):
                    yield event

        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        backend = DelayedBackend()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}
        ):
            try:
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    workflow = app.query_one(WorkflowPane)
                    document = app.query_one(DocumentPane)
                    slug = document.active_document.slug
                    fixture = DOCUMENT_FIXTURES[slug]
                    service = app._engine_adapter.service
                    if scenario == "append":
                        fixture.content = original + "Appended selection"
                        start, end = len(original), len(fixture.content)
                    else:
                        fixture.content = "# New" + original[5:]
                        start, end = 0, 5
                    captured = fixture.content
                    app._dirty_document_slugs.add(slug)
                    context = dict(document_slug=slug, document_title=fixture.title,
                                   target_range=(start, end), original_text=captured[start:end])
                    app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Rewrite this"
                    with patch.object(app, "shell_rewrite_context", return_value=context):
                        if scenario == "save_failure":
                            with patch.object(app._engine_adapter, "save_document", side_effect=OSError("disk unavailable")):
                                workflow.rewrite_selection()
                            self.assertFalse(backend.started.is_set())
                            self.assertFalse(workflow.active_chat.generating)
                            self.assertIn("could not start", workflow._status_message)
                            self.assertFalse(service.get_pending_patches())
                            self.assertFalse(service._project_store.db.get_proposals_for_document(app._document_id_by_slug[slug]))
                            return
                        workflow.rewrite_selection()
                    await asyncio.wait_for(backend.started.wait(), timeout=5)
                    self.assertEqual(service.state.document.current_document_content, captured)
                    captured_version = service.state.document.last_saved_version_id
                    if scenario in {"saved", "restored", "unsaved"}:
                        fixture.content = captured + " Changed during generation"
                        app._dirty_document_slugs.add(slug)
                        if scenario != "unsaved":
                            app._save_dirty_documents({slug})
                        if scenario == "restored":
                            fixture.content = captured
                            app._dirty_document_slugs.add(slug)
                            app._save_dirty_documents({slug})
                    target = workflow.active_chat.active_rewrite_target
                    self.assertEqual(target.document_id, app._document_id_by_slug[slug])
                    self.assertEqual(target.project_id, service.state.project.current_project_id_or_path)
                    if scenario == "project":
                        destination = Path(tmp) / "copied-project"
                        shutil.copytree(app._project_root, destination)
                        app._engine_adapter.open_project(destination)
                        app._engine_adapter.open_document(target.document_id)
                        self.assertNotEqual(service.state.project.current_project_id_or_path, target.project_id)
                        self.assertEqual(service.state.document.current_document_content, captured)
                        self.assertEqual(service.state.document.last_saved_version_id, captured_version)
                    elif scenario == "document":
                        app._document_id_by_slug[slug] = "different-canonical-document"
                    with patch.object(service, "open_document", wraps=service.open_document) as open_document, patch.object(
                        service._project_store.db, "record_model_run", wraps=service._project_store.db.record_model_run
                    ) as record_model_run:
                        backend.release.set()
                        await pilot.pause()
                        await pilot.pause()
                        if scenario in {"project", "document"}:
                            open_document.assert_not_called()
                            record_model_run.assert_not_called()
                            self.assertFalse(service._project_store.db.get_proposals_for_document(target.document_id))
                    preview = document.pending_preview_for(slug)
                    if scenario in {"saved", "restored", "unsaved", "project", "document"}:
                        self.assertIsNone(preview)
                        self.assertIn("Rewrite discarded", workflow._status_message)
                        self.assertFalse(service.get_pending_patches())
                        self.assertFalse(workflow.has_patch_review())
                        self.assertFalse(service._project_store.db.get_proposals_for_document(app._document_id_by_slug[slug]))
                        return
                    self.assertIsNotNone(preview)
                    self.assertEqual(preview.original_text, captured[start:end])
                    self.assertEqual(backend.last_context.selected_text, captured[start:end])
                    proposal = service.get_proposal(preview.patch_id)
                    self.assertEqual(proposal["base_version_id"], captured_version)
                    self.assertTrue(service.verify_proposal_link(preview.patch_id))
                    self.assertTrue(service.verify_model_run_link(proposal["model_run_id"]))
                    project_root = app._project_root
                reopened = ExegesisAppService()
                reopened.open_project(project_root)
                durable = reopened.get_proposal(preview.patch_id)
                self.assertEqual(durable, proposal)
                self.assertTrue(reopened.verify_proposal_link(preview.patch_id))
            finally:
                backend.release.set()
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_textual_rewrite_accept_produces_durable_sqlite_audit_version_and_survives_reopen(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        with tempfile.TemporaryDirectory() as tmp:
            previous_projects_dir = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                backend = FakeBackend(configured=True)
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    project_root = app._project_root
                    document_pane = app.query_one(DocumentPane)
                    workflow_pane = app.query_one(WorkflowPane)
                    active_doc = document_pane.active_document

                    app._rewrite_adapter.set_selection(
                        document_id=active_doc.slug,
                        start=0,
                        end=len(active_doc.content.splitlines()[0]),
                        selected_text=active_doc.content.splitlines()[0],
                    )
                    proposal = app._rewrite_adapter.revise_selection(
                        document_id=active_doc.slug,
                        instruction_text="Make title bolder",
                        source_chat_slug="test-chat",
                        proposed_text="# Master Draft",
                    )
                    workflow_pane.show_patch_review(
                        PatchReviewCardData(
                            patch_id=proposal.patch_id,
                            document_title=active_doc.title,
                            instruction_text=proposal.instruction_text,
                            source_chat_slug=proposal.source_chat_slug,
                            original_text=proposal.original_text,
                            proposed_text=proposal.proposed_text,
                            document_slug=active_doc.slug,
                            target_range=proposal.target_range,
                        )
                    )
                    document_pane.show_pending_rewrite(
                        PendingRewritePreview(
                            patch_id=proposal.patch_id,
                            document_slug=active_doc.slug,
                            target_range=proposal.target_range,
                            original_text=proposal.original_text,
                            proposed_text=proposal.proposed_text,
                            instruction_text=proposal.instruction_text,
                            source_chat_slug=proposal.source_chat_slug,
                        )
                    )
                    await pilot.pause()

                    app.on_workflow_pane_patch_decision_requested(
                        WorkflowPane.PatchDecisionRequested(workflow_pane, proposal.patch_id, "apply")
                    )
                    await pilot.pause()

                    self.assertIn("# Master Draft", DOCUMENT_FIXTURES[active_doc.slug].content)

                    store = app._engine_adapter.service._project_store
                    self.assertIsNotNone(store)
                    self.assertIsNotNone(store.db)

                    canonical_doc_id = app._document_id_by_slug[active_doc.slug]
                    history = store.db.get_document_history(canonical_doc_id)
                    self.assertGreaterEqual(len(history), 2)
                    self.assertIn("# Master Draft", history[0]["content"])

                    audit_events = store.db.get_audit_events()
                    apply_events = [
                        e for e in audit_events
                        if e["event_type"] in ("patch.applied", "action.request.apply_patch", "workflow.apply_patch")
                    ]
                    self.assertTrue(len(apply_events) > 0)

                reopened = ExegesisAppService()
                reopened.open_project(project_root)
                reopened.open_document(canonical_doc_id)
                self.assertIn("# Master Draft", reopened.state.document.current_document_content)
                reopened_history = reopened._project_store.db.get_document_history(canonical_doc_id)
                self.assertGreaterEqual(len(reopened_history), 2)
                self.assertIn("# Master Draft", reopened_history[0]["content"])
                reopened_audits = reopened._project_store.db.get_audit_events()
                reopened_apply = [
                    e for e in reopened_audits
                    if e["event_type"] in ("patch.applied", "action.request.apply_patch", "workflow.apply_patch")
                ]
                self.assertTrue(len(reopened_apply) > 0)
            finally:
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original
                if previous_projects_dir is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous_projects_dir

    async def test_textual_reviewed_apply_keeps_unrelated_dirty_editor(self) -> None:
        from contextlib import closing
        from copy import deepcopy

        for gesture, decision_case in (
            ("generated", "matching"), ("generated", "stale-version"), ("generated", "no-op"),
            ("button", "matching"), ("button", "stale-version"),
            ("shortcut", "matching"), ("shortcut", "stale-version"),
        ):
            with (
                self.subTest(gesture=gesture, decision_case=decision_case),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(project_controller, "PROJECT_ENTRIES", [
                    entry for entry in project_controller.PROJECT_ENTRIES
                    if entry.slug in {CURRENT_DRAFT_SLUG, "project-root-memo"}
                ]),
                patch.object(project_controller, "default_project_fixture_content", return_value="Seed. Document."),
            ):
                proposed_text = "Seed." if decision_case == "no-op" else "Model replacement."
                app = ShellWorkflowTestApp(
                    DraftProvenanceBackend([proposed_text]), use_real_rewrite=True,
                    projects_base_dir=Path(tmp),
                )
                async with app.run_test(size=(160, 64)) as pilot:
                    await pilot.pause()
                    pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
                    service = app._engine_adapter.service
                    db = service._project_store.db
                    target_slug = pane.active_document.slug
                    target_label = app._document_id_by_slug[target_slug]
                    owner = db.resolve_active_document_id(target_label)
                    editor_slug = next(slug for slug in app._document_id_by_slug if slug != target_slug)
                    editor_label = app._document_id_by_slug[editor_slug]
                    editor_saved = service.read_document_content(editor_label)
                    before = app.document_registry[target_slug].content
                    pane.query_one(f"#document-editor-{target_slug}", TextArea).selection = Selection((0, 0), (0, 5))
                    result = await app.dispatch_app_action(
                        "rewrite_selection", {"instruction": "Rewrite the opening"}, source="user_ui",
                    )
                    self.assertEqual(result.status, "completed", result.message)
                    await pilot.pause()
                    preview = pane.pending_preview_for(target_slug)
                    self.assertIsNotNone(preview)
                    if decision_case == "no-op":
                        self.assertEqual(preview.original_text, preview.proposed_text)
                    patch_id = preview.patch_id
                    deadline = asyncio.get_running_loop().time() + 20
                    while patch_id not in app._rendered_candidates:
                        self.assertLess(asyncio.get_running_loop().time(), deadline, workflow._status_message)
                        await pilot.pause(0.05)
                    reviewed = deepcopy(service.state.workflow.last_patch_preview)
                    self.assertEqual(reviewed["status"], "ready_to_apply")
                    if decision_case == "stale-version":
                        service.save_document(before + " External edit.", document_id=target_label, confirm=True, source="system")
                        service.save_document(before, document_id=target_label, confirm=True, source="system")
                        self.assertNotEqual(db.get_exact_document_history(owner)[0]["version_id"],
                                            reviewed["preview_document_version_id"])
                    history_before = db.get_exact_document_history(owner)
                    result = await app.dispatch_app_action("open_document", {"document": editor_slug}, source="button")
                    self.assertEqual(result.status, "completed", result.message)
                    await pilot.pause()
                    self.assertEqual(pane.active_document.slug, editor_slug)
                    service.open_document(editor_label)
                    editor = pane.query_one(f"#document-editor-{editor_slug}", TextArea)
                    self.assertFalse(editor.read_only)
                    editor.replace("Unrelated unsaved editor text.", (0, 0), editor.document.end)
                    await pilot.pause()
                    selection = Selection((0, 1), (0, 8))
                    editor.selection = selection
                    service.update_document_content(editor.text, author="researcher")
                    service.set_document_selection(start=1, end=8)
                    dirty_editor = service.state.document.snapshot()
                    self.assertIn(editor_slug, app._dirty_document_slugs)
                    if gesture == "button" and decision_case == "matching":
                        for source, channel in (("user_ui", None), ("shortcut", "button")):
                            with self.assertRaises(PermissionError):
                                service.apply_patch(
                                    patch_id, persist=True, confirm=True, source=source, confirmation_source=channel,
                                )
                        self.assertEqual(db.get_exact_document_history(owner), history_before)
                        self.assertEqual(db.get_audit_events("action.request.apply_patch"), [])
                    with (
                        patch.object(app._engine_adapter, "open_document", wraps=app._engine_adapter.open_document) as activate,
                        patch.object(service, "preview_patch", wraps=service.preview_patch) as repreview,
                    ):
                        if gesture == "shortcut":
                            editor.focus()
                            await pilot.press("shift+enter")
                        elif gesture == "generated":
                            apply_button = workflow.query_one("#rewrite-apply", Button)
                            apply_button.scroll_visible(animate=False)
                            await pilot.pause()
                            self.assertTrue(await pilot.click(apply_button))
                        else:
                            self.assertTrue(await pilot.click(f"#{TOP_TERMINAL_ACCEPT_ID}"))
                        await pilot.pause()
                    activate.assert_not_called()
                    repreview.assert_not_called()
                    self.assertEqual(pane.active_document.slug, editor_slug)
                    self.assertEqual(editor.selection, selection)
                    self.assertEqual(editor.text, "Unrelated unsaved editor text.")
                    self.assertIn(editor_slug, app._dirty_document_slugs)
                    self.assertEqual(service.state.document.snapshot(), dirty_editor)
                    self.assertEqual(service.state.workflow.last_patch_preview, reviewed)
                    if decision_case != "matching":
                        self.assertIs(pane.pending_preview_for(target_slug), preview)
                    else:
                        self.assertIsNone(pane.pending_preview_for(target_slug))
                        self.assertIn("Model replacement.", app.document_registry[target_slug].content)
                with closing(ExegesisAppService()) as reopened:
                    reopened.open_project(app._project_root)
                    db = reopened._project_store.db
                    self.assertEqual(reopened.read_document_content(editor_label), editor_saved)
                    proposal = reopened.get_proposal(patch_id)
                    [request] = db.get_audit_events("action.request.apply_patch")
                    [response] = db.get_audit_events("action.response.apply_patch")
                    expected_source = "shortcut" if gesture == "shortcut" else "button"
                    self.assertIs(request["payload"]["confirmed"], True)
                    self.assertEqual(request["payload"]["source"], expected_source)
                    self.assertEqual(request["payload"]["confirmation_source"], expected_source)
                    self.assertEqual(response["payload"]["source"], expected_source)
                    if decision_case != "matching":
                        self.assertEqual(response["payload"]["status"], "failed")
                        self.assertEqual(proposal["status"], "pending")
                        self.assertEqual(db.get_exact_document_history(owner), history_before)
                        self.assertEqual(reopened.read_document_content(target_label), before)
                    else:
                        self.assertEqual(proposal["status"], "accepted")
                        version = db.get_exact_document_history(owner)[0]
                        self.assertEqual(proposal["resulting_version_id"], version["version_id"])
                        self.assertEqual(version["content"], app.document_registry[target_slug].content)
                        [write] = [row for row in db.get_audit_events("document.written")
                                   if row["payload"]["version_id"] == version["version_id"]]
                        self.assertTrue(db.verify_document_mutation_signature(write["event_id"]))
                        self.assertEqual(response["payload"]["status"], "completed")
                        self.assertEqual(response["payload"]["resulting_version_id"], version["version_id"])

    async def test_textual_rewrite_reject_uses_saved_target_without_moving_dirty_engine_editor(self) -> None:
        import hashlib

        for generated_card in (False, True):
            with self.subTest(generated_card=generated_card), tempfile.TemporaryDirectory() as tmp:
                with (
                    patch.object(project_controller, "PROJECT_ENTRIES", [
                        entry for entry in project_controller.PROJECT_ENTRIES
                        if entry.slug in {CURRENT_DRAFT_SLUG, "project-root-memo"}
                    ]),
                    patch.object(project_controller, "default_project_fixture_content", return_value="Seed document."),
                ):
                    app = ShellWorkflowTestApp(
                        DraftProvenanceBackend(["Model replacement."]), use_real_rewrite=True,
                        projects_base_dir=Path(tmp),
                    )
                    async with app.run_test(size=(160, 64)) as pilot:
                        await pilot.pause()
                        pane, workflow = app.query_one(DocumentPane), app.query_one(WorkflowPane)
                        service = app._engine_adapter.service
                        slug = pane.active_document.slug
                        target_id = app._document_id_by_slug[slug]
                        editor_id = next(doc_id for doc_id in app._document_id_by_slug.values() if doc_id != target_id)
                        before = app.document_registry[slug].content
                        self.assertTrue(before.startswith("Seed"))
                        editor = pane.query_one(f"#document-editor-{slug}", TextArea)
                        editor.selection = Selection((0, 0), (0, 4))
                        result = await app.dispatch_app_action(
                            "rewrite_selection", {"instruction": "Rewrite the opening word"}, source="user_ui",
                        )
                        self.assertEqual(result.status, "completed", result.message)
                        await pilot.pause()
                        preview = pane.pending_preview_for(slug)
                        self.assertIsNotNone(preview)
                        patch_id = preview.patch_id
                        deadline = asyncio.get_running_loop().time() + 20
                        while patch_id not in app._rendered_candidates:
                            self.assertLess(asyncio.get_running_loop().time(), deadline, workflow._status_message)
                            await pilot.pause(0.05)

                        # The preview's clean cache predates a real save to its target. A
                        # separate engine editor is then opened and edited without saving.
                        newer_saved = before + "\n\nA later saved paragraph."
                        saved = service.save_document(newer_saved, document_id=target_id, confirm=True, source="system")
                        service.open_document(editor_id)
                        editor_saved = service.read_document_content(editor_id)
                        editor_draft = "Unrelated draft that must stay unsaved."
                        service.update_document_content(editor_draft, author="test-author")
                        service.set_document_selection(start=0, end=9)
                        dirty_editor = service.state.document.snapshot()
                        self.assertTrue(dirty_editor.dirty)
                        self.assertEqual(app.document_registry[slug].content, before)
                        self.assertIs(pane.pending_preview_for(slug), preview)
                        base = service.patch_preview_base(patch_id)
                        self.assertEqual(base.content_sha256, hashlib.sha256(before.encode("utf-8")).hexdigest())
                        self.assertNotEqual(base.version_id, saved.last_saved_version_id)
                        self.assertIsNone(service.patch_preview_base("unrelated-patch"))

                        def read_rejected_base(requested_patch_id):
                            self.assertEqual(service.get_proposal(requested_patch_id)["status"], "rejected")
                            return service_patch_preview_base(requested_patch_id)

                        service_patch_preview_base = service.patch_preview_base
                        with (
                            patch.object(service, "reject_patch", wraps=service.reject_patch) as reject,
                            patch.object(service, "patch_preview_base", side_effect=read_rejected_base) as read_base,
                        ):
                            if generated_card:
                                reject_button = workflow.query_one("#rewrite-reject", Button)
                                reject_button.scroll_visible(animate=False)
                                await pilot.pause()
                                self.assertTrue(await pilot.click(reject_button))
                            else:
                                self.assertTrue(await pilot.click(f"#{TOP_TERMINAL_REJECT_ID}"))
                            await pilot.pause()
                        reject.assert_called_once()
                        read_base.assert_called_once_with(patch_id)
                        self.assertEqual(reject.call_args.args, (patch_id,))
                        self.assertEqual(reject.call_args.kwargs["from_generated_card"], generated_card)
                        self.assertEqual(reject.call_args.kwargs["source"], "button")
                        self.assertIs(reject.call_args.kwargs["confirm"], True)
                        expected_candidate = {"a2ui_candidate_id": patch_id} if generated_card else None
                        self.assertEqual(reject.call_args.kwargs["metadata"], expected_candidate)
                        [request] = service._project_store.db.get_audit_events("action.request.reject_patch")
                        self.assertEqual(request["payload"]["source"], "button")
                        self.assertEqual(request["payload"]["confirmation_source"], "button")
                        self.assertEqual(service.state.document.snapshot(), dirty_editor)
                        self.assertEqual(pane.active_document.slug, slug)
                        self.assertIsNone(pane.pending_preview_for(slug))
                        self.assertEqual(app.document_registry[slug].content, newer_saved)
                        self.assertEqual(editor.text, newer_saved)
                        self.assertEqual(service.read_document_content(editor_id), editor_saved)
                        self.assertEqual(service.read_document_content(target_id), newer_saved)
                        self.assertEqual(service.get_proposal(patch_id)["status"], "rejected")
                        audit = service.get_audit_events(name_filter="workflow.reject_patch")[-1].metadata
                        self.assertEqual(audit["target_document_id"], {
                            "value_fingerprint": hashlib.sha256(json.dumps(target_id).encode("utf-8")).hexdigest(),
                            "char_count": len(target_id),
                        })
                        self.assertEqual(audit["resulting_version_id"], saved.last_saved_version_id)

    async def test_textual_rewrite_reject_preserves_content_records_audit_and_survives_reopen(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        with tempfile.TemporaryDirectory() as tmp:
            previous_projects_dir = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                backend = FakeBackend(configured=True)
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    project_root = app._project_root
                    document_pane = app.query_one(DocumentPane)
                    workflow_pane = app.query_one(WorkflowPane)
                    active_doc = document_pane.active_document
                    canonical_doc_id = app._document_id_by_slug[active_doc.slug]
                    saved_before = app._engine_adapter.read_document(canonical_doc_id)
                    heading = saved_before.splitlines()[0]
                    self.assertTrue(heading.startswith("# "))

                    app._rewrite_adapter.set_selection(
                        document_id=active_doc.slug,
                        start=0,
                        end=len(heading),
                        selected_text=heading,
                    )
                    proposal = app._rewrite_adapter.revise_selection(
                        document_id=active_doc.slug,
                        instruction_text="Make title different",
                        source_chat_slug="test-chat",
                        proposed_text="# Rejected Draft",
                    )
                    workflow_pane.show_patch_review(
                        PatchReviewCardData(
                            patch_id=proposal.patch_id,
                            document_title=active_doc.title,
                            instruction_text=proposal.instruction_text,
                            source_chat_slug=proposal.source_chat_slug,
                            original_text=proposal.original_text,
                            proposed_text=proposal.proposed_text,
                            document_slug=active_doc.slug,
                            target_range=proposal.target_range,
                        )
                    )
                    document_pane.show_pending_rewrite(
                        PendingRewritePreview(
                            patch_id=proposal.patch_id,
                            document_slug=active_doc.slug,
                            target_range=proposal.target_range,
                            original_text=proposal.original_text,
                            proposed_text=proposal.proposed_text,
                            instruction_text=proposal.instruction_text,
                            source_chat_slug=proposal.source_chat_slug,
                        )
                    )
                    await pilot.pause()

                    app.on_workflow_pane_patch_decision_requested(
                        WorkflowPane.PatchDecisionRequested(workflow_pane, proposal.patch_id, "reject")
                    )
                    await pilot.pause()

                    self.assertEqual(DOCUMENT_FIXTURES[active_doc.slug].content, saved_before)

                    store = app._engine_adapter.service._project_store
                    self.assertIsNotNone(store)

                    audit_events = store.db.get_audit_events()
                    reject_events = [
                        e for e in audit_events
                        if e["event_type"] in ("patch.rejected", "action.request.reject_patch", "workflow.reject_patch")
                    ]
                    self.assertTrue(len(reject_events) > 0)

                reopened = ExegesisAppService()
                reopened.open_project(project_root)
                reopened.open_document(canonical_doc_id)
                self.assertEqual(reopened.state.document.current_document_content, saved_before)
                reopened_audits = reopened._project_store.db.get_audit_events()
                reopened_reject = [
                    e for e in reopened_audits
                    if e["event_type"] in ("patch.rejected", "action.request.reject_patch", "workflow.reject_patch")
                ]
                self.assertTrue(len(reopened_reject) > 0)
            finally:
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original
                if previous_projects_dir is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous_projects_dir

    async def test_draft_target_sync_failure_preserves_documents_and_clears_preview(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        for failure in ("open", "wrong_target", "edit", "snapshot_version"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}), patch.object(
                    project_controller, "PROJECT_ENTRIES",
                    [entry for entry in project_controller.PROJECT_ENTRIES if entry.slug in {CURRENT_DRAFT_SLUG, "project-root-memo"}],
                ), patch.object(project_controller, "default_project_fixture_content", return_value="Seed document."):
                    app = ShellWorkflowTestApp(
                        FakeBackend(configured=True), use_real_rewrite=True, projects_base_dir=Path(tmp)
                    )
                    try:
                        async with app.run_test() as pilot:
                            await pilot.pause()
                            adapter = app._engine_adapter
                            service = adapter.service
                            pane = app.query_one(DocumentPane)
                            workflow = app.query_one(WorkflowPane)
                            slug = pane.active_document.slug
                            target = app._document_id_by_slug[slug]
                            other = next(doc for doc in app._document_id_by_slug.values() if doc != target)
                            store = service._project_store
                            before = {doc: store.read_document(doc)[1] for doc in (target, other)}
                            histories = {doc: store.db.get_document_history(doc) for doc in before}
                            request_target = app.shell_prepare_draft()
                            open_target = other if failure in ("open", "wrong_target") else target
                            opened = service.open_document(open_target)
                            if failure == "snapshot_version":
                                self.assertIsNotNone(request_target.document_version_id)
                                self.assertEqual(opened.last_saved_version_id, request_target.document_version_id)
                                # Simulate a stale open result while the live editor still matches.
                                opened = replace(opened, last_saved_version_id=None)
                            if failure == "edit":
                                DOCUMENT_FIXTURES[slug].content = before[target] + "\nUnsaved target edit."
                            with (
                                patch.object(
                                    service, "open_document",
                                    return_value=opened,
                                    side_effect=OSError("open failed") if failure == "open" else None,
                                ) as open_document,
                                patch.object(adapter, "save_document", side_effect=OSError("save failed")) as save,
                                patch.object(service, "register_draft_proposal") as register,
                                patch.object(workflow, "set_status") as status,
                            ):
                                app.on_workflow_pane_draft_requested(
                                    WorkflowPane.DraftRequested(
                                        workflow, generated_text="Proposed draft.",
                                        instruction_text="Draft a section", chat_slug="draft-chat",
                                        request_target=request_target,
                                    )
                                )
                                register.assert_not_called()
                                if failure == "edit":
                                    open_document.assert_not_called()
                                else:
                                    open_document.assert_called_once_with(target)
                                save.assert_not_called()
                                self.assertIsNone(pane.pending_preview_for(slug))
                                self.assertIn("Draft proposal could not be registered", status.call_args.args[0])
                            for doc in before:
                                self.assertEqual(store.read_document(doc)[1], before[doc])
                                self.assertEqual(store.db.get_document_history(doc), histories[doc])
                    finally:
                        DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_draft_decision_failures_preserve_review_and_allow_retry(self) -> None:
        from contextlib import ExitStack

        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        cases = (
            ("apply", "save_document", OSError("injected durable save failure")),
            ("reject", "reject_patch", OSError("injected reject failure")),
            ("apply", "missing_preview", PermissionError("missing preview")),
            ("apply", "_enforce_matching_patch_preview", ValueError("stale preview")),
        )
        for decision, failing_method, error in cases:
            with self.subTest(failing_method=failing_method), tempfile.TemporaryDirectory() as tmp:
                with (
                    patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}),
                    patch.object(project_controller, "PROJECT_ENTRIES", [
                        entry for entry in project_controller.PROJECT_ENTRIES if entry.slug == CURRENT_DRAFT_SLUG
                    ]),
                    patch.object(project_controller, "default_project_fixture_content", return_value="Seed document."),
                ):
                    app = ShellWorkflowTestApp(
                        FakeBackend(configured=True), use_real_rewrite=True, projects_base_dir=Path(tmp)
                    )
                    try:
                        async with app.run_test() as pilot:
                            await pilot.pause()
                            workflow = app.query_one(WorkflowPane)
                            document = app.query_one(DocumentPane)
                            service = app._engine_adapter.service
                            slug = document.active_document.slug
                            app.on_workflow_pane_draft_requested(
                                WorkflowPane.DraftRequested(
                                    workflow, generated_text="\n\nRetryable draft content.",
                                    instruction_text="Draft a section", chat_slug=workflow.active_chat.slug,
                                    request_target=app.shell_prepare_draft(),
                                )
                            )
                            await pilot.pause()
                            preview = document.pending_preview_for(slug)
                            self.assertIsNotNone(preview)
                            before = DOCUMENT_FIXTURES[slug].content
                            doc_id = app._document_id_by_slug[slug]
                            history = service._project_store.db.get_document_history(doc_id)
                            cards = [
                                entry for entry in workflow.active_chat.history_entries
                                if isinstance(entry, HistoryRewriteEntry)
                            ]
                            self.assertTrue(cards)
                            deadline = asyncio.get_running_loop().time() + 20
                            while preview.patch_id not in app._rendered_candidates:
                                self.assertLess(asyncio.get_running_loop().time(), deadline, "Review must finish its actual render acknowledgment")
                                await pilot.pause(0.05)
                            with ExitStack() as faults:
                                if failing_method == "missing_preview":
                                    faults.enter_context(patch.object(service.state.workflow, "last_previewed_patch_id", None))
                                    failure = faults.enter_context(patch.object(service, "_enforce_matching_patch_preview", wraps=service._enforce_matching_patch_preview))
                                else:
                                    failure = faults.enter_context(patch.object(service, failing_method, side_effect=error))
                                resolution = faults.enter_context(patch.object(workflow, "note_patch_resolution", wraps=workflow.note_patch_resolution))
                                # Exercise Textual dispatch, including inherited handlers.
                                workflow.post_message(WorkflowPane.PatchDecisionRequested(workflow, preview.patch_id, decision))
                                deadline = asyncio.get_running_loop().time() + 20
                                while not failure.called or "could not be completed" not in workflow._status_message:
                                    self.assertLess(asyncio.get_running_loop().time(), deadline, workflow._status_message)
                                    await pilot.pause(0.05)
                                failure.assert_called()
                                resolution.assert_not_called()
                                self.assertTrue(app.is_running)
                                self.assertIs(document.pending_preview_for(slug), preview)
                                self.assertEqual(DOCUMENT_FIXTURES[slug].content, before)
                                self.assertEqual(service._project_store.db.get_document_history(doc_id), history)
                                self.assertEqual(
                                    [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)],
                                    cards,
                                )
                                self.assertIn("could not be completed", workflow._status_message)
                                self.assertIn("try again", workflow._status_message)
                                self.assertNotIn(str(error), workflow._status_message)
                            workflow.post_message(WorkflowPane.PatchDecisionRequested(workflow, preview.patch_id, decision))
                            deadline = asyncio.get_running_loop().time() + 20
                            while document.pending_preview_for(slug) is not None:
                                self.assertLess(asyncio.get_running_loop().time(), deadline, workflow._status_message)
                                await pilot.pause(0.05)
                            self.assertTrue(app.is_running)
                            self.assertIsNone(document.pending_preview_for(slug))
                            self.assertIn("Applied draft" if decision == "apply" else "Rejected draft", workflow._status_message)
                            if decision == "apply":
                                self.assertIn("Retryable draft content.", DOCUMENT_FIXTURES[slug].content)
                            else:
                                self.assertEqual(DOCUMENT_FIXTURES[slug].content, before)
                    finally:
                        DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_rewrite_decision_failures_preserve_review_and_allow_retry(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        cases = (
            ("apply", "save_document", OSError("injected durable save failure")),
            ("reject", "reject_patch", OSError("injected reject persistence failure")),
            ("apply", "_enforce_matching_patch_preview", PermissionError("stale rewrite preview")),
            ("reject", "_enforce_matching_patch_preview", PermissionError("stale rewrite preview")),
        )
        for decision, failing_method, error in cases:
            with self.subTest(decision=decision, failing_method=failing_method), tempfile.TemporaryDirectory() as tmp:
                with (
                    patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}),
                    patch.object(project_controller, "PROJECT_ENTRIES", [
                        entry for entry in project_controller.PROJECT_ENTRIES if entry.slug == CURRENT_DRAFT_SLUG
                    ]),
                    patch.object(project_controller, "default_project_fixture_content", return_value="Seed document."),
                ):
                    app = ShellWorkflowTestApp(
                        FakeBackend(configured=True), use_real_rewrite=True, projects_base_dir=Path(tmp)
                    )
                    try:
                        async with app.run_test() as pilot:
                            await pilot.pause()
                            workflow = app.query_one(WorkflowPane)
                            document = app.query_one(DocumentPane)
                            service = app._engine_adapter.service
                            slug = document.active_document.slug
                            active_doc = document.active_document

                            target_text = "Seed"
                            start_idx = DOCUMENT_FIXTURES[slug].content.find(target_text)
                            self.assertNotEqual(start_idx, -1)
                            end_idx = start_idx + len(target_text)

                            app._rewrite_adapter.set_selection(
                                document_id=slug,
                                start=start_idx,
                                end=end_idx,
                                selected_text=target_text,
                            )
                            proposal = app._rewrite_adapter.revise_selection(
                                document_id=slug,
                                instruction_text="Make section bolder",
                                source_chat_slug=workflow.active_chat.slug,
                                proposed_text="Sprouted",
                            )
                            workflow.show_patch_review(
                                PatchReviewCardData(
                                    patch_id=proposal.patch_id,
                                    document_title=active_doc.title,
                                    instruction_text=proposal.instruction_text,
                                    source_chat_slug=proposal.source_chat_slug,
                                    original_text=proposal.original_text,
                                    proposed_text=proposal.proposed_text,
                                    document_slug=slug,
                                    target_range=proposal.target_range,
                                )
                            )
                            preview = PendingRewritePreview(
                                patch_id=proposal.patch_id,
                                document_slug=slug,
                                target_range=proposal.target_range,
                                original_text=proposal.original_text,
                                proposed_text=proposal.proposed_text,
                                instruction_text=proposal.instruction_text,
                                source_chat_slug=proposal.source_chat_slug,
                            )
                            document.show_pending_rewrite(preview)
                            await pilot.pause()

                            self.assertIsNotNone(document.pending_preview_for(slug))
                            before = DOCUMENT_FIXTURES[slug].content
                            doc_id = app._document_id_by_slug[slug]
                            history = service._project_store.db.get_document_history(doc_id)
                            cards = [
                                entry for entry in workflow.active_chat.history_entries
                                if isinstance(entry, HistoryRewriteEntry)
                            ]
                            self.assertTrue(cards)
                            deadline = asyncio.get_running_loop().time() + 20
                            while preview.patch_id not in app._rendered_candidates:
                                self.assertLess(asyncio.get_running_loop().time(), deadline, "Review must finish its actual render acknowledgment")
                                await pilot.pause(0.05)

                            with (
                                patch.object(service, failing_method, side_effect=error) as failure,
                                patch.object(workflow, "note_patch_resolution", wraps=workflow.note_patch_resolution) as resolution,
                            ):
                                # Exercise Textual dispatch, including inherited handlers.
                                workflow.post_message(WorkflowPane.PatchDecisionRequested(workflow, preview.patch_id, decision))
                                deadline = asyncio.get_running_loop().time() + 20
                                while not failure.called or "could not be completed" not in workflow._status_message:
                                    self.assertLess(asyncio.get_running_loop().time(), deadline, workflow._status_message)
                                    await pilot.pause(0.05)
                                failure.assert_called()
                                resolution.assert_not_called()
                                self.assertTrue(app.is_running)
                                self.assertIs(document.pending_preview_for(slug), preview)
                                self.assertEqual(DOCUMENT_FIXTURES[slug].content, before)
                                self.assertEqual(service._project_store.db.get_document_history(doc_id), history)
                                self.assertEqual(
                                    [entry for entry in workflow.active_chat.history_entries if isinstance(entry, HistoryRewriteEntry)],
                                    cards,
                                )
                                self.assertIn("could not be completed", workflow._status_message)
                                self.assertIn("try again", workflow._status_message)
                                self.assertNotIn(str(error), workflow._status_message)

                            # Retry the decision now that the transient failure is gone
                            workflow.post_message(WorkflowPane.PatchDecisionRequested(workflow, preview.patch_id, decision))
                            deadline = asyncio.get_running_loop().time() + 20
                            while document.pending_preview_for(slug) is not None:
                                self.assertLess(asyncio.get_running_loop().time(), deadline, workflow._status_message)
                                await pilot.pause(0.05)
                            self.assertTrue(app.is_running)
                            self.assertIsNone(document.pending_preview_for(slug))
                            self.assertIn("Applied rewrite" if decision == "apply" else "Rejected rewrite", workflow._status_message)
                            if decision == "apply":
                                self.assertIn("Sprouted", DOCUMENT_FIXTURES[slug].content)
                            else:
                                self.assertEqual(DOCUMENT_FIXTURES[slug].content, before)
                    finally:
                        DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_isolated_handler_rewrite_decision_failures_preserve_review_and_allow_retry(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        cases = (
            ("apply", PermissionError("stale rewrite preview")),
            ("apply", OSError("durable persistence failure")),
            ("reject", PermissionError("stale rewrite preview")),
            ("reject", OSError("durable persistence failure")),
        )
        for decision, error in cases:
            with self.subTest(decision=decision, error=type(error).__name__), tempfile.TemporaryDirectory() as tmp:
                with (
                    patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}),
                    patch.object(project_controller, "PROJECT_ENTRIES", [
                        entry for entry in project_controller.PROJECT_ENTRIES if entry.slug == CURRENT_DRAFT_SLUG
                    ]),
                    patch.object(project_controller, "default_project_fixture_content", return_value="Seed document."),
                ):
                    app = ShellWorkflowTestApp(
                        FakeBackend(configured=True), use_real_rewrite=True, projects_base_dir=Path(tmp)
                    )
                    try:
                        async with app.run_test() as pilot:
                            await pilot.pause()
                            workflow = app.query_one(WorkflowPane)
                            document = app.query_one(DocumentPane)
                            slug = document.active_document.slug
                            active_doc = document.active_document

                            target_text = "Seed"
                            start_idx = DOCUMENT_FIXTURES[slug].content.find(target_text)
                            end_idx = start_idx + len(target_text)

                            app._rewrite_adapter.set_selection(
                                document_id=slug,
                                start=start_idx,
                                end=end_idx,
                                selected_text=target_text,
                            )
                            proposal = app._rewrite_adapter.revise_selection(
                                document_id=slug,
                                instruction_text="Make section bolder",
                                source_chat_slug=workflow.active_chat.slug,
                                proposed_text="Sprouted",
                            )
                            workflow.show_patch_review(
                                PatchReviewCardData(
                                    patch_id=proposal.patch_id,
                                    document_title=active_doc.title,
                                    instruction_text=proposal.instruction_text,
                                    source_chat_slug=proposal.source_chat_slug,
                                    original_text=proposal.original_text,
                                    proposed_text=proposal.proposed_text,
                                    document_slug=slug,
                                    target_range=proposal.target_range,
                                )
                            )
                            preview = PendingRewritePreview(
                                patch_id=proposal.patch_id,
                                document_slug=slug,
                                target_range=proposal.target_range,
                                original_text=proposal.original_text,
                                proposed_text=proposal.proposed_text,
                                instruction_text=proposal.instruction_text,
                                source_chat_slug=proposal.source_chat_slug,
                            )
                            document.show_pending_rewrite(preview)
                            await pilot.pause()

                            adapter_method = "apply_patch" if decision == "apply" else "reject_patch"
                            with patch.object(app._rewrite_adapter, adapter_method, side_effect=error):
                                # Direct handler call must not escape
                                app.on_workflow_pane_patch_decision_requested(
                                    WorkflowPane.PatchDecisionRequested(workflow, preview.patch_id, decision)
                                )
                                self.assertIs(document.pending_preview_for(slug), preview)
                                self.assertIn("could not be completed", workflow._status_message)
                                self.assertIn("try again", workflow._status_message)

                            # Retry directly succeeds
                            app.on_workflow_pane_patch_decision_requested(
                                WorkflowPane.PatchDecisionRequested(workflow, preview.patch_id, decision)
                            )
                            await pilot.pause()
                            self.assertIsNone(document.pending_preview_for(slug))
                            self.assertIn("Applied rewrite" if decision == "apply" else "Rejected rewrite", workflow._status_message)
                    finally:
                        DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_textual_draft_accept_and_reject_produces_durable_sqlite_audit_and_survives_reopen(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        with tempfile.TemporaryDirectory() as tmp:
            previous_projects_dir = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                backend = FakeBackend(configured=True)
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    project_root = app._project_root
                    workflow_pane = app.query_one(WorkflowPane)
                    document_pane = app.query_one(DocumentPane)
                    active_doc = document_pane.active_document

                    app.on_workflow_pane_draft_requested(
                        WorkflowPane.DraftRequested(
                            workflow_pane,
                            generated_text="\n\n## Section One\nDraft body content.",
                            instruction_text="Draft section one",
                            chat_slug="draft-chat",
                            request_target=app.shell_prepare_draft(),
                        )
                    )
                    await pilot.pause()

                    preview = document_pane.pending_preview_for(active_doc.slug)
                    self.assertIsNotNone(preview)
                    draft_patch_id = preview.patch_id

                    app.on_workflow_pane_patch_decision_requested(
                        WorkflowPane.PatchDecisionRequested(workflow_pane, draft_patch_id, "apply")
                    )
                    await pilot.pause()

                    self.assertIn("## Section One", DOCUMENT_FIXTURES[active_doc.slug].content)

                    store = app._engine_adapter.service._project_store
                    self.assertIsNotNone(store)
                    canonical_doc_id = app._document_id_by_slug[active_doc.slug]
                    history = store.db.get_document_history(canonical_doc_id)
                    self.assertGreaterEqual(len(history), 2)
                    self.assertIn("## Section One", history[0]["content"])

                    app.on_workflow_pane_draft_requested(
                        WorkflowPane.DraftRequested(
                            workflow_pane,
                            generated_text="\n\n## Bad Section\nThis should be rejected.",
                            instruction_text="Draft bad section",
                            chat_slug="draft-chat",
                            request_target=app.shell_prepare_draft(),
                        )
                    )
                    await pilot.pause()

                    preview2 = document_pane.pending_preview_for(active_doc.slug)
                    self.assertIsNotNone(preview2)
                    draft_patch_id2 = preview2.patch_id

                    app.on_workflow_pane_patch_decision_requested(
                        WorkflowPane.PatchDecisionRequested(workflow_pane, draft_patch_id2, "reject")
                    )
                    await pilot.pause()

                    self.assertNotIn("## Bad Section", DOCUMENT_FIXTURES[active_doc.slug].content)

                reopened = ExegesisAppService()
                reopened.open_project(project_root)
                reopened.open_document(canonical_doc_id)
                self.assertIn("## Section One", reopened.state.document.current_document_content)
                self.assertNotIn("## Bad Section", reopened.state.document.current_document_content)
                reopened_history = reopened._project_store.db.get_document_history(canonical_doc_id)
                self.assertGreaterEqual(len(reopened_history), 2)
                self.assertIn("## Section One", reopened_history[0]["content"])
            finally:
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original
                if previous_projects_dir is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous_projects_dir

    async def test_draft_action_prepares_against_the_opened_document_snapshot(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        seed = "# Introduction\n\nSeed document."
        prompt = "Draft a section"
        for matches in (True, False):
            with self.subTest(matches=matches), tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}
            ), patch.object(
                project_controller, "PROJECT_ENTRIES",
                [entry for entry in project_controller.PROJECT_ENTRIES if entry.slug in {CURRENT_DRAFT_SLUG, "project-root-memo"}],
            ), patch.object(project_controller, "default_project_fixture_content", return_value=seed):
                backend = DraftProvenanceBackend(["Generated content."])
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                try:
                    async with app.run_test() as pilot:
                        await pilot.pause()
                        service = app._engine_adapter.service
                        pane = app.query_one(DocumentPane)
                        workflow = app.query_one(WorkflowPane)
                        composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                        slug = pane.active_document.slug
                        document_id = app._document_id_by_slug[slug]
                        store = service._project_store
                        histories = {doc: store.db.get_exact_document_history(doc) for doc in app._document_id_by_slug.values()}
                        self.assertEqual(len(histories), 2)
                        self.assertTrue(all(histories.values()))
                        opened = service.open_document(document_id)
                        self.assertEqual(opened.current_document_content, seed)
                        self.assertIsNotNone(opened.last_saved_version_id)
                        snapshot = opened if matches else replace(opened, current_document_content="Different document text.")
                        prepare = app.shell_prepare_draft

                        def prepare_with_snapshot(target_range):
                            with patch.object(service, "open_document", return_value=snapshot) as open_document:
                                try:
                                    return prepare(target_range)
                                finally:
                                    open_document.assert_called_once_with(document_id)

                        composer.value = prompt
                        with (
                            patch.object(app, "shell_prepare_draft", side_effect=prepare_with_snapshot),
                            patch.object(backend, "stream_reply", wraps=backend.stream_reply) as stream,
                            patch.object(service, "register_draft_proposal", wraps=service.register_draft_proposal) as register,
                        ):
                            result = await app.dispatch_app_action(
                                "draft_into_document", {"insert_after_heading": "Introduction"}, source="button", confirmed=True,
                            )
                            if matches:
                                self.assertEqual(result.status, "completed")
                                target = workflow.active_chat.active_draft_target
                                self.assertIsNotNone(target)
                                self.assertEqual(target.document_id, document_id)
                                self.assertEqual(target.document_version_id, opened.last_saved_version_id)
                                offset = len("# Introduction\n")
                                self.assertEqual(target.target_range, (offset, offset))
                                await pilot.pause()
                                stream.assert_called_once()
                                register.assert_called_once()
                                self.assertIsNotNone(pane.pending_preview_for(slug))
                            else:
                                await pilot.pause()
                                self.assertEqual(result.status, "failed")
                                self.assertIn("out of sync", result.message)
                                self.assertEqual(composer.value, prompt)
                                stream.assert_not_called()
                                register.assert_not_called()
                                self.assertIsNone(pane.pending_preview_for(slug))
                            for doc, history in histories.items():
                                self.assertEqual(store.db.get_exact_document_history(doc), history)
                finally:
                    app._engine_adapter.service.close()
                    DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_draft_rejects_target_changes_during_generation(self) -> None:
        class DelayedDraftBackend(DraftProvenanceBackend):
            def __init__(self) -> None:
                super().__init__(["Generated content."])
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def stream_reply(self, *args, **kwargs):
                self.started.set()
                await self.release.wait()
                async for event in super().stream_reply(*args, **kwargs):
                    yield event

        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        for change in ("switch", "edit", "version", "project"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}
            ), patch.object(
                project_controller, "PROJECT_ENTRIES",
                [entry for entry in project_controller.PROJECT_ENTRIES if entry.slug in {CURRENT_DRAFT_SLUG, "project-root-memo"}],
            ), patch.object(project_controller, "default_project_fixture_content", return_value="Seed document."):
                backend = DelayedDraftBackend()
                try:
                    app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                    async with app.run_test() as pilot:
                        await pilot.pause()
                        workflow = app.query_one(WorkflowPane)
                        pane = app.query_one(DocumentPane)
                        service = app._engine_adapter.service
                        app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Draft a section"
                        workflow.draft_into_document()
                        await asyncio.wait_for(backend.started.wait(), timeout=5)
                        target = workflow.active_chat.active_draft_target
                        self.assertIsNotNone(target)
                        self.assertEqual(target.document_id, app._document_id_by_slug[pane.active_document.slug])
                        self.assertEqual(target.document_version_id, service.state.document.last_saved_version_id)
                        if change == "switch":
                            other = next(slug for slug in app._document_id_by_slug if slug != target.document_slug)
                            await pane.open_document(other)
                        elif change == "edit":
                            DOCUMENT_FIXTURES[target.document_slug].content += " Unsaved edit."
                        elif change == "version":
                            app._engine_adapter.save_document(target.document_content + " Saved edit.", confirm=True, source="user_ui")
                            app._engine_adapter.save_document(target.document_content, confirm=True, source="user_ui")
                        else:
                            service.state.project.current_project_id_or_path = "another-project"
                        store = service._project_store
                        before = {doc: store.read_document(doc)[1] for doc in app._document_id_by_slug.values()}
                        with patch.object(service, "register_draft_proposal", wraps=service.register_draft_proposal) as register:
                            backend.release.set()
                            await pilot.pause()
                            await pilot.pause()
                            register.assert_not_called()
                        self.assertIsNone(pane.pending_preview_for(target.document_slug))
                        self.assertIsNone(pane.pending_preview_for(pane.active_document.slug))
                        for doc, content in before.items():
                            self.assertEqual(store.read_document(doc)[1], content)
                finally:
                    backend.release.set()
                    DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_refused_draft_completion_preserves_the_active_saved_editor(self) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        seed = "Seed. Original text."
        for refusal in (None, "stale_version", "registration"):
            with (
                self.subTest(refusal=refusal),
                tempfile.TemporaryDirectory() as tmp,
                patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}),
                patch.object(project_controller, "PROJECT_ENTRIES", [
                    entry for entry in project_controller.PROJECT_ENTRIES
                    if entry.slug in {CURRENT_DRAFT_SLUG, "project-root-memo"}
                ]),
                patch.object(project_controller, "default_project_fixture_content", return_value=seed),
            ):
                backend = DraftProvenanceBackend(["Generated draft section."])
                started = asyncio.Event()
                release = asyncio.Event()
                stream_reply = backend.stream_reply

                async def delayed_reply(*args, **kwargs):
                    started.set()
                    await release.wait()
                    async for event in stream_reply(*args, **kwargs):
                        yield event

                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                try:
                    async with app.run_test(size=(160, 64)) as pilot:
                        await pilot.pause()
                        service = app._engine_adapter.service
                        pane = app.query_one(DocumentPane)
                        workflow = app.query_one(WorkflowPane)
                        slug = pane.active_document.slug
                        document_id = app._document_id_by_slug[slug]
                        sibling_id = app._document_id_by_slug["project-root-memo"]
                        db = service._project_store.db
                        app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Draft a section"
                        with patch.object(backend, "stream_reply", side_effect=delayed_reply):
                            workflow.draft_into_document()
                            await asyncio.wait_for(started.wait(), timeout=5)
                        target = workflow.active_chat.active_draft_target
                        self.assertEqual(target.document_id, document_id)
                        if refusal == "stale_version":
                            service.save_document(seed + " Saved edit.", confirm=True, source="user_ui")
                            service.save_document(seed, confirm=True, source="user_ui")
                            self.assertNotEqual(service.state.document.last_saved_version_id, target.document_version_id)
                        histories = {doc: db.get_exact_document_history(doc) for doc in (document_id, sibling_id)}
                        service.open_document(sibling_id)
                        service.set_document_selection(start=6, end=14)
                        before = service.state.document.snapshot()
                        prior_open = service.state.project.open_document_id
                        project_root = app._project_root
                        with patch.object(
                            service, "_register_draft_proposal_locked",
                            wraps=service._register_draft_proposal_locked,
                            side_effect=OSError("Proposal storage unavailable") if refusal == "registration" else None,
                        ) as register:
                            release.set()
                            await pilot.pause()
                            await pilot.pause()
                        preview = pane.pending_preview_for(slug)
                        if refusal is None:
                            register.assert_called_once()
                            self.assertIsNotNone(preview)
                            self.assertEqual(service.state.document.current_document_id, document_id)
                            self.assertEqual(preview.target_range, target.target_range)
                            proposal = service.get_proposal(preview.patch_id)
                            self.assertEqual(proposal["base_version_id"], target.document_version_id)
                            self.assertTrue(service.verify_proposal_link(preview.patch_id))
                            self.assertTrue(service.verify_model_run_link(proposal["model_run_id"]))
                        else:
                            if refusal == "registration":
                                register.assert_called_once()
                            else:
                                register.assert_not_called()
                            self.assertIn("Draft proposal could not be registered", workflow._status_message)
                            self.assertIsNone(preview)
                            self.assertFalse(workflow.has_patch_review())
                            self.assertFalse(service.get_pending_patches())
                            self.assertFalse(db.get_proposals_for_document(document_id))
                        self.assertEqual(backend.response_ids, ["resp-draft-001"])
                        after = service.state.document.snapshot()
                        after_open = service.state.project.open_document_id
                    service.close()
                    with closing(ExegesisAppService()) as reopened:
                        reopened.open_project(project_root)
                        for doc, history in histories.items():
                            self.assertEqual(reopened._project_store.db.get_exact_document_history(doc), history)
                        if refusal is None:
                            self.assertTrue(reopened.verify_proposal_link(preview.patch_id))
                            self.assertTrue(reopened.verify_model_run_link(proposal["model_run_id"]))
                        else:
                            self.assertFalse(reopened._project_store.db.get_proposals_for_document(document_id))
                    if refusal is not None:
                        self.assertEqual(after, before)
                        self.assertEqual(after_open, prior_open)
                finally:
                    release.set()
                    app._engine_adapter.service.close()
                    DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_draft_retains_request_identity_when_settings_change_during_stream(self) -> None:
        await self._assert_inflight_request_identity("draft")

    async def test_rewrite_retains_request_identity_when_settings_change_during_stream(self) -> None:
        await self._assert_inflight_request_identity("rewrite")

    async def _assert_inflight_request_identity(self, mode: str) -> None:
        class DelayedIdentityBackend(DraftProvenanceBackend):
            def __init__(self) -> None:
                super().__init__(["Generated content."])
                self.settings = ModelSettings(provider="mistral", model=MISTRAL_LARGE_MODEL)
                self.started = asyncio.Event()
                self.release = asyncio.Event()
                self.request_settings = None

            def model_settings(self) -> ModelSettings:
                return self.settings

            async def stream_reply(self, *args, **kwargs):
                self.request_settings = self.model_settings()
                self.started.set()
                await self.release.wait()
                async for event in super().stream_reply(*args, **kwargs):
                    yield event

        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}
        ):
            backend = DelayedIdentityBackend()
            try:
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    workflow = app.query_one(WorkflowPane)
                    document = app.query_one(DocumentPane)
                    app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Generate a section"
                    if mode == "draft":
                        workflow.draft_into_document()
                    else:
                        workflow.rewrite_selection()
                    await asyncio.wait_for(backend.started.wait(), timeout=5)
                    backend.settings = ModelSettings(provider="openai", model="requested-B")
                    backend.release.set()
                    await pilot.pause()
                    await pilot.pause()
                    preview = document.pending_preview_for(document.active_document.slug)
                    self.assertIsNotNone(preview)
                    service = app._engine_adapter.service
                    proposal = service.get_proposal(preview.patch_id)
                    run_id = proposal["model_run_id"]
                    project_root = app._project_root

                reopened = ExegesisAppService()
                reopened.open_project(project_root)
                run = reopened.get_model_run(run_id)
                self.assertEqual(run["metadata"]["producing_provider"], backend.request_settings.provider)
                self.assertEqual(run["metadata"]["requested_model_id"], backend.request_settings.model)
                self.assertEqual(run["metadata"]["configured_model_id"], backend.request_settings.model)
                self.assertEqual(run["model_id"], backend.PRODUCING_MODEL)
            finally:
                backend.release.set()
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_draft_context_snapshot_survives_changes_before_dispatch(self) -> None:
        await self._assert_context_snapshot_survives_changes_before_dispatch("draft")

    async def test_draft_with_copied_neighbor_does_not_offer_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = ShellWorkflowTestApp(
                DraftProvenanceBackend([]), use_real_rewrite=True, projects_base_dir=Path(tmp)
            )
            async with app.run_test() as pilot:
                pane = app.query_one(DocumentPane)
                workflow = app.query_one(WorkflowPane)
                editor = pane._editor_for_slug(pane.active_document.slug)
                original = editor.text
                neighbor = next(block for block in original.split("\n\n")[1:] if len(block) >= 32)
                offset = original.index(neighbor)
                app._backend.draft_outputs.append(f"New text for the draft.\n\n{neighbor}")
                editor.move_cursor((original[:offset].count("\n"), 0))
                app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Draft a paragraph here"
                await pilot.press("ctrl+shift+g")
                await pilot.pause()
                self.assertEqual(app._backend.last_context.draft_insert_at, offset)
                self.assertIn("copied document context", workflow._status_message)
                self.assertFalse(pane.has_pending_preview(pane.active_document.slug))
                self.assertEqual(editor.text, original)

    async def test_rewrite_context_snapshot_survives_changes_before_dispatch(self) -> None:
        await self._assert_context_snapshot_survives_changes_before_dispatch("rewrite")

    async def _assert_context_snapshot_survives_changes_before_dispatch(self, mode: str) -> None:
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}
        ):
            try:
                backend = DraftProvenanceBackend(["Generated snapshot response."])
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                async with app.run_test() as pilot:
                    await pilot.pause()
                    workflow = app.query_one(WorkflowPane)
                    document = app.query_one(DocumentPane)
                    context = dict(app.shell_chat_context())
                    context["basket_context"] = "Original basket context"
                    with patch.object(app, "shell_chat_context", side_effect=lambda: dict(context)):
                        app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input).value = "Generate a section"
                        if mode == "draft":
                            workflow.draft_into_document()
                        else:
                            workflow.rewrite_selection()
                        submitted_digest = workflow.active_chat.active_context_digest
                        # No await: the scheduled worker has not entered the backend yet.
                        self.assertIsNone(backend.last_context)
                        context["document_content"] = "Document changed before dispatch"
                        context["basket_context"] = "Basket changed before dispatch"
                        self.assertNotEqual(
                            submitted_digest, generation_context_digest(workflow._shell_context())
                        )
                        await pilot.pause()
                        await pilot.pause()
                    self.assertEqual(backend.last_context.document_content, original)
                    self.assertEqual(backend.last_context.basket_context, "Original basket context")
                    if mode == "draft":
                        self.assertEqual(backend.last_context.draft_insert_at, len(original))
                    else:
                        self.assertIsNone(backend.last_context.draft_insert_at)
                    preview = document.pending_preview_for(document.active_document.slug)
                    self.assertIsNotNone(preview)
                    service = app._engine_adapter.service
                    proposal = service.get_proposal(preview.patch_id)
                    run_id = proposal["model_run_id"]
                    instruction_id = proposal["instruction_message_id"]
                    project_root = app._project_root

                reopened = ExegesisAppService()
                reopened.open_project(project_root)
                run = reopened.get_model_run(run_id)
                instruction = reopened.get_instruction_message(instruction_id)
                dispatched_digest = generation_context_digest(backend.last_context)
                self.assertEqual(submitted_digest, dispatched_digest)
                self.assertEqual(run["metadata"]["context_digest"], dispatched_digest)
                self.assertEqual(instruction["metadata"]["context_digest"], dispatched_digest)
                self.assertEqual(
                    run["metadata"]["context_summary"], generation_context_summary(backend.last_context)
                )
            finally:
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original

    async def test_textual_generated_draft_carries_model_provenance_through_apply_reject_and_reopen(self) -> None:
        """Text produced by a live draft request is stored as model output, not as a human draft."""
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        with tempfile.TemporaryDirectory() as tmp:
            previous_projects_dir = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                backend = DraftProvenanceBackend(
                    [
                        "## Section One\n\nGenerated body content.",
                        "## Bad Section\n\nRejected body content.",
                    ]
                )
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                # Reopen the seeded project to populate the real retrieval index.
                app._engine_adapter.open_project(app._project_root)
                app.shell_search_documents = QualShellApp.shell_search_documents.__get__(app)
                async with app.run_test() as pilot:
                    await pilot.pause()
                    project_root = app._project_root
                    document_pane = app.query_one(DocumentPane)
                    active_doc = document_pane.active_document
                    service = app._engine_adapter.service
                    store = service._project_store
                    self.assertIsNotNone(store)

                    query = "theoretical frameworks"
                    search = await app.dispatch_app_action(
                        "search_documents", {"query": query, "exact_only": True}, source="user_ui",
                    )
                    self.assertEqual(search.status, "completed", search.message)
                    match = next(row for row in search.data["results"] if row["document_slug"] == "project-demo-essay")
                    start_offset, end_offset = match["matches"][0]["match_range"]
                    promotion = await app.dispatch_app_action(
                        "add_excerpt_to_basket",
                        {"document_slug": match["document_slug"], "start": start_offset, "end": end_offset},
                        source="user_ui", confirmed=True,
                    )
                    self.assertEqual(promotion.status, "completed", promotion.message)

                    # 1. Generate through the registered draft shortcut with the retrieved excerpt.
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Draft section one"
                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        await pilot.press("ctrl+shift+g")
                    dispatch.assert_awaited_once_with("draft_into_document", source="shortcut")
                    await pilot.pause()
                    await pilot.pause()

                    preview = document_pane.pending_preview_for(active_doc.slug)
                    self.assertIsNotNone(preview)
                    accepted_patch_id = preview.patch_id
                    self.assertIn("## Section One", preview.proposed_text)
                    self.assertIn(query, backend.last_context.basket_context)

                    self.assertEqual(backend.last_mode, "draft")
                    self.assertEqual(backend.response_ids, ["resp-draft-001"])

                    # 2. The pending proposal is attributed to the producing run.
                    pending = service.get_proposal(accepted_patch_id)
                    self.assertIsNotNone(pending)
                    pending_meta = pending["metadata"]
                    self.assertEqual(pending_meta.get("origin_actor_kind"), "model")
                    self.assertEqual(pending_meta.get("content_origin_actor"), "model")
                    self.assertNotIn("author_principal_id", pending_meta)
                    requester = pending_meta.get("requested_by_principal_id")
                    self.assertTrue(requester)

                    run_id = pending["model_run_id"]
                    instruction_id = pending["instruction_message_id"]
                    self.assertTrue(run_id)
                    self.assertTrue(instruction_id)
                    self.assertTrue(service.verify_model_run_link(run_id))
                    self.assertTrue(store.db.verify_instruction_link(instruction_id))
                    self.assertTrue(service.verify_proposal_link(accepted_patch_id))

                    model_run = service.get_model_run(run_id)
                    self.assertEqual(model_run["model_id"], DraftProvenanceBackend.PRODUCING_MODEL)
                    self.assertEqual(model_run["instruction_message_id"], instruction_id)
                    self.assertEqual(
                        model_run["metadata"].get("configured_model_id"), MISTRAL_LARGE_MODEL
                    )
                    self.assertEqual(model_run["metadata"].get("model_response_id"), "resp-draft-001")
                    self.assertTrue(model_run["metadata"].get("context_digest", "").startswith("sha256:"))

                    instruction = service.get_instruction_message(instruction_id)
                    self.assertIsNotNone(instruction)
                    self.assertEqual(instruction["instruction"], "Draft section one")

                    # 3. A human decides; model authorship survives the accepted version.
                    result = await app.dispatch_app_action("accept_proposal", source="user_ui")
                    self.assertEqual(result.status, "completed", result.message)
                    await pilot.pause()
                    self.assertIn("## Section One", DOCUMENT_FIXTURES[active_doc.slug].content)

                    accepted = service.get_proposal(accepted_patch_id)
                    self.assertEqual(accepted["status"], "accepted")
                    self.assertEqual(accepted["model_run_id"], run_id)
                    self.assertTrue(accepted["decision_actor"])
                    version_id = accepted["resulting_version_id"]
                    self.assertTrue(version_id)
                    version_meta = store.db.get_document_version(version_id)["metadata"]
                    # The model wrote the text; a human committed it.
                    self.assertEqual(version_meta.get("content_origin_actor"), "model")
                    self.assertEqual(version_meta.get("origin_actor_kind"), "human")
                    self.assertEqual(version_meta.get("actor_kind"), "human")
                    self.assertEqual(version_meta.get("model_run_id"), run_id)
                    self.assertEqual(version_meta.get("instruction_message_id"), instruction_id)
                    self.assertEqual(
                        version_meta.get("model_id"), DraftProvenanceBackend.PRODUCING_MODEL
                    )
                    self.assertTrue(version_meta.get("author_principal_id"))
                    self.assertTrue(service.verify_proposal_link(accepted_patch_id))

                    # 4. A rejected generation keeps its own distinct run identity.
                    result = await app.dispatch_app_action(
                        "draft_into_document", {"instruction": "Draft a bad section"}, source="user_ui",
                    )
                    self.assertEqual(result.status, "completed", result.message)
                    await pilot.pause()
                    await pilot.pause()

                    rejected_preview = document_pane.pending_preview_for(active_doc.slug)
                    self.assertIsNotNone(rejected_preview)
                    rejected_patch_id = rejected_preview.patch_id
                    rejected_pending = service.get_proposal(rejected_patch_id)
                    rejected_run_id = rejected_pending["model_run_id"]
                    self.assertTrue(rejected_run_id)
                    self.assertNotEqual(rejected_run_id, run_id)
                    self.assertEqual(backend.response_ids, ["resp-draft-001", "resp-draft-002"])
                    self.assertEqual(
                        rejected_pending["metadata"].get("origin_actor_kind"), "model"
                    )

                    result = await app.dispatch_app_action("reject_proposal", source="user_ui")
                    self.assertEqual(result.status, "completed", result.message)
                    await pilot.pause()
                    self.assertNotIn("## Bad Section", DOCUMENT_FIXTURES[active_doc.slug].content)

                    rejected = service.get_proposal(rejected_patch_id)
                    self.assertEqual(rejected["status"], "rejected")
                    self.assertIsNone(rejected["resulting_version_id"])
                    self.assertTrue(service.verify_proposal_link(rejected_patch_id))

                    canonical_doc_id = app._document_id_by_slug[active_doc.slug]

                # 5. Provenance is durable across reopen.
                reopened = ExegesisAppService()
                reopened.open_project(project_root)
                reopened.open_document(canonical_doc_id)
                self.assertEqual(backend.response_ids, ["resp-draft-001", "resp-draft-002"])
                registration_events = reopened.get_audit_events(name_filter="action.request.register_draft_proposal")
                self.assertEqual(len(registration_events), 2)
                self.assertTrue(all(event.metadata.get("source") == "user_ui" for event in registration_events))
                self.assertIn("## Section One", reopened.state.document.current_document_content)
                self.assertNotIn("## Bad Section", reopened.state.document.current_document_content)

                reopened_accepted = reopened.get_proposal(accepted_patch_id)
                self.assertEqual(reopened_accepted["model_run_id"], run_id)
                self.assertEqual(reopened_accepted["instruction_message_id"], instruction_id)
                self.assertEqual(reopened_accepted["metadata"].get("origin_actor_kind"), "model")
                self.assertNotIn("author_principal_id", reopened_accepted["metadata"])
                self.assertTrue(reopened.verify_model_run_link(run_id))
                self.assertTrue(reopened.verify_proposal_link(accepted_patch_id))
                self.assertEqual(
                    reopened.get_model_run(run_id)["model_id"],
                    DraftProvenanceBackend.PRODUCING_MODEL,
                )
                reopened_version_meta = reopened._project_store.db.get_document_version(
                    reopened_accepted["resulting_version_id"]
                )["metadata"]
                self.assertEqual(reopened_version_meta.get("model_run_id"), run_id)
                self.assertEqual(reopened_version_meta.get("content_origin_actor"), "model")
                self.assertEqual(reopened_version_meta.get("actor_kind"), "human")
                self.assertTrue(reopened.verify_proposal_link(rejected_patch_id))
            finally:
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original
                if previous_projects_dir is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous_projects_dir

    async def test_textual_generated_rewrite_carries_model_provenance_through_apply_reject_and_reopen(self) -> None:
        """Text produced by a live rewrite request is stored as model output, not as a human draft."""
        original = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content
        with tempfile.TemporaryDirectory() as tmp:
            previous_projects_dir = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
            os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = tmp
            try:
                backend = DraftProvenanceBackend(
                    [
                        "## Section One\n\nGenerated body content.",
                        "## Bad Section\n\nRejected body content.",
                    ]
                )
                app = ShellWorkflowTestApp(backend, use_real_rewrite=True, projects_base_dir=Path(tmp))
                async with app.run_test(size=(160, 64)) as pilot:
                    await pilot.pause()
                    project_root = app._project_root
                    document_pane = app.query_one(DocumentPane)
                    active_doc = document_pane.active_document
                    service = app._engine_adapter.service
                    store = service._project_store
                    self.assertIsNotNone(store)

                    # 1. Generate through the registered rewrite shortcut for the selected text.
                    editor = document_pane.query_one(f"#document-editor-{active_doc.slug}", TextArea)
                    editor.selection = Selection((0, 0), (0, 5))
                    composer = app.query_one(f"#{WORKFLOW_COMPOSER_INPUT_ID}", Input)
                    composer.value = "Rewrite section one"
                    with patch.object(app, "dispatch_app_action", wraps=app.dispatch_app_action) as dispatch:
                        await pilot.press("ctrl+shift+w")
                    dispatch.assert_awaited_once_with("rewrite_selection", source="shortcut")
                    await pilot.pause()
                    await pilot.pause()

                    preview = document_pane.pending_preview_for(active_doc.slug)
                    self.assertIsNotNone(preview)
                    accepted_patch_id = preview.patch_id
                    self.assertIn("## Section One", preview.proposed_text)

                    self.assertEqual(backend.last_mode, "rewrite")
                    self.assertEqual(backend.response_ids, ["resp-draft-001"])

                    # 2. The pending proposal is attributed to the producing run.
                    pending = service.get_proposal(accepted_patch_id)
                    self.assertIsNotNone(pending)
                    pending_meta = pending["metadata"]
                    self.assertEqual(pending_meta.get("origin_actor_kind"), "model")
                    self.assertEqual(pending_meta.get("content_origin_actor"), "model")
                    self.assertNotIn("author_principal_id", pending_meta)
                    requester = pending_meta.get("requested_by_principal_id")
                    self.assertTrue(requester)

                    run_id = pending["model_run_id"]
                    instruction_id = pending["instruction_message_id"]
                    self.assertTrue(run_id)
                    self.assertTrue(instruction_id)
                    self.assertTrue(service.verify_model_run_link(run_id))
                    self.assertTrue(store.db.verify_instruction_link(instruction_id))
                    self.assertTrue(service.verify_proposal_link(accepted_patch_id))

                    model_run = service.get_model_run(run_id)
                    self.assertEqual(model_run["model_id"], DraftProvenanceBackend.PRODUCING_MODEL)
                    self.assertEqual(model_run["instruction_message_id"], instruction_id)
                    self.assertEqual(
                        model_run["metadata"].get("configured_model_id"), MISTRAL_LARGE_MODEL
                    )
                    self.assertEqual(model_run["metadata"].get("model_response_id"), "resp-draft-001")
                    self.assertTrue(model_run["metadata"].get("context_digest", "").startswith("sha256:"))
                    self.assertEqual(model_run["metadata"].get("action"), "revise_selection")
                    self.assertEqual(pending["proposal_type"], "patch")
                    self.assertFalse(pending_meta["is_draft"])
                    self.assertTrue(pending_meta["model_dispatched"])

                    instruction = service.get_instruction_message(instruction_id)
                    self.assertIsNotNone(instruction)
                    self.assertEqual(instruction["instruction"], "Rewrite section one")
                    self.assertTrue(instruction["metadata"].get("request_id"))
                    self.assertEqual(instruction["metadata"].get("context_digest"), model_run["metadata"]["context_digest"])

                    # 3. The rendered Apply button uses the exact candidate; authorship survives the accepted version.
                    workflow = app.query_one(WorkflowPane)
                    deadline = asyncio.get_running_loop().time() + 20
                    while accepted_patch_id not in app._rendered_candidates:
                        self.assertLess(asyncio.get_running_loop().time(), deadline, workflow._status_message)
                        await pilot.pause(0.05)
                    with patch.object(service, "apply_patch", wraps=service.apply_patch) as apply:
                        self.assertTrue(await pilot.click("#rewrite-apply"))
                        await pilot.pause()
                        self.assertTrue(apply.call_args.kwargs.get("from_generated_card"))
                        self.assertEqual(apply.call_args.kwargs["metadata"], {"a2ui_candidate_id": accepted_patch_id})
                    self.assertIn("## Section One", DOCUMENT_FIXTURES[active_doc.slug].content)

                    accepted = service.get_proposal(accepted_patch_id)
                    self.assertEqual(accepted["status"], "accepted")
                    self.assertEqual(accepted["model_run_id"], run_id)
                    self.assertTrue(accepted["decision_actor"])
                    version_id = accepted["resulting_version_id"]
                    self.assertTrue(version_id)
                    version_meta = store.db.get_document_version(version_id)["metadata"]
                    # The model wrote the text; a human committed it.
                    self.assertEqual(version_meta.get("content_origin_actor"), "model")
                    self.assertEqual(version_meta.get("origin_actor_kind"), "human")
                    self.assertEqual(version_meta.get("actor_kind"), "human")
                    self.assertEqual(version_meta.get("model_run_id"), run_id)
                    self.assertEqual(version_meta.get("instruction_message_id"), instruction_id)
                    self.assertEqual(
                        version_meta.get("model_id"), DraftProvenanceBackend.PRODUCING_MODEL
                    )
                    self.assertTrue(version_meta.get("author_principal_id"))
                    self.assertTrue(service.verify_proposal_link(accepted_patch_id))

                    # 4. A rejected generation keeps its own distinct run identity.
                    editor = document_pane.query_one(f"#document-editor-{active_doc.slug}", TextArea)
                    editor.selection = Selection((0, 0), (0, 5))
                    result = await app.dispatch_app_action(
                        "rewrite_selection", {"instruction": "Rewrite a bad section"}, source="user_ui",
                    )
                    self.assertEqual(result.status, "completed", result.message)
                    await pilot.pause()
                    await pilot.pause()

                    rejected_preview = document_pane.pending_preview_for(active_doc.slug)
                    self.assertIsNotNone(rejected_preview)
                    rejected_patch_id = rejected_preview.patch_id
                    rejected_pending = service.get_proposal(rejected_patch_id)
                    rejected_run_id = rejected_pending["model_run_id"]
                    self.assertTrue(rejected_run_id)
                    self.assertNotEqual(rejected_run_id, run_id)
                    self.assertEqual(backend.response_ids, ["resp-draft-001", "resp-draft-002"])
                    self.assertEqual(
                        rejected_pending["metadata"].get("origin_actor_kind"), "model"
                    )

                    result = await app.dispatch_app_action("reject_proposal", source="user_ui")
                    self.assertEqual(result.status, "completed", result.message)
                    await pilot.pause()
                    self.assertNotIn("## Bad Section", DOCUMENT_FIXTURES[active_doc.slug].content)

                    rejected = service.get_proposal(rejected_patch_id)
                    self.assertEqual(rejected["status"], "rejected")
                    self.assertIsNone(rejected["resulting_version_id"])
                    self.assertTrue(service.verify_proposal_link(rejected_patch_id))

                    canonical_doc_id = app._document_id_by_slug[active_doc.slug]

                # 5. Provenance is durable across reopen.
                reopened = ExegesisAppService()
                reopened.open_project(project_root)
                reopened.open_document(canonical_doc_id)
                self.assertEqual(backend.response_ids, ["resp-draft-001", "resp-draft-002"])
                registration_events = reopened.get_audit_events(name_filter="action.request.register_draft_proposal")
                self.assertEqual(len(registration_events), 2)
                self.assertTrue(all(event.metadata.get("source") == "user_ui" for event in registration_events))
                self.assertIn("## Section One", reopened.state.document.current_document_content)
                self.assertNotIn("## Bad Section", reopened.state.document.current_document_content)

                reopened_accepted = reopened.get_proposal(accepted_patch_id)
                self.assertEqual(reopened_accepted["model_run_id"], run_id)
                self.assertEqual(reopened_accepted["instruction_message_id"], instruction_id)
                self.assertEqual(reopened_accepted["metadata"].get("origin_actor_kind"), "model")
                self.assertNotIn("author_principal_id", reopened_accepted["metadata"])
                self.assertTrue(reopened.verify_model_run_link(run_id))
                self.assertTrue(reopened.verify_proposal_link(accepted_patch_id))
                self.assertEqual(
                    reopened.get_model_run(run_id)["model_id"],
                    DraftProvenanceBackend.PRODUCING_MODEL,
                )
                reopened_version_meta = reopened._project_store.db.get_document_version(
                    reopened_accepted["resulting_version_id"]
                )["metadata"]
                self.assertEqual(reopened_version_meta.get("model_run_id"), run_id)
                self.assertEqual(reopened_version_meta.get("content_origin_actor"), "model")
                self.assertEqual(reopened_version_meta.get("actor_kind"), "human")
                self.assertTrue(reopened.verify_proposal_link(rejected_patch_id))
                with reopened._project_store.db._connect() as conn:
                    usage = conn.execute("SELECT usage_outcome FROM a2ui_candidates WHERE candidate_id = ?", (accepted_patch_id,)).fetchone()
                self.assertEqual(usage, ("acted_on:apply_patch",))
            finally:
                DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content = original
                if previous_projects_dir is None:
                    os.environ.pop("EXEGESIS_TEXTUAL_PROJECTS_DIR", None)
                else:
                    os.environ["EXEGESIS_TEXTUAL_PROJECTS_DIR"] = previous_projects_dir


if __name__ == "__main__":
    unittest.main()
