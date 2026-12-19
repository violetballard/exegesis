from __future__ import annotations

import asyncio
from copy import deepcopy
import unittest

from textual.widgets import Static

from exegesis_textual.services.notebook_state import decode, encode
from exegesis_textual.workflow.mistral_chat import ChatEvent, ChatMessage
from exegesis_textual.workflow.workflow_pane import HistoryReasoningEntry, HistoryStatusEntry, HistoryTextEntry, ReasoningTraceHistoryCard, WorkflowPane
from test_terminal_mistral_chat import FakeBackend, WorkflowTestApp


class NotebookCancellationStateTests(unittest.IsolatedAsyncioTestCase):
    async def test_classified_context_limit_offers_compaction_whatever_the_wording(self):
        from exegesis_textual.workflow.provider_errors import CONTEXT_LIMIT_ERROR
        reworded = "The provider declined this request."
        for error_kind, expected in ((CONTEXT_LIMIT_ERROR, "Context full: compact chat"), ("", reworded.rstrip("."))):
            with self.subTest(error_kind=error_kind):
                app = WorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    workflow, chat = app.query_one(WorkflowPane), app.query_one(WorkflowPane).active_chat
                    chat.messages = [ChatMessage("user", "Question"), ChatMessage("assistant", "", streaming=True)]
                    chat.history_entries = [HistoryTextEntry("user", "Question"), HistoryTextEntry("assistant", "", streaming=True, visible=False)]
                    chat.generating, chat.active_request_id, chat.active_request_mode = True, 99, "chat"
                    chat.active_history_index = 1
                    workflow._fail_chat_stream(chat.slug, 99, reworded, error_kind=error_kind)
                    await pilot.pause()
                    self.assertEqual(workflow.query_one("#workflow-status", Static).content.plain, expected)
                    self.assertIn(HistoryStatusEntry(reworded, error_title="Request Failed"), chat.history_entries)

    async def test_failure_preserves_interrupted_trace_but_not_unfinished_answer_replay(self):
        for native in (None, {"role": "assistant", "tool_calls": [{"id": "retained-call", "type": "function"}]}):
            with self.subTest(native=native):
                app = WorkflowTestApp(FakeBackend(configured=True))
                async with app.run_test() as pilot:
                    workflow, chat = app.query_one(WorkflowPane), app.query_one(WorkflowPane).active_chat
                    chat.messages = [ChatMessage("user", "Question"), ChatMessage("assistant", "Incomplete answer." if native is None else "", provider_content=deepcopy(native), streaming=True)]
                    chat.history_entries = [HistoryTextEntry("user", "Question"), HistoryReasoningEntry("Retained partial trace.", streaming=True), HistoryTextEntry("assistant", "", streaming=True, visible=False)]
                    chat.generating, chat.active_request_id, chat.active_request_mode = True, 99, "chat"
                    chat.active_history_index, chat.active_reasoning_index = 2, 1
                    chat.active_context_digest = chat.active_context_summary = "pending context"
                    workflow._fail_chat_stream(chat.slug, 99, "Connection failed.")
                    await pilot.pause()
                    self.assertEqual(len(chat.messages), 1 if native is None else 2)
                    if native is not None:
                        self.assertEqual(chat.messages[-1].provider_content, native)
                        self.assertFalse(chat.messages[-1].streaming)
                    trace = next(entry for entry in chat.history_entries if isinstance(entry, HistoryReasoningEntry))
                    self.assertEqual(trace.content, "Retained partial trace.")
                    self.assertTrue(trace.interrupted)
                    self.assertFalse(trace.streaming)
                    self.assertIsNone(chat.active_reasoning_index)
                    self.assertEqual(chat.active_context_digest, "")
                    self.assertEqual(chat.active_context_summary, "")
                    self.assertEqual([(entry.role, entry.content) for entry in chat.history_entries if isinstance(entry, HistoryTextEntry)], [("user", "Question")])
                    self.assertEqual(chat.history_entries[-1], HistoryStatusEntry("Connection failed.", error_title="Request Failed"))
                    restored = decode(encode(trace))
                    self.assertTrue(restored.interrupted)
                    self.assertFalse(restored.streaming)
                    self.assertEqual(restored.content, trace.content)

    async def test_closing_stopped_auxiliary_clears_its_status_without_rewriting_history(self):
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            workflow = app.query_one(WorkflowPane)
            original = deepcopy(workflow.project_snapshot()["chats"])
            auxiliary = await workflow.new_chat()
            auxiliary.history_entries = [HistoryReasoningEntry("Retained partial trace.", interrupted=True), HistoryStatusEntry("Stopped response.")]
            saved_history = deepcopy(auxiliary.history_entries)
            workflow.set_status("Stopped response.")
            self.assertTrue(await workflow.close_active_chat())
            await pilot.pause()
            self.assertEqual(workflow._status_message, "")
            self.assertEqual(str(workflow.query_one("#workflow-status", Static).content), "")
            self.assertEqual(workflow.project_snapshot()["chats"], original)
            self.assertEqual(auxiliary.history_entries, saved_history)

    async def test_stop_finalizes_empty_and_partial_reasoning_without_complete_output(self):
        for project_stop in (False, True):
            for partial in (False, True):
                with self.subTest(project_stop=project_stop, partial=partial):
                    class DelayedBackend(FakeBackend):
                        def __init__(self):
                            super().__init__(configured=True)
                            self.started, self.ended, self.release = asyncio.Event(), asyncio.Event(), asyncio.Event()
                            self.replayed = []
                        async def stream_reply(self, chat_slug, messages, *args, **kwargs):
                            try:
                                self.replayed.append([(message.role, message.content) for message in messages if not message.streaming])
                                if partial:
                                    yield ChatEvent(kind="reasoning_delta", text="A partial trace.")
                                self.started.set()
                                await self.release.wait()
                                yield ChatEvent(kind="assistant_done")
                            finally:
                                self.ended.set()
                    backend = DelayedBackend()
                    app = WorkflowTestApp(backend)
                    async with app.run_test() as pilot:
                        workflow = app.query_one(WorkflowPane)
                        workflow.query_one("#workflow-composer-input").value = "Explain the memo."
                        workflow.send_active_message()
                        await asyncio.wait_for(backend.started.wait(), timeout=3)
                        await pilot.pause()
                        chat = workflow.active_chat
                        self.assertTrue(chat.generating)
                        if project_stop:
                            await workflow.stop_project_requests()
                            workflow._render_chat(chat.slug)
                        else:
                            workflow.stop_active_generation()
                        await asyncio.wait_for(backend.ended.wait(), timeout=3)
                        await pilot.pause()
                        self.assertFalse(chat.generating)
                        self.assertIsNone(chat.active_request_id)
                        self.assertIsNone(chat.active_reasoning_index)
                        self.assertEqual(chat.messages, [])
                        self.assertIn(HistoryTextEntry("user", "Explain the memo."), chat.history_entries)
                        self.assertTrue(all(not entry.streaming for entry in chat.history_entries if isinstance(entry, (HistoryReasoningEntry, HistoryTextEntry))))
                        reasoning = next(entry for entry in chat.history_entries if isinstance(entry, HistoryReasoningEntry))
                        self.assertTrue(reasoning.interrupted)
                        self.assertEqual(reasoning.content, "A partial trace." if partial else "")
                        cards = list(workflow.query(ReasoningTraceHistoryCard))
                        self.assertEqual(len(cards), 1 if partial else 0)
                        if partial:
                            self.assertEqual(str(cards[0].query_one(".workflow-reasoning-summary", Static).content), "Thinking stopped")
                        self.assertTrue(any(isinstance(entry, HistoryStatusEntry) and "Stopped response" in entry.content or isinstance(entry, HistoryStatusEntry) and "interrupted" in entry.content for entry in chat.history_entries))
                        restored = decode(encode(reasoning))
                        self.assertTrue(restored.interrupted)
                        self.assertFalse(restored.streaming)
                        self.assertEqual(restored.content, reasoning.content)
                        backend.release.set()
                        backend.started.clear()
                        workflow.query_one("#workflow-composer-input").value = "Reply with only RESUMED."
                        workflow.send_active_message()
                        await asyncio.wait_for(backend.started.wait(), timeout=3)
                        self.assertEqual(backend.replayed[-1], [("user", "Reply with only RESUMED.")])

    def test_older_reasoning_records_remain_readable(self):
        old = decode({"record_type": "HistoryReasoningEntry", "fields": {"content": "Earlier trace", "streaming": False}})
        self.assertFalse(old.interrupted)
        self.assertEqual(old.content, "Earlier trace")

    async def test_stop_preserves_existing_tool_replay_even_without_visible_text(self):
        app = WorkflowTestApp(FakeBackend(configured=True))
        async with app.run_test() as pilot:
            workflow = app.query_one(WorkflowPane)
            chat = workflow.active_chat
            native = {"role": "assistant", "tool_calls": [{"id": "retained-call", "type": "function"}]}
            chat.messages = [ChatMessage("user", "Read the source"), ChatMessage("assistant", "", provider_content=native, streaming=True)]
            chat.generating, chat.active_request_id, chat.active_request_mode = True, 99, "chat"
            workflow.stop_active_generation()
            await pilot.pause()
            self.assertEqual(len(chat.messages), 2)
            self.assertEqual(chat.messages[-1].provider_content, native)
            self.assertFalse(chat.messages[-1].streaming)
