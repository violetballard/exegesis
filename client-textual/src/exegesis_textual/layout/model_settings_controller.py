"""Model Settings modal round trip for the shell.

Opening the modal, persisting its result (credentials and settings), and the
project reopen that follows when the saved provider changes the active
confidentiality profile.
"""

from __future__ import annotations

from dataclasses import dataclass

from textual.widgets import Input
from textual.widgets.text_area import Selection

from exegesis_textual.layout.modals import ModelSettingsAction, ModelSettingsModal
from exegesis_textual.panes.document_pane import DocumentPane
from exegesis_textual.panes.project_pane import ProjectPane
from exegesis_textual.services.credentials import CredentialStoreError
from exegesis_textual.services.model_settings import LOCAL_OPENAI_PROVIDER, PROVIDER_OPTIONS, ModelSettings
from exegesis_textual.workflow.mistral_chat import MistralChatBackend
from exegesis_textual.workflow.workflow_pane import WorkflowPane

_COMPOSER_INPUT_SELECTOR = "#workflow-composer-input"


@dataclass(frozen=True)
class _ProfileReopenSnapshot:
    """Workspace view state captured before a profile-change reopen."""

    pending_input: str
    refused_composer_draft: str | None
    active_document_id: str | None
    documents: tuple[tuple[str, Selection], ...]


def _profile_for_settings(settings: ModelSettings) -> str:
    if settings.provider == LOCAL_OPENAI_PROVIDER and settings.local_endpoint_configured():
        return "confidential"
    return "standard"


def _open_slug_for(document_id_by_slug: dict[str, str], document_id: str | None) -> str | None:
    """Exact mapping lookup only; the reopen restores tabs it captured, so no alias resolution."""
    return next((slug for slug, value in document_id_by_slug.items() if value == document_id), None)


class ModelSettingsControllerMixin:
    async def _open_model_settings(self, *, first_launch: bool) -> None:
        backend = self._model_backend()
        if backend is None:
            self._set_status("Model Settings are available for the Mistral backend.")
            return
        settings = backend.model_settings()
        await backend.refresh_credentials()
        status = await self._trust_io(backend.credential_status)
        result = await self.push_screen_wait(
            ModelSettingsModal(
                settings=settings,
                has_api_key=backend.has_api_key(),
                has_api_keys={provider: backend.has_api_key(provider) for provider in PROVIDER_OPTIONS},
                secure_storage_available=status.available,
                secure_storage_message=status.error_message,
                first_launch=first_launch,
                lock_to_local_openai=False,
            )
        )
        await self._handle_model_settings_result(result)

    async def _handle_model_settings_result(self, result: ModelSettingsAction | None) -> None:
        if result is None:
            return
        backend = self._model_backend()
        if backend is None:
            return
        action, settings, api_key = result
        previous_settings = backend.model_settings()
        reopen = self._project_ready and (
            _profile_for_settings(settings) != self._engine_adapter.service.active_confidentiality_profile
        )
        try:
            snapshot = None
            if reopen:
                snapshot = await self._suspend_project_for_profile_change()
                if snapshot is None:
                    return
            self._set_status("Updating model settings...")
            await self._persist_model_settings(backend, action, settings, api_key)
            if snapshot is not None:
                if not await self._reopen_project_after_profile_change(snapshot):
                    backend.save_model_settings(previous_settings)
                    return
            self._sync_footer_bar()
            self._refresh_notebook_context_meter()
        except CredentialStoreError as exc:
            self._set_status(str(exc))
        except OSError as exc:
            self._set_status(f"Could not save model settings: {exc}")
        finally:
            if reopen and not self._project_ready:
                self._recover_project_ready_after_profile_change()
            self.query_one(WorkflowPane)._sync_status()

    async def _suspend_project_for_profile_change(self) -> _ProfileReopenSnapshot | None:
        """Flush and close the project views; None when unsaved documents block the reopen."""
        await self.query_one(WorkflowPane).stop_project_requests()
        self._save_dirty_documents()
        if self._dirty_document_slugs:
            await self._show_document_save_failure()
            return None
        await self._persist_notebook()
        pane = self.query_one(DocumentPane)
        workflow = self.query_one(WorkflowPane)
        snapshot = _ProfileReopenSnapshot(
            pending_input=workflow.query_one(_COMPOSER_INPUT_SELECTOR, Input).value,
            refused_composer_draft=workflow.refused_composer_draft,
            active_document_id=self._document_id_by_slug.get(pane.active_document.slug),
            documents=tuple(
                (self._document_id_by_slug[slug], pane._editor_for_slug(slug).selection)
                for slug in pane._open_tabs
                if slug in self._document_id_by_slug
            ),
        )
        self._project_ready = False
        self._sync_workspace_availability()
        return snapshot

    async def _persist_model_settings(
        self, backend: MistralChatBackend, action: str, settings: ModelSettings, api_key: str
    ) -> None:
        if action in {"save", "skip"}:
            if action == "save" and api_key:
                await self._trust_io(backend.set_api_key, api_key, settings.provider)
            backend.save_model_settings(settings)
            self._set_status("Model settings saved." if action == "save" else "Model setup skipped for now.")
        elif action == "clear":
            await self._trust_io(backend.clear_api_key, settings.provider)
            backend.save_model_settings(settings)
            self._set_status(f"{settings.provider_label()} API key cleared from secure storage.")

    async def _reopen_project_after_profile_change(self, snapshot: _ProfileReopenSnapshot) -> bool:
        """Reopen under the new profile and restore the captured tabs; False when the reopen failed."""
        opened = await self._open_project_interactively(
            self._current_project_name, created=False, project_slug=self._current_project_slug
        )
        if not opened:
            return False
        self._project_ready = False
        self._sync_workspace_availability(preserve_project_views=True)
        pane = self.query_one(DocumentPane)
        for identity, selection in snapshot.documents:
            slug = _open_slug_for(self._document_id_by_slug, identity)
            if slug is not None:
                await pane.open_document(slug, focus=False)
                pane._editor_for_slug(slug).selection = selection
        active = _open_slug_for(self._document_id_by_slug, snapshot.active_document_id)
        if active is not None:
            await pane.open_document(active, focus=False)
        workflow = self.query_one(WorkflowPane)
        workflow.query_one(_COMPOSER_INPUT_SELECTOR, Input).value = snapshot.pending_input
        workflow.refused_composer_draft = snapshot.refused_composer_draft
        return True

    def _recover_project_ready_after_profile_change(self) -> None:
        """Mark the project ready again only when the store is open under the expected profile."""
        expected = "confidential" if self._current_project_is_confidential() else "standard"
        adapter = self._engine_adapter
        if adapter.has_open_project and adapter.service.active_confidentiality_profile == expected:
            self._project_ready = True
            self._sync_workspace_availability()
            self.query_one(ProjectPane).set_project_name(self._current_project_name)
            self._refresh_basket_from_engine()

    def on_model_settings_modal_test_connection_requested(
        self, message: ModelSettingsModal.TestConnectionRequested
    ) -> None:
        message.stop()

        async def run_test() -> None:
            backend = self._model_backend()
            if backend is None:
                message.modal.complete_connection_test("The model backend is unavailable. Reopen Model Settings and try again.", passed=False)
                return
            try:
                result = await backend.test_connection(message.settings, message.api_key)
            except Exception:
                message.modal.complete_connection_test("Connection test could not finish. Check the provider settings and try again.", passed=False)
                return
            if not message.modal.is_mounted:
                return
            message.modal.complete_connection_test(result.message, passed=result.ok)
            self._set_status(result.message)

        self.run_worker(run_test(), name="model-settings-live-test", group="model-settings", exclusive=True, thread=False)
