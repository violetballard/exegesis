from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from exegesis_textual.panes import basket_pane, document_pane
from exegesis_textual.panes.document_pane import (
    CURRENT_DRAFT_SLUG,
    DEFAULT_DOCUMENT_FIXTURES,
    DOCUMENT_FIXTURES,
    load_document_fixture_content,
    new_document_registry,
)


class DocumentFixtureTests(unittest.TestCase):
    def test_seeded_current_draft_loads_from_markdown_fixture(self) -> None:
        fixture = DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG]
        seed_content = load_document_fixture_content(Path(fixture.location).name)
        self.assertTrue(seed_content.strip())
        self.assertTrue(fixture.content.strip())
        self.assertEqual(Path(fixture.location).name, "current_draft.md")

    def test_built_in_documents_are_read_only(self) -> None:
        seed = DEFAULT_DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG]
        with self.assertRaises(TypeError):
            DEFAULT_DOCUMENT_FIXTURES["injected"] = seed  # type: ignore[index]
        with self.assertRaises(FrozenInstanceError):
            seed.content = "Edited default."  # type: ignore[misc]

    def test_each_new_registry_owns_its_copy_of_the_built_in_documents(self) -> None:
        first, second = new_document_registry(), new_document_registry()
        self.assertEqual(list(first), list(DEFAULT_DOCUMENT_FIXTURES))
        for slug, seed in DEFAULT_DOCUMENT_FIXTURES.items():
            self.assertEqual(
                (first[slug].title, first[slug].content, first[slug].document_type, first[slug].is_transcript),
                (seed.title, seed.content, seed.document_type, seed.is_transcript),
            )
        first[CURRENT_DRAFT_SLUG].content = "Edited in one registry."
        first.pop("project-demo-essay")
        self.assertEqual(second[CURRENT_DRAFT_SLUG].content, DEFAULT_DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG].content)
        self.assertIn("project-demo-essay", second)
        self.assertIsNot(DOCUMENT_FIXTURES[CURRENT_DRAFT_SLUG], first[CURRENT_DRAFT_SLUG])

    def test_shell_code_reaches_documents_through_a_given_registry(self) -> None:
        # Only the pane module (which defines the shared registry) and the
        # shell (which falls back to it) may name the module-level registry;
        # every other caller registers documents into the registry it was given.
        src = Path(document_pane.__file__).resolve().parents[1]
        allowed = {"panes/document_pane.py", "layout/shell.py"}
        for path in sorted(src.rglob("*.py")):
            relative = path.relative_to(src).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            with self.subTest(module=relative):
                if relative not in allowed:
                    named = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
                    named |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
                    self.assertNotIn("DOCUMENT_FIXTURES", named)
                if relative != "panes/document_pane.py":
                    for node in ast.walk(tree):
                        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                                and node.func.id == "register_document_fixture"):
                            self.assertIn("registry", {keyword.arg for keyword in node.keywords}, node.lineno)

    def test_document_fixture_loader_uses_configured_directory(self) -> None:
        old_value = os.environ.get("EXEGESIS_DOCUMENT_FIXTURE_DIR")
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "example.md").write_text("# From Disk\n", encoding="utf-8")
            os.environ["EXEGESIS_DOCUMENT_FIXTURE_DIR"] = tmpdir
            try:
                self.assertEqual(load_document_fixture_content("example.md"), "# From Disk\n")
            finally:
                if old_value is None:
                    os.environ.pop("EXEGESIS_DOCUMENT_FIXTURE_DIR", None)
                else:
                    os.environ["EXEGESIS_DOCUMENT_FIXTURE_DIR"] = old_value

    def test_initial_basket_memo_uses_configured_fixture_directory(self) -> None:
        module_name = "_basket_pane_configured_fixture_probe"
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "data_memo_1.md").write_text("# Configured Memo\n", encoding="utf-8")
            with patch.dict(os.environ, {"EXEGESIS_DOCUMENT_FIXTURE_DIR": tmpdir}):
                os.environ.pop("EXEGESIS_TEXTUAL_RELEASE_MODE", None)
                spec = importlib.util.spec_from_file_location(module_name, basket_pane.__file__)
                assert spec is not None and spec.loader is not None
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                try:
                    spec.loader.exec_module(module)
                finally:
                    sys.modules.pop(module_name, None)
        memo = next(entry for entry in module.INITIAL_BASKET_ENTRIES if entry.kind == "document")
        self.assertEqual(memo.content, "# Configured Memo\n")


if __name__ == "__main__":
    unittest.main()
