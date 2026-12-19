from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

from textual.screen import Screen
from textual.app import App
from textual.command import CommandInput, CommandList
from textual.widgets import Button, Input

from exegesis_textual.commands.palette import (
    ExegesisCommandPalette, ExegesisCommandProvider, _bounded_match,
    _PALETTE_DESCRIPTIONS, _palette_command_from_spec, default_palette_commands,
)
from exegesis_textual.actions.registry import AppActionResult, palette_action_specs, get_app_action_spec


class PaletteSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_footer_launched_refused_command_restores_opener_focus(self):
        class FocusApp(App):
            def compose(self):
                yield Input(id="composer")
                yield Button("Palette", id="palette-opener")
            def on_button_pressed(self, event):
                self.push_screen(ExegesisCommandPalette(providers=[ExegesisCommandProvider]))
            async def dispatch_app_action(self, *args, **kwargs):
                self.calls.append((args, kwargs))
                return AppActionResult("refused", "Synthetic focus probe; no project open")
        app = FocusApp()
        app.calls = []
        with patch("exegesis_textual.commands.palette.is_local_developer_mode", return_value=False):
            async with app.run_test(size=(100, 34)) as pilot:
                await pilot.click("#composer")
                self.assertIs(app.focused, app.query_one("#composer"))
                workspace = app.screen
                opener = workspace.query_one("#palette-opener")
                await pilot.click(opener)
                await pilot.pause(0.5)
                self.assertIs(workspace.focused, opener)
                query = app.screen.query_one(CommandInput)
                await pilot.click(query)
                await pilot.press(*"Close chat")
                await pilot.pause(0.5)
                options = app.screen.query_one(CommandList)
                target = next(i for i in range(options.option_count) if options.get_option_at_index(i).hit.text == "Close chat")
                if options.highlighted is None:
                    await pilot.press("down")
                while options.highlighted != target:
                    await pilot.press("down" if options.highlighted < target else "up")
                await pilot.press("enter")
                await pilot.pause(0.5)
                self.assertEqual(app.calls, [(("close_chat",), {"source": "palette"})])
                self.assertIs(app.screen, workspace)
                self.assertIs(app.focused, opener)

    def test_every_palette_command_has_concise_separate_user_copy(self):
        specs = palette_action_specs(include_local_developer=True)
        self.assertEqual(set(_PALETTE_DESCRIPTIONS), {spec.id for spec in specs})
        for spec in specs:
            with self.subTest(command=spec.id):
                command = _palette_command_from_spec(spec)
                self.assertEqual(command.description, _PALETTE_DESCRIPTIONS[spec.id])
                self.assertTrue(command.description.strip())
                self.assertLessEqual(len(command.description), 110)
                self.assertNotIn("\n", command.description)
                self.assertNotIn("_", command.description)
                if "_" in spec.id:
                    self.assertNotIn(spec.id, command.description)
                self.assertEqual(command.action_id, spec.id)
                for name in spec.input_schema.get("properties", {}):
                    if "_" in name:
                        self.assertNotIn(name, command.description)
                internal = replace(spec, description="INTERNAL TOOL GUIDANCE: use hidden_parameter and internal_action.")
                self.assertEqual(_palette_command_from_spec(internal).description, command.description)
                self.assertEqual(internal.as_tool_spec().description, internal.description)

    def test_unknown_command_never_falls_back_to_internal_tool_guidance(self):
        spec = replace(get_app_action_spec("add_document_to_basket"), id="future_action",
                       description="INTERNAL: call secret_parameter before internal_action.")
        self.assertEqual(_palette_command_from_spec(spec).description, "Run the selected command.")

    async def test_search_help_uses_user_copy_without_exposing_tool_names(self):
        provider = ExegesisCommandProvider(Screen())
        with patch("exegesis_textual.commands.palette.is_local_developer_mode", return_value=True):
            for command in default_palette_commands():
                hits = [hit async for hit in provider.search(command.label)]
                hit = next(hit for hit in hits if hit.text == command.label)
                self.assertEqual(hit.help, command.description)
                self.assertNotIn("_", hit.help)
            hits = [hit async for hit in provider.search("Add document")]
            self.assertEqual(next(hit for hit in hits if hit.text == "Add document").help,
                             "Add the whole document to the context basket.")

    async def test_long_summary_query_and_every_prefix_avoid_recursive_matcher(self):
        provider = ExegesisCommandProvider(Screen())
        query = "Save Medium Summary"
        with patch.object(provider, "matcher", side_effect=AssertionError("Recursive matcher is forbidden")):
            for end in range(1, len(query) + 1):
                hits = [hit async for hit in provider.search(query[:end])]
                self.assertIn("Save Medium Summary", [hit.text for hit in hits])
            self.assertEqual(max(hits, key=lambda hit: hit.score).text, "Save Medium Summary")
            self.assertEqual(max(hits, key=lambda hit: hit.score).match_display.plain,
                             "Inspector > Save Medium Summary [ctrl+shift+2]")

    async def test_discovery_has_categories_and_keeps_command_identity(self):
        hits = [hit async for hit in ExegesisCommandProvider(Screen()).discover()]
        transcript = next(hit for hit in hits if hit.text == "Save transcript")
        self.assertEqual(transcript.category, "Notebook")
        self.assertEqual(transcript.display, "Save transcript [ctrl+shift+x]")
        self.assertIsNone(transcript.help)
        self.assertEqual(next(hit for hit in hits if hit.text == "Model Settings").category, "Settings")

    async def test_only_real_shortcuts_are_displayed_in_discovery_and_search(self):
        provider = ExegesisCommandProvider(Screen())
        with patch("exegesis_textual.commands.palette.is_local_developer_mode", return_value=True):
            discovered = {hit.text: hit async for hit in provider.discover()}
            for spec in palette_action_specs(include_local_developer=True):
                with self.subTest(command=spec.id):
                    command = _palette_command_from_spec(spec)
                    suffix = f" [{spec.shortcut}]" if spec.shortcut else ""
                    self.assertEqual(discovered[spec.label].display, f"{spec.label}{suffix}")
                    hits = [hit async for hit in provider.search(spec.label)]
                    hit = next(hit for hit in hits if hit.text == spec.label)
                    self.assertEqual(hit.match_display.plain, f"{command.category} > {spec.label}{suffix}")
                    self.assertNotIn("[palette]", hit.match_display.plain)

    async def test_real_palette_groups_discovery_skips_headers_and_flattens_search(self):
        app = App()
        with patch("exegesis_textual.commands.palette.is_local_developer_mode", return_value=False):
            async with app.run_test(size=(100, 34)) as pilot:
                palette = ExegesisCommandPalette(providers=[ExegesisCommandProvider])
                await app.push_screen(palette)
                await pilot.pause(0.5)
                options = palette.query_one(CommandList)
                headings = [options.get_option_at_index(i).hit.text for i in range(options.option_count)
                            if options.get_option_at_index(i).disabled]
                self.assertEqual(headings, ["Project", "Document", "Basket", "Notebook", "Inspector", "Navigation", "Settings", "Application"])
                self.assertTrue(all("[palette]" not in str(options.get_option_at_index(i).hit.display)
                                    for i in range(options.option_count)))
                self.assertFalse(options.get_option_at_index(options.highlighted).disabled)
                for index in range(1, options.option_count):
                    if options.get_option_at_index(index).disabled:
                        options.highlighted = index - 1
                        await pilot.press("down")
                        self.assertGreater(options.highlighted, index)
                        self.assertFalse(options.get_option_at_index(options.highlighted).disabled)
                await pilot.press("ctrl+end", "up", "down", "home")
                self.assertFalse(options.get_option_at_index(options.highlighted).disabled)
                palette.query_one(CommandInput).insert_text_at_cursor("Save transcript")
                await pilot.pause(0.5)
                self.assertTrue(options.option_count)
                self.assertTrue(all(not options.get_option_at_index(i).disabled for i in range(options.option_count)))
                first = options.get_option_at_index(0)
                self.assertEqual(first.hit.text, "Save transcript")
                self.assertEqual(first.hit.match_display.plain, "Notebook > Save transcript [ctrl+shift+x]")
                palette.query_one(CommandInput).value = ""
                await pilot.pause(0.5)
                self.assertTrue(options.get_option_at_index(0).disabled)
                await pilot.press("escape")
                self.assertEqual(len(app.screen_stack), 1)

    async def test_shortcut_identifier_description_and_fuzzy_label_remain_searchable(self):
        provider = ExegesisCommandProvider(Screen())
        for query in ("ctrl+shift+2", "save_medium_summary", "roughly 500", "svmdsumm"):
            with self.subTest(query=query):
                hits = [hit async for hit in provider.search(query)]
                self.assertIn("Save Medium Summary", [hit.text for hit in hits])

    async def test_blank_and_unmatched_queries_return_no_hits(self):
        provider = ExegesisCommandProvider(Screen())
        for query in ("", "  ", "zzzzzzzzzzzzzzzzzzzz"):
            self.assertEqual([hit async for hit in provider.search(query)], [])

    def test_repeated_character_input_does_not_enumerate_matches(self):
        score, offsets = _bounded_match("a" * 256, "a" * 512)
        self.assertGreater(score, 0)
        self.assertEqual(offsets, tuple(range(256)))

    def test_casefold_expansion_maps_highlights_back_to_original_characters(self):
        score, offsets = _bounded_match("STRASSE", "Straße")
        self.assertGreater(score, 0)
        self.assertEqual(offsets, tuple(range(6)))
        self.assertEqual(_bounded_match("missing", "Straße"), (0.0, ()))


if __name__ == "__main__":
    unittest.main()
