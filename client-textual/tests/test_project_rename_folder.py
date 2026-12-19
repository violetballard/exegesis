"""Fault injection for the single-project rename folder transaction.

Folders are modelled in memory so every partial-failure path runs anywhere,
including sandboxes that deny directory renames and removals. The controller
tests use only names that existed before the transaction moved into
services.project_relocation, so they also pin the old observable behaviour.
"""
import re
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, PropertyMock, patch

from exegesis_engine.api.app_service import ProjectRenamePublicationUncertain
from exegesis_textual.layout import project_controller
from exegesis_textual.layout.project_controller import ProjectControllerMixin
from exegesis_textual.panes.project_pane import ProjectPane
from exegesis_textual.services import project_relocation

_BACKUP_NAME = re.compile(r"\.project-replacement-[0-9a-f]{32}")
_LINK = object()


class _Folders:
    """Folder table: name -> contents, or _LINK for a symbolic link."""

    def __init__(self, **entries):
        self.entries = dict(entries)
        self.moves, self.removed = [], []
        self.refuse_move = lambda source, destination: False
        self.refuse_remove = None

    def root(self, name):
        return _Root(self, name)

    def replace(self, source, destination):
        if self.refuse_move(source.name, destination.name):
            raise PermissionError(f"synthetic move failure: {source.name}")
        if source.name not in self.entries:
            raise FileNotFoundError(source.name)
        if destination.name in self.entries:
            raise FileExistsError(destination.name)
        self.entries[destination.name] = self.entries.pop(source.name)
        self.moves.append((source.name, destination.name))

    def remove(self, root):
        if self.refuse_remove is not None:
            raise self.refuse_remove
        del self.entries[root.name]
        self.removed.append(root.name)

    def backups(self):
        return sorted(name for name in self.entries if _BACKUP_NAME.fullmatch(name))

    def patches(self):
        return (patch.object(project_relocation.os, "replace", side_effect=self.replace),
                patch.object(project_relocation.shutil, "rmtree", side_effect=self.remove))


class _Root:
    def __init__(self, folders, name):
        self.folders, self.name = folders, name
        self.parent = SimpleNamespace(mkdir=lambda **_: None)

    def exists(self):
        return self.name in self.folders.entries

    def is_symlink(self):
        return self.folders.entries.get(self.name) is _LINK

    def with_name(self, name):
        return _Root(self.folders, name)

    def resolve(self):
        return self

    def __eq__(self, other):
        return isinstance(other, _Root) and other.name == self.name

    def __hash__(self):
        return hash(self.name)

    def __repr__(self):
        return f"_Root({self.name!r})"


class _FolderCase(unittest.TestCase):
    def use_folders(self, **entries):
        folders = _Folders(**entries)
        for patcher in folders.patches():
            patcher.start()
            self.addCleanup(patcher.stop)
        return folders


class RenameProjectFolderTests(_FolderCase):
    def test_rename_moves_the_folder_and_activates_it_at_the_new_path(self):
        folders = self.use_folders(before="active")
        seen = []
        activate = Mock(side_effect=lambda root: seen.append((root.name, dict(folders.entries))))
        restore = Mock()
        retained = project_relocation.rename_project_folder(folders.root("before"), folders.root("after"),
                                                            activate=activate, restore=restore)
        self.assertIsNone(retained)
        self.assertEqual(seen, [("after", {"after": "active"})])
        restore.assert_not_called()
        self.assertEqual(folders.removed, [])

    def test_replaced_folder_is_kept_aside_until_activation_succeeds(self):
        folders = self.use_folders(before="active", after="peer")
        held = []
        activate = Mock(side_effect=lambda root: held.extend((name, folders.entries[name]) for name in folders.backups()))
        retained = project_relocation.rename_project_folder(folders.root("before"), folders.root("after"),
                                                            activate=activate, restore=Mock())
        self.assertIsNone(retained)
        [(backup, contents)] = held
        self.assertEqual(contents, "peer")
        self.assertEqual(folders.moves, [("after", backup), ("before", "after")])
        self.assertEqual(folders.removed, [backup])
        self.assertEqual(folders.entries, {"after": "active"})

    def test_failed_activation_puts_both_folders_back_and_reopens_the_original(self):
        folders = self.use_folders(before="active", after="peer")
        failure = OSError("synthetic activation failure")
        restore = Mock(side_effect=lambda root: self.assertEqual(folders.entries, {"before": "active", "after": "peer"}))
        with self.assertRaises(OSError) as raised:
            project_relocation.rename_project_folder(folders.root("before"), folders.root("after"),
                                                     activate=Mock(side_effect=failure), restore=restore)
        self.assertIs(raised.exception, failure)
        restore.assert_called_once_with(folders.root("before"))
        self.assertEqual(folders.entries, {"before": "active", "after": "peer"})
        self.assertEqual(folders.removed, [])

    def test_failed_reopen_after_undo_needs_recovery_and_deletes_nothing(self):
        folders = self.use_folders(before="active", after="peer")
        with self.assertRaises(project_relocation.RenameRecoveryRequired) as raised:
            project_relocation.rename_project_folder(folders.root("before"), folders.root("after"),
                                                     activate=Mock(side_effect=OSError("activation")),
                                                     restore=Mock(side_effect=ValueError("synthetic reopen failure")))
        self.assertIsInstance(raised.exception.__cause__, ValueError)
        self.assertEqual(folders.entries, {"before": "active", "after": "peer"})
        self.assertEqual(folders.removed, [])

    def test_failed_backup_return_keeps_the_replaced_project_in_its_backup(self):
        folders = self.use_folders(before="active", after="peer")
        folders.refuse_move = lambda source, destination: bool(_BACKUP_NAME.fullmatch(source))
        restore = Mock()
        with self.assertRaises(project_relocation.RenameRecoveryRequired):
            project_relocation.rename_project_folder(folders.root("before"), folders.root("after"),
                                                     activate=Mock(side_effect=OSError("activation")), restore=restore)
        restore.assert_not_called()
        [backup] = folders.backups()
        self.assertEqual(folders.entries, {"before": "active", backup: "peer"})
        self.assertEqual(folders.removed, [])

    def test_failed_move_of_the_project_restores_the_replaced_folder(self):
        folders = self.use_folders(before="active", after="peer")
        folders.refuse_move = lambda source, destination: source == "before"
        activate, restore = Mock(), Mock()
        with self.assertRaises(PermissionError):
            project_relocation.rename_project_folder(folders.root("before"), folders.root("after"),
                                                     activate=activate, restore=restore)
        activate.assert_not_called()
        restore.assert_called_once_with(folders.root("before"))
        self.assertEqual(folders.entries, {"before": "active", "after": "peer"})

    def test_backup_cleanup_failure_returns_the_retained_backup(self):
        folders = self.use_folders(before="active", after="peer")
        folders.refuse_remove = PermissionError("synthetic cleanup failure")
        retained = project_relocation.rename_project_folder(folders.root("before"), folders.root("after"),
                                                            activate=Mock(), restore=Mock())
        [backup] = folders.backups()
        self.assertEqual(retained, folders.root(backup))
        self.assertEqual(folders.entries, {"after": "active", backup: "peer"})

    def test_unexpected_cleanup_error_is_not_swallowed(self):
        folders = self.use_folders(before="active", after="peer")
        folders.refuse_remove = RuntimeError("unexpected")
        restore = Mock()
        with self.assertRaises(RuntimeError):
            project_relocation.rename_project_folder(folders.root("before"), folders.root("after"),
                                                     activate=Mock(), restore=restore)
        restore.assert_not_called()
        self.assertEqual(folders.entries["after"], "active")

    def test_symbolic_link_target_is_refused_and_the_original_is_reopened(self):
        folders = self.use_folders(before="active", after=_LINK)
        activate, restore = Mock(), Mock()
        with self.assertRaises(ValueError):
            project_relocation.rename_project_folder(folders.root("before"), folders.root("after"),
                                                     activate=activate, restore=restore)
        activate.assert_not_called()
        restore.assert_called_once_with(folders.root("before"))
        self.assertEqual(folders.moves, [])


class SameProjectFolderTests(unittest.TestCase):
    def test_resolved_paths_are_compared_and_literal_paths_are_the_fallback(self):
        unresolvable = SimpleNamespace(resolve=Mock(side_effect=OSError("synthetic resolve failure")))
        first = SimpleNamespace(resolve=lambda: "project")
        self.assertTrue(project_relocation.same_project_folder(first, SimpleNamespace(resolve=lambda: "project")))
        self.assertFalse(project_relocation.same_project_folder(first, SimpleNamespace(resolve=lambda: "other")))
        self.assertTrue(project_relocation.same_project_folder(unresolvable, unresolvable))
        self.assertFalse(project_relocation.same_project_folder(unresolvable, first))


class _RenameHost(ProjectControllerMixin):
    """Just enough shell for _rename_active_project_now; every effect lands in one ordered log."""

    def __init__(self, folders, *, current_document="drafts/current_draft.md"):
        self.log = Mock()
        self.folders = folders
        self._project_root = folders.root("before")
        self._current_project_name = "Before"
        self._current_project_slug = "before"
        self._project_ready = True
        self._unlocked_project_access = (self._project_root, "cached-access")
        self.body = SimpleNamespace(disabled=False)
        adapter = self.log.adapter
        adapter.has_open_project = True
        def finish(rollback, restore_view):
            adapter.reopen_project_for_rename(rollback)
            restore_view()
            if not rollback:
                adapter.publish_signed_rename()

        adapter.rename_confirmed_project_folder.return_value = nullcontext(finish)
        adapter.state = SimpleNamespace(document=SimpleNamespace(current_document_id=current_document))
        self._engine_adapter = adapter

    def _project_root_for_name(self, project_name):
        return self.folders.root(project_name.lower())

    def _save_dirty_documents(self):
        self.log.save_dirty_documents()

    def _refresh_project_names(self, *, include_fallback=True):
        self.log.refresh_project_names()

    def _set_status(self, message, *args, **kwargs):
        self.log.status(message)

    def _repo_root(self):
        return "repo-root"

    def push_screen(self, screen, callback=None):
        self.log.push_screen(type(screen).__name__)

    def _review_project_rename_destination(self, root):
        # This in-memory route tests folder sequencing; mounted tests bind disk identities.
        return None

    def query_one(self, selector):
        if selector is ProjectPane:
            return self.log.project_pane
        return self.body if selector == "#shell-body" else self.log.unexpected(selector)


class RenameActiveProjectTransactionTests(_FolderCase):
    def rename(self, host, name, *, replace_existing=False, allow_conflict_modal=True):
        with patch.object(project_controller, "save_textual_last_project_name",
                          side_effect=lambda value, root: host.log.save_last_project_name(value, root)):
            return host._rename_active_project_now(name, replace_existing=replace_existing,
                                                   allow_conflict_modal=allow_conflict_modal)

    @staticmethod
    def effects(host):
        return list(host.log.mock_calls)

    def reopen_calls(self, *, rollback):
        from unittest.mock import call
        return [
            call.adapter.reopen_project_for_rename(rollback),
            call.adapter.open_document("drafts/current_draft.md"),
        ]

    def test_successful_rename_reopens_the_moved_project_and_updates_the_shell(self):
        from unittest.mock import call
        folders = self.use_folders(before="active")
        host = _RenameHost(folders)
        self.assertTrue(self.rename(host, "After"))
        self.assertEqual(self.effects(host), [
            call.save_dirty_documents(),
            call.adapter.rename_confirmed_project_folder(folders.root("before"), folders.root("after"), "After"),
            *self.reopen_calls(rollback=False),
            call.adapter.publish_signed_rename(),
            call.project_pane.set_project_name("After"),
            call.refresh_project_names(),
            call.save_last_project_name("After", "repo-root"),
            call.status("Renamed project to After."),
        ])
        self.assertEqual(folders.entries, {"after": "active"})
        self.assertEqual((host._current_project_name, host._current_project_slug, host._project_root),
                         ("After", "after", folders.root("after")))
        self.assertEqual(host._unlocked_project_access, (folders.root("after"), "cached-access"))

    def test_replacing_rename_removes_the_backup_after_reopening(self):
        folders = self.use_folders(before="active", after="peer")
        host = _RenameHost(folders)
        self.assertTrue(self.rename(host, "After", replace_existing=True))
        self.assertEqual(folders.entries, {"after": "active"})
        self.assertEqual(len(folders.removed), 1)
        self.assertEqual(host.log.status.call_args_list[-1].args,
                         ("Renamed project to After. Replaced the existing project folder.",))

    def test_retained_backup_is_reported_before_the_final_status(self):
        folders = self.use_folders(before="active", after="peer")
        folders.refuse_remove = PermissionError("synthetic cleanup failure")
        host = _RenameHost(folders)
        self.assertTrue(self.rename(host, "After", replace_existing=True))
        self.assertEqual([c.args[0] for c in host.log.status.call_args_list], [
            "Project renamed; the replaced folder remains in a hidden recovery backup.",
            "Renamed project to After. Replaced the existing project folder.",
        ])
        self.assertEqual(len(folders.backups()), 1)

    def test_unexpected_cleanup_error_preserves_the_activated_project(self):
        folders = self.use_folders(before="active", after="peer")
        failure = RuntimeError("unexpected cleanup failure")
        folders.refuse_remove = failure
        host = _RenameHost(folders)

        with self.assertRaises(RuntimeError) as raised:
            self.rename(host, "After", replace_existing=True)

        self.assertIs(raised.exception, failure)
        self.assertEqual(host._project_root, folders.root("after"))
        self.assertEqual(host._current_project_slug, "after")
        self.assertEqual(folders.entries["after"], "active")
        [backup] = folders.backups()
        self.assertEqual(folders.entries[backup], "peer")
        self.assertNotIn(
            "Project rename failed; original folders were restored.",
            [call.args[0] for call in host.log.status.call_args_list],
        )

    def test_failed_reopen_restores_folders_and_the_original_project(self):
        from unittest.mock import call
        folders = self.use_folders(before="active", after="peer")
        host = _RenameHost(folders)
        host.log.adapter.reopen_project_for_rename.side_effect = [OSError("synthetic reopen failure"), None]
        self.assertFalse(self.rename(host, "After", replace_existing=True))
        self.assertEqual(self.effects(host), [
            call.save_dirty_documents(),
            call.adapter.rename_confirmed_project_folder(folders.root("before"), folders.root("after"), "After"),
            call.adapter.reopen_project_for_rename(False),
            *self.reopen_calls(rollback=True),
            call.status("Project rename failed; original folders were restored."),
        ])
        self.assertEqual(folders.entries, {"before": "active", "after": "peer"})
        self.assertEqual((host._current_project_name, host._project_root, host._project_ready, host.body.disabled),
                         ("Before", folders.root("before"), True, False))

    def test_uncertain_signed_publication_preserves_the_moved_project_and_backup(self):
        folders = self.use_folders(before="active", after="peer")
        host = _RenameHost(folders)
        host.log.adapter.publish_signed_rename.side_effect = ProjectRenamePublicationUncertain("synthetic fault")

        self.assertFalse(self.rename(host, "After", replace_existing=True))
        [backup] = folders.backups()
        self.assertEqual(folders.entries, {"after": "active", backup: "peer"})
        self.assertEqual(folders.removed, [])
        host.log.adapter.reopen_project_for_rename.assert_called_once_with(False)
        self.assertFalse(host._project_ready)
        self.assertTrue(host.body.disabled)

    def test_failed_undo_disables_the_shell_and_keeps_every_folder(self):
        folders = self.use_folders(before="active", after="peer")
        host = _RenameHost(folders)
        host.log.adapter.reopen_project_for_rename.side_effect = OSError("synthetic reopen failure")
        self.assertFalse(self.rename(host, "After", replace_existing=True))
        self.assertEqual(host.log.status.call_args_list[-1].args, (
            "Project rename could not finish. Preserved folders require recovery; no replacement backup was deleted.",))
        self.assertEqual((host._project_ready, host.body.disabled, host._project_root), (False, True, folders.root("before")))
        self.assertEqual(folders.entries, {"before": "active", "after": "peer"})
        self.assertEqual(folders.removed, [])

    def test_conflict_prompts_without_moving_and_silent_conflict_only_refuses(self):
        from unittest.mock import call
        folders = self.use_folders(before="active", after="peer")
        host = _RenameHost(folders)
        self.assertFalse(self.rename(host, "After"))
        self.assertEqual(self.effects(host), [
            call.push_screen("DuplicateProjectModal"),
            call.status("Rename conflict: after already exists."),
        ])
        quiet = _RenameHost(folders)
        self.assertFalse(self.rename(quiet, "After", allow_conflict_modal=False))
        self.assertEqual(self.effects(quiet), [])
        self.assertEqual(folders.moves, [])

    def test_same_folder_rename_changes_only_the_name_records(self):
        from unittest.mock import call
        folders = self.use_folders(before="active")
        host = _RenameHost(folders)
        self.assertTrue(self.rename(host, "BEFORE"))
        self.assertEqual(self.effects(host), [
            call.adapter.rename_project_in_place(folders.root("before"), "BEFORE"),
            call.project_pane.set_project_name("BEFORE"),
            call.refresh_project_names(),
            call.save_last_project_name("BEFORE", "repo-root"),
            call.status("Renamed project to BEFORE."),
        ])
        self.assertEqual(folders.moves, [])

    def test_locked_project_and_symbolic_link_targets_are_refused_before_any_move(self):
        from unittest.mock import call
        folders = self.use_folders(before="active", after=_LINK)
        linked = _RenameHost(folders)
        self.assertFalse(self.rename(linked, "After", replace_existing=True))
        self.assertEqual(self.effects(linked), [])
        locked = _RenameHost(folders)
        locked.log.adapter.has_open_project = False
        with patch.object(type(locked.log.adapter), "project_store", create=True, new_callable=PropertyMock,
                          side_effect=AssertionError("Rename must use the public project open check")):
            self.assertFalse(self.rename(locked, "Other"))
        self.assertEqual(self.effects(locked), [call.status("Unlock the project before renaming it.")])
        self.assertEqual(folders.moves, [])


if __name__ == "__main__":
    unittest.main()
