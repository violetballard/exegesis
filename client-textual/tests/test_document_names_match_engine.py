from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest

from exegesis_engine.api.app_service import ExegesisAppService
from exegesis_textual.layout.project_controller import ProjectControllerMixin

TITLES = (
    "Dr. Smith interview",
    "Smith & Jones. Notes (v2)",
    "Chapter 1. Introduction",
    "Q3. What happened?",
    "notes.md",
    "report.final.MD",
    "source.mdown",
    "v1.2 plan",
    "What happened?",
    "..",
    "  spaced title  ",
)


class ClientDocumentNamesMatchTheEngineTests(unittest.TestCase):
    """The client names a document the way the engine does."""

    def test_the_client_makes_the_engines_file_name_from_a_title(self) -> None:
        for title in TITLES:
            for allow_extensionless in (False, True):
                with self.subTest(title=title, allow_extensionless=allow_extensionless):
                    self.assertEqual(
                        ProjectControllerMixin._safe_document_filename(
                            None, title, "memo", allow_extensionless=allow_extensionless  # type: ignore[arg-type]
                        ),
                        ExegesisAppService._safe_document_filename(
                            title, default_stem="memo", allow_extensionless=allow_extensionless
                        ),
                    )

    def test_a_period_in_a_typed_title_keeps_the_markdown_suffix(self) -> None:
        host = SimpleNamespace(
            _category_folder=lambda category: ProjectControllerMixin._category_folder(None, category),  # type: ignore[arg-type]
            _category_document_type=lambda category: ProjectControllerMixin._category_document_type(host, category),  # type: ignore[arg-type]
            _category_slug_prefix=lambda category: ProjectControllerMixin._category_slug_prefix(None, category),  # type: ignore[arg-type]
            _safe_folder_path=lambda folder: ProjectControllerMixin._safe_folder_path(None, folder),  # type: ignore[arg-type]
            _safe_document_filename=lambda title, stem, **kw: ProjectControllerMixin._safe_document_filename(None, title, stem, **kw),  # type: ignore[arg-type]
        )
        target = ProjectControllerMixin._target_document_id(host, "Memos", "Dr. Smith interview")  # type: ignore[arg-type]
        nested = ProjectControllerMixin._target_document_id(host, "Memos", "Smith & Jones. Notes (v2)", "round 1")  # type: ignore[arg-type]

        self.assertEqual(target, "memos/Dr. Smith interview.md")
        self.assertEqual(nested, "memos/round 1/Smith - Jones. Notes -v2.md")
        self.assertEqual(ProjectControllerMixin._category_for_document_id(None, "memos/round 1/a.md"), "Memos")  # type: ignore[arg-type]
        self.assertEqual(Path(target).suffix, ".md")


if __name__ == "__main__":
    unittest.main()
