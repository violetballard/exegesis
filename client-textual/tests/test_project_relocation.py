from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from exegesis_textual.services.project_relocation import RelocationRecoveryRequired, _copy_workspace, relocate_projects, tree_manifest


class ProjectRelocationTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX lock contention proof")
    def test_busy_project_fails_before_copy_or_settings_changes(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            source, target = self.fixture(tmp)
            persist = Mock()
            with (source / "a/.exegesis_trust.lock").open("a+b") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                with self.assertRaises(OSError): relocate_projects(source, target, activate=Mock(), persist=persist)
            self.assertTrue(source.is_dir())
            self.assertFalse(target.exists())
            persist.assert_not_called()

    def fixture(self, parent):
        source, target = Path(parent) / "old", Path(parent) / "new"
        for name, data in {"a/.exegesis_trust.db.enc": b"ciphertext", "a/.exegesis_trust.envelopes.json": b"wrapped-keys",
                "a/.exegesis_trust.lock": b"", "b/versions.bin": b"history", ".removed-projects/c/audit.enc": b"retained",
                ".stock-fixture-history/baseline/state": b"backup", "a/.support/bundle.json": b"diagnostics"}.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return source.resolve(), target.resolve()

    def test_all_projects_hidden_archives_and_files_move_before_original_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = self.fixture(tmp)
            target.mkdir()
            expected, events = tree_manifest(source), []
            def activate(path):
                self.assertEqual(tree_manifest(path), expected)
                self.assertEqual(tree_manifest(source), expected)
                events.append("activate")
            def persist(path):
                self.assertEqual(path, target)
                self.assertEqual(tree_manifest(path), expected)
                self.assertTrue(source.exists())
                events.append("persist")
            self.assertIsNone(relocate_projects(source, target, activate=activate, persist=persist))
            self.assertEqual(events, ["activate", "persist"])
            self.assertEqual(tree_manifest(target), expected)
            self.assertFalse(source.exists())

    def test_invalid_targets_do_not_overwrite_merge_or_move_anything(self):
        for kind in ("same", "inside", "above", "occupied", "symlink"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                source, target = self.fixture(tmp)
                if kind == "same": target = source
                elif kind == "inside": target = source / "nested"
                elif kind == "above": target = source.parent
                elif kind == "occupied":
                    target.mkdir()
                    (target / "keep").write_text("existing")
                else: target.symlink_to(source, target_is_directory=True)
                expected, activate, persist = tree_manifest(source), Mock(), Mock()
                if kind == "same": relocate_projects(source, target, activate=activate, persist=persist)
                else:
                    with self.assertRaises(ValueError): relocate_projects(source, target, activate=activate, persist=persist)
                self.assertEqual(tree_manifest(source), expected)
                activate.assert_not_called()
                persist.assert_not_called()

    def test_copy_verification_activation_and_settings_failures_keep_originals(self):
        for fault in ("copy", "verify", "activate", "settings"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                source, target = self.fixture(tmp)
                expected, activate, persist = tree_manifest(source), Mock(), Mock()
                if fault == "activate": activate.side_effect = [OSError("open failed"), None]
                if fault == "settings": persist.side_effect = [OSError("save failed"), None]
                def copy(*args, **kwargs):
                    if fault == "copy": raise OSError("disk full")
                    result = _copy_workspace(*args, **kwargs)
                    if fault == "verify": (Path(args[1]) / "b/versions.bin").write_bytes(b"damaged")
                    return result
                with patch("exegesis_textual.services.project_relocation._copy_workspace", side_effect=copy), self.assertRaises(OSError):
                    relocate_projects(source, target, activate=activate, persist=persist)
                self.assertEqual(tree_manifest(source), expected)
                self.assertFalse(target.exists())

    def test_an_empty_initial_workspace_can_be_relocated(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / "absent", Path(tmp) / "new"
            persist = Mock()
            relocate_projects(source, target, activate=Mock(), persist=persist)
            self.assertTrue(target.is_dir())
            self.assertEqual(tree_manifest(target), {})
            persist.assert_called_once_with(target.resolve())

    def test_source_change_during_settings_commit_rolls_back_without_discarding_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = self.fixture(tmp)
            def persist(path):
                if path == target:
                    (source / "b/versions.bin").write_bytes(b"new external edit")
            with self.assertRaises(OSError):
                relocate_projects(source, target, activate=Mock(), persist=persist)
            self.assertEqual((source / "b/versions.bin").read_bytes(), b"new external edit")
            self.assertFalse(target.exists())

    def test_uncertain_settings_rollback_preserves_both_complete_copies(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = self.fixture(tmp)
            expected = tree_manifest(source)
            with self.assertRaises(RelocationRecoveryRequired):
                relocate_projects(source, target, activate=Mock(), persist=Mock(side_effect=OSError("settings denied")))
            self.assertEqual(tree_manifest(source), expected)
            self.assertEqual(tree_manifest(target), expected)

    def test_source_links_are_rejected_and_cleanup_failure_retains_verified_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = self.fixture(tmp)
            link = source / "link"
            link.symlink_to(target)
            with self.assertRaises(OSError): relocate_projects(source, target, activate=Mock(), persist=Mock())
            link.unlink()
            expected = tree_manifest(source)
            with patch("exegesis_textual.services.project_relocation.shutil.rmtree", side_effect=OSError("cleanup denied")):
                retained = relocate_projects(source, target, activate=Mock(), persist=Mock())
            self.assertEqual(tree_manifest(target), expected)
            self.assertEqual(tree_manifest(retained), expected)

    def test_process_crash_on_either_side_of_commit_keeps_a_complete_authoritative_tree(self):
        for phase in ("activate", "persist"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                source, target = self.fixture(tmp)
                pointer = Path(tmp) / "pointer"
                pointer.write_text(str(source))
                expected = tree_manifest(source)
                code = "from pathlib import Path; import os,sys; from exegesis_textual.services.project_relocation import relocate_projects\ns,t,p=map(Path,sys.argv[1:4])\ndef activate(path):\n if sys.argv[4]=='activate': os._exit(23)\ndef persist(path):\n p.write_text(str(path)); os._exit(24)\nrelocate_projects(s,t,activate=activate,persist=persist)\n"
                env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
                result = subprocess.run([sys.executable, "-c", code, str(source), str(target), str(pointer), phase], env=env, timeout=20)
                self.assertIn(result.returncode, (23, 24))
                self.assertEqual(tree_manifest(Path(pointer.read_text())), expected)


class RetiredCopyCleanupTests(unittest.TestCase):
    def test_only_filesystem_failures_are_ignored_when_removing_retired_originals(self):
        from exegesis_textual.services import project_relocation
        with tempfile.TemporaryDirectory() as tmp:
            retired = Path(tmp) / ".exegesis-moved-test"
            retired.mkdir()
            with patch.object(project_relocation.shutil, "rmtree", side_effect=PermissionError("cleanup denied")):
                self.assertFalse(project_relocation._remove_retired_workspace(retired))
            with patch.object(project_relocation.shutil, "rmtree", side_effect=RuntimeError("unexpected")):
                with self.assertRaises(RuntimeError):
                    project_relocation._remove_retired_workspace(retired)
            self.assertTrue(retired.exists())
            with patch.object(project_relocation.shutil, "rmtree") as removed, \
                    patch.object(project_relocation, "sync_directory") as synced:
                self.assertTrue(project_relocation._remove_retired_workspace(retired))
            removed.assert_called_once_with(retired)
            synced.assert_called_once_with(retired.parent)
