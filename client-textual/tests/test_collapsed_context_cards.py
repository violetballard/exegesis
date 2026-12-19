from __future__ import annotations

from copy import deepcopy
import unittest
from unittest.mock import patch

from textual.app import App
from textual.containers import VerticalScroll
from textual.widgets import Static
from rich.text import Text

from exegesis_textual.layout.styles import SHELL_CSS
from exegesis_textual.workflow.status import context_overage_message
from exegesis_textual.workflow.workflow_pane import (
    HistoryMarkdownEntry, HistoryPromotionEntry, HistoryReasoningEntry, HistoryStatusEntry,
    HistoryTextEntry, PromotionSuggestionCard, ReasoningTraceHistoryCard, WorkflowPane,
    Static as CardStatic,
)
from test_terminal_mistral_chat import FakeBackend, WorkflowTestApp


class CollapsedContextCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_compaction_prompt_labels_unknown_context_capacity(self):
        from exegesis_textual.workflow.workflow_pane import CompactionPromptCard, HistoryCompactionPromptEntry

        entry = HistoryCompactionPromptEntry(33_369, 0, "The model reported a context limit.")
        card = CompactionPromptCard(entry)

        class Panel(App):
            CSS = SHELL_CSS

            def compose(self):
                yield card

        async with Panel().run_test() as pilot:
            await pilot.pause()
            label = card.query_one(".workflow-card-meta", Static)
            self.assertEqual(str(label.content), "context used (~33,369 tokens / unknown limit)")

    async def test_compaction_trigger_labels_are_capitalized_without_changing_records(self):
        from exegesis_textual.workflow import workflow_pane as w
        entries = [w.HistoryCompactionEntry("Saved chat", "transcripts/saved.md", "chat-main", 3, 100, 50, 0.5, automatic)
                   for automatic in (False, True)]
        original = deepcopy(entries)
        cards = [w.CompactionHistoryCard(entry) for entry in entries]
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                yield from cards
        app = Panel()
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            for card, label in zip(cards, ("Manual", "Automatic")):
                self.assertTrue(str(card.query_one(".workflow-card-meta", Static).content).startswith(label + " compaction from "))
            self.assertEqual(entries, original)

    async def test_all_card_shapes_have_one_blank_row_after_the_user_prompt(self):
        from exegesis_textual.workflow import workflow_pane as w
        factories = [lambda: HistoryMarkdownEntry(HistoryStatusEntry("Status notice.")),
            lambda: HistoryMarkdownEntry(HistoryStatusEntry("Failed request.", error_title="Request Failed")),
            lambda: HistoryMarkdownEntry(HistoryStatusEntry(context_overage_message("~3,988 / 1,940 input tokens.")), context_details_revealed=False),
            lambda: ReasoningTraceHistoryCard(HistoryReasoningEntry("Trace.")),
            lambda: PromotionSuggestionCard(HistoryPromotionEntry("spacing-view", {})),
            lambda: w.SearchResultsCard(w.HistorySearchEntry("query", [])),
            lambda: w.ActionRequestCard(w.HistoryActionRequestEntry("create_memo", "New memo", "Create a memo?")),
            lambda: w.ActionResultCard(w.HistoryActionResultEntry("create_memo", "New memo", "completed", "Created memo.")),
            lambda: w.ActionResultCard(w.HistoryActionResultEntry("create_memo", "New memo", "failed", "Could not create memo.")),
            lambda: w.RewriteReviewHistoryCard(w.HistoryRewriteEntry("patch-spacing", "Memo", "Revise.", "chat-main", "Old.", "New.")),
            lambda: w.CompactionHistoryCard(w.HistoryCompactionEntry("Saved chat", "transcripts/saved.md", "chat-main", 3, 100, 50, 0.5, False)),
            lambda: w.CompactionPromptCard(w.HistoryCompactionPromptEntry(100, 120, "Context is filling."))]
        pairs = []
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                with VerticalScroll(classes="workflow-history"):
                    for factory in factories:
                        prompt, card = HistoryMarkdownEntry(HistoryTextEntry("user", "Please help with this.")), factory()
                        pairs.append((prompt, card))
                        yield prompt
                        yield card
        app = Panel()
        async with app.run_test(size=(140, 160)) as pilot:
            await pilot.pause()
            for prompt, card in pairs:
                self.assertEqual(card.region.y - prompt.region.bottom, 1, type(card).__name__)

    async def test_adjacent_cards_use_one_gap_without_a_leading_spacer(self):
        from exegesis_textual.workflow import workflow_pane as w
        cards = [HistoryMarkdownEntry(HistoryStatusEntry("Error.", error_title="Request Failed")),
                 ReasoningTraceHistoryCard(HistoryReasoningEntry("Trace.")),
                 PromotionSuggestionCard(HistoryPromotionEntry("spacing-adjacent", {})),
                 w.ActionResultCard(w.HistoryActionResultEntry("create_memo", "New memo", "completed", "Created memo."))]
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                with VerticalScroll(classes="workflow-history", id="spacing-history"):
                    yield from cards
        app = Panel()
        async with app.run_test(size=(140, 60)) as pilot:
            await pilot.pause()
            self.assertEqual(cards[0].region.y, app.query_one("#spacing-history").content_region.y)
            for before, after in zip(cards, cards[1:]):
                self.assertEqual(after.region.y - before.region.bottom, 1)

    async def test_notebook_errors_have_red_bold_headers_red_bands_and_normal_bodies(self):
        from textual.color import Color
        from exegesis_textual.services.notebook_state import decode, encode
        entries = [HistoryStatusEntry("An unexpected failure [literal].", error_title="Request Failed"),
                   HistoryStatusEntry("Local OpenAI Compatible Endpoint request failed. Try again."),
                   HistoryStatusEntry("Operation denied: Confidential context is required."),
                   HistoryStatusEntry(context_overage_message("~3,988 / 1,940 input tokens."))]
        original = deepcopy(entries)
        self.assertEqual(decode(encode(entries)), entries)
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                with VerticalScroll():
                    for entry in entries:
                        yield HistoryMarkdownEntry(entry, context_details_revealed=False)
        app = Panel()
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            red = Color.parse(app.get_css_variables()["error"])
            for card in app.query(HistoryMarkdownEntry):
                frame = card.query_one(".workflow-history-status-content")
                title = card.query_one(".workflow-error-label", Static)
                self.assertEqual(frame.styles.border_left, ("thick", red))
                self.assertTrue(title.styles.text_style.bold)
                self.assertEqual(title.styles.color, red)
                body = list(frame.children)[-1]
                self.assertNotEqual(body.styles.color, red)
                self.assertEqual(body.region.y, title.region.bottom)
                self.assertEqual(frame.content_region.bottom, body.region.bottom)
            self.assertEqual(entries, original)
            self.assertEqual(list(app.query(HistoryMarkdownEntry))[0].query_one(".workflow-error-body", Static).content, entries[0].content)

    async def test_action_failures_and_denials_use_error_chrome_but_cancellation_does_not(self):
        from textual.color import Color
        from exegesis_textual.workflow.workflow_pane import ActionResultCard, HistoryActionResultEntry
        entries = [HistoryActionResultEntry("create_memo", "New memo", status, message, {"keep": "internal"}) for status, message in
                   (("failed", "Could not create the memo."), ("refused", "The operation is not permitted."), ("refused", "Cancelled creating a new memo."), ("completed", "Created memo."))]
        original = deepcopy(entries)
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                for entry in entries:
                    yield ActionResultCard(entry)
                for text in ("The request was interrupted before completion.", "Saved view suggestion locally. Nothing was uploaded."):
                    yield HistoryMarkdownEntry(HistoryStatusEntry(text))
        app = Panel()
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause()
            for index, card in enumerate(app.query(ActionResultCard)):
                self.assertEqual(card.has_class("workflow-notebook-error"), index < 2)
                if index < 2:
                    self.assertEqual(card.styles.border_left, ("thick", Color.parse(app.get_css_variables()["error"])))
                    self.assertEqual(str(card.query_one(".workflow-card-title", Static).content), "Operation Failed" if index == 0 else "Operation Denied")
                    self.assertEqual(str(card.query_one(".workflow-card-body", Static).content), entries[index].message)
            self.assertEqual(entries, original)
            for card in app.query(HistoryMarkdownEntry):
                self.assertFalse(list(card.query(".workflow-error-label")))
                self.assertNotEqual(card.query_one(".workflow-history-status-content").styles.border_left[1], Color.parse(app.get_css_variables()["error"]))

    async def test_inline_name_validation_uses_error_header_and_clears_on_edit(self):
        from exegesis_textual.workflow.workflow_pane import ActionRequestCard, HistoryActionRequestEntry
        from textual.widgets import Input
        entry = HistoryActionRequestEntry("rename_project", "Rename project", "Choose another name.",
            options=({"label": "Rename", "payload": {"duplicate_action": "rename"}},), input_name="duplicate_name")
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                yield ActionRequestCard(entry)
        app = Panel()
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.pause()
            await pilot.click("#action-request-option-0")
            await pilot.pause()
            body = app.query_one(".workflow-card-body", Static)
            self.assertTrue(body.has_class("workflow-notebook-error"))
            self.assertEqual(body.content.plain, "Invalid Name\nEnter an alternate project name.")
            self.assertEqual(body.content.spans[0].start, 0)
            self.assertEqual(body.content.spans[0].end, len("Invalid Name"))
            await pilot.click(app.query_one(Input))
            await pilot.press("A")
            await pilot.pause()
            self.assertFalse(body.has_class("workflow-notebook-error"))
            self.assertEqual(body.content.plain, entry.message)

    async def test_expanded_markdown_has_no_terminal_margin_and_preserves_raw_source(self):
        for text in ("First paragraph.\n\nLast paragraph.", "- First\n- Last", "- First\n  - Nested last", "> Quoted text.", "> > Nested quote.", "# Last heading", "| A |\n|---|\n| B |", "```text\nFirst\n\nLast\n\n\n```"):
            with self.subTest(text=text):
                raw = text + "\n\n\t \n"
                entry = HistoryReasoningEntry(raw, revealed=True)
                class Panel(App):
                    CSS = SHELL_CSS
                    def compose(self):
                        with VerticalScroll():
                            yield ReasoningTraceHistoryCard(entry)
                app = Panel()
                async with app.run_test(size=(120, 45)) as pilot:
                    await pilot.pause()
                    card = app.query_one(ReasoningTraceHistoryCard)
                    markdown = card.query_one(".workflow-history-message")
                    last = list(markdown.children)[-1]
                    self.assertEqual(last.styles.margin.bottom, 0)
                    self.assertEqual(markdown.content_region.bottom, last.region.bottom)
                    self.assertEqual(card.query_one(".workflow-history-status-content").content_region.bottom, markdown.region.bottom)
                    for block in markdown.query("MarkdownBlock:last-child"):
                        self.assertEqual(block.styles.margin.bottom, 0)
                    self.assertEqual(markdown.source, raw)
                    self.assertEqual(entry.content, raw)
                    if text.startswith("First paragraph"):
                        self.assertEqual(list(markdown.children)[0].styles.margin.bottom, 1)
                    if text.startswith("```text"):
                        code = last.query_one("#code-content")
                        self.assertEqual(code.styles.padding.bottom, 0)
                        self.assertEqual(code.visual.plain, "First\n\nLast")
                        self.assertEqual(last.source, text + "\n")

    async def test_static_views_trim_only_visual_tail_for_plain_markup_and_rich_updates(self):
        raw_values = ("First\n\nLast\n\n", "[b]First\n\nLast\n\n[/b]", Text("First\n\nLast\n\n", style="bold"))
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                for value in raw_values:
                    yield CardStatic(value)
        app = Panel()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            for widget, raw in zip(app.query(CardStatic), raw_values):
                self.assertEqual(widget.visual.plain, "First\n\nLast")
                self.assertIs(widget.content, raw)
                if isinstance(raw, Text):
                    self.assertEqual(raw.plain, "First\n\nLast\n\n")
                widget.update("Updated\n\n")
                self.assertEqual(widget.visual.plain, "Updated")
                self.assertEqual(widget.content, "Updated\n\n")
                widget.content = Text("Final\n\n", style="blue")
                self.assertEqual(widget.visual.plain, "Final")
                self.assertEqual(widget.content.plain, "Final\n\n")

    async def test_shared_readonly_primitives_cover_modals_inspector_history_and_preview(self):
        from exegesis_textual.cards.promotion_preview import Markdown as PreviewMarkdown, PrimitiveBlocks, Static as PreviewStatic
        from exegesis_textual.layout.history_view import HistoryMarkdown
        from exegesis_textual.layout.trust_modals import Markdown as ModalMarkdown, Static as ModalStatic
        from exegesis_textual.panes.inspector_pane import Markdown as InspectorMarkdown, Static as InspectorStatic
        from exegesis_textual.widgets.presentation import ViewMarkdown
        self.assertTrue(all(cls is CardStatic for cls in (PreviewStatic, ModalStatic, InspectorStatic)))
        self.assertTrue(all(cls is ViewMarkdown for cls in (PreviewMarkdown, ModalMarkdown, InspectorMarkdown)))
        self.assertTrue(issubclass(HistoryMarkdown, ViewMarkdown))
        blocks = [{"type": "MarkdownBlock", "markdown": "First\n\nLast\n\n"}, {"type": "CodeBlock", "language": "text", "code": "Code\n\n"}]
        original = deepcopy(blocks)
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                yield PrimitiveBlocks(blocks)
        app = Panel()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(app.query_one(PreviewStatic).visual.plain, "Code")
            self.assertEqual(app.query_one(ViewMarkdown).source, blocks[0]["markdown"])
            self.assertEqual(blocks, original)

    async def test_plain_and_markdown_modals_keep_control_gap_without_terminal_spacer(self):
        from exegesis_textual.layout.trust_modals import ChoiceModal, ProjectUnlockModal
        from exegesis_textual.widgets.presentation import ViewMarkdown
        for kind in ("plain", "markdown", "unlock", "protect"):
            with self.subTest(kind=kind):
                class Panel(App):
                    CSS = SHELL_CSS
                    def on_mount(self):
                        modal = ProjectUnlockModal(creating=kind == "protect") if kind in {"unlock", "protect"} else ChoiceModal("Test view", "First\n\nLast\n\n", (("close", "Close"),), markdown=kind == "markdown")
                        self.push_screen(modal)
                app = Panel()
                async with app.run_test(size=(120, 45)) as pilot:
                    await pilot.pause()
                    content = app.screen.query_one(".trust-content")
                    actions = app.screen.query_one(".trust-actions")
                    self.assertEqual(actions.region.y - content.region.bottom, 1)
                    if kind == "markdown":
                        self.assertEqual(app.screen.query_one(ViewMarkdown).source, "First\n\nLast\n\n")
                    elif kind == "plain":
                        self.assertEqual(app.screen.query_one("#trust-message").content, "First\n\nLast\n\n")

    async def test_collapsed_summaries_omit_trailing_blank_rows_without_trimming_records(self):
        for suffix in ("\n", "\n\n", "\n\n\t \n"):
            with self.subTest(suffix=repr(suffix)):
                raw = context_overage_message("~3,988 / 1,940 input tokens.") + suffix
                status = HistoryStatusEntry(raw)
                thought = HistoryReasoningEntry("Preserved trace content." + suffix)
                class Panel(App):
                    CSS = SHELL_CSS
                    def compose(self):
                        with VerticalScroll(classes="workflow-history"):
                            yield HistoryMarkdownEntry(status, context_details_revealed=False)
                            yield ReasoningTraceHistoryCard(thought)
                app = Panel()
                async with app.run_test(size=(140, 40)) as pilot:
                    await pilot.pause()
                    card, trace = app.query_one(HistoryMarkdownEntry), app.query_one(ReasoningTraceHistoryCard)
                    summary = card.query_one(".workflow-reasoning-summary", Static)
                    self.assertEqual(str(summary.content), "Please remove basket items, use excerpts instead of whole files, or switch to a smaller current document.")
                    for widget in (card, trace):
                        frame = widget.query_one(".workflow-history-status-content")
                        last = list(widget.query(".workflow-reasoning-summary"))[-1]
                        self.assertEqual(frame.content_region.bottom, last.region.bottom)
                    self.assertEqual(status.content, raw)
                    self.assertEqual(thought.content, "Preserved trace content." + suffix)
                    await pilot.click(trace.query_one(".workflow-history-label", Static))
                    await pilot.pause()
                    self.assertTrue(thought.revealed)
                    self.assertEqual(trace.query_one(".workflow-history-message").source, thought.content)

    async def test_shared_width_thick_band_and_adjacent_colored_collapsed_titles(self):
        entry = HistoryStatusEntry(context_overage_message("~3,988 / 1,940 input tokens."))
        class Panel(App):
            CSS = SHELL_CSS
            def compose(self):
                with VerticalScroll(classes="workflow-history"):
                    yield HistoryMarkdownEntry(entry, context_details_revealed=False)
                    yield ReasoningTraceHistoryCard(HistoryReasoningEntry("A supplied trace."))
                    yield PromotionSuggestionCard(HistoryPromotionEntry("geometry-view", {}))
        app = Panel()
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            context = app.query_one(HistoryMarkdownEntry)
            reasoning = app.query_one(ReasoningTraceHistoryCard)
            suggestion = app.query_one(PromotionSuggestionCard)
            frames = [widget.query_one(".workflow-history-status-content") for widget in (context, reasoning, suggestion)]
            for frame in frames[1:]:
                self.assertEqual((frame.region.x, frame.region.width), (frames[0].region.x, frames[0].region.width))
                self.assertEqual(frame.styles.padding, frames[0].styles.padding)
                self.assertEqual(frame.styles.margin, frames[0].styles.margin)
                self.assertEqual(frame.styles.background, frames[0].styles.background)
            self.assertTrue(all(frame.styles.border_left[0] == "thick" for frame in frames))
            titles = [widget.query_one(".workflow-history-label", Static) for widget in (context, reasoning, suggestion)]
            self.assertTrue(all(title.styles.text_style.bold for title in titles))
            self.assertNotEqual(titles[0].styles.color, titles[2].styles.color)
            self.assertNotEqual(titles[0].styles.color, titles[1].styles.color)
            self.assertNotEqual(frames[0].styles.border_left, frames[2].styles.border_left)
            self.assertNotEqual(frames[0].styles.border_left[1], frames[1].styles.border_left[1])
            for widget, title in zip((context, reasoning, suggestion), titles):
                summary = widget.query_one(".workflow-reasoning-summary", Static)
                self.assertEqual(summary.region.y, title.region.bottom)
            self.assertEqual(str(context.query_one(".workflow-reasoning-summary", Static).content), entry.content.rsplit("\n\n", 1)[-1])

    async def test_historical_refusal_collapses_and_view_toggles_preserve_records(self):
        class Panel(WorkflowTestApp):
            CSS = SHELL_CSS
        app = Panel(FakeBackend(configured=True))
        async with app.run_test(size=(140, 45)) as pilot:
            workflow = app.query_one(WorkflowPane)
            entry = HistoryStatusEntry(context_overage_message("~3,988 / 1,940 input tokens."))
            chat = workflow.active_chat
            chat.history_entries = [HistoryTextEntry("user", "First request"), entry]
            workflow._render_chat(chat.slug)
            await pilot.pause()
            card = next(w for w in workflow.query(HistoryMarkdownEntry) if w.source_entry is entry)
            self.assertTrue(card.context_details_revealed)
            self.assertEqual(card.query_one(".workflow-history-status-content", Static).content.plain, entry.content)
            chat.history_entries.append(HistoryTextEntry("user", "Later request"))
            workflow._render_chat(chat.slug)
            await pilot.pause()
            card = next(w for w in workflow.query(HistoryMarkdownEntry) if w.source_entry is entry)
            self.assertFalse(card.context_details_revealed)
            before = deepcopy(workflow.project_snapshot())
            with patch.object(app._backend, "stream_reply", side_effect=AssertionError("View toggles must not call a model")) as model:
                title = card.query_one(".workflow-history-label", Static)
                title.scroll_visible(animate=False)
                await pilot.pause()
                self.assertTrue(title.visible and title.region.height == 1)
                await pilot.click(title, offset=(1, 0))
                await pilot.pause()
                self.assertTrue(card.context_details_revealed)
                self.assertEqual(card.query_one(".workflow-history-status-content", Static).content.plain, entry.content)
                await pilot.press("enter")
                await pilot.pause()
                self.assertFalse(card.context_details_revealed)
                await pilot.press("space")
                await pilot.pause()
                self.assertTrue(card.context_details_revealed)
                workflow._render_chat(chat.slug)
                await pilot.pause()
                card = next(w for w in workflow.query(HistoryMarkdownEntry) if w.source_entry is entry)
                self.assertTrue(card.context_details_revealed)
                self.assertEqual(workflow.project_snapshot(), before)
                model.assert_not_called()
            await workflow.reset_for_project(before)
            await pilot.pause()
            self.assertTrue(all(not states for states in workflow._context_refusal_view_overrides.values()))
            restored = next(w for w in workflow.query(HistoryMarkdownEntry) if isinstance(w.source_entry, HistoryStatusEntry))
            self.assertFalse(restored.context_details_revealed)
            self.assertEqual(restored.source_entry.content, entry.content)
