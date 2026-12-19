"""Small scrollable setup/security screens sharing one modal layout."""
from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, ProgressBar
from textual.widgets.button import ButtonVariant

from exegesis_textual.services.project_security import ProjectCredentials
from exegesis_textual.widgets import SystemClipboardInput as Input
from exegesis_textual.widgets.presentation import ViewMarkdown as Markdown, ViewStatic as Static


class ChoiceModal(ModalScreen[object]):
    DEFAULT_CSS = """
    ChoiceModal { align: center middle; }
    ChoiceModal .trust-dialog { width: 92; max-width: 94%; height: auto;
        max-height: 100%; border: round $accent; padding: 1 2; }
    ChoiceModal .trust-content { height: auto; }
    ChoiceModal .trust-content.markdown-notice { scrollbar-gutter: stable; }
    ChoiceModal Static { height: auto; margin-bottom: 1; }
    ChoiceModal .trust-content > *:last-child { margin-bottom: 0; }
    ChoiceModal .trust-title { text-style: bold; }
    ChoiceModal.unlock-failed .trust-dialog, ChoiceModal.security-failed .trust-dialog,
    ChoiceModal.operation-failed .trust-dialog { border: round $error; }
    ChoiceModal.unlock-failed #trust-message, ChoiceModal.security-failed #trust-message,
    ChoiceModal.operation-failed #trust-message { color: $error; }
    ChoiceModal .trust-actions { height: auto; margin-top: 1; layout: grid; grid-size: 2;
        grid-columns: 1fr 1fr; grid-rows: 3; grid-gutter: 1; }
    ChoiceModal .trust-actions.single-action { layout: horizontal; align-horizontal: center; }
    ChoiceModal .trust-actions.single-action Button { width: 24; max-width: 100%; }
    ChoiceModal Button { width: 1fr; min-width: 0; }
    ChoiceModal Input, ChoiceModal Checkbox { margin-bottom: 1; }
    ChoiceModal Markdown { height: auto; margin: 0; }
    ChoiceModal .recovery-key-row { height: auto; }
    ChoiceModal #project-recovery-loss-warning { color: $error; }
    ChoiceModal .recovery-key-row Input { width: 1fr; }
    ChoiceModal #project-recovery-copy { border: tall $primary; height: 3; }
    ChoiceModal .recovery-key-row Button { width: 10; margin-left: 1; }
    """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, title: str, message: str, choices: tuple[tuple[str, str], ...], *, markdown: bool = False,
                 button_variants: dict[str, ButtonVariant] | None = None) -> None:
        super().__init__()
        self.title_text, self.message_text, self.choices = title, message, choices
        self.markdown = markdown
        self.button_variants = dict(button_variants or {})

    def compose(self) -> ComposeResult:
        with Vertical(classes="trust-dialog"):
            if self.title_text:
                yield Static(self.title_text, markup=False, classes="trust-title")
            # Text wraps at the same width before and after a height-only resize.
            with VerticalScroll(classes="trust-content markdown-notice" if self.markdown else "trust-content"):
                if self.markdown:
                    yield Markdown(self.message_text, id="trust-message", open_links=False)
                else:
                    yield Static(self.message_text, id="trust-message", markup=False)
                yield from self.fields()
            with Horizontal(classes="trust-actions single-action" if len(self.choices) == 1 else "trust-actions"):
                yield from self.buttons()

    def buttons(self) -> ComposeResult:
        for action, label in self.choices:
            yield self._configured_choice_button(action, label)

    def _configured_choice_button(self, action: str, label: str) -> Button:
        button = self.choice_button(action, label)
        if action in self.button_variants:
            button.variant = self.button_variants[action]
        return button

    @staticmethod
    def choice_button(action: str, label: str) -> Button:
        # Blue confirms without changing anything, yellow runs an operation, black declines or
        # dismisses like Cancel, and red is for permanent acts and rejections.
        variant = ("error" if action == "quit" else "default" if action in {"cancel", "later", "close"}
                   else "warning" if action == "download" else "primary")
        return Button(label, id=f"trust-{action}", variant=variant)

    async def set_choices(self, choices: tuple[tuple[str, str], ...]) -> None:
        if not self.is_mounted or not self.is_attached or self.choices == choices:
            return
        self.choices = choices
        actions = self.query_one(".trust-actions")
        actions.set_class(len(choices) == 1, "single-action")
        await actions.remove_children()
        if not self.is_mounted or not self.is_attached:
            return
        await actions.mount(*(self._configured_choice_button(action, label) for action, label in choices))
        self._fit_content()

    def fields(self) -> ComposeResult:
        yield from ()

    def on_mount(self) -> None:
        self._fit_content()
        inputs = list(self.query(Input))
        if inputs:
            inputs[0].focus()
        elif self.choices:
            self.query_one(f"#trust-{self.choices[0][0]}", Button).focus()

    def on_resize(self) -> None:
        self.call_after_refresh(self._fit_content)

    def _fit_content(self) -> None:
        if not self.is_mounted or not self.is_attached:
            return
        dialog = self.query_one(".trust-dialog")
        if not dialog.styles.height.is_auto:
            return
        # Bound the scroll area against the screen, not its auto-sized parent.
        maximum = max(1, self.app.size.height - 2)
        titles = list(self.query(".trust-title"))
        title_height = (titles[0].outer_size.height or 1) + titles[0].styles.margin.height if titles else 0
        rows = (len(self.choices) + 1) // 2
        actions_height = rows * 3 + max(0, rows - 1) + self.query_one(".trust-actions").styles.margin.height
        dialog.styles.max_height = maximum
        self.query_one(".trust-content").styles.max_height = max(
            1, maximum - dialog.styles.gutter.height - title_height - actions_height
        )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        event.prevent_default()
        inputs = [item for item in self.query(Input) if item.display and not item.is_disabled]
        index = inputs.index(event.input)
        if index + 1 < len(inputs):
            inputs[index + 1].focus()
        elif self.choices:
            self.choose(self.choices[0][0])

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.choose((event.button.id or "").removeprefix("trust-"))

    def choose(self, action: str) -> None:
        self.dismiss(action)


class ProjectMoveProgressModal(ChoiceModal):
    def action_cancel(self) -> None:
        pass


class GeneratedReadOnlyViewModal(ChoiceModal):
    """A schema-validated composition; actionable generated views need a binder."""
    def __init__(self, payload, *, a2ui_version: int = 1):
        import asyncio
        import json
        from exegesis_shared.contracts.cards import A2UI_VERSION, validate_bounded_primitive_blocks, validate_generic_card
        if type(a2ui_version) is not int or a2ui_version != A2UI_VERSION:
            raise ValueError("Unsupported A2UI version")
        encoded = json.dumps(payload, allow_nan=False)
        if len(encoded.encode("utf-8")) > 65536:
            raise ValueError("Generated view exceeds display capability")
        self.payload = json.loads(encoded)
        if type(self.payload) is not dict or self.payload.get("type") != "GenericCard":
            raise ValueError("Generated read-only view requires an A2UI GenericCard")
        if set(self.payload) - {"type", "title", "blocks", "actions"}:
            raise ValueError("Unsupported read-only generated view fields")
        validate_generic_card(self.payload, strict_actions=True)
        validate_bounded_primitive_blocks(self.payload["blocks"])
        if self.payload.get("actions"):
            raise ValueError("This presenter supports read-only generated views")
        self.rendered = asyncio.Event()
        self.render_recorded = False
        super().__init__(self.payload["title"], "", (("close", "Close"),))

    def compose(self):
        from exegesis_textual.cards.promotion_preview import PrimitiveBlocks
        with Vertical(classes="trust-dialog"):
            yield Static(self.title_text, markup=False, classes="trust-title")
            with VerticalScroll(classes="trust-content"):
                yield PrimitiveBlocks(self.payload["blocks"])
            with Horizontal(classes="trust-actions single-action"):
                yield from self.buttons()

    def on_mount(self):
        super().on_mount()
        self.call_after_refresh(self.rendered.set)


class SettingsPickerModal(ChoiceModal):
    """Keep the originating picker mounted while an awaited subsection is open."""
    DEFAULT_CSS = """
    SettingsPickerModal .security-cancel-row { column-span: 2; height: 3; align-horizontal: center; }
    SettingsPickerModal .security-cancel-row Button { width: 24; max-width: 100%; }
    """
    def __init__(self, title, message, choices, actions):
        super().__init__(title, message, choices)
        self._actions = actions
        self._busy = False

    def buttons(self) -> ComposeResult:
        if not self.has_class("project-security"):
            yield from super().buttons()
            return
        variants = {"password": "warning", "recovery": "error", "forget": "error", "lock": "warning", "close": "default"}
        for action, label in self.choices:
            button = self.choice_button(action, label)
            if action in variants:
                button.variant = variants[action]
            if action == "close":
                with Horizontal(classes="security-cancel-row"):
                    yield button
            else:
                yield button

    def choose(self, action: str) -> None:
        if self._busy:
            return
        if action not in self._actions:
            super().choose(action)
            return
        self._busy = True
        self.query_one(".trust-dialog").disabled = True
        self.run_worker(self._open_section(action), group="settings-section", exclusive=True)

    async def _open_section(self, action: str) -> None:
        try:
            await self._actions[action]()
        except Exception:
            self.notify("Could not finish this settings change. Please retry.", severity="error")
        finally:
            self._busy = False
            if self.is_attached:
                self.query_one(".trust-dialog").disabled = False
                if self.app.screen is self:
                    self.query_one(f"#trust-{action}", Button).focus()

    def action_cancel(self) -> None:
        if not self._busy:
            super().action_cancel()


class SearchDownloadModal(ChoiceModal):
    DEFAULT_CSS = """
    SearchDownloadModal .download-fields { height: auto; }
    SearchDownloadModal #search-download-progress { width: 100%; }
    SearchDownloadModal #search-download-progress #bar { width: 1fr; }
    SearchDownloadModal #trust-message { min-height: 1; }
    SearchDownloadModal #search-download-intro { display: none; }
    SearchDownloadModal.introduction #search-download-intro { display: block; }
    SearchDownloadModal.introduction #trust-message,
    SearchDownloadModal.introduction .download-fields { display: none; }
    """

    def __init__(self, download=None, *, introduction: str | None = None,
                 start_download=None, download_label: str = "Download Now") -> None:
        self.download = download
        self._introduction = introduction
        self._start_download = start_download
        self._starting = False
        self._last_progress = None
        progress_choices = (("close", "Close"), ("cancel_download", "Cancel Download"))
        intro_choices = (("download", download_label), ("later", "Continue with keyword search"))
        self._all_choices = intro_choices + progress_choices if introduction is not None else progress_choices
        super().__init__("Local Search", introduction or "Preparing model download...",
                         intro_choices if introduction is not None else progress_choices)
        self.set_class(introduction is not None, "introduction")

    @staticmethod
    def choice_button(action: str, label: str) -> Button:
        if action in {"download", "later"}:
            return ChoiceModal.choice_button(action, label)
        # Cancelling the download stops an operation (yellow); Close only dismisses the window (black).
        variant = "warning" if action == "cancel_download" else "default" if action == "close" else "primary"
        return Button(label, id=f"trust-{action}", variant=variant)

    def fields(self) -> ComposeResult:
        if self._introduction is not None:
            yield Markdown(self._introduction, id="search-download-intro", open_links=False)
        with Vertical(classes="download-fields"):
            yield ProgressBar(total=None, show_eta=False, id="search-download-progress")
            yield Static("", id="search-download-bytes", markup=False)

    def buttons(self) -> ComposeResult:
        visible = dict(self.choices)
        for action, label in self._all_choices:
            button = self.choice_button(action, label)
            button.display = action in visible
            yield button

    async def set_choices(self, choices: tuple[tuple[str, str], ...]) -> None:
        if not self.is_mounted or not self.is_attached or choices == self.choices:
            return
        with self.app.batch_update():
            self.choices = choices
            self.query_one(".trust-actions").set_class(len(choices) == 1, "single-action")
            visible = {f"trust-{action}" for action, _ in choices}
            for button in self.query(".trust-actions Button"):
                button.display = button.id in visible
            self._fit_content()

    def choose(self, action: str) -> None:
        if action != "download":
            super().choose(action)
        elif not self._starting:
            self._starting = True
            self.run_worker(self._begin_download(), group="download-start", exclusive=True)

    async def _begin_download(self) -> None:
        try:
            self.download = self._start_download()
        except Exception:
            self._starting = False
            self.notify("Download could not start. Check settings access and retry.", severity="error")
            return
        with self.app.batch_update():
            self.remove_class("introduction")
            self.query_one(".trust-content").scroll_home(animate=False)
            await self.set_choices((("close", "Close"), ("cancel_download", "Cancel Download")))
            await self._refresh_progress()
            self.query_one("#trust-close", Button).focus()

    def on_mount(self) -> None:
        super().on_mount()
        self.set_interval(0.2, self._refresh_progress)
        self.call_after_refresh(self._refresh_progress)

    async def _refresh_progress(self) -> None:
        if not self.is_mounted or not self.is_attached or self.download is None:
            return
        progress = self.download.snapshot()
        if progress == self._last_progress:
            return
        previous = self._last_progress
        self._last_progress = progress
        with self.app.batch_update():
            await self._apply_progress_snapshot(previous, progress)

    async def _apply_progress_snapshot(self, previous, progress) -> None:
        """Update only the widgets whose part of the download snapshot changed."""
        if previous is None or previous.message != progress.message:
            self.query_one("#trust-message", Static).update(progress.message)
        self._update_progress_bar(progress)
        if previous is None or (previous.received, previous.total) != (progress.received, progress.total):
            self.query_one("#search-download-bytes", Static).update(
                f"{progress.received / 1_000_000:.1f} / {progress.total / 1_000_000:.1f} MB")
        if progress.state in {"ready", "failed", "cancelled"}:
            await self.set_choices((("close", "Close"),))
            if previous is None or previous.state != progress.state:
                self.query_one("#trust-close", Button).focus()

    def _update_progress_bar(self, progress) -> None:
        bar = self.query_one("#search-download-progress", ProgressBar)
        total = progress.total if progress.total > 0 else None
        received = min(progress.received, progress.total) if total else progress.received
        if (bar.total, bar.progress) != (total, received):
            bar.update(total=total, progress=received)


class SharingPreferenceModal(ChoiceModal):
    def __init__(self, *, required: bool, current_choice: str | None = None) -> None:
        from exegesis_textual.services.setup import SHARING_NOTICE
        self.required, self.current_choice = required, current_choice
        super().__init__("Privacy & Sharing", SHARING_NOTICE,
                         (("share", "Share views"), ("dont_share", "Don't share")), markdown=True)

    def fields(self) -> ComposeResult:
        if self.current_choice:
            label = "Share views" if self.current_choice == "share" else "Don't share"
            yield Static(f"Current choice: {label}", markup=False)

    def on_mount(self) -> None:
        self.call_after_refresh(self._focus_choice)

    def _focus_choice(self) -> None:
        self.query_one(f"#trust-{self.current_choice or 'dont_share'}", Button).focus()

    def action_cancel(self) -> None:
        if not self.required:
            super().action_cancel()


class ResearchConsentModal(ChoiceModal):
    def __init__(self, current_consent: bool | None = None) -> None:
        from exegesis_textual.services.setup import RESEARCH_CONSENT_TITLE, RESEARCH_CONSENT_NOTICE
        self.current_consent = current_consent
        super().__init__(RESEARCH_CONSENT_TITLE, RESEARCH_CONSENT_NOTICE,
                         (("consent", "I consent"), ("decline", "I don't consent")), markdown=True)

    def fields(self) -> ComposeResult:
        if self.current_consent is not None:
            yield Static("Current choice: " + ("I consent" if self.current_consent else "I don't consent"), markup=False)

    def on_mount(self) -> None:
        self.call_after_refresh(lambda: self.query_one("#trust-decline", Button).focus())

    def action_cancel(self) -> None:
        pass


class _CredentialInputBase(ChoiceModal):
    """Shared handling for modals that collect a password or recovery key.

    Every exit path clears the password inputs so a typed secret never
    outlives the dialog, and validation errors replace the dialog message.
    """

    def _clear_password_fields(self) -> None:
        for field in self.query(Input):
            if field.password:
                field.value = ""

    def _show_validation_error(self, text: str) -> None:
        message = self.query_one("#trust-message", Static)
        message.add_class("validation-error")
        message.update(text)

    def _dismiss_clearing_secrets(self, result: object) -> None:
        self._clear_password_fields()
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.choose("cancel")


class ProjectUnlockModal(_CredentialInputBase):
    DEFAULT_CSS = """
    ProjectUnlockModal #trust-message.validation-error { color: $error; }
    ProjectUnlockModal .unlock-cancel-row { column-span: 2; height: 3; align-horizontal: center; }
    ProjectUnlockModal .unlock-cancel-row Button { width: 24; max-width: 100%; }
    """

    def __init__(self, *, creating: bool = False, error: str = "") -> None:
        self.creating = creating
        super().__init__(
            "Protect Project" if creating else "Unlock Project",
            error or ("Choose a long, unique project passphrase. A separate recovery key will be shown next."
                      if creating else "Enter your project password. Cancelling leaves the current project unchanged."),
            (("unlock", "Create" if creating else "Unlock"), ("cancel", "Cancel")),
            button_variants={"unlock": "warning"} if creating else None,
        )
        if not creating:
            self.choices = (("unlock", "Unlock"), ("forgot", "Forgot Password"), ("cancel", "Cancel"))

    def buttons(self) -> ComposeResult:
        if self.creating:
            yield from super().buttons()
            return
        yield self.choice_button("unlock", "Unlock")
        yield self.choice_button("forgot", "Forgot Password")
        with Horizontal(classes="unlock-cancel-row"):
            cancel = self.choice_button("cancel", "Cancel")
            cancel.variant = "default"
            yield cancel

    @staticmethod
    def choice_button(action: str, label: str) -> Button:
        if action == "forgot":
            return Button(label, id="trust-forgot", variant="error")
        return ChoiceModal.choice_button(action, label)

    def fields(self) -> ComposeResult:
        yield Static("Project password", markup=False)
        yield Input(password=True, id="project-password")
        if self.creating:
            yield Static("Confirm password", markup=False)
            yield Input(password=True, id="project-password-confirm")
        yield Checkbox("Remember password on this device using keyring", id="project-remember")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.prevent_default()
        if self.creating:
            super().on_input_submitted(event)
        else:
            event.stop()
            self.choose("unlock")

    def choose(self, action: str) -> None:
        if action == "forgot" and not self.creating:
            self._dismiss_clearing_secrets("forgot")
            return
        if action != "unlock":
            self._dismiss_clearing_secrets(None)
            return
        password = self.query_one("#project-password", Input).value
        if not password:
            self._show_validation_error("Enter a project password.")
            return
        if self.creating and password != self.query_one("#project-password-confirm", Input).value:
            self._show_validation_error("Passwords do not match.")
            return
        try:
            credentials = ProjectCredentials(
                password=password or None,
                remember=self.query_one("#project-remember", Checkbox).value,
            )
        except ValueError as exc:
            self._show_validation_error(str(exc))
            return
        self._dismiss_clearing_secrets(credentials)


class RecoveryKeyModal(ChoiceModal):
    LOSS_WARNING = "If you forget your password and lose the recovery key, you will be unable to access or restore your project."

    def __init__(self, recovery_key: str) -> None:
        self._recovery_key = recovery_key
        super().__init__("Project Recovery Key", "Keep this key outside the project, in a safe location. "
                         "It can unlock the project without its password in case you forget it. Do not include it in screenshots or support reports.",
                         (("ack", "I have saved the key"),))

    def fields(self) -> ComposeResult:
        yield Static(self.LOSS_WARNING, id="project-recovery-loss-warning", markup=False)
        with Horizontal(classes="recovery-key-row"):
            yield Input(value=self._recovery_key, read_only=True, id="project-recovery-copy")
            yield Button("Copy", id="project-recovery-copy-button", variant="primary")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        event.prevent_default()
        self.query_one("#trust-ack", Button).focus()

    def action_cancel(self) -> None:
        self.query_one("#trust-message", Static).update("Save the recovery key before continuing.")

    def choose(self, action: str) -> None:
        if action == "project-recovery-copy-button":
            from exegesis_textual.services.clipboard import write_system_clipboard
            self.app.copy_to_clipboard(self._recovery_key)
            copied = write_system_clipboard(self._recovery_key)
            button = self.query_one("#project-recovery-copy-button", Button)
            button.label = "Copied" if copied else "Retry"
            button.tooltip = ("Recovery key copied. Store it somewhere safe outside the project." if copied else
                              "System clipboard unavailable. Select the key and use your terminal's copy command.")
            return
        if action != "ack":
            return
        self._recovery_key = ""
        self.query_one("#project-recovery-copy", Input).value = ""
        self.dismiss("ack")


class ChangeProjectPasswordModal(ProjectUnlockModal):
    def __init__(self) -> None:
        super().__init__(creating=True)
        self.title_text = "Change Project Password"
        self.message_text = "Choose a new project password. Your recovery key and document contents stay unchanged."
        self.choices = (("unlock", "Set Password"), ("cancel", "Cancel"))


class ProjectRecoveryModal(_CredentialInputBase):
    def __init__(self, *, error: str = "") -> None:
        super().__init__("Recover Project Access",
            error or "Enter your recovery key to verify access, then set a new password. Cancel returns to password entry.",
            (("recover", "Create New Password"), ("cancel", "Cancel")), button_variants={"recover": "warning"})

    def fields(self) -> ComposeResult:
        yield Static("Recovery key", markup=False)
        yield Input(password=True, id="project-recovery")

    def choose(self, action: str) -> None:
        if action != "recover":
            self._dismiss_clearing_secrets(None)
            return
        key = self.query_one("#project-recovery", Input).value.strip()
        if not key:
            self._show_validation_error("Enter your recovery key.")
            return
        self._clear_password_fields()
        self.dismiss(ProjectCredentials(recovery_key=key))


class ReadOnlyTextModal(ChoiceModal):
    DEFAULT_CSS = """
    ReadOnlyTextModal .trust-dialog { height: 90%; padding: 1 2 0 2; }
    ReadOnlyTextModal .trust-content { height: 1fr; max-height: 100%; }
    ReadOnlyTextModal .trust-readonly { height: 1fr; min-height: 10; }
    ReadOnlyTextModal .trust-actions { height: 5; margin-top: 0; align: center middle; }
    ReadOnlyTextModal.formatted-history .trust-content { border: round $primary; padding: 0 1; }
    ReadOnlyTextModal.formatted-history .trust-readonly { height: auto; min-height: 0; }
    ReadOnlyTextModal.formatted-history MarkdownH2 { text-style: bold; color: $warning; }
    ReadOnlyTextModal.formatted-history MarkdownBlock,
    ReadOnlyTextModal.formatted-history MarkdownBulletList { margin: 0; }
    ReadOnlyTextModal.formatted-history MarkdownH3 { margin: 1 0 0 0; }
    ReadOnlyTextModal.formatted-history MarkdownH2 { margin: 1 0 0 0; }
    ReadOnlyTextModal.formatted-history MarkdownH2:first-child { margin-top: 0; }
    ReadOnlyTextModal.formatted-history HistoryTextBlock > Label { padding: 0 1; margin: 0; }
    ReadOnlyTextModal #history-source-status { height: auto; padding: 0 1; margin: 1 0; text-style: bold; }
    ReadOnlyTextModal #history-source-status.history-source-deleted { border: round $error; color: $error; }
    ReadOnlyTextModal #history-source-status.history-source-trashed { border: round $warning; color: $warning; }
    """

    def __init__(self, title: str, content: str, *, formatted: bool = False, source_status: str | None = None):
        self.content = content
        self.formatted = formatted
        self.source_status = source_status
        super().__init__(title, "Read-only local view. Select text to copy using the usual OS shortcuts.", (("close", "Close"),))
        self.set_class(formatted, "formatted-history")

    def compose(self) -> ComposeResult:
        if not self.formatted:
            yield from super().compose()
            return
        with Vertical(classes="trust-dialog"):
            yield Static(self.title_text, markup=False, classes="trust-title")
            yield Static(self.message_text, markup=False, id="trust-message")
            if self.source_status in {"trashed", "permanently_deleted"}:
                deleted = self.source_status == "permanently_deleted"
                label = "Deleted" if deleted else "In trash"
                yield Static(f"Source status: {label}. Retained read-only history.", markup=False,
                             id="history-source-status", classes="history-source-deleted" if deleted else "history-source-trashed")
            with VerticalScroll(classes="trust-content"):
                yield from self.fields()
            with Horizontal(classes="trust-actions single-action"):
                yield from self.buttons()

    def fields(self) -> ComposeResult:
        if self.formatted:
            from exegesis_textual.layout.history_view import HistoryMarkdown
            yield HistoryMarkdown(self.content, open_links=False, classes="trust-readonly")
            return
        from exegesis_textual.widgets.clipboard_input import SystemClipboardTextArea
        yield SystemClipboardTextArea(self.content, read_only=True, classes="trust-readonly")

    def action_copy_text(self) -> None:
        from exegesis_textual.services.clipboard import write_system_clipboard
        selected = self.get_selected_text()
        super().action_copy_text()
        if selected:
            write_system_clipboard(selected)
