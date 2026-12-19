from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from exegesis_textual.layout.project_controller import ProjectControllerMixin
from exegesis_textual.panes.document_pane import DocumentPane


class ProjectDocumentTemplateTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_templates_use_explicit_document_type_not_category_singularization(self):
        for category, kind, stem, title in (
            ("Drafts", "draft", "working_draft", "Working Draft"),
            ("Memos", "memo", "memo", "Working Memo"),
            ("Summaries", "summary", "summary", "Summary"),
            ("Transcripts", "transcript", "transcript", "Transcript"),
            ("Literature", "literature", "literature_note", "Literature Note"),
        ):
            with self.subTest(category=category):
                location = f"{category.lower()}/{stem}_02.md"
                pane = SimpleNamespace(open_document=AsyncMock())
                tree = SimpleNamespace(add_dynamic_entry=Mock())
                create = Mock(return_value=SimpleNamespace(id=location))
                owner = SimpleNamespace(
                    _save_dirty_documents=Mock(), _next_dynamic_slug=Mock(return_value=f"{kind}-02"),
                    _selected_project_folder_path=Mock(return_value=Path()),
                    _target_document_id=Mock(return_value=location),
                    _project_document_exists=Mock(return_value=False),
                    _engine_adapter=SimpleNamespace(create_document=create),
                    _document_id_by_slug={}, _sync_save_controls=Mock(), _set_status=Mock(),
                    query_one=lambda widget: pane if widget is DocumentPane else tree, document_registry={},
                )
                with patch("exegesis_textual.layout.project_controller.register_document_fixture") as register:
                    await ProjectControllerMixin._create_project_document(owner, category)
                expected = f"# {title} 02\n\nThis is a new {kind} document.\n"
                owner._project_document_exists.assert_called_once_with(location)
                create.assert_called_once_with(category=category, title=f"{stem}_02.md",
                                               content=expected, document_type=kind, relative_path=location)
                self.assertEqual(register.call_args.kwargs["content"], expected)
                self.assertEqual(register.call_args.kwargs["document_type"], kind)
                self.assertIs(register.call_args.kwargs["registry"], owner.document_registry)
                pane.open_document.assert_awaited_once_with(f"{kind}-02")
