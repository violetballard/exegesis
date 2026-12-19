"""Control colours: blue confirms without changing anything, yellow runs an operation, black (the
shared Cancel style) cancels, declines or dismisses, and red is for permanent acts and rejections."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from textual.app import App, ComposeResult
from textual.color import Color
from textual.widgets import Button

from exegesis_textual.layout.action_handlers.core import conflict_card_result
from exegesis_textual.layout.project_modals import (
    PROJECT_DELETE_CANCEL_ID,
    PROJECT_NAME_CANCEL_ID,
    PROJECT_NAME_CREATE_ID,
    PROJECT_RENAME_ACTIVE_CANCEL_ID,
    TRASH_CANCEL_ID,
    DeleteProjectConfirmModal,
    NewProjectModal,
    RenameActiveProjectModal,
    TrashDocumentModal,
)
from exegesis_textual.layout.styles import SHELL_CSS
from exegesis_textual.layout.trust_modals import (
    ChangeProjectPasswordModal,
    ChoiceModal,
    ProjectRecoveryModal,
    ProjectUnlockModal,
    SearchDownloadModal,
)
from exegesis_textual.services.local_search import DownloadProgress
from exegesis_textual.services.projects import ProjectRecord
from exegesis_textual.workflow.cards import ActionRequestCard, action_confirm_classes
from exegesis_textual.workflow.models import HistoryActionRequestEntry


class _ModalApp(App):
    CSS = SHELL_CSS


def _color(app: App, name: str) -> Color:
    return Color.parse(app.get_css_variables()[name])


def _look(button: Button) -> tuple[object, ...]:
    styles = button.styles
    return (styles.background, styles.color, styles.border_top, styles.border_bottom, styles.text_style)


async def _neutral_look(app: App, pilot, button: Button) -> tuple[tuple[object, ...], tuple[object, ...]]:
    """The button's look with nothing focused and the mouse away, then with the mouse over it."""
    app.set_focus(None)
    await pilot.hover(app.screen, offset=(0, 0))
    await pilot.pause()
    rest = _look(button)
    await pilot.hover(button)
    await pilot.pause()
    return rest, _look(button)


async def _look_at_rest_and_hover(pilot, button: Button) -> tuple[tuple[object, ...], tuple[object, ...]]:
    await pilot.hover("#project-modal-title")
    await pilot.pause()
    rest = _look(button)
    await pilot.hover(button)
    await pilot.pause()
    return rest, _look(button)


class NewProjectModalVariantTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_project_is_a_warning_operation_and_cancel_is_default(self) -> None:
        app = _ModalApp()
        async with app.run_test(size=(140, 50)) as pilot:
            await app.push_screen(NewProjectModal())
            await pilot.pause()
            modal = app.screen
            create = modal.query_one(f"#{PROJECT_NAME_CREATE_ID}", Button)
            cancel = modal.query_one(f"#{PROJECT_NAME_CANCEL_ID}", Button)
            self.assertEqual(
                [(button.id, button.label.plain, button.variant) for button in modal.query(Button)],
                [(PROJECT_NAME_CREATE_ID, "Create Project", "warning"), (PROJECT_NAME_CANCEL_ID, "Cancel", "default")],
            )
            self.assertEqual(create.styles.background, _color(app, "warning"))
            create_background = create.styles.background
            cancel_background = cancel.styles.background

            app.pop_screen()
            await app.push_screen(RenameActiveProjectModal("Project"))
            await pilot.pause()
            other_cancel = app.screen.query_one(f"#{PROJECT_RENAME_ACTIVE_CANCEL_ID}", Button)
            self.assertEqual(other_cancel.variant, "default")
            self.assertEqual(cancel_background, other_cancel.styles.background)
            self.assertNotEqual(create_background, other_cancel.styles.background)


class ModalCancelStyleTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_project_and_trash_cancel_match_the_other_cancels(self) -> None:
        app = _ModalApp()
        async with app.run_test(size=(140, 50)) as pilot:
            await app.push_screen(RenameActiveProjectModal("Project"))
            await pilot.pause()
            reference_button = app.screen.query_one(f"#{PROJECT_RENAME_ACTIVE_CANCEL_ID}", Button)
            reference = reference_button.styles.background
            reference_rest, reference_hover = await _look_at_rest_and_hover(pilot, reference_button)
            self.assertNotEqual(reference_rest, reference_hover)
            app.pop_screen()
            for modal, cancel_id in (
                (DeleteProjectConfirmModal(ProjectRecord("Project", "project")), PROJECT_DELETE_CANCEL_ID),
                (TrashDocumentModal("Draft", "draft"), TRASH_CANCEL_ID),
            ):
                with self.subTest(modal=type(modal).__name__):
                    await app.push_screen(modal)
                    await pilot.pause()
                    cancel = modal.query_one(f"#{cancel_id}", Button)
                    self.assertEqual((cancel.label.plain, cancel.variant), ("Cancel", "default"))
                    self.assertEqual(cancel.styles.background, reference)
                    self.assertNotEqual(cancel.styles.background, _color(app, "warning"))
                    self.assertEqual(await _look_at_rest_and_hover(pilot, cancel), (reference_rest, reference_hover))
                    if cancel_id == TRASH_CANCEL_ID:
                        self.assertTrue(cancel.has_class("trash-modal-button", "trash-modal-side-button"))
                        restore = modal.query_one("#trash-restore", Button)
                        self.assertEqual(cancel.region.size, restore.region.size)
                        self.assertEqual(cancel.region.y, restore.region.y)
                    app.pop_screen()
                    await pilot.pause()

    async def test_choice_modal_cancel_choices_use_the_default_style(self) -> None:
        self.assertEqual(ChoiceModal.choice_button("cancel", "Cancel").variant, "default")
        self.assertEqual(ChoiceModal.choice_button("later", "Continue with keyword search").variant, "default")
        for factory in (
            lambda: ProjectUnlockModal(creating=True),
            ChangeProjectPasswordModal,
            ProjectRecoveryModal,
            lambda: ProjectUnlockModal(creating=False),
        ):
            app = _ModalApp()
            async with app.run_test(size=(120, 52)) as pilot:
                modal = factory()
                with self.subTest(modal=type(modal).__name__, creating=getattr(modal, "creating", None)):
                    await app.push_screen(modal)
                    await pilot.pause()
                    cancel = modal.query_one("#trust-cancel", Button)
                    self.assertEqual((cancel.label.plain, cancel.variant), ("Cancel", "default"))
                    self.assertNotEqual(cancel.styles.background, _color(app, "warning"))


    async def test_cancel_download_is_a_yellow_operation_and_close_stays_black(self) -> None:
        self.assertEqual(SearchDownloadModal.choice_button("cancel_download", "Cancel Download").variant, "warning")
        self.assertEqual(SearchDownloadModal.choice_button("close", "Close").variant, "default")
        progress = DownloadProgress(state="downloading", received=20, total=100, message="Downloading Nomic Q8.")
        app = _ModalApp()
        async with app.run_test(size=(100, 35)) as pilot:
            modal = SearchDownloadModal(SimpleNamespace(snapshot=lambda: progress))
            await app.push_screen(modal)
            await pilot.pause()
            cancel = modal.query_one("#trust-cancel_download", Button)
            self.assertEqual((str(cancel.label), cancel.variant), ("Cancel Download", "warning"))
            self.assertEqual(cancel.styles.background, _color(app, "warning"))
            close = modal.query_one("#trust-close", Button)
            self.assertEqual((str(close.label), close.variant), ("Close", "default"))
            self.assertEqual(close.styles.background, _color(app, "surface"))


class EveryCancelSharesOneStyleTests(unittest.IsolatedAsyncioTestCase):
    """Every Cancel control (and the black download-progress Close) looks like the reference modal Cancel at rest and on hover."""

    @staticmethod
    def _cases():
        from exegesis_textual.layout.import_modals import ImportProgressModal
        from exegesis_textual.layout.modals import ModelSettingsModal, RenameChatModal, SummaryProgressModal
        from exegesis_textual.layout.project_modals import (
            DeleteFolderConfirmModal,
            DuplicateDocumentModal,
            PermanentDeleteTrashConfirmModal,
        )
        from exegesis_textual.layout.trust_modals import SettingsPickerModal
        from exegesis_textual.services.model_settings import ModelSettings

        def security_picker():
            picker = SettingsPickerModal("Project Security", "Security.", (
                ("password", "Change password"), ("lock", "Lock project"), ("close", "Cancel")), {})
            picker.add_class("project-security")
            return picker

        progress = DownloadProgress(state="downloading", received=20, total=100, message="Downloading Nomic Q8.")
        return (
            ("new project", NewProjectModal, f"#{PROJECT_NAME_CANCEL_ID}"),
            ("delete project", lambda: DeleteProjectConfirmModal(ProjectRecord("Project", "project")), f"#{PROJECT_DELETE_CANCEL_ID}"),
            ("move folder to trash", lambda: DeleteFolderConfirmModal("Folder", 2), f"#{PROJECT_DELETE_CANCEL_ID}"),
            ("delete forever", lambda: PermanentDeleteTrashConfirmModal("Draft"), f"#{PROJECT_DELETE_CANCEL_ID}"),
            ("trash", lambda: TrashDocumentModal("Draft", "draft"), f"#{TRASH_CANCEL_ID}"),
            ("duplicate document", lambda: DuplicateDocumentModal("memo.md", "memos/memo.md"), "#duplicate-cancel"),
            ("protect project", lambda: ProjectUnlockModal(creating=True), "#trust-cancel"),
            ("unlock project", lambda: ProjectUnlockModal(creating=False), "#trust-cancel"),
            ("change password", ChangeProjectPasswordModal, "#trust-cancel"),
            ("recover access", ProjectRecoveryModal, "#trust-cancel"),
            ("choice modal", lambda: ChoiceModal("Move All Projects", "Move?", (("move", "Move Projects"), ("cancel", "Cancel")),
                                                 button_variants={"move": "warning", "cancel": "default"}), "#trust-cancel"),
            ("project security picker", security_picker, "#trust-close"),
            ("download progress close", lambda: SearchDownloadModal(SimpleNamespace(snapshot=lambda: progress)), "#trust-close"),
            ("rename chat", lambda: RenameChatModal("Chat"), "#chat-rename-cancel"),
            ("summary progress", lambda: SummaryProgressModal(size="short", title="Draft", chat_slug="chat"), "#summary-progress-cancel"),
            ("model settings", lambda: ModelSettingsModal(settings=ModelSettings(), has_api_key=False), "#model-settings-cancel"),
            ("import progress", lambda: ImportProgressModal(total=3, category="memo"), "#import-progress-cancel"),
        )

    async def _reference(self, app: App, pilot) -> tuple[tuple[object, ...], tuple[object, ...]]:
        await app.push_screen(RenameActiveProjectModal("Project"))
        await pilot.pause()
        reference = await _neutral_look(app, pilot, app.screen.query_one(f"#{PROJECT_RENAME_ACTIVE_CANCEL_ID}", Button))
        app.pop_screen()
        await pilot.pause()
        return reference

    async def test_every_cancel_matches_the_reference_at_rest_and_on_hover(self) -> None:
        app = _ModalApp()
        async with app.run_test(size=(160, 60)) as pilot:
            reference = await self._reference(app, pilot)
            self.assertNotEqual(reference[0], reference[1])
            for name, factory, selector in self._cases():
                with self.subTest(control=name):
                    modal = factory()
                    await app.push_screen(modal)
                    await pilot.pause()
                    cancel = modal.query_one(selector, Button)
                    self.assertEqual(cancel.variant, "default")
                    self.assertEqual(await _neutral_look(app, pilot, cancel), reference)
                    app.pop_screen()
                    await pilot.pause()

    async def test_close_skip_and_keyword_search_match_the_reference_cancel(self) -> None:
        from exegesis_textual.layout.project_modals import DuplicateDocumentModal
        from exegesis_textual.layout.trust_modals import ReadOnlyTextModal, SettingsPickerModal

        def batch_duplicate():
            return DuplicateDocumentModal("memo.md", "memos/memo.md", cancel_label="Skip", cancel_result=("skip", None),
                                          skip_all_label="Skip all", skip_all_result=("skip_all", None))

        cases = (
            ("settings close", lambda: SettingsPickerModal("Settings", "Settings.", (("models", "Model Settings"), ("close", "Close")), {}), "#trust-close"),
            ("read-only close", lambda: ReadOnlyTextModal("History", "text"), "#trust-close"),
            ("keyword search", lambda: ChoiceModal("Local Search", "Set up?", (("download", "Download now"), ("later", "Continue with keyword search"))), "#trust-later"),
            ("batch skip", batch_duplicate, "#duplicate-cancel"),
            ("skip all", batch_duplicate, "#duplicate-skip-all-import"),
        )
        app = _ModalApp()
        async with app.run_test(size=(160, 60)) as pilot:
            reference = await self._reference(app, pilot)
            for name, factory, selector in cases:
                with self.subTest(control=name):
                    modal = factory()
                    await app.push_screen(modal)
                    await pilot.pause()
                    control = modal.query_one(selector, Button)
                    self.assertEqual(control.variant, "default")
                    self.assertEqual(await _neutral_look(app, pilot, control), reference)
                    app.pop_screen()
                    await pilot.pause()

    async def test_compact_card_cancel_uses_the_shared_cancel_colours(self) -> None:
        app = _ModalApp()
        async with app.run_test(size=(160, 60)) as pilot:
            reference = await self._reference(app, pilot)
        card_app = ActionRequestCancelStyleTests._panel(HistoryActionRequestEntry("create_memo", "New memo", "Create a memo?"))
        async with card_app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            cancel = card_app.query_one("#action-request-cancel", Button)
            card_app.set_focus(None)
            await pilot.hover(card_app.screen, offset=(0, 0))
            await pilot.pause()
            rest = cancel.styles
            self.assertEqual((rest.background, rest.color), reference[0][:2])
            await pilot.hover(cancel)
            await pilot.pause()
            self.assertEqual((cancel.styles.background, cancel.styles.color), reference[1][:2])


class ActionRequestCancelStyleTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _panel(entry: HistoryActionRequestEntry) -> App:
        class Panel(App):
            CSS = SHELL_CSS

            def compose(self) -> ComposeResult:
                yield ActionRequestCard(entry)

        return Panel()

    async def test_confirmation_card_cancel_is_compact_default(self) -> None:
        app = self._panel(HistoryActionRequestEntry("create_memo", "New memo", "Create a memo?"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            confirm = app.query_one("#action-request-confirm", Button)
            cancel = app.query_one("#action-request-cancel", Button)
            self.assertTrue(cancel.has_class("compact-action-default"))
            self.assertFalse(cancel.has_class("compact-action-warning"))
            self.assertEqual(cancel.styles.background, _color(app, "surface"))
            self.assertNotEqual(cancel.styles.background, _color(app, "warning"))
            self.assertEqual((cancel.region.height, cancel.region.y), (1, confirm.region.y))
            self.assertEqual(cancel.styles.border_top[0], confirm.styles.border_top[0])

    async def test_conflict_card_cancel_option_is_compact_default(self) -> None:
        result = conflict_card_result(
            action_id="rename_project", label="Rename project", message="Choose another name.",
            payload={}, input_name="duplicate_name",
        )
        options = result.card["options"]
        self.assertEqual([(option["label"], option["classes"]) for option in options], [
            ("Replace", "compact-action-error"), ("Rename", "compact-action-warning"), ("Cancel", "compact-action-default"),
        ])
        app = self._panel(HistoryActionRequestEntry(
            "rename_project", "Rename project", "Choose another name.", options=tuple(options), input_name="duplicate_name",
        ))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            cancel = app.query_one("#action-request-option-2", Button)
            self.assertEqual(str(cancel.label), "Cancel")
            self.assertEqual(cancel.styles.background, _color(app, "surface"))
            self.assertEqual(cancel.region.height, 1)


class ActionColourRuleTests(unittest.IsolatedAsyncioTestCase):
    def test_action_request_confirm_takes_the_colour_of_its_action(self) -> None:
        self.assertEqual(action_confirm_classes("permanently_delete_trash_item"), "compact-action-error")
        for action_id in ("move_document_to_trash", "restore_trash_item", "create_memo", "rename_project", "compact_chat"):
            self.assertEqual(action_confirm_classes(action_id), "compact-action-warning", action_id)
        for action_id in ("draft_into_document", "rewrite_selection", "document_history", "unknown_action"):
            self.assertEqual(action_confirm_classes(action_id), "compact-action-primary", action_id)

    async def test_permanent_delete_confirm_is_red(self) -> None:
        app = ActionRequestCancelStyleTests._panel(HistoryActionRequestEntry(
            "permanently_delete_trash_item", "Delete forever", "Delete the item?"))
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            confirm = app.query_one("#action-request-confirm", Button)
            self.assertEqual(confirm.styles.background, _color(app, "error"))
            self.assertEqual(confirm.region.height, 1)

    def test_conflict_replace_is_red_only_where_nothing_is_kept(self) -> None:
        for action_id, expected in (("create_memo", "compact-action-warning"), ("restore_trash_item", "compact-action-warning"),
                                    ("update_selected_project_item", "compact-action-warning"), ("rename_project", "compact-action-error")):
            options = conflict_card_result(action_id=action_id, label="Conflict", message="Exists.", payload={}).card["options"]
            self.assertEqual(options[0]["classes"], expected, action_id)

    def test_modal_operation_and_opener_variants(self) -> None:
        from exegesis_textual.layout.trust_modals import SettingsPickerModal
        self.assertEqual(ProjectUnlockModal(creating=True)._configured_choice_button("unlock", "Create").variant, "warning")
        self.assertEqual(ChangeProjectPasswordModal()._configured_choice_button("unlock", "Set Password").variant, "warning")
        self.assertEqual(ProjectRecoveryModal()._configured_choice_button("recover", "Create New Password").variant, "warning")
        self.assertEqual(ProjectUnlockModal(creating=False)._configured_choice_button("unlock", "Unlock").variant, "primary")
        self.assertEqual(ProjectUnlockModal.choice_button("forgot", "Forgot Password").variant, "error")
        self.assertEqual(ChoiceModal.choice_button("download", "Download now").variant, "warning")
        picker = SettingsPickerModal("Project Security", "Security.", (("forget", "Forget saved password"), ("lock", "Lock project")), {})
        picker.add_class("project-security")
        self.assertEqual([button.variant for button in picker.buttons()], ["error", "warning"])


class CloseTabFollowsUnsavedChangesTests(unittest.IsolatedAsyncioTestCase):
    """Close tab saves first, so it is yellow while the active document has unsaved changes and blue when clean."""

    async def test_close_tab_turns_yellow_on_typing_and_blue_after_save_and_on_a_clean_tab(self) -> None:
        import os
        import tempfile
        from unittest.mock import patch

        from textual.widgets import TabbedContent

        from exegesis_textual.panes.document_pane import DOCUMENT_CLOSE_BUTTON_ID, DOCUMENT_TABBED_CONTENT_ID
        from test_terminal_mistral_chat import FakeBackend, ShellWorkflowTestApp

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXEGESIS_TEXTUAL_PROJECTS_DIR": tmp}):
            app = ShellWorkflowTestApp(FakeBackend(configured=True))
            async with app.run_test() as pilot:
                await pilot.pause()
                close = app.query_one(f"#{DOCUMENT_CLOSE_BUTTON_ID}", Button)

                def look() -> tuple[bool, bool, object]:
                    return close.has_class("compact-action-warning"), close.has_class("compact-action-primary"), close.styles.background

                blue = (False, True, _color(app, "primary"))
                yellow = (True, False, _color(app, "warning"))
                self.assertEqual(look(), blue)
                created = []
                for _ in range(2):
                    before = set(app._document_id_by_slug)
                    await app._create_project_document("Drafts")
                    await pilot.pause()
                    created += [slug for slug in app._document_id_by_slug if slug not in before]
                first, second = created
                self.assertEqual(look(), blue)

                app.query_one(f"#document-editor-{second}").text = "# Edited\n\nNot saved yet.\n"
                await pilot.pause()
                self.assertIn(second, app._dirty_document_slugs)
                self.assertEqual(look(), yellow)
                self.assertEqual(close.region.height, 1)

                tabs = app.query_one(f"#{DOCUMENT_TABBED_CONTENT_ID}", TabbedContent)
                tabs.active = first
                await pilot.pause()
                self.assertEqual(look(), blue)
                tabs.active = second
                await pilot.pause()
                self.assertEqual(look(), yellow if second in app._dirty_document_slugs else blue)

                await pilot.press("ctrl+s")
                await pilot.pause()
                self.assertNotIn(second, app._dirty_document_slugs)
                self.assertEqual(look(), blue)


if __name__ == "__main__":
    unittest.main()
