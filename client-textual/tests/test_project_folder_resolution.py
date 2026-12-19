from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import Mock

from exegesis_textual.layout.project_controller import ProjectControllerMixin


FOLDERS = ("", "fieldwork", "fieldwork/round_1", "fieldwork/round_1/notes", "archive", "archive/notes", "memos")


class _FolderHost(ProjectControllerMixin):
    """Just enough of the shell to exercise the model folder resolvers."""

    def __init__(self, selected: str = "", folders: tuple[str, ...] = FOLDERS) -> None:
        self._project_category_folders = Mock(return_value=folders)
        self._selected_project_folder_path = Mock(return_value=selected)


class ModelFolderResolutionThroughTheShellTests(unittest.TestCase):
    """These go through the shell methods, so they hold before and after the move."""

    def test_project_document_category_uses_the_exact_saved_label(self) -> None:
        host = _FolderHost()
        cases = {
            "memos": None,
            "./memos/source.md": None,
            "/memos/source.md": None,
            "Memos/source.md": None,
            "memos/transcripts/source.md": "Memos",
            "transcripts/interviews/source.md": "Transcripts",
        }
        for label, category in cases.items():
            with self.subTest(label=label):
                self.assertEqual(host._category_for_document_id(label), category)

    def test_document_folder_hints(self) -> None:
        cases = [
            # (selected, requested, expected)
            ("", None, "."),  # an empty Path; callers re-sanitise it to the category root
            ("fieldwork/round_1", None, "fieldwork/round_1"),
            ("", "Memos/fieldwork", "fieldwork"),
            ("", "memos", "memos"),
            ("", "Memos", ""),
            ("fieldwork/round_1", "round_1", "fieldwork/round_1"),
            ("fieldwork", "fieldwork/new", "fieldwork/new"),
            ("fieldwork", "round_1", "fieldwork/round_1"),
            ("fieldwork", "archive", "archive"),
            ("fieldwork", "../../escape", "escape"),
            ("", "a<b>/c", "a-b/c"),
        ]
        for selected, requested, expected in cases:
            with self.subTest(selected=selected, requested=requested):
                host = _FolderHost(selected)
                self.assertEqual(host._resolve_model_document_folder_path("Memos", requested), expected)

    def test_document_folder_without_a_hint_does_not_list_folders(self) -> None:
        host = _FolderHost("fieldwork")
        self.assertEqual(host._resolve_model_document_folder_path("Memos", None), "fieldwork")
        host._project_category_folders.assert_not_called()

    def test_move_folder_resolution(self) -> None:
        cases = [
            ("", ""),
            ("fieldwork/round_1", "fieldwork/round_1"),
            ("Memos/archive", "archive"),
            ("memos", "memos"),
            ("round_1", "fieldwork/round_1"),
        ]
        for requested, expected in cases:
            with self.subTest(requested=requested):
                self.assertEqual(_FolderHost()._resolve_model_move_folder("Memos", requested), expected)

    def test_move_folder_refusals(self) -> None:
        cases = [
            ("..", "Choose an existing destination folder"),
            ("missing", "Choose an existing destination folder"),
            ("notes", "More than one folder has that name"),
            ("Memos/missing", "Choose an existing destination folder"),
        ]
        for requested, message in cases:
            with self.subTest(requested=requested):
                with self.assertRaisesRegex(ValueError, message):
                    _FolderHost()._resolve_model_move_folder("Memos", requested)

    def test_move_folder_lists_folders_even_for_a_blank_destination(self) -> None:
        host = _FolderHost()
        host._project_category_folders.side_effect = RuntimeError("Open an encrypted project before browsing its folders.")
        with self.assertRaises(RuntimeError):
            host._resolve_model_move_folder("Memos", "")

    def test_folder_creation_paths(self) -> None:
        cases = [
            # (selected, name, parent, expected)
            ("", "new", None, Path("new")),
            ("fieldwork", "new", None, Path("fieldwork/new")),
            ("fieldwork", "fieldwork/new", None, Path("fieldwork/new")),
            ("fieldwork", "other/new", None, Path("other/new")),
            ("fieldwork/round_1", "round_1", None, Path("fieldwork/round_1")),
            ("", "Memos/new/child", None, Path("new/child")),
            ("", "new", "archive", Path("archive/new")),
            ("", "other/new", "archive", Path("archive/other/new")),
            ("", "new", "Memos/archive", Path("archive/new")),
            ("", "new", "memos", Path("memos/new")),
            ("", "..", None, Path("")),
        ]
        for selected, name, parent, expected in cases:
            with self.subTest(selected=selected, name=name, parent=parent):
                host = _FolderHost(selected)
                self.assertEqual(host._resolve_model_folder_creation_path("Memos", name, parent), expected)

    def test_folder_creation_with_a_parent_ignores_the_browser_selection(self) -> None:
        host = _FolderHost("fieldwork")
        self.assertEqual(host._resolve_model_folder_creation_path("Memos", "new", "archive"), Path("archive/new"))
        host._selected_project_folder_path.assert_not_called()


class PureFolderHelperTests(unittest.TestCase):
    def test_pure_resolvers_need_no_shell(self) -> None:
        from exegesis_textual.services.projects import (
            folder_path_has_suffix,
            has_category_path_prefix,
            resolve_model_document_folder_path,
            resolve_model_folder_creation_path,
            resolve_model_move_folder,
            safe_folder_path,
        )

        exists = {"fieldwork", "fieldwork/round_1"}.__contains__
        self.assertEqual(safe_folder_path(" /../a/./b?/ "), Path("a/b"))
        self.assertEqual(safe_folder_path(None), Path(""))
        self.assertTrue(folder_path_has_suffix(Path("a/b/c"), Path("b/c")))
        self.assertFalse(folder_path_has_suffix(Path("c"), Path("b/c")))
        self.assertTrue(has_category_path_prefix("memos", Path("MEMOS/x")))
        self.assertEqual(
            resolve_model_document_folder_path(
                "round_1", category_root="memos", selected_folder="fieldwork",
                folder_exists=lambda path: exists(path.as_posix()),
            ),
            "fieldwork/round_1",
        )
        self.assertEqual(
            resolve_model_move_folder("round_1", category_root="memos", folders={"", "fieldwork", "fieldwork/round_1"}),
            "fieldwork/round_1",
        )
        selected = Mock(return_value="fieldwork")
        self.assertEqual(
            resolve_model_folder_creation_path(
                "new", category_root="memos", selected_folder=selected,
                folder_exists=lambda path: exists(path.as_posix()),
            ),
            Path("fieldwork/new"),
        )
        selected.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
