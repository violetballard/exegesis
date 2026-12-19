from __future__ import annotations

from exegesis_textual.layout.trust_modals import ChoiceModal, SettingsPickerModal, SharingPreferenceModal, ResearchConsentModal
from exegesis_textual.services import setup


class OnboardingPrivacyControllerMixin:
    """First-launch setup, the settings picker, view sharing and research consent."""

    async def _run_setup_steps(self) -> bool:
        root = self._repo_root()
        if setup.needs_setup_step("privacy", root):
            result = await self.push_screen_wait(ChoiceModal("Data Handling", setup.DATA_HANDLING_NOTICE,
                (("ack", "I Understand"), ("quit", "Quit")), markdown=True))
            if result != "ack":
                self.exit()
                return False
            setup.complete_setup_step("privacy", repo_root=root)
            self._data_handling_acknowledged = True
            self._sync_workspace_availability()
        if setup.needs_setup_step("models", root):
            await self._open_model_settings(first_launch=True)
            backend = self._model_backend()
            setup.complete_setup_step("models", skipped=not backend or not backend.is_configured(), repo_root=root)
        if setup.needs_setup_step("search", root):
            await self.action_local_search_settings(first_launch=True)
            setup.complete_setup_step("search", skipped=not setup.model_download_allowed(root), repo_root=root)
        if setup.needs_setup_step("sharing", root):
            if not await self.action_privacy_settings(required=True):
                return False
        if setup.needs_research_consent(root):
            if not await self._choose_research_consent():
                return False
        return True

    async def action_settings(self) -> None:
        actions = {key: lambda action=action: self.dispatch_app_action(action, source="button")
                   for key, action in (("models", "model_settings"), ("search", "local_search_settings"),
                                       ("privacy", "privacy_settings"), ("security", "project_security"),
                                       ("history", "document_history"))}
        await self.push_screen_wait(SettingsPickerModal("Settings", "Settings apply to this device. Project security is separate from provider API keys.", (
            ("models", "Model Settings"), ("search", "Local Search"),
            ("privacy", "Privacy & Sharing"), ("security", "Project Security"),
            ("history", "Document History"), ("close", "Close"),
        ), actions))

    async def action_privacy_settings(self, *, required: bool = False) -> bool:
        while True:
            choice = await self.push_screen_wait(SharingPreferenceModal(
                required=required, current_choice=setup.view_sharing_choice(self._repo_root())))
            if choice not in {"share", "dont_share"}:
                if required:
                    self.exit()
                return False
            try:
                setup.save_sharing_preference(choice == "share", self._repo_root())
                setup.complete_setup_step("sharing", repo_root=self._repo_root())
                from exegesis_textual.workflow.workflow_pane import WorkflowPane
                self.query_one(WorkflowPane)._render_chat(self.query_one(WorkflowPane).active_chat.slug)
            except OSError:
                self._set_status("Sharing choice could not be saved. Please retry.")
                if required:
                    continue
                return False
            if choice == "share":
                if not await self._choose_research_consent():
                    return False
            else:
                self._sharing_choice_recorded = True
                self._sync_workspace_availability()
                self._set_status("View sharing is off.")
            return True

    async def _choose_research_consent(self) -> bool:
        root = self._repo_root()
        if setup.view_sharing_choice(root) != "share":
            return False
        while True:
            choice = await self.push_screen_wait(ResearchConsentModal(setup.research_consent_choice(root)))
            if choice not in {"consent", "decline"}:
                self.exit()
                return False
            try:
                setup.save_research_consent(choice == "consent", root)
            except (OSError, ValueError):
                self._set_status("Research choice could not be saved. Please retry.")
                continue
            self._sharing_choice_recorded = True
            self._sync_workspace_availability()
            self._set_status("Research consent saved locally; uploads are not connected yet." if choice == "consent"
                             else "Research participation is off. Your view-sharing choice remains enabled.")
            return True
