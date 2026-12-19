from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.widgets import Footer, OptionList, Static

from exegesis_textual.layout.modals import (
    IMPORT_BROWSER_OPTIONS_ID,
    ImportMarkdownModal,
)
from exegesis_textual.services.imports import (
    browseable_import_entries,
    importable_markdown_files_in_folder,
    is_safe_external_link,
    is_safe_markdown_import_source,
    is_markdown_file,
)
from exegesis_textual.panes.project_pane import ProjectBrowserTree


class ImportModalTests(unittest.TestCase):
    def test_selection_and_marking_do_not_follow_retargeted_parent(self) -> None:
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            selected, outside = root / "selected", root / "outside"
            selected.mkdir()
            outside.mkdir()
            (selected / "source.md").touch()
            (outside / "source.md").touch()
            modal = ImportMarkdownModal(start_dir=selected)
            modal._entry_map = {"stale": selected / "source.md"}
            modal.dismiss, modal._refresh_entries, modal._refresh_option_label = Mock(), Mock(), Mock()
            selected.rename(root / "held")
            selected.symlink_to(outside)
            self.assertFalse(modal.select_option_id("stale"))
            self.assertFalse(modal.toggle_option_id("stale", include_highlighted=False))
            modal._mark_option_id("stale")
            self.assertFalse(modal._selected_paths)
            modal.dismiss.assert_not_called()
            modal._refresh_option_label.assert_not_called()

    def test_picker_normalizes_platform_alias_before_selected_source_validation(self) -> None:
        from exegesis_textual.services.imports import import_source_path_error
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "source.md").touch()
            modal = ImportMarkdownModal(start_dir=root)
            self.assertEqual(modal._current_dir, root.resolve())
            self.assertIsNone(import_source_path_error(modal._current_dir / "source.md"))

    def test_stale_picker_link_cannot_be_opened_or_imported(self) -> None:
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "outside.md").touch()
            (root / "outside-folder").mkdir()
            for name, target in (("linked.md", root / "outside.md"), ("linked-folder", root / "outside-folder")):
                (root / name).symlink_to(target)
                modal = ImportMarkdownModal(start_dir=root)
                modal._entry_map = {"stale": root / name}
                modal.dismiss, modal._refresh_entries = Mock(), Mock()
                with self.subTest(name=name):
                    self.assertFalse(modal.select_option_id("stale"))
                    self.assertEqual(modal._current_dir, root)
                    modal.dismiss.assert_not_called()
                    modal._refresh_entries.assert_called_once_with()

    def test_batch_source_boundary_requires_root_and_rejects_outside_and_parent_links(self) -> None:
        from exegesis_textual.services.imports import import_source_path_error
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / "selected"
            root.mkdir()
            nested = root / "nested"
            nested.mkdir()
            (root / "alias").symlink_to(nested)
            outside = root.parent / "outside.md"
            for mode in ("folder_flat", "folder_tree"):
                for source, boundary in ((outside, root), (root / ".." / "outside.md", root),
                        (root / "alias" / "note.md", root), (root / "note.md", None)):
                    with self.subTest(mode=mode, source=source):
                        self.assertIsNotNone(import_source_path_error(source, mode=mode, source_root=boundary))
                self.assertIsNone(import_source_path_error(nested / "note.md", mode=mode, source_root=root))
            self.assertIsNone(import_source_path_error(outside))

    def test_import_picker_and_collector_exclude_linked_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / "selected"
            root.mkdir()
            outside = root.parent / "outside"
            outside.mkdir()
            (root / "real.md").write_text("# Real\n", encoding="utf-8")
            (outside / "other.md").write_text("# Outside\n", encoding="utf-8")
            for name, target in (("linked.md", outside / "other.md"), ("inside.md", root / "real.md"),
                    ("linked-folder", outside), ("broken.md", outside / "missing.md")):
                (root / name).symlink_to(target)
            self.assertEqual([p.name for p in browseable_import_entries(root)], ["real.md"])
            self.assertEqual(importable_markdown_files_in_folder(root), [root / "real.md"])
            self.assertFalse(is_safe_markdown_import_source(root / "linked.md"))
            self.assertEqual(importable_markdown_files_in_folder(root / "linked-folder"), [])

    def test_is_markdown_file_accepts_markdown_extensions_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            markdown = root / "draft.md"
            other = root / "notes.txt"
            markdown.write_text("# Draft\n", encoding="utf-8")
            other.write_text("notes\n", encoding="utf-8")
            self.assertTrue(is_markdown_file(markdown))
            self.assertFalse(is_markdown_file(other))

    def test_browseable_import_entries_shows_markdown_files_first_then_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "docs").mkdir()
            (root / "alpha.md").write_text("# Alpha\n", encoding="utf-8")
            (root / "draft.md").write_text("# Draft\n", encoding="utf-8")
            (root / "notes.txt").write_text("notes\n", encoding="utf-8")
            (root / ".hidden.md").write_text("# Hidden\n", encoding="utf-8")
            names = [entry.name for entry in browseable_import_entries(root)]
            self.assertEqual(names, ["alpha.md", "draft.md", "docs"])
            self.assertNotIn("notes.txt", names)
            self.assertNotIn(".hidden.md", names)

    def test_browseable_import_entries_filters_by_current_directory_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "fieldnotes").mkdir()
            (root / "field_memo.md").write_text("# Field\n", encoding="utf-8")
            (root / "draft.md").write_text("# Draft\n", encoding="utf-8")

            names = [entry.name for entry in browseable_import_entries(root, "field")]

            self.assertEqual(names, ["field_memo.md", "fieldnotes"])

    def test_importable_markdown_files_in_folder_recurses_without_hidden_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            nested = root / "nested"
            nested.mkdir()
            hidden = root / ".hidden"
            hidden.mkdir()
            (root / "root.md").write_text("# Root\n", encoding="utf-8")
            (nested / "nested.md").write_text("# Nested\n", encoding="utf-8")
            (hidden / "secret.md").write_text("# Secret\n", encoding="utf-8")
            (root / "notes.txt").write_text("notes\n", encoding="utf-8")

            names = [path.relative_to(root).as_posix() for path in importable_markdown_files_in_folder(root)]

            self.assertEqual(names, ["nested/nested.md", "root.md"])

    def test_safe_markdown_import_source_rejects_hidden_files_and_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            visible = root / "visible.md"
            hidden_file = root / ".hidden.md"
            hidden_dir = root / ".hidden"
            hidden_dir.mkdir()
            hidden_nested = hidden_dir / "nested.md"
            visible.write_text("# Visible\n", encoding="utf-8")
            hidden_file.write_text("# Hidden\n", encoding="utf-8")
            hidden_nested.write_text("# Hidden nested\n", encoding="utf-8")

            self.assertTrue(is_safe_markdown_import_source(visible))
            self.assertFalse(is_safe_markdown_import_source(hidden_file))
            self.assertFalse(is_safe_markdown_import_source(hidden_nested))

    def test_safe_external_link_allows_only_web_and_local_file_urls(self) -> None:
        self.assertTrue(is_safe_external_link("https://example.com/source.pdf"))
        self.assertTrue(is_safe_external_link("http://example.com/source.pdf"))
        self.assertTrue(is_safe_external_link("file:///tmp/source.pdf"))
        self.assertFalse(is_safe_external_link("javascript:alert(1)"))
        self.assertFalse(is_safe_external_link("exegesis://settings/secret"))
        self.assertFalse(is_safe_external_link("file://evil.example/tmp/source.pdf"))


class ImportModalInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_batch_rows_colors_and_decision_wiring(self) -> None:
        from exegesis_textual.layout.modals import DuplicateDocumentModal
        from exegesis_textual.layout.styles import SHELL_CSS
        from textual.widgets import Button

        class TestApp(App[None]):
            CSS = SHELL_CSS

        choices = [("duplicate-replace", ("replace", None)), ("duplicate-replace-all", ("replace_all", None)),
            ("duplicate-rename", ("rename", "alpha_copy.md")), ("duplicate-cancel", ("skip", None)),
            ("duplicate-skip-all-import", ("skip_all", None)), ("duplicate-cancel-import", ("cancel_import", None)), ("escape", ("cancel_import", None))]
        for control, expected in choices:
            with self.subTest(control=control):
                results, app = [], TestApp()
                async with app.run_test(size=(120, 50)) as pilot:
                    modal = DuplicateDocumentModal("alpha.md", "literature/alpha.md", cancel_label="Skip", cancel_result=("skip", None),
                        replace_all_label="Replace all", replace_all_result=("replace_all", None), skip_all_label="Skip all", skip_all_result=("skip_all", None),
                        cancel_import_label="Cancel", cancel_import_result=("cancel_import", None),
                        progress_summary="[b]Conflicts:[/b] 1 of 3 resolved\n[b]Skipped:[/b] 1 | [b]Renamed:[/b] 0")
                    await app.push_screen(modal, results.append)
                    await pilot.pause()
                    self.assertIn("Conflicts: 1 of 3 resolved", str(modal.query_one("#duplicate-document-details", Static).render()))
                    first = list(modal.query_one(".duplicate-modal-actions").query(Button))
                    second = list(modal.query_one(".duplicate-modal-cancel-actions").query(Button))
                    self.assertEqual([b.id for b in first], ["duplicate-replace", "duplicate-replace-all", "duplicate-rename"])
                    self.assertEqual([b.id for b in second], ["duplicate-cancel", "duplicate-skip-all-import", "duplicate-cancel-import"])
                    self.assertEqual([b.variant for b in first], ["warning", "warning", "warning"])
                    self.assertEqual([b.variant for b in second], ["default", "default", "default"])
                    self.assertEqual(len({b.region.y for b in first}), 1)
                    self.assertEqual(len({b.region.y for b in second}), 1)
                    self.assertEqual(second[0].region.y - first[0].region.bottom, 1)
                    self.assertEqual([b.region.x for b in second], sorted(b.region.x for b in second))
                    self.assertEqual([(b.region.x, b.region.width, b.region.height) for b in first],
                        [(b.region.x, b.region.width, b.region.height) for b in second])
                    self.assertEqual([b.region.width for b in first + second], [18] * 6)
                    self.assertEqual([b.region.height for b in first + second], [3] * 6)
                    self.assertEqual([row[i + 1].region.x - row[i].region.right for row in (first, second) for i in range(2)], [1] * 4)
                    self.assertEqual(results, [])
                    if control == "duplicate-rename":
                        modal.query_one("#duplicate-rename-input").value = "alpha_copy.md"
                    if control == "escape":
                        await pilot.press("escape")
                    else:
                        self.assertTrue(await pilot.click("#" + control))
                    await pilot.pause()
                    self.assertEqual(results, [expected])

    async def test_duplicate_single_file_keeps_cancel_with_actions(self) -> None:
        from exegesis_textual.layout.modals import DuplicateDocumentModal
        from exegesis_textual.layout.styles import SHELL_CSS
        from textual.widgets import Button

        class TestApp(App[None]):
            CSS = SHELL_CSS

        for control, expected in (("duplicate-replace", ("replace", None)), ("duplicate-rename", ("rename", "alpha_copy.md")), ("duplicate-cancel", None), ("escape", None)):
            with self.subTest(control=control):
                results, app = [], TestApp()
                async with app.run_test(size=(120, 50)) as pilot:
                    modal = DuplicateDocumentModal("alpha.md", "literature/alpha.md")
                    await app.push_screen(modal, results.append)
                    await pilot.pause()
                    first = list(modal.query_one(".duplicate-modal-actions").query(Button))
                    self.assertEqual([b.id for b in first], ["duplicate-replace", "duplicate-rename", "duplicate-cancel"])
                    self.assertEqual([b.variant for b in first], ["warning", "warning", "default"])
                    self.assertEqual([b.region.width for b in first], [18] * 3)
                    self.assertEqual([first[i + 1].region.x - first[i].region.right for i in range(2)], [1] * 2)
                    self.assertFalse(list(modal.query(".duplicate-modal-cancel-actions")))
                    self.assertEqual(results, [])
                    if control == "duplicate-rename":
                        modal.query_one("#duplicate-rename-input").value = "alpha_copy.md"
                    if control == "escape":
                        await pilot.press("escape")
                    else:
                        await pilot.click("#" + control)
                    await pilot.pause()
                    self.assertEqual(results, [expected])

    async def test_duplicate_rename_rejects_invalid_names_and_trims_valid_name_on_button_and_enter(self) -> None:
        from exegesis_textual.layout.modals import DuplicateDocumentModal
        from exegesis_textual.layout.styles import SHELL_CSS
        from unittest.mock import Mock

        class TestApp(App[None]):
            CSS = SHELL_CSS

        invalid_names = ("", "   ", "\u2003\t", ".", "..", "../escape.md", "folder\\name.md", "bad?.md", "bad\x00.md", "bad\nname.md", "CON.md", "___", "alpha.md", "beta.md", "beta", "x" * 253)
        for route in ("button", "enter"):
            results, app = [], TestApp()
            validator = Mock(side_effect=lambda name: "A file with that name already exists. Choose a different name." if name in {"alpha.md", "beta.md", "beta"} else None)
            async with app.run_test(size=(120, 50)) as pilot:
                modal = DuplicateDocumentModal("alpha.md", "literature/alpha.md", validate_name=validator)
                await app.push_screen(modal, results.append)
                field = modal.query_one("#duplicate-rename-input")
                for value in invalid_names:
                    with self.subTest(route=route, value=value):
                        field.value = value
                        field.focus()
                        await pilot.pause()
                        if route == "enter":
                            await pilot.press("enter")
                        else:
                            await pilot.click("#duplicate-rename")
                        await pilot.pause()
                        self.assertIs(app.screen, modal)
                        self.assertIs(app.focused, field)
                        self.assertEqual(results, [])
                        self.assertTrue(modal._rename_error)
                        details = modal._details_text()
                        self.assertIn(modal._rename_error, str(modal.query_one("#duplicate-document-details", Static).render()))
                        self.assertTrue(any(str(span.style) == "red" and modal._rename_error in details.plain[span.start:span.end] for span in details.spans))
                with self.subTest(route=route, value="trimmed-valid"):
                    field.value = " \talpha_copy.md\u2003 "
                    field.focus()
                    await pilot.pause()
                    self.assertIsNone(modal._rename_error)
                    if route == "enter":
                        await pilot.press("enter")
                    else:
                        await pilot.click("#duplicate-rename")
                    await pilot.pause()
                    self.assertEqual(results, [("rename", "alpha_copy.md")])
                    self.assertEqual(validator.call_args.args, ("alpha_copy.md",))

    async def test_enter_activates_marked_files_or_highlight_without_changing_space(self) -> None:
        class TestApp(App[None]):
            CSS = """
            #import-browser-modal { width: 90; height: auto; }
            #import-browser-options { height: 8; }
            .project-modal-actions { height: 3; }
            """

        for scenario in ("highlight", "one-marked", "two-marked", "mouse-marked", "mouse-single", "empty", "folder", "button"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir).resolve()
                alpha, beta, child = root / "alpha.md", root / "beta.md", root / "child"
                alpha.write_text("Synthetic alpha", encoding="utf-8")
                beta.write_text("Synthetic beta", encoding="utf-8")
                child.mkdir()
                results = []
                app = TestApp()
                async with app.run_test(size=(100, 50)) as pilot:
                    modal = ImportMarkdownModal(root)
                    await app.push_screen(modal, results.append)
                    await pilot.pause()
                    options = modal.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
                    if scenario in {"mouse-marked", "mouse-single"}:
                        await pilot.click(options, offset=(2, 2))
                        if scenario == "mouse-marked":
                            await pilot.click(options, offset=(2, 3), shift=True)
                    elif scenario == "folder":
                        await pilot.press("down", "down", "down", "down")
                    elif scenario != "empty":
                        await pilot.press("down", "down")
                        if scenario in {"one-marked", "two-marked", "button"}:
                            await pilot.press("space", "down")
                            self.assertIs(app.screen, modal)
                            self.assertEqual(results, [])
                            self.assertEqual(modal._selected_paths, {alpha})
                            if scenario in {"two-marked", "button"}:
                                await pilot.press("space")
                    await pilot.pause()
                    if scenario == "button":
                        await pilot.click("#import-browser-import-selected")
                    else:
                        await pilot.press("enter")
                    await pilot.pause()
                    if scenario in {"empty", "folder"}:
                        self.assertIs(app.screen, modal)
                        self.assertEqual(results, [])
                        self.assertEqual(modal._current_dir, child if scenario == "folder" else root)
                    elif scenario in {"one-marked", "two-marked", "mouse-marked", "button"}:
                        paths = (str(alpha),) if scenario == "one-marked" else (str(alpha), str(beta))
                        self.assertEqual(results, [(paths, "Memos", "selected", None)])
                        self.assertIsNot(app.screen, modal)
                    else:
                        self.assertEqual(results, [(str(alpha), "Memos")])
                        self.assertIsNot(app.screen, modal)
                    self.assertEqual(alpha.read_text(encoding="utf-8"), "Synthetic alpha")
                    self.assertEqual(beta.read_text(encoding="utf-8"), "Synthetic beta")

    async def test_mouse_file_selection_contract_preserves_keyboard_space_and_originals(self) -> None:
        class TestApp(App[None]):
            CSS = """
            #import-browser-modal { width: 90; height: auto; }
            #import-browser-options { height: 8; }
            .project-modal-actions { height: 3; }
            """

        for scenario in ("single", "import", "double", "shift", "collapse", "collapse-import", "plain-resets", "keyboard", "blank-double", "search-clears"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir).resolve()
                alpha, beta = root / "alpha.md", root / "beta.md"
                alpha.write_text("Synthetic alpha", encoding="utf-8")
                beta.write_text("Synthetic beta", encoding="utf-8")
                results = []
                app = TestApp()
                async with app.run_test(size=(100, 40)) as pilot:
                    modal = ImportMarkdownModal(root)
                    await app.push_screen(modal, results.append)
                    await pilot.pause()
                    options = modal.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
                    help_text = str(modal.query_one("#import-browser-help", Static).content)
                    self.assertEqual(
                        help_text,
                        "Click a file to select it. Shift-click to add or remove files.\n"
                        "Double-click a file to import it. Click a folder to open it.\n"
                        "Use arrow keys to move and Space to mark or unmark files.\n"
                        "Enter imports selected files or the highlighted file.",
                    )
                    def labels():
                        return [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
                    if scenario == "double":
                        await pilot.click(options, offset=(2, 2), times=2)
                        await pilot.pause()
                        self.assertEqual(results, [(str(alpha), "Memos")])
                    else:
                        await pilot.click(options, offset=(2, 2))
                        await pilot.pause()
                        self.assertIs(app.screen, modal)
                        self.assertEqual(results, [])
                        self.assertEqual(labels(), ["../", "alpha.md", "beta.md"])
                        self.assertEqual(modal._selected_paths, set())
                        self.assertEqual(modal._mouse_single_path, alpha)
                        if scenario == "import":
                            await pilot.click("#import-browser-import-selected")
                            await pilot.pause()
                            self.assertEqual(results, [(str(alpha), "Memos")])
                        elif scenario in {"shift", "collapse", "collapse-import", "plain-resets"}:
                            await pilot.click(options, offset=(2, 3), shift=True)
                            await pilot.pause()
                            self.assertEqual(modal._selected_paths, {alpha, beta})
                            self.assertEqual(labels(), ["../", "[*] alpha.md", "[*] beta.md"])
                            if scenario in {"collapse", "collapse-import"}:
                                await pilot.click(options, offset=(2, 3), shift=True)
                                await pilot.pause()
                                self.assertEqual(modal._selected_paths, set())
                                self.assertEqual(modal._mouse_single_path, alpha)
                                self.assertEqual(options.highlighted, 1)
                                self.assertEqual(labels(), ["../", "alpha.md", "beta.md"])
                                if scenario == "collapse-import":
                                    await pilot.click("#import-browser-import-selected")
                                    await pilot.pause()
                                    self.assertEqual(results, [(str(alpha), "Memos")])
                            elif scenario == "plain-resets":
                                await pilot.click(options, offset=(2, 3))
                                await pilot.pause()
                                self.assertEqual(modal._selected_paths, set())
                                self.assertEqual(modal._mouse_single_path, beta)
                                self.assertEqual(labels(), ["../", "alpha.md", "beta.md"])
                        elif scenario == "keyboard":
                            await pilot.press("space", "down", "space", "space")
                            await pilot.pause()
                            self.assertIsNone(modal._mouse_single_path)
                            self.assertEqual(modal._selected_paths, {alpha})
                            self.assertEqual(labels(), ["../", "[*] alpha.md", "beta.md"])
                        elif scenario == "blank-double":
                            await pilot.click(options, offset=(2, 7), times=2)
                            await pilot.pause()
                            self.assertEqual(modal._selected_paths, set())
                            self.assertEqual(results, [])
                        elif scenario == "search-clears":
                            await pilot.press("shift+tab")
                            await pilot.press(*"beta")
                            await pilot.pause()
                            self.assertIsNone(modal._mouse_single_path)
                            await pilot.click("#import-browser-import-selected")
                            await pilot.pause()
                            self.assertEqual(results, [])
                        if scenario not in {"import", "collapse-import"}:
                            self.assertIs(app.screen, modal)
                            self.assertEqual(results, [])
                    self.assertEqual(alpha.read_text(encoding="utf-8"), "Synthetic alpha")
                    self.assertEqual(beta.read_text(encoding="utf-8"), "Synthetic beta")

    async def test_selection_marker_matches_browser_after_toggle_refresh_and_deselect(self) -> None:
        class TestApp(App[None]):
            def compose(self) -> ComposeResult:
                yield Footer()

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            filename = "alpha [draft]*.md"
            target = root / filename
            target.write_text("# Synthetic alpha\n", encoding="utf-8")
            (root / "beta.md").write_text("# Synthetic beta\n", encoding="utf-8")
            browser = ProjectBrowserTree()
            browser._marked_slugs.add("alpha")
            expected = browser._entry_label(filename, "alpha").plain
            self.assertEqual(expected, "[*] " + filename)
            app = TestApp()
            async with app.run_test(size=(100, 50)) as pilot:
                modal = ImportMarkdownModal(root)
                await app.push_screen(modal)
                await pilot.pause()
                options = modal.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}", OptionList)
                await pilot.press("down", "down", "space")
                await pilot.pause()
                self.assertEqual(modal._selected_paths, {target})
                prompt = options.get_option_at_index(1).prompt
                self.assertIsInstance(prompt, Text)
                self.assertEqual(str(prompt), expected)
                await pilot.press("shift+tab")
                await pilot.press(*"alpha")
                await pilot.pause()
                self.assertEqual(options.option_count, 2)
                prompt = options.get_option_at_index(1).prompt
                self.assertIsInstance(prompt, Text)
                self.assertEqual(str(prompt), expected)
                self.assertEqual(modal._selected_paths, {target})
                await pilot.press("ctrl+a", "backspace", "tab", "down", "down", "space")
                await pilot.pause()
                self.assertEqual(modal._selected_paths, set())
                prompt = options.get_option_at_index(1).prompt
                self.assertIsInstance(prompt, Text)
                self.assertEqual(str(prompt), filename)
                self.assertEqual(target.read_text(encoding="utf-8"), "# Synthetic alpha\n")
                self.assertIs(app.screen, modal)

    async def test_mouse_clicking_folder_navigates_without_stale_option_crash(self) -> None:
        class TestApp(App[None]):
            def compose(self) -> ComposeResult:
                yield Footer()

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            imports = root / "imports"
            imports.mkdir()
            (imports / "sample.md").write_text("# Sample\n", encoding="utf-8")
            (root / "demo-project").mkdir()

            app = TestApp()
            async with app.run_test(size=(100, 50)) as pilot:
                await app.push_screen(ImportMarkdownModal(root))
                await pilot.pause()

                clicked = await pilot.click(f"#{IMPORT_BROWSER_OPTIONS_ID}", offset=(2, 3))
                await pilot.pause()

                self.assertTrue(clicked)
                self.assertEqual(app.screen._current_dir, imports)
                option_list = app.screen.query_one(f"#{IMPORT_BROWSER_OPTIONS_ID}")
                self.assertIn("sample.md", [str(option.prompt) for option in option_list._options])


if __name__ == "__main__":
    unittest.main()
