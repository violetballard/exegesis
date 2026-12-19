import unittest

from exegesis_textual.actions.registry import ToolCallRequest
from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.workflow import intent_coercion
from exegesis_textual.workflow.mistral_chat import MistralChatBackend, ShellChatContext
from exegesis_textual.workflow.workflow_pane import WorkflowPane


DOCUMENT = (
    "# Paper\n\n"
    "## **Findings:**\n\n"
    "Body line one.\n"
    "#hashtag is prose, not a heading.\n"
    "Body line two.\n\n"
    "## Results & Discussion\n\n"
    "Discussion body.\n"
)


class MarkdownSectionHelperTests(unittest.TestCase):
    def test_notebook_and_shell_dispatch_resolve_the_same_section(self) -> None:
        for heading in ("Findings", "findings:", "Results & Discussion", "Results Discussion", "Paper", "Missing"):
            with self.subTest(heading=heading):
                expected = intent_coercion.document_section_body_range(DOCUMENT, heading)
                self.assertEqual(QualShellApp._document_section_body_range(DOCUMENT, heading), expected)
                self.assertEqual(WorkflowPane._document_section_body_range(DOCUMENT, heading), expected)

    def test_prose_starting_with_a_hash_does_not_end_a_section(self) -> None:
        start, end = QualShellApp._document_section_body_range(DOCUMENT, "Findings")
        self.assertIn("#hashtag is prose", DOCUMENT[start:end])
        self.assertIn("Body line two.", DOCUMENT[start:end])
        self.assertNotIn("Discussion body.", DOCUMENT[start:end])

    def test_provider_section_list_uses_the_shared_heading_parser(self) -> None:
        headings = intent_coercion.document_headings(DOCUMENT)
        self.assertEqual(headings, ("Paper", "Findings", "Results & Discussion"))
        context = ShellChatContext("Project", "Paper", "draft", DOCUMENT, "online", "")
        prompt = MistralChatBackend._build_messages(MistralChatBackend.__new__(MistralChatBackend), "Base", [], context, "chat")[1]["content"]
        self.assertIn("Available document sections:\n- Paper\n- Findings\n- Results & Discussion\n", prompt)


NON_LATIN_DOCUMENT = (
    "# Введение\n\n"
    "Вводный текст.\n\n"
    "## Глава 1\n\n"
    "Текст главы.\n\n"
    "## Раздел 1\n\n"
    "Текст раздела.\n\n"
    "## 引言\n\n"
    "中文正文。\n\n"
    "## R\u00e9sum\u00e9\n\n"
    "Accented body.\n\n"
    "## \U0001f52c\n\n"
    "Symbol body.\n"
)


class NonLatinHeadingTests(unittest.TestCase):
    def _section(self, document: str, heading: str) -> str | None:
        expected = intent_coercion.document_section_body_range(document, heading)
        self.assertEqual(QualShellApp._document_section_body_range(document, heading), expected)
        self.assertEqual(WorkflowPane._document_section_body_range(document, heading), expected)
        return None if expected is None else document[expected[0] : expected[1]]

    def test_cyrillic_and_cjk_headings_resolve_to_their_own_sections(self) -> None:
        self.assertIn("Вводный текст.", self._section(NON_LATIN_DOCUMENT, "введение"))
        self.assertIn("中文正文。", self._section(NON_LATIN_DOCUMENT, "引言"))

    def test_headings_sharing_only_digits_do_not_collide(self) -> None:
        chapter = self._section(NON_LATIN_DOCUMENT, "Глава 1")
        part = self._section(NON_LATIN_DOCUMENT, "Раздел 1")
        self.assertIn("Текст главы.", chapter)
        self.assertNotIn("Текст раздела.", chapter)
        self.assertIn("Текст раздела.", part)
        self.assertIsNone(self._section(NON_LATIN_DOCUMENT, "1"))

    def test_decomposed_accents_match_and_symbol_headings_match_exactly(self) -> None:
        self.assertIn("Accented body.", self._section(NON_LATIN_DOCUMENT, "Re\u0301sume\u0301"))
        self.assertIn("Symbol body.", self._section(NON_LATIN_DOCUMENT, "\U0001f52c"))
        self.assertIsNone(self._section(NON_LATIN_DOCUMENT, "\U0001f9ea"))

    def test_punctuation_variants_prefer_the_exact_label_and_refuse_to_guess(self) -> None:
        document = "## Results & Discussion\n\nAmpersand body.\n\n## Results/Discussion\n\nSlash body.\n"
        self.assertIn("Slash body.", self._section(document, "results/discussion"))
        self.assertIn("Ampersand body.", self._section(document, "Results & Discussion"))
        self.assertIsNone(self._section(document, "Results Discussion"))

    def test_draft_heading_inference_keeps_non_latin_headings(self) -> None:
        self.assertEqual(intent_coercion.draft_heading_from_prompt("Напиши главу: Глава 1", NON_LATIN_DOCUMENT), "Глава 1")


class PromptIntentHelperTests(unittest.TestCase):
    def test_draft_heading_prefers_the_longest_named_heading(self) -> None:
        self.assertEqual(intent_coercion.draft_heading_from_prompt("Write the results discussion", DOCUMENT), "Results & Discussion")
        self.assertEqual(intent_coercion.draft_heading_from_prompt("Draft the findings", DOCUMENT), "Findings")
        self.assertIsNone(intent_coercion.draft_heading_from_prompt("Draft a conclusion", DOCUMENT))

    def test_direct_file_commands_parse_without_a_pane(self) -> None:
        self.assertEqual(
            intent_coercion.direct_app_command_from_prompt("Restore the deleted memo Alpha Notes from the trash."),
            intent_coercion.DirectAppCommand("restore_trash_item", {"trash_item": "Alpha Notes"}),
        )
        self.assertIsNone(intent_coercion.direct_app_command_from_prompt("How do I delete a file?"))

    def test_tool_call_coercion_follows_the_latest_prompt(self) -> None:
        call = ToolCallRequest("mistral", "permanently_delete_trash_item", {"trash_item": "Alpha", "_hidden": True})
        coerced = intent_coercion.coerce_tool_call_from_prompt("Restore Alpha from the trash", call)
        self.assertEqual(coerced.action_id, "restore_trash_item")
        self.assertEqual(coerced.arguments, {"trash_item": "Alpha"})

    def test_explicit_verified_occurrence_uses_the_search_card_contract(self) -> None:
        call = ToolCallRequest("local_openai", "open_document", {"document": "literature_note_04.md"})
        for prompt in (
            "Use open_search_result for the verified HAZEL-656 occurrence.",
            "Open the verified occurrence of HAZEL-656.",
            "Open the result and select the verified occurrence.",
        ):
            with self.subTest(prompt=prompt):
                result = intent_coercion.coerce_tool_call_from_prompt(prompt, call)
                self.assertEqual(result.action_id, "open_search_result")
                self.assertEqual(result.arguments, {"document_slug": "literature_note_04.md"})
        self.assertEqual(intent_coercion.coerce_tool_call_from_prompt("Open literature_note_04.md.", call), call)

    def test_explicit_draft_insertion_location_overrides_document_title_and_model_heading(self) -> None:
        prompt = 'Draft another sentence in Paper under the "Findings" heading.'
        call = ToolCallRequest("local_openai", "draft_into_document", {"instruction": "other text", "after_heading": "Paper"})
        result = intent_coercion.coerce_tool_call_from_prompt(prompt, call)
        self.assertEqual(result.arguments, {"instruction": prompt, "insert_after_heading": "Findings"})
        self.assertEqual(intent_coercion.draft_heading_from_prompt(prompt, DOCUMENT), "Findings")
        missing = "Draft in Paper under the Absent Appendix heading."
        self.assertIsNone(intent_coercion.draft_heading_from_prompt(missing, DOCUMENT))
        self.assertEqual(intent_coercion.coerce_tool_call_from_prompt(missing, call).arguments["insert_after_heading"],
                         "Absent Appendix")

    def test_explicit_saved_summary_length_takes_precedence_over_model_guess(self) -> None:
        for length in ("short", "medium", "long"):
            with self.subTest(length=length):
                call = ToolCallRequest("local_openai", "save_summary", {"length": "wrong", "document": "Notes"})
                result = intent_coercion.coerce_tool_call_from_prompt(f"Please save a {length} summary of Notes.", call)
                self.assertEqual(result.arguments, {"length": length, "document": "Notes"})
        call = ToolCallRequest("local_openai", "save_summary", {"length": "medium"})
        self.assertEqual(intent_coercion.coerce_tool_call_from_prompt("Save a summary of Short Notes.", call), call)

    def test_explicit_update_to_an_occupied_project_path_uses_both_asked_for_paths(self) -> None:
        source = "memos/fieldwork/dev3_e4b_renamed_709.md"
        destination = "memos/existing memo.md"
        call = ToolCallRequest("local_openai", "update_selected_project_item", {
            "document": destination, "title": "dev3_e4b_renamed_709.md", "folder": "fieldwork",
            "duplicate_action": "replace", "duplicate_title": "Other.md",
        })
        for prompt in (
            f'Please rename "{source}" to "{destination}".',
            f'Could you move and rename {source} to "{destination}"?',
        ):
            with self.subTest(prompt=prompt):
                result = intent_coercion.coerce_tool_call_from_prompt(prompt, call)
                self.assertEqual(result.arguments, {"document": source, "title": "existing memo.md", "folder": ""})

        prompt = f"Move {source} to memos/review/another.md."
        result = intent_coercion.coerce_tool_call_from_prompt(prompt, call)
        self.assertEqual(result.arguments, {"document": source, "title": "another.md", "folder": "memos/review"})

    def test_proposing_new_prose_infers_draft(self) -> None:
        self.assertTrue(intent_coercion.prompt_requests_active_document_draft("Please propose an abstract for the current draft."))
        self.assertTrue(intent_coercion.prompt_requests_active_document_draft("Could you propose writing an abstract?"))
        self.assertFalse(intent_coercion.prompt_requests_active_document_draft("Please propose a shorter version of the selected paragraph."))

    def test_polite_request_to_write_an_abstract_infers_draft(self) -> None:
        self.assertTrue(intent_coercion.prompt_requests_active_document_draft("I'd like you to write an abstract."))
        self.assertTrue(intent_coercion.prompt_requests_active_document_draft("I would like you to draft the findings."))
        for prompt in (
            "Write the pending edits to disk.",
            "I would like you to write the pending edits to disk.",
            "I'd like you to write a memo.",
            "I'd like you to create a blank draft.",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(intent_coercion.prompt_requests_active_document_draft(prompt))


if __name__ == "__main__":
    unittest.main()
