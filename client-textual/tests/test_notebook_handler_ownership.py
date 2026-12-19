import unittest

from exegesis_textual.layout.notebook_controller import NotebookControllerMixin
from exegesis_textual.layout.proposal_controller import NotebookProposalControllerMixin
from exegesis_textual.layout.search_controller import SearchControllerMixin
from exegesis_textual.layout.shell import QualShellApp


class NotebookHandlerOwnershipTests(unittest.TestCase):
    def test_each_workflow_pane_handler_is_defined_by_exactly_one_class(self):
        # Textual calls a naming-convention handler once for every class in the
        # MRO that defines it, so a second definition means a second dispatch.
        owners: dict[str, list[str]] = {}
        for cls in QualShellApp.__mro__:
            for name in vars(cls):
                if name.startswith("on_workflow_pane_"):
                    owners.setdefault(name, []).append(cls.__name__)
        self.assertIn("on_workflow_pane_draft_requested", owners)
        self.assertIn("on_workflow_pane_patch_decision_requested", owners)
        for name, classes in sorted(owners.items()):
            with self.subTest(handler=name):
                self.assertEqual(len(classes), 1, classes)

    def test_search_and_proposal_handlers_live_in_their_own_mixins(self):
        self.assertTrue(issubclass(NotebookControllerMixin, SearchControllerMixin))
        self.assertTrue(issubclass(NotebookControllerMixin, NotebookProposalControllerMixin))
        for name in ("on_workflow_pane_draft_requested", "on_workflow_pane_patch_decision_requested",
                     "on_workflow_pane_rewrite_proposal_ready"):
            with self.subTest(handler=name):
                self.assertIn(name, vars(NotebookProposalControllerMixin))
        for name in ("on_workflow_pane_search_result_selected", "shell_search_documents"):
            with self.subTest(member=name):
                self.assertIn(name, vars(SearchControllerMixin))


if __name__ == "__main__":
    unittest.main()
