from __future__ import annotations

from types import SimpleNamespace
import unittest

from exegesis_textual.layout.notebook_controller import NotebookControllerMixin
from exegesis_textual.panes.basket_pane import BasketEntry
from exegesis_textual.services.project_fixtures import compaction_filler_content


class BasketContextBudgetTests(unittest.TestCase):
    def test_budget_does_not_truncate_captured_content_or_drop_later_items(self):
        content = compaction_filler_content(1)
        first = BasketEntry("one", "document", "Filler", "Filler", "source-one", "memo", "", (), content, captured_at="2026-10-29")
        second = BasketEntry("two", "excerpt", "Literature excerpt", "Literature", "source-two", "literature", "", (), "Exact later excerpt.", captured_at="2026-10-29")
        expected = ("[1] kind=document\nsource_title=Filler\nsource_slug=source-one\nsource_type=memo\n"
            "source_status=current\ncaptured_at=2026-10-29\ncontent:\n" + content.strip()
            + "\n\n[2] kind=excerpt\nsource_title=Literature\nsource_slug=source-two\nsource_type=literature\n"
            "source_status=current\ncaptured_at=2026-10-29\ncontent:\nExact later excerpt.")
        for window in (0, 2048, 65536, 256000):
            with self.subTest(window=window):
                pane = SimpleNamespace(entries={"two": second, "one": first})
                controller = SimpleNamespace(query_one=lambda _: pane, _current_project_is_confidential=lambda: True,
                    _workflow_context_window_tokens=lambda: window)
                controller._basket_entries_for_context = lambda: NotebookControllerMixin._basket_entries_for_context(controller)
                actual = NotebookControllerMixin._serialize_basket_context(controller)
                self.assertEqual(len(actual), len(expected))
                self.assertEqual(actual, expected)
                self.assertEqual(first.content, content)
                self.assertEqual(second.content, "Exact later excerpt.")

    def test_shell_resolves_one_context_window_implementation(self):
        from exegesis_textual.layout.inspector_controller import InspectorControllerMixin
        from exegesis_textual.layout.shell import QualShellApp

        self.assertNotIn("_workflow_context_window_tokens", vars(NotebookControllerMixin))
        self.assertIs(QualShellApp._workflow_context_window_tokens, InspectorControllerMixin._workflow_context_window_tokens)


if __name__ == "__main__":
    unittest.main()
