from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from exegesis_textual.layout.shell import QualShellApp
from exegesis_textual.panes.document_pane import DocumentPane


class UnavailableScreen:
    screen_stack = []
    _shutting_down = False

    @property
    def screen(self):
        raise AssertionError("Late focus must not access an unavailable screen")


class FocusTeardownTests(unittest.TestCase):
    def test_queued_focus_ignores_empty_screen_stack(self):
        QualShellApp.on_descendant_focus(UnavailableScreen(), Mock())

    def test_queued_focus_ignores_shutting_down_app(self):
        app = UnavailableScreen()
        app.screen_stack, app._shutting_down = [object()], True
        QualShellApp.on_descendant_focus(app, Mock())

    def test_normal_editor_focus_still_updates_document_subject(self):
        app = SimpleNamespace(screen_stack=[object()], _shutting_down=False, screen=object(),
            query_one=Mock(return_value=SimpleNamespace(active_document="active-document")), _show_document_subject=Mock())
        event = SimpleNamespace(widget=SimpleNamespace(id="document-editor-fixture", ancestors=[]))
        QualShellApp.on_descendant_focus(app, event)
        app.query_one.assert_called_once_with(DocumentPane)
        app._show_document_subject.assert_called_once_with("active-document")
