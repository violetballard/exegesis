from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from exegesis_textual.layout.modals import ImportProgressModal
from exegesis_textual.layout.project_controller import ProjectControllerMixin


class ImportHost(ProjectControllerMixin):
    def __init__(self, root: Path, existing: set[str]) -> None:
        self._project_root, self._engine_adapter, self._unlocked_project_access = root / "project", object(), object()
        self.existing = existing
        self._trust_io = AsyncMock(side_effect=lambda function, *args: function(*args))
        self._import_project_document = AsyncMock(return_value=True)
        self._finish_import_progress, self._set_status, self.push_screen, self.notify = Mock(), Mock(), Mock(), Mock()

    def _target_document_id(self, category, title, folder="", **kwargs):
        return (Path(category.lower()) / folder / title).as_posix()

    def _project_document_exists(self, document_id):
        return document_id in self.existing


def unmounted_progress(total=3):
    progress = ImportProgressModal(total=total, category="Literature")
    progress.begin_current_file, progress.update_progress = Mock(), Mock()
    return progress


class ImportConflictProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_marked_import_rejects_retargeted_parent_without_importing_anything(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            selected, outside = root / "selected", root / "outside"
            selected.mkdir()
            outside.mkdir()
            paths = [selected / name for name in ("alpha.md", "beta.md")]
            for path in paths:
                path.touch()
                (outside / path.name).touch()
            selected.rename(root / "held")
            selected.symlink_to(outside)
            host, progress = ImportHost(root, set()), unmounted_progress(2)
            await host._import_project_documents(paths, category="Literature", progress_modal=progress)
            host._import_project_document.assert_not_awaited()
            self.assertEqual([name for name, _ in progress.failures], ["alpha.md", "beta.md"])
            host._finish_import_progress.assert_called_once_with(progress, "Imported 0 markdown files into Literature. Failed 2.")
            host.push_screen.assert_not_called()

    async def test_single_import_parent_alias_is_rejected_before_source_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            outside = root / "outside"
            outside.mkdir()
            (outside / "source.md").touch()
            linked = root / "selected"
            linked.symlink_to(outside)
            host, progress = ImportHost(root, set()), ImportProgressModal(total=1, category="Literature")
            host._engine_adapter = Mock()
            result = await ProjectControllerMixin._import_project_document(host, linked / "source.md", category="Literature", progress_modal=progress)
            self.assertFalse(result)
            host._trust_io.assert_not_awaited()
            host._engine_adapter.import_markdown_document.assert_not_called()
            self.assertEqual(progress.failures, [("source.md", "This file's folder changed. Select the files again.")])

    async def test_callback_preserves_linked_root_until_boundary_validation(self):
        from exegesis_textual.services.imports import import_source_path_error
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            outside = root / "outside"
            outside.mkdir()
            linked = root / "selected"
            linked.symlink_to(outside)
            host = ImportHost(root, set())
            for mode in ("folder_flat", "folder_tree"):
                result = host._parse_import_result(((str(outside / "source.md"),), "Literature", mode, str(linked)))
                self.assertEqual(result[3], linked)
                self.assertIsNotNone(import_source_path_error(outside / "source.md", mode=result[2], source_root=result[3]))
            host._trust_io.assert_not_awaited()

    async def test_batch_rejects_link_and_outside_source_before_import_or_conflict(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            selected = root / "selected"
            selected.mkdir()
            good, outside = selected / "good.md", root / "outside.md"
            good.touch()
            outside.write_text("Outside content", encoding="utf-8")
            link = selected / "linked.md"
            link.symlink_to(outside)
            host, progress = ImportHost(root, set()), unmounted_progress()
            await host._import_project_documents([good, link, outside], category="Literature",
                mode="folder_flat", source_root=selected, progress_modal=progress)
            self.assertEqual([c.args[0] for c in host._import_project_document.await_args_list], [good])
            self.assertEqual([name for name, _ in progress.failures], ["linked.md", "outside.md"])
            host.push_screen.assert_not_called()
            host._finish_import_progress.assert_called_once_with(progress, "Imported 1 markdown files into Literature. Failed 2.")

    async def test_single_link_is_rejected_before_canonical_import(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            outside, link = root / "outside.md", root / "linked.md"
            outside.touch()
            link.symlink_to(outside)
            host, progress = ImportHost(root, set()), ImportProgressModal(total=1, category="Literature")
            host._engine_adapter = Mock()
            result = await ProjectControllerMixin._import_project_document(host, link, category="Literature", progress_modal=progress)
            self.assertFalse(result)
            host._engine_adapter.import_markdown_document.assert_not_called()
            host._trust_io.assert_not_awaited()
            self.assertEqual(len(progress.failures), 1)
            self.assertEqual(progress.failures[0][0], "linked.md")

    async def test_selected_missing_markdown_is_a_failure_not_a_non_markdown_skip(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            paths = [root / name for name in ("alpha.md", "beta.md", "gamma.md")]
            paths[0].touch()
            paths[2].touch()
            host, progress = ImportHost(root, set()), unmounted_progress()
            await host._import_project_documents(paths, category="Literature", progress_modal=progress)
            self.assertEqual([call.args[0] for call in host._import_project_document.await_args_list], [paths[0], paths[2]])
            self.assertEqual(progress.failures, [("beta.md", "This file could not be found. Check that it still exists and try again.")])
            host._finish_import_progress.assert_called_once_with(progress, "Imported 2 markdown files into Literature. Failed 1.")

    async def test_single_missing_markdown_reports_missing_source_before_canonical_import(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            host, progress = ImportHost(root, set()), ImportProgressModal(total=1, category="Literature")
            host._engine_adapter = Mock()
            result = await ProjectControllerMixin._import_project_document(host, root / "missing.md", category="Literature", progress_modal=progress)
            self.assertFalse(result)
            host._engine_adapter.import_markdown_document.assert_not_called()
            self.assertEqual(progress.failures, [("missing.md", "This file could not be found. Check that it still exists and try again.")])

    async def test_failed_import_is_retained_separately_from_a_deliberate_skip(self):
        progress = ImportProgressModal(total=3, category="Literature")
        controls = Mock()
        progress.query_one = Mock(return_value=controls)
        progress.record_failure("beta_notes.md", "This file is not valid UTF-8 Markdown. Save it as UTF-8 and try again.")
        progress.update_progress(current="Import complete.", processed=3, imported=2, skipped=1)
        self.assertIn(unittest.mock.call("3 of 3 processed. 2 added. 1 failed. 0 skipped."), controls.update.call_args_list)
        self.assertIn("2 files were imported into Literature. 1 file could not be imported.", progress.failure_message())
        self.assertIn("beta_notes.md\nThis file is not valid UTF-8 Markdown.", progress.failure_message())

    async def test_non_utf8_source_is_refused_before_canonical_import_with_friendly_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "invalid.md"
            source.write_bytes(b"\xff\xfe invalid Markdown")
            host, progress = ImportHost(root, set()), ImportProgressModal(total=1, category="Literature")
            host._engine_adapter = Mock()
            host._trust_io = AsyncMock(side_effect=lambda function, *args, **kwargs: function(*args, **kwargs))
            result = await ProjectControllerMixin._import_project_document(host, source, category="Literature", progress_modal=progress)
            self.assertFalse(result)
            host._engine_adapter.import_markdown_document.assert_not_called()
            self.assertEqual(progress.failures, [("invalid.md", "This file is not valid UTF-8 Markdown. Save it as UTF-8 and try again.")])

    async def test_batch_errors_close_progress_and_show_red_acknowledgeable_summary(self):
        progress = ImportProgressModal(total=3, category="Literature")
        progress.query_one = Mock(return_value=Mock())
        progress.record_failure("beta_notes.md", "This file is not valid UTF-8 Markdown. Save it as UTF-8 and try again.")
        progress.update_progress(current="Import complete.", processed=3, imported=2, skipped=1)
        host = ImportHost(Path("/tmp/import-summary-test"), set())
        host.screen, host.pop_screen = progress, Mock()
        ProjectControllerMixin._finish_import_progress(host, progress, "Imported 2 markdown files into Literature. Skipped 1.")
        host.pop_screen.assert_called_once_with()
        notice = host.push_screen.call_args.args[0]
        self.assertEqual(notice.title_text, "Import Finished with Errors")
        self.assertTrue(notice.has_class("operation-failed"))
        self.assertEqual(notice.choices, (("ok", "OK"),))
        self.assertFalse(notice.markdown)

    async def test_pending_cancel_refuses_a_new_commit_without_touching_controls(self):
        progress = ImportProgressModal(total=3, category="Literature")
        progress.cancel_requested = True
        with patch.object(progress, "query_one", side_effect=AssertionError("Cancelled imports must not begin saving")):
            self.assertFalse(progress.begin_commit())

    async def test_cancel_before_second_save_does_not_count_unimported_file_as_skipped(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            paths = [root / name for name in ("alpha.md", "beta.md", "gamma.md")]
            for path in paths:
                path.touch()
            host, progress = ImportHost(root, set()), unmounted_progress()
            async def import_one(path, **kwargs):
                if path == paths[0]:
                    return True
                progress.cancel_requested = True
                return False
            host._import_project_document.side_effect = import_one
            await host._import_project_documents(paths, category="Literature", progress_modal=progress)
            self.assertEqual(host._import_project_document.await_count, 2)
            host._finish_import_progress.assert_called_once_with(progress, "Import stopped. Imported 1 markdown files into Literature.")
            self.assertEqual(progress.update_progress.call_args.kwargs["processed"], 1)
            self.assertEqual(progress.update_progress.call_args.kwargs["imported"], 1)
            self.assertEqual(progress.update_progress.call_args.kwargs["skipped"], 0)

    async def test_progress_distinguishes_replacements_from_added_documents(self):
        progress = ImportProgressModal(total=3, category="Literature")
        counts = Mock()
        progress.query_one = Mock(return_value=counts)
        progress.set_conflicts({0})
        progress.resolve_conflict(0, "replace")
        progress.update_progress(current="beta.md", processed=1, imported=1, skipped=0)
        self.assertIn(unittest.mock.call("1 of 3 processed. 0 added. 1 replaced. 0 skipped."), counts.update.call_args_list)

    async def test_name_validator_checks_canonical_targets_and_project_identity(self):
        host = ImportHost(Path("/tmp/unit-import"), {"literature/beta.md"})
        host._target_document_id = ProjectControllerMixin._target_document_id.__get__(host)
        validator = host._duplicate_name_validator("Literature")
        self.assertIn("already exists", validator(" beta "))
        self.assertIsNone(validator("  beta_copy.md  "))
        self.assertEqual(validator("../escape.md"), "Use a file name, not a folder path.")
        host._unlocked_project_access = object()
        self.assertIn("project changed", validator("copy.md"))

    async def test_invalid_import_rename_is_refused_before_reading_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "alpha.md"
            source.touch()
            host = ImportHost(root, {"literature/alpha.md", "literature/beta.md"})
            host._target_document_id = ProjectControllerMixin._target_document_id.__get__(host)
            for value in (None, "", "   ", "../escape.md", "beta"):
                with self.subTest(value=value), patch.object(Path, "read_text", side_effect=AssertionError("Invalid rename must not read source contents")):
                    host.notify.reset_mock()
                    result = await ProjectControllerMixin._import_project_document(host, source, category="Literature", duplicate_action="rename", duplicate_title=value)
                    self.assertFalse(result)
                    host.notify.assert_called_once()
                    self.assertEqual(host.notify.call_args.kwargs, {"severity": "error"})

    async def test_preflight_and_successful_rename_replace_skip_survive_continuations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            paths = [root / name for name in ("alpha.md", "beta.md", "gamma.md")]
            for path in paths:
                path.touch()
            host = ImportHost(root, {"literature/" + p.name for p in paths})
            progress = unmounted_progress()
            with patch.object(Path, "read_text", side_effect=AssertionError("Counting conflicts must not read contents")):
                await host._import_project_documents(paths, category="Literature", progress_modal=progress, duplicate_result=("rename", "new.md"))
            self.assertIn("1 of 3 resolved", progress.conflict_summary(processed=1, skipped=0))
            self.assertIn("[b]Renamed:[/b] 1", progress.conflict_summary(processed=1, skipped=0))
            self.assertIn("1 of 3 resolved", host.push_screen.call_args.args[0]._progress_summary)
            await host._import_project_documents(paths, category="Literature", progress_modal=progress, start_index=1,
                duplicate_result=("replace", None), imported_count=1)
            await host._import_project_documents(paths, category="Literature", progress_modal=progress, start_index=2,
                duplicate_result=("skip", None), imported_count=2)
            self.assertEqual(host._trust_io.await_count, 1)
            self.assertEqual(host._import_project_document.await_count, 2)
            self.assertEqual(progress.conflict_summary(processed=3, skipped=1),
                "[b]Conflicts:[/b] 3 of 3 resolved | [b]Files processed:[/b] 3 of 3\n[b]Skipped:[/b] 1 | [b]Renamed:[/b] 1 | [b]Replaced:[/b] 1")

    async def test_batch_duplicate_prompt_hands_back_positional_continuation_and_resumes_with_exact_keywords(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            paths = [root / name for name in ("alpha.md", "beta.md", "gamma.md")]
            for path in paths:
                path.touch()
            host = ImportHost(root, {"literature/beta.md"})
            progress = unmounted_progress()
            # The sandbox's temporary root is hidden. Exercise continuation for
            # visible source files while retaining the other preflight checks.
            with patch("exegesis_textual.layout.project_controller.path_has_hidden_part", return_value=False):
                await host._import_project_documents(paths, category="Literature", progress_modal=progress, skipped_count=0)
            self.assertEqual([call.args[0] for call in host._import_project_document.await_args_list], [paths[0]])
            modal = host.push_screen.call_args.args[0]
            self.assertEqual((modal._title, modal._existing_id, modal._cancel_result), ("beta.md", "literature/beta.md", ("skip", None)))
            host._set_status.assert_called_with("Import conflict: literature/beta.md already exists.")
            decide = host.push_screen.call_args.kwargs["callback"]
            with patch.object(host, "_handle_duplicate_batch_import_result") as decision:
                decide(("replace_all", None))
            self.assertEqual(decision.call_args.args,
                (paths, "Literature", 1, ("replace_all", None), progress, 1, 0, "", "selected", None, False, False))
            self.assertEqual(decision.call_args.kwargs, {})
            host.run_worker = Mock()
            host._import_project_documents = Mock(return_value="resumed")
            ProjectControllerMixin._handle_duplicate_batch_import_result(host, *decision.call_args.args)
            host._import_project_documents.assert_called_once_with(paths, category="Literature", destination_folder="", mode="selected",
                source_root=None, start_index=1, duplicate_result=("replace_all", None), progress_modal=progress, imported_count=1,
                skipped_count=0, replace_all_duplicates=True, skip_all_duplicates=False)
            host.run_worker.assert_called_once_with("resumed", thread=False, exclusive=False, group="project-import")

    async def test_single_file_duplicate_decision_reenters_the_single_file_route(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "alpha.md"
            source.touch()
            host = ImportHost(root, {"literature/notes/alpha.md"})
            host.run_worker = Mock()
            with patch("exegesis_textual.layout.project_controller.path_has_hidden_part", return_value=False):
                result = await ProjectControllerMixin._import_project_document(host, source, category="Literature", destination_folder="notes")
            self.assertFalse(result)
            host._trust_io.assert_not_awaited()
            modal = host.push_screen.call_args.args[0]
            self.assertEqual((modal._existing_id, modal._cancel_result, modal._replace_all_label), ("literature/notes/alpha.md", None, None))
            decide = host.push_screen.call_args.kwargs["callback"]
            decide(None)
            host._set_status.assert_called_with("Import cancelled.")
            host.run_worker.assert_not_called()
            decide(("rename", "beta.md"))
            host._import_project_document.assert_called_once_with(source, category="Literature", destination_folder="notes",
                duplicate_action="rename", duplicate_title="beta.md")
            resumed = host.run_worker.call_args.args[0]
            resumed.close()
            self.assertEqual(host.run_worker.call_args.kwargs, {"thread": False, "exclusive": False, "group": "project-import"})

    async def test_failed_rename_does_not_count_as_renamed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "alpha.md"
            source.touch()
            host, progress = ImportHost(root, {"literature/alpha.md"}), unmounted_progress(1)
            host._import_project_document.return_value = False
            await host._import_project_documents([source], category="Literature", progress_modal=progress, duplicate_result=("rename", "taken.md"))
            self.assertIn("[b]Renamed:[/b] 0", progress.conflict_summary(processed=1, skipped=1))
            self.assertEqual(progress._conflict_resolutions, {0: "skip"})

    async def test_preflight_uses_folder_mode_and_excludes_hidden_non_markdown_and_self(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "sources"
            (source / "nested").mkdir(parents=True)
            paths = [source / "nested/alpha.md", source / ".hidden.md", source / "ignored.txt"]
            for path in paths:
                path.touch()
            host = ImportHost(root, {"literature/alpha.md", "literature/sources/nested/alpha.md", "literature/.hidden.md"})
            self.assertEqual(host._count_import_conflicts(paths, "Literature", "", "folder_flat", source), {0})
            self.assertEqual(host._count_import_conflicts(paths, "Literature", "", "folder_tree", source), {0})
            host._is_self_import = Mock(return_value=True)
            self.assertEqual(host._count_import_conflicts(paths, "Literature", "", "folder_flat", source), set())

    async def test_new_conflicts_and_repeated_resolution_are_counted_once(self):
        progress = unmounted_progress()
        progress.set_conflicts({0})
        progress.record_conflict(1)
        progress.record_conflict(1)
        progress.resolve_conflict(0, "rename")
        progress.resolve_conflict(0, "rename")
        progress.resolve_conflict(2, "replace")
        self.assertIn("1 of 2 resolved", progress.conflict_summary(processed=1, skipped=0))
        self.assertEqual(progress._conflict_resolutions, {0: "rename"})
        with self.assertRaises(ValueError):
            progress.resolve_conflict(0, "unknown")

    async def test_preflight_failure_stops_without_importing(self):
        host, progress = ImportHost(Path("/tmp/unit-import"), set()), unmounted_progress(1)
        host._trust_io.side_effect = OSError("fixture metadata unavailable")
        await host._import_project_documents([Path("/tmp/unit-import/alpha.md")], category="Literature", progress_modal=progress)
        host._import_project_document.assert_not_awaited()
        host._finish_import_progress.assert_called_once_with(progress, "Could not check import conflicts. Try importing again.")
        host.notify.assert_called_once_with("Could not check import conflicts. Try importing again.", severity="error")

    async def test_project_change_during_preflight_stops_without_importing(self):
        host, progress = ImportHost(Path("/tmp/unit-import"), set()), unmounted_progress(1)
        def change_project(*args):
            host._engine_adapter = object()
            return set()
        host._trust_io.side_effect = change_project
        await host._import_project_documents([Path("/tmp/unit-import/alpha.md")], category="Literature", progress_modal=progress)
        host._import_project_document.assert_not_awaited()
        host._finish_import_progress.assert_called_once_with(progress, "Import stopped because the project changed.")
