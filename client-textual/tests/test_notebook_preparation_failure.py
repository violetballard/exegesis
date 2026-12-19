from types import MethodType, SimpleNamespace
from contextlib import contextmanager
import asyncio
from unittest.mock import Mock, patch
import unittest

from exegesis_textual.workflow.workflow_pane import HistoryStatusEntry, HistoryTextEntry, WorkflowPane


class NotebookPreparationFailureTests(unittest.TestCase):
    def test_preparation_refusals_show_error_keep_prompt_and_never_send(self):
        for mode, message in (("draft", "Save the target document and retry."), ("rewrite", "The document could not be saved. Retry after saving it.")):
            with self.subTest(mode=mode):
                chat = SimpleNamespace(slug="main", generating=False, messages=[], history_entries=[])
                composer = SimpleNamespace(value="Write an abstract")
                prepare = Mock(side_effect=RuntimeError(message))
                pane = SimpleNamespace(active_chat=chat, query_one=Mock(return_value=composer),
                    _backend=SimpleNamespace(is_configured=Mock(return_value=True)),
                    _shell_context=Mock(return_value=SimpleNamespace(basket_contains_transcript=False)),
                    _draft_target_range_from_prompt=Mock(return_value=None), _render_chat=Mock(), set_status=Mock(),
                    app=SimpleNamespace(shell_prepare_draft=prepare, shell_prepare_rewrite=prepare))
                for helper in ("_show_preparation_failure", "_preflight_request_submission", "_prepare_generation_targets"):
                    setattr(pane, helper, MethodType(getattr(WorkflowPane, helper), pane))
                WorkflowPane._start_request(pane, mode)
                self.assertEqual(composer.value, "Write an abstract")
                self.assertFalse(chat.generating or chat.messages)
                self.assertEqual(len(chat.history_entries), 1)
                entry = chat.history_entries[0]
                self.assertIsInstance(entry, HistoryStatusEntry)
                self.assertEqual(entry.error_title, f"{mode.title()} Could Not Start")
                self.assertEqual(entry.content, message)
                pane._render_chat.assert_called_once_with("main")
                prepare.assert_called_once()

    def test_unknown_exception_details_are_not_copied_into_history_or_status(self):
        pane = SimpleNamespace(active_chat=SimpleNamespace(slug="main", history_entries=[]), _render_chat=Mock(), set_status=Mock())
        WorkflowPane._show_preparation_failure(pane, "draft", ValueError("private-path-and-key-material"))
        entry = pane.active_chat.history_entries[0]
        self.assertNotIn("private-path", entry.content)
        self.assertNotIn("private-path", pane.set_status.call_args.args[0])

    def test_streaming_replacement_never_exposes_an_empty_history(self):
        async def observe():
            state = {"batch": False, "children": ["previous history"]}
            pane = SimpleNamespace(_history_render_versions={"qa": 1}, _history_render_locks={},
                _context_refusal_view_overrides={}, _compaction_view_overrides={},
                _history_entry_is_visible=lambda _: True, _widget_for_history_entry=lambda entry: entry)

            @contextmanager
            def batch():
                state["batch"] = True
                try:
                    yield
                finally:
                    self.assertTrue(state["children"])
                    state["batch"] = False

            async def remove():
                self.assertTrue(state["batch"])
                state["children"] = []
                pane._history_render_versions["qa"] = 2
                await asyncio.sleep(0)

            async def mount(widgets):
                self.assertTrue(state["batch"])
                state["children"] = widgets

            history = SimpleNamespace(remove_children=remove, mount_all=mount, scroll_end=Mock())
            pane._history_for_slug = lambda _: history
            pane.app = SimpleNamespace(batch_update=batch)
            entry = HistoryTextEntry("user", "Keep this conversation visible")
            pane._chats = {"qa": SimpleNamespace(history_entries=[entry])}
            await WorkflowPane._refresh_history_view(pane, "qa", 1)
            self.assertEqual(state["children"], [entry])
            history.scroll_end.assert_called_once_with(animate=False)

        asyncio.run(observe())
