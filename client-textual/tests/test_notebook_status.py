from __future__ import annotations

import ast
from pathlib import Path
import unittest

from rich.cells import cell_len
from rich.text import Text
from textual.widgets import Button, Static

from exegesis_textual.actions.registry import app_action_specs, tool_action_specs
from exegesis_textual.layout.styles import SHELL_CSS
from exegesis_textual.workflow import status as copy
from exegesis_textual.workflow.status import notebook_status_label
from exegesis_textual.workflow.workflow_pane import WorkflowPane
from test_terminal_mistral_chat import FakeBackend, WorkflowTestApp, WorkflowActionDispatchTestApp

_EXPECTED_ACTIVITIES = {
    "draft_into_document": "drafting text in the current document", "rewrite_selection": "rewriting the selected text",
    "add_excerpt_to_basket": "adding an excerpt to the basket", "add_document_to_basket": "adding a document to the basket",
    "save_summary": "generating a summary", "save_transcript": "saving the chat transcript", "compact_chat": "compacting the chat",
    "start_new_chat_from_compaction": "starting a new chat", "close_chat": "closing the chat", "new_chat": "starting a new chat",
    "move_document_to_trash": "moving the document to trash", "restore_trash_item": "restoring the item from trash",
    "close_document_tab": "closing the document tab", "save_current_document": "saving the current document", "rename_project": "renaming the project",
    "create_draft": "creating a new draft", "create_memo": "creating a new memo", "create_summary": "creating a new summary",
    "create_transcript": "creating a new transcript", "create_literature": "creating a new literature document", "create_folder": "creating a new folder",
    "update_selected_project_item": "updating the selected item", "permanently_delete_trash_item": "deleting the item permanently",
    "save_short_summary": "generating a short summary", "save_medium_summary": "generating a medium summary", "save_long_summary": "generating a long summary",
}


class NotebookStatusCopyTests(unittest.TestCase):
    def test_context_overage_paths_share_heading_and_reduction_guidance(self):
        for count_line in ("~77,520 / 65,536 tokens before chat history.", "~3,988 / 1,940 input tokens (4,096 reserved for the response)."):
            with self.subTest(count_line=count_line):
                message = copy.context_overage_message(count_line)
                self.assertEqual(message, "Request Not Sent: Context Too Large\n\n" + count_line
                    + "\n\nCompaction only reduces notebook chat history.\n\n"
                    "Please remove basket items, use excerpts instead of whole files, or switch to a smaller current document.")
                self.assertNotIn("Settings", message)
                self.assertEqual(notebook_status_label(message), "Context too large: reduce basket")

    def test_every_registered_action_has_separate_plain_language_copy(self):
        specs = app_action_specs(include_local_developer=True)
        self.assertEqual(set(copy._ACTION_REQUESTS), {spec.id for spec in specs})
        self.assertEqual(set(_EXPECTED_ACTIVITIES), {spec.id for spec in specs if spec.requires_confirmation})
        for spec in specs:
            with self.subTest(action=spec.id):
                self.assertNotIn("_", copy.action_description(spec.id))
                self.assertTrue(copy.action_description(spec.id)[0].islower())
                self.assertTrue(copy.action_description(spec.id, activity=True)[0].islower())
                self.assertEqual(notebook_status_label(copy.action_confirmation_message(spec.id)), spec.label)
                phrase = copy.action_description(spec.id)
                self.assertEqual(copy.action_confirmation_label(spec.id), phrase[:1].upper() + phrase[1:])
                self.assertNotIn(copy.action_confirmation_label(spec.id).casefold(), {"confirm", "yes", "accept", "proceed"})
        self.assertEqual(copy.action_confirmation_message("create_memo"), "Please confirm that you want to create a new memo.")
        self.assertEqual(copy.manual_action_message("model_settings"), "Please use the app controls to configure models and providers.")
        self.assertEqual(copy.inactive_action_message("create_memo"), "The request to create a new memo is no longer active.")
        self.assertEqual(copy.action_progress_message("create_memo"), "Creating a new memo...")
        self.assertEqual(copy.action_result_message("create_memo", "New memo failed: Storage unavailable."), "Could not create a new memo: Storage unavailable.")

    def test_confirmation_labels_name_the_actual_operation(self):
        expected = {"create_memo": "Create a new memo", "create_draft": "Create a new draft",
                    "create_folder": "Create a new folder", "rename_project": "Rename the project",
                    "move_document_to_trash": "Move the document to trash", "restore_trash_item": "Restore the item from trash",
                    "permanently_delete_trash_item": "Delete the item permanently", "save_short_summary": "Generate a short summary"}
        for action_id, label in expected.items():
            with self.subTest(action=action_id):
                self.assertEqual(copy.action_confirmation_label(action_id), label)

    def test_modals_and_cards_have_no_generic_affirmation_buttons(self):
        root = Path(__file__).resolve().parents[1] / "src/exegesis_textual"
        files = [*(root / "layout" / name for name in ("modals.py", "project_modals.py", "import_modals.py", "model_settings_modal.py")),
                 root / "layout/trust_modals.py", root / "workflow/workflow_pane.py", root / "workflow/cards.py",
                 *sorted((root / "cards").glob("*.py")), *sorted((root / "layout").glob("*controller.py"))]
        generic = {"confirm", "yes", "accept", "proceed"}
        for path in files:
            for node in ast.walk(ast.parse(path.read_text())):
                labels = []
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if node.func.id == "Button" and node.args:
                        labels = node.args[:1]
                    elif node.func.id == "ChoiceModal" and len(node.args) > 2 and isinstance(node.args[2], (ast.Tuple, ast.List)):
                        labels = [choice.elts[1] for choice in node.args[2].elts if isinstance(choice, (ast.Tuple, ast.List)) and len(choice.elts) == 2]
                for label in labels:
                    if isinstance(label, ast.Constant) and isinstance(label.value, str):
                        with self.subTest(path=path.name, line=node.lineno):
                            self.assertNotIn(label.value.strip().casefold(), generic)

    def test_cancellation_and_legacy_copy_for_every_cancellable_action(self):
        from exegesis_textual.workflow.workflow_pane import ActionResultCard, HistoryActionResultEntry
        for spec in app_action_specs():
            if not spec.requires_confirmation:
                continue
            expected = "Cancelled " + _EXPECTED_ACTIVITIES[spec.id] + "."
            with self.subTest(action=spec.id):
                self.assertEqual(copy.cancelled_action_message(spec.id), expected)
                self.assertLessEqual(cell_len(notebook_status_label(expected)), 32)
                entry = HistoryActionResultEntry(spec.id, spec.label, "refused", f"Cancelled {spec.label}.", {"location": "memos/test.md"})
                self.assertEqual(str(list(ActionResultCard(entry).compose())[1].render()), expected)
                self.assertEqual(entry.message, f"Cancelled {spec.label}.")
                self.assertEqual(copy.notebook_message_text(entry.message), expected)
                self.assertEqual(notebook_status_label(entry.message), notebook_status_label(expected))
        self.assertEqual(copy.action_result_message("create_memo", "Document creation cancelled."), "Cancelled creating a new memo.")
        self.assertEqual(copy.action_result_message("create_memo", "Cancelled New Memo.", label="New Memo"), "Cancelled creating a new memo.")
        self.assertEqual(copy.action_result_message("create_memo", "The provider cancelled validation; retry."), "The provider cancelled validation; retry.")
        from exegesis_textual.workflow.workflow_pane import HistoryMarkdownEntry, HistoryStatusEntry
        saved = HistoryStatusEntry("Cancelled New memo.")
        self.assertEqual(HistoryMarkdownEntry(saved)._status_text, "Cancelled creating a new memo.")
        self.assertEqual(saved.content, "Cancelled New memo.")

    def test_all_literal_notebook_status_call_sites_have_short_labels(self):
        root = Path(__file__).resolve().parents[1] / "src/exegesis_textual"
        messages = set()
        for relative in ("workflow/workflow_pane.py", "layout/shell.py", "layout/notebook_controller.py",
                         "layout/search_controller.py", "layout/proposal_controller.py"):
            for node in ast.walk(ast.parse((root / relative).read_text())):
                if isinstance(node, ast.Call) and node.args and (
                    isinstance(node.func, ast.Attribute) and node.func.attr == "set_status"
                    or isinstance(node.func, ast.Name) and node.func.id == "status"
                ) and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    messages.add(node.args[0].value)
        self.assertGreater(len(messages), 20)
        for message in messages:
            with self.subTest(message=message):
                self.assertLessEqual(cell_len(notebook_status_label(message)), 32)

    def test_emitters_pass_the_label_their_wording_would_otherwise_be_matched_to(self):
        """A status whose wording the fallback tables recognise must carry its label.

        Then rewording the message cannot silently change or lose the toolbar
        label. Placeholders in f-strings are sampled as "1" on both sides.
        """
        def sample(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value
            if isinstance(node, ast.JoinedStr):
                return "".join(part.value if isinstance(part, ast.Constant) else "1" for part in node.values)
            return None

        root = Path(__file__).resolve().parents[1] / "src/exegesis_textual"
        checked = []
        for path in sorted(root.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, ast.Call):
                    continue
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                keywords = {keyword.arg: keyword.value for keyword in node.keywords}
                if name in {"set_status", "status"} and node.args:
                    message, label_key = node.args[0], "label"
                elif name == "AppActionResult" and (len(node.args) > 1 or "message" in keywords):
                    message, label_key = node.args[1] if len(node.args) > 1 else keywords["message"], "status_label"
                else:
                    continue
                text = sample(message)
                expected = copy.matched_status_label(text) if text is not None else ""
                if not expected:
                    continue
                where = f"{path.relative_to(root)}:{node.lineno}"
                checked.append(where)
                with self.subTest(at=where, message=text, expected=expected):
                    self.assertIn(label_key, keywords)
                    label = sample(keywords[label_key])
                    if label is not None:
                        self.assertEqual(label, expected)
        self.assertGreater(len(checked), 40)

    def test_status_entries_with_error_wording_carry_a_typed_error_title(self):
        from exegesis_textual.workflow.cards import _notebook_error_title
        root = Path(__file__).resolve().parents[1] / "src/exegesis_textual"
        checked = []
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text())
            constants = {target.id: node.value.value for node in tree.body if isinstance(node, ast.Assign)
                         and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
                         for target in node.targets if isinstance(target, ast.Name)}
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "HistoryStatusEntry" and node.args):
                    continue
                content = node.args[0]
                if isinstance(content, ast.Constant) and isinstance(content.value, str):
                    text = content.value
                elif isinstance(content, ast.Name) and content.id in constants:
                    text = constants[content.id]
                else:
                    continue
                if _notebook_error_title(text):
                    where = f"{path.relative_to(root)}:{node.lineno}"
                    checked.append(where)
                    with self.subTest(at=where):
                        self.assertIn("error_title", {keyword.arg for keyword in node.keywords})
        self.assertTrue(checked)

    def test_every_confirm_required_tool_displays_its_action_label(self):
        for spec in tool_action_specs():
            if spec.requires_confirmation:
                with self.subTest(action=spec.id):
                    self.assertEqual(notebook_status_label(f"{spec.label} requires confirmation before Exegesis changes project state."), spec.label)

    def test_dynamic_results_instructions_errors_and_unknown_messages(self):
        long_title = "long project document title " * 20
        cases = {
            f"Renamed chat: {long_title}.": "Chat renamed",
            f"Draft inserted into {long_title}.": "Draft inserted",
            f"Revision proposal ready for {long_title}.": "Proposal ready",
            f"Applied draft to {long_title}.": "Draft applied",
            f"Rejected rewrite for {long_title}.": "Rewrite rejected",
            f"Rewrite discarded: {long_title}": "Rewrite discarded",
            f"Created folder {long_title} in Memos.": "Folder created",
            f"Using existing folder {long_title} in Memos.": "Folder already exists",
            f"Updated {long_title}.": "Item updated",
            f"Added document {long_title} to the basket.": "Document added to basket",
            f"Added excerpt from {long_title} to the basket.": "Excerpt added to basket",
            f"Moved {long_title} to trash.": "Moved to trash",
            f"Could not move {long_title} to trash.": "Move to trash failed",
            "Enter a drafting instruction first.": "Enter a drafting instruction",
            "Search found 1 matching document(s).": "Search: 1 document",
            "Search found 12 matching document(s).": "Search: 12 documents",
            f"Search found 12 matching document(s): {long_title}.": "Search: 12 documents",
            "Processed 1 excerpt(s) for the basket; existing items are not duplicated.": "Basket: 1 excerpt processed",
            "Processed 12 document(s) for the basket; existing items are not duplicated.": "Basket: 12 documents processed",
            "Request not sent: current document and basket context already exceed the model window.\nFixed context: 999 tokens.": "Context too large: reduce basket",
            "Request Not Sent\n~77,520 / 65,536 tokens before chat history.\n\nCompaction only reduces notebook chat history.\n\nPlease remove basket items.": "Context too large: reduce basket",
            "Request Not Sent: Context Too Large\n\n~77,520 / 65,536 tokens before chat history.\n\nCompaction only reduces notebook chat history.\n\nPlease remove basket items.": "Context too large: reduce basket",
            "Operation denied: Transcript documents and excerpts require a confidential local model.": "Operation denied",
            "Transcripts and transcript excerpts require a confidential local model. Anonymize and save excerpts in a memo or summary first.": "Transcript admission denied",
            "Mistral rate limit reached.\nPlease try again later.": "Mistral rate limit reached",
            "Unknown app action requested by model: internal_id": "Action unavailable",
            "New folder is no longer active.": "Request no longer active",
            "Project security must be invoked manually from Exegesis.": "Manual action required",
            "Future failure. Your work was preserved.": "Future failure",
            "": "",
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                self.assertEqual(notebook_status_label(message), expected)
                self.assertLessEqual(cell_len(expected), 32)


class NotebookStatusLayoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_button_and_escape_cancellations_use_plain_language_for_all_actions(self):
        import asyncio
        from exegesis_textual.workflow.workflow_pane import ActionRequestCard, ActionResultCard, HistoryActionRequestEntry, HistoryActionResultEntry
        class StyledApp(WorkflowActionDispatchTestApp):
            CSS = SHELL_CSS
            async def dispatch_app_action(self, action_id, *args, **kwargs):
                result = await super().dispatch_app_action(action_id, *args, **kwargs)
                if action_id == "reject_proposal":
                    return self.query_one(WorkflowPane).decide_active_notebook_card("reject")
                return result
        app = StyledApp(FakeBackend())
        async with app.run_test(size=(120, 40)) as pilot:
            workflow = app.query_one(WorkflowPane)
            expected_dispatches = []
            async def wait_for_card(card_type, entry):
                deadline = asyncio.get_running_loop().time() + 3
                while True:
                    card = next((card for card in workflow.query(card_type) if card._entry is entry), None)
                    if card is not None and card.region.height:
                        return card
                    if asyncio.get_running_loop().time() >= deadline:
                        self.fail("Current cancellation fixture card did not finish rendering")
                    await pilot.pause(0.01)
            for spec in app_action_specs():
                if not spec.requires_confirmation:
                    continue
                for route in ("button", "escape"):
                    with self.subTest(action=spec.id, route=route):
                        chat = workflow.active_chat
                        request = HistoryActionRequestEntry(spec.id, spec.label, "Please confirm.", {})
                        chat.history_entries = [request]
                        workflow._render_chat(chat.slug)
                        await wait_for_card(ActionRequestCard, request)
                        if route == "button":
                            button = workflow.query_one("#action-request-cancel", Button)
                            button.scroll_visible(animate=False)
                            await pilot.pause(0.01)
                            await pilot.click(button)
                        else:
                            workflow.focus_editor()
                            await pilot.press("escape")
                        await pilot.pause(0.01)
                        expected = "Cancelled " + _EXPECTED_ACTIVITIES[spec.id] + "."
                        results = [entry for entry in chat.history_entries if isinstance(entry, HistoryActionResultEntry)]
                        self.assertEqual(len(results), 1)
                        self.assertEqual(results[0].status, "refused")
                        self.assertEqual(results[0].message, expected)
                        await wait_for_card(ActionResultCard, results[0])
                        self.assertEqual(workflow._status_message, expected)
                        self.assertEqual(str(workflow.query_one(".workflow-action-result-body", Static).content), expected)
                        status = workflow.query_one("#workflow-status", Static)
                        self.assertEqual(status.content.plain, notebook_status_label(expected))
                        self.assertEqual(status.tooltip.plain, expected)
                        self.assertFalse(list(workflow.query("#action-request-confirm")))
                        self.assertFalse(list(workflow.query("#action-request-cancel")))
                        expected_dispatches.append(("reject_proposal", {}, "button" if route == "button" else "shortcut", False))
                        self.assertEqual(app.dispatched_actions, expected_dispatches)

    async def test_toolbar_labels_resize_and_preserve_literal_full_details(self):
        class StyledWorkflowApp(WorkflowTestApp):
            CSS = SHELL_CSS
        app = StyledWorkflowApp(FakeBackend())
        async with app.run_test(size=(110, 32)) as pilot:
            workflow = app.query_one(WorkflowPane)
            widget = workflow.query_one("#workflow-status", Static)
            full = "New folder requires confirmation before Exegesis changes project state."
            workflow.set_status(full)
            await pilot.pause()
            self.assertEqual(widget.content.plain, "New folder")
            self.assertEqual(widget.tooltip.plain, copy.notebook_message_text(full))
            self.assertEqual(workflow._status_message, full)
            self.assertFalse(list(workflow.query(".workflow-status-spacer")))
            for width in (110, 90, 80, 110):
                await pilot.resize_terminal(width, 32)
                for message in (full, "Search found 12 matching document(s).", "界" * 150 + " [red]literal[/red]\nmore detail"):
                    workflow.set_status(message)
                    await pilot.pause()
                    rendered = widget.content
                    self.assertIsInstance(rendered, Text)
                    self.assertTrue(rendered.no_wrap)
                    self.assertEqual(rendered.overflow, "ellipsis")
                    self.assertEqual(rendered.spans, [])
                    self.assertEqual(widget.tooltip.plain, copy.notebook_message_text(message))
                    self.assertEqual(workflow._status_message, message)
                    self.assertGreater(widget.content_size.width, 2)
                    self.assertEqual(widget.size.height, 1)
                    text = widget.render_line(0).text.strip()
                    self.assertLessEqual(cell_len(text), widget.content_size.width, (width, message, text))
                    self.assertLessEqual(widget.region.right, workflow.query_one("#workflow-toolbar").region.right)
                    if message.startswith("界"):
                        self.assertTrue(text.endswith("…"))
                    if message == full:
                        self.assertEqual(text, "New folder")
                for button in workflow.query("#workflow-toolbar Button"):
                    self.assertIsInstance(button, Button)
                    self.assertFalse(button.disabled)
            workflow.set_status("")
            self.assertEqual(widget.content.plain, "")
            self.assertIsNone(widget.tooltip)

    async def test_emitter_labels_do_not_depend_on_message_wording(self):
        from exegesis_textual.workflow.workflow_pane import HistoryActionRequestEntry
        app = WorkflowTestApp(FakeBackend())
        async with app.run_test() as pilot:
            workflow = app.query_one(WorkflowPane)
            widget = workflow.query_one("#workflow-status", Static)
            reworded = "The memo request was withdrawn at your request."
            workflow.set_status(reworded, label="Cancelled memo")
            await pilot.pause()
            self.assertEqual((widget.content.plain, widget.tooltip.plain), ("Cancelled memo", reworded))
            workflow.set_status(reworded)
            self.assertEqual(widget.content.plain, notebook_status_label(reworded))
            workflow.active_chat.history_entries = [HistoryActionRequestEntry("create_memo", "New memo", "Please confirm.", {})]
            result = workflow.decide_active_notebook_card("reject")
            self.assertEqual(result.message, copy.cancelled_action_message("create_memo"))
            self.assertEqual(result.status_label, copy.cancelled_action_label("create_memo"))
            self.assertEqual(result.status_label, notebook_status_label(result.message))
            self.assertEqual(widget.content.plain, result.status_label)
            missing = workflow.decide_active_notebook_card("reject")
            self.assertEqual(missing.status_label, "No active card")
            self.assertEqual(missing.status_label, notebook_status_label(missing.message))

    async def test_target_bound_confirmation_uses_registered_label_and_preserves_details(self):
        from exegesis_textual.workflow.workflow_pane import HistoryActionRequestEntry
        app = WorkflowTestApp(FakeBackend())
        async with app.run_test() as pilot:
            workflow = app.query_one(WorkflowPane)
            widget = workflow.query_one("#workflow-status", Static)
            for action_id, expected, message in (
                ("create_folder", "New folder", "Exegesis will create the folder Memos/research.v2."),
                ("create_memo", "New memo", "Exegesis will create Memos/research.v2/notes.md."),
            ):
                with self.subTest(action_id=action_id):
                    request = HistoryActionRequestEntry(action_id, "Untrusted display label", message, {})
                    workflow.active_chat.history_entries = [request]
                    workflow.set_status(message)
                    await pilot.pause()
                    self.assertEqual(widget.content.plain, expected)
                    self.assertEqual(widget.tooltip.plain, message)
                    self.assertEqual(workflow._status_message, message)
                    self.assertIs(workflow.active_chat.history_entries[0], request)
                    unrelated = "Could not open the selected source."
                    workflow.set_status(unrelated)
                    self.assertEqual(widget.content.plain, notebook_status_label(unrelated))
                    self.assertEqual(widget.tooltip.plain, unrelated)
                    workflow.active_chat.history_entries = []
                    workflow.set_status(message)
                    self.assertEqual(widget.content.plain, notebook_status_label(message))

    async def test_unconfigured_model_has_short_hint_with_full_instructions(self):
        app = WorkflowTestApp(FakeBackend(configured=False))
        async with app.run_test() as pilot:
            await pilot.pause()
            widget = app.query_one("#workflow-status", Static)
            self.assertEqual(widget.content.plain, "Keyword search available")
            self.assertIn("Open Model Settings", widget.tooltip.plain)
