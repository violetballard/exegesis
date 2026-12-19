from __future__ import annotations

import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from exegesis_textual.services.support_export import write_project_support_bundle


class ProjectSupportExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.bundle_id = "support-" + "a" * 32
        self.payload = {"bundle": {"schema_version": 1}, "sources": []}

    def test_private_file_is_inside_project_not_cache(self):
        target = write_project_support_bundle(self.root, self.bundle_id, self.payload)
        self.assertEqual(target, self.root / ".support" / (self.bundle_id + ".json"))
        self.assertEqual(json.loads(target.read_text()), self.payload)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)

    def test_existing_export_is_never_overwritten(self):
        target = write_project_support_bundle(self.root, self.bundle_id, self.payload)
        with self.assertRaises(FileExistsError):
            write_project_support_bundle(self.root, self.bundle_id, {"replacement": True})
        self.assertEqual(json.loads(target.read_text()), self.payload)

    def test_existing_directory_becomes_private_and_keeps_older_files(self):
        directory = self.root / ".support"
        directory.mkdir(mode=0o755)
        older = directory / "older.json"
        older.write_text("older")
        write_project_support_bundle(self.root, self.bundle_id, self.payload)
        self.assertEqual(older.read_text(), "older")
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def test_invalid_identifiers_cannot_escape_project(self):
        for identifier in ("../outside", "support-" + "a" * 32 + "/outside", "/tmp/outside"):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                write_project_support_bundle(self.root, identifier, self.payload)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_symlink_support_directory_is_refused(self):
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (self.root / ".support").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            write_project_support_bundle(self.root, self.bundle_id, self.payload)
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlink_project_root_is_refused(self):
        alias = Path(self.temp.name) / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            write_project_support_bundle(alias, self.bundle_id, self.payload)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_write_discards_its_partial_export(self):
        with patch("exegesis_textual.services.support_export.os.fsync", side_effect=OSError("synthetic failure")):
            with self.assertRaises(OSError):
                write_project_support_bundle(self.root, self.bundle_id, self.payload)
        self.assertEqual(list((self.root / ".support").iterdir()), [])
