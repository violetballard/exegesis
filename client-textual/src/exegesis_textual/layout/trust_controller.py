from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path

from exegesis_engine.api.app_service import ExegesisAppService
from exegesis_engine.api.project_credentials import ProjectCredentialTarget
from exegesis_shared.utils.document_names import is_transcript_document_path
from exegesis_textual.engine_adapter import ShellEngineAdapter, ShellEngineRewriteAdapter
from exegesis_textual.layout.generated_ui_controller import GeneratedUiPromotionControllerMixin
from exegesis_textual.layout.local_search_controller import LocalSearchIndexControllerMixin
from exegesis_textual.layout.onboarding_controller import OnboardingPrivacyControllerMixin
from exegesis_textual.layout.trust_modals import ChoiceModal, SettingsPickerModal, RecoveryKeyModal, ReadOnlyTextModal
from exegesis_textual.layout.project_unlock import ProjectUnlockCoordinator, RecoveredPassword
from exegesis_textual.services.project_security import ProjectCredentialStore, project_envelope_id
from exegesis_textual.services.projects import STOCK_FIXTURE_DISPLAY_NAME, is_prepared_stock_fixture
from exegesis_textual.services import setup


@dataclass(frozen=True)
class _UnlockedProjectStatus:
    remember: bool


def _project_unlocker(host, credential_store_factory=None) -> ProjectUnlockCoordinator:
    # Resolve this module's names on each call so patches of them keep applying.
    return ProjectUnlockCoordinator(host, credential_store_factory=credential_store_factory or ProjectCredentialStore,
                                    service_factory=ExegesisAppService, adapter_factory=ShellEngineAdapter)


class TrustControllerMixin(OnboardingPrivacyControllerMixin, LocalSearchIndexControllerMixin, GeneratedUiPromotionControllerMixin):
    """Project trust: unlock, password and recovery changes, locking, notebook persistence and trust I/O.

    Onboarding, local search indexing and generated-UI promotion live in their own controller mixins.
    """

    def _sync_workspace_availability(self, *, preserve_project_views: bool = False) -> None:
        from exegesis_textual.panes.project_pane import ProjectPane
        from exegesis_textual.panes.basket_pane import BasketPane
        ready = self._project_ready
        self.query_one("#shell-body").disabled = False
        self.query_one("#shell-body").display = True
        self.query_one("#project-project-actions").disabled = not (self._data_handling_acknowledged and self._sharing_choice_recorded)
        self.query_one("#project-delete-project").disabled = not ready
        for selector in ("#document-column", "#right-column"):
            self.query_one(selector).display = ready
        for selector in ("#project-actions", "#project-browser", "#project-header", "#shell-command-bar"):
            self.query_one(selector).disabled = not ready
        if not ready and not preserve_project_views:
            self.query_one(ProjectPane).reset_project_entries(())
            self.query_one(ProjectPane).set_project_name("No project open")
            self.query_one(BasketPane).clear_entries()

    def _init_trust_runtime(self) -> None:
        self._project_ready = False
        self._locking_project = False
        self._manual_unlock_required = setup.manual_unlock_required(self._repo_root())
        self._index_runtime = None
        self._download_runtime = None
        self._index_polling = False
        self._notebook_digest = ""
        self._trust_io_tasks = set()
        self._rendered_candidates = set()
        self._last_candidate_id = None
        self._download_retry_done = False
        self._shutting_down = False
        self._local_search_status = "Nomic Q8 is fixed and local. Keyword search remains available without it."
        if hasattr(self._workflow_backend, "request_observer"):
            from exegesis_textual.services.model_run_observer import ModelRunObserver
            self._workflow_backend.request_observer = ModelRunObserver(self)

    async def on_unmount(self) -> None:
        self._shutting_down = True
        timer = getattr(self, "_index_timer", None)
        if timer is not None:
            timer.stop()
        if self._download_runtime is not None:
            await self._trust_io(self._download_runtime.pause)
        if self._index_runtime is not None:
            await self._trust_io(self._index_runtime.close)
        if self._trust_io_tasks:
            await asyncio.gather(*self._trust_io_tasks, return_exceptions=True)
        await self._trust_io(self._engine_adapter.service.close)

    async def _trust_io(self, function, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        self._trust_io_tasks.add(task)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Cancellation of a modal/worker must not abandon an in-flight
            # SQLite publication while teardown deletes or changes its project.
            await asyncio.shield(task)
            raise
        finally:
            self._trust_io_tasks.discard(task)

    async def _show_document_save_failure(self) -> None:
        failure = ChoiceModal("Save Failed",
            "Your changes are still open but could not be saved. Check project storage and try again.",
            (("ok", "OK"),))
        failure.add_class("operation-failed")
        await self.push_screen(failure)

    async def _restore_notebook(self, snapshot) -> None:
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        # Hash stored state, not its normalized replacement: pending cards must still be resaved safely.
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest() if isinstance(snapshot, dict) else ""
        await self.query_one(WorkflowPane).reset_for_project(snapshot)
        self._notebook_digest = digest

    async def _persist_notebook(self) -> None:
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        from exegesis_textual.services.notebook_state import storage_snapshot
        adapter = self._engine_adapter
        # During a project switch the new store is mounted before its chats are restored.
        if not self._project_ready or not adapter.has_open_project or not self.is_mounted:
            return
        panes = list(self.query(WorkflowPane))
        if not panes or any(chat.generating for pane in panes for chat in pane.chats.values()):
            return
        snapshot = storage_snapshot(panes[0].project_snapshot(for_storage=True))
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        if digest == self._notebook_digest:
            return
        await self._trust_io(adapter.service.save_project_notebook, snapshot)
        self._notebook_digest = digest

    async def action_support_bundle(self) -> None:
        adapter = self._engine_adapter
        opening = adapter.current_project_opening
        if opening is None:
            self._set_status("Open a project to generate its local support bundle.")
            return
        decision = await self.push_screen_wait(ChoiceModal("Local Support Bundle",
            "Generate redacted diagnostics locally. No document content, API keys or prompts should be included. "
            "Nothing will be uploaded. Inspect the file before sharing it.", (("create", "Generate locally"), ("cancel", "Cancel")),
            button_variants={"create": "warning", "cancel": "default"}))
        if decision != "create":
            return
        describe_prompt = getattr(self._workflow_backend, "system_prompt_diagnostic_label", None)
        def export():
            # Identity of the packaged instructions only: id, version and short hash.
            diagnostics = {"system_instructions": describe_prompt() if callable(describe_prompt) else "unavailable"}
            return adapter.export_support_bundle(diagnostics=diagnostics, project=opening)
        try:
            if adapter is not self._engine_adapter or opening is not adapter.current_project_opening:
                raise RuntimeError("The project changed while reviewing the support bundle.")
            path = await self._trust_io(export)
            await self.push_screen_wait(ChoiceModal("Support Bundle Saved", f"Saved locally:\n{path}\n\nNothing was uploaded. Inspect the JSON before sharing it.", (("close", "Close"),)))
        except Exception:
            self._set_status("Support bundle not saved.")
            await self.push_screen_wait(ChoiceModal("Support Bundle Not Saved",
                "Could not save the support bundle.\n\n"
                "Check that the project's .support folder is available and writable, then try again.\n\n"
                "Nothing was uploaded.", (("close", "Close"),)).add_class("operation-failed"))

    def _request_project_switch(self, name: str, *, created: bool, project_slug: str | None = None, confidentiality: str | None = None) -> None:
        self.run_worker(self._open_project_interactively(name, created=created, project_slug=project_slug,
            confidentiality=confidentiality), group="project-opening", exclusive=True)

    async def _remember_changed_password(self, root, credentials, target: ProjectCredentialTarget, *,
                                         replace_remembered: bool = True) -> None:
        active_status = None
        if root == self._project_root and self._project_ready:
            active_status = (root, _UnlockedProjectStatus(credentials.remember))
            self._unlocked_project_access = active_status
        remembered = await _project_unlocker(self).remember_changed(credentials, target,
            replace_remembered=replace_remembered)
        if active_status is not None and self._unlocked_project_access is active_status and remembered is not credentials:
            self._unlocked_project_access = (root, _UnlockedProjectStatus(remembered.remember))

    async def _recover_project_password(
        self, root: Path, *, expected_project_id: str | None = None,
        target: ProjectCredentialTarget | None = None, active_adapter: ShellEngineAdapter | None = None,
    ) -> RecoveredPassword | None:
        active_reset = None
        adapter = self._engine_adapter
        cached = getattr(self, "_unlocked_project_access", None)
        current = self._project_ready and root == self._project_root and adapter.has_open_project
        if active_adapter is not None and (not current or adapter is not active_adapter):
            return None
        if current:
            project_id = adapter.project_id()
            if expected_project_id is None:
                expected_project_id = project_id

            async def reset_active(
                reviewed: ProjectCredentialTarget, recovery_key: str, new_password: str,
            ) -> ProjectCredentialTarget | None:
                if (not self._project_ready or self._project_root != root or self._engine_adapter is not adapter
                        or self._unlocked_project_access is not cached):
                    return None
                with adapter.confirmation_context(True, "button", "button"):
                    return await self._trust_io(adapter.change_unlocked_project_password, project_id, new_password,
                                                recovery_key=recovery_key, credential_target=reviewed)

            active_reset = reset_active
        recovered = await _project_unlocker(self).recover_password(
            root, expected_project_id=expected_project_id, target=target, active_reset=active_reset)
        if recovered is None:
            return None
        await self._remember_changed_password(root, recovered.credentials, recovered.target, replace_remembered=False)
        return recovered

    def shell_can_change_project_password(self, project) -> bool:
        cached = getattr(self, "_unlocked_project_access", None)
        return bool(self._project_ready and cached and cached[0] == self._project_root
                    and project.slug == self._current_project_slug)

    def shell_change_project_password_from_browser(self, browser, project) -> None:
        if browser._opening or not self.shell_can_change_project_password(project):
            return
        browser.set_opening(project.name, action="Changing password for")
        async def change_password():
            try:
                await self._change_authenticated_project_password()
            finally:
                if browser.is_attached:
                    browser.set_opening(None)
        self.run_worker(change_password(), group="project-security", exclusive=True)

    async def _change_authenticated_project_password(self) -> None:
        cached = getattr(self, "_unlocked_project_access", None)
        # Bound to this project's adapter: if its service closes while the
        # modal is open, the change fails instead of reaching the released store.
        adapter = self._engine_adapter
        if not self._project_ready or not cached or cached[0] != self._project_root or not adapter.has_open_project:
            self._set_status("Unlock this project before changing its password.")
            return
        root = cached[0]
        changed = await _project_unlocker(self).change_password(adapter, adapter.project_id(),
            still_current=lambda: (self._project_ready and self._project_root == root and self._engine_adapter is adapter
                                   and self._unlocked_project_access is cached))
        if changed is not None:
            credentials, target = changed
            await self._remember_changed_password(root, credentials, target)

    def shell_open_project_from_browser(self, browser, project) -> None:
        async def open_selected():
            try:
                opened = await self._open_project_interactively(project.name, created=False, project_slug=project.slug)
            except Exception:
                opened = False
                self._sync_workspace_availability()
                self._set_status("Project could not finish opening. Choose a project to retry.")
            if not browser.is_attached:
                return
            if opened:
                # Keep the picker over the workspace through the first settled frame.
                def finish_opening():
                    if browser.is_attached:
                        browser.dismiss(None)
                self.call_after_refresh(finish_opening)
            else:
                browser.set_opening(None)
        self.run_worker(open_selected(), group="project-opening", exclusive=True)

    def shell_new_project_from_browser(self, browser) -> None:
        if browser._opening:
            return
        browser.set_opening("project", action="Creating")
        async def create_project():
            from exegesis_textual.layout.modals import NewProjectModal
            opened = False
            try:
                result = await self.push_screen_wait(NewProjectModal())
                if result is None:
                    return
                name = result[0] if isinstance(result, tuple) else result
                if self._dirty_document_slugs:
                    self.notify("Save the current project's edits before creating another project.", severity="error")
                    return
                opened = await self._open_project_interactively(name, created=True,
                    project_slug=self._dedupe_project_folder_slug(name))
                if opened:
                    self._prompt_for_initial_project = False
            except Exception:
                self.notify("Project could not be created. Check storage and retry.", severity="error")
            finally:
                if browser.is_attached:
                    if opened:
                        def finish_creating():
                            if browser.is_attached:
                                browser.dismiss(None)
                        self.call_after_refresh(finish_creating)
                    else:
                        browser.set_opening(None)
        self.run_worker(create_project(), group="project-opening", exclusive=True)

    async def _open_project_interactively(self, name: str, *, created: bool, project_slug: str | None = None, confidentiality: str | None = None, _ignore_remembered: bool = False) -> bool:
        slug = project_slug or self._project_slug_for_name(name) or self._safe_project_dir_name(name)
        root = self._project_root_for_slug(slug)
        policy = "confidential" if self._current_project_is_confidential() else "non_confidential"
        # Built before anything else, so a store that cannot be built stops the open before any project is touched.
        credential_store = ProjectCredentialStore()
        unlocker = _project_unlocker(self, lambda: credential_store)
        cached = getattr(self, "_unlocked_project_access", None)
        manual = self._manual_unlock_required
        try:
            existing = project_envelope_id(root)
        except ValueError:
            self._set_status("Project security metadata is invalid. Existing files were preserved.")
            return False
        if created and existing is not None:
            self._set_status("A project already occupies the selected folder. Choose another name.")
            return False
        if not created and existing is None:
            self._set_status("The selected project is no longer available. Choose a project again.")
            return False
        adapter = self._engine_adapter
        if (not created and not (_ignore_remembered or manual) and self._project_ready and cached and cached[0] == root
                and existing and adapter.has_open_project and adapter.project_id() == existing):
            return await self._activate_unlocked_project(name, created=False, slug=slug, policy=policy,
                service=adapter.service, adapter=adapter, manual=manual, existing=existing,
                remember=cached[1].remember)
        credentials, read_error = None, ""
        if existing and not (_ignore_remembered or manual):
            credentials, read_error = await unlocker.remembered(root)
        unlocked = await unlocker.unlock(root, existing=existing, policy=policy, credentials=credentials,
                                         read_error=read_error, ignore_remembered=_ignore_remembered,
                                         creation_display_name=name if created else None)
        if unlocked is None:
            return False
        service, adapter, credentials = unlocked.service, unlocked.adapter, unlocked.credentials
        try:
            if not adapter.has_open_project:
                raise RuntimeError("The unlocked project is no longer open.")
            if unlocked.creation_recovery is not None:
                recovery = unlocked.creation_recovery
                await self._trust_io(recovery.target.require_current)
                await self.push_screen_wait(RecoveryKeyModal(recovery.recovery_key))
                await self._trust_io(recovery.target.require_current)
            credentials = await unlocker.remember(credentials, unlocked.target, replace_remembered=unlocked.replace_remembered)
            return await self._activate_unlocked_project(name, created=created, slug=slug, policy=policy,
                service=service, adapter=adapter, manual=manual, existing=existing, remember=credentials.remember)
        finally:
            if self._engine_adapter is not adapter:
                service.close()

    async def _activate_unlocked_project(self, name: str, *, created: bool, slug: str, policy: str, service, adapter,
                                         manual: bool, existing: str | None, remember: bool) -> bool:
        """Replace the workspace with an unlocked project's documents, notebook and index."""
        if not created:
            if existing is None:
                raise RuntimeError("The reviewed project is no longer open.")
            root = self._project_root_for_slug(slug)
            name = await self._trust_io(adapter.read_open_project_name, root, expected_project_id=existing)
            # The Developer fixture baseline is generated in a directory named "building".
            if name == "building" and is_prepared_stock_fixture(root, self._repo_root()):
                name = STOCK_FIXTURE_DISPLAY_NAME
        if self._index_runtime is not None:
            await self._trust_io(self._index_runtime.close)
            self._index_runtime = None
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        await self.query_one(WorkflowPane).stop_project_requests()
        await self._persist_notebook()
        if not any(item.id == "drafts/current_draft.md" for item in adapter.state.project.project_items):
            from exegesis_textual.services.project_fixtures import NEW_PROJECT_CURRENT_DRAFT_CONTENT
            await self._trust_io(adapter.create_document, category="Drafts", title="current_draft.md",
                content=NEW_PROJECT_CURRENT_DRAFT_CONTENT, document_type="draft", relative_path="drafts/current_draft.md")
        if self._engine_adapter is adapter:
            await self._trust_io(adapter.list_project_items)
        contents = await self._trust_io(service.load_project_document_contents)
        try:
            snapshot = await self._trust_io(service.load_project_notebook)
        except ValueError:
            await self.push_screen_wait(ChoiceModal("Saved Chat Unavailable",
                "Saved conversations could not be opened. Existing histories were preserved.", (("ok", "OK"),)))
            return False
        self._project_ready = False
        self._switch_project(name, created=created, project_slug=slug, confidentiality=policy, engine_adapter=adapter,
            document_contents=contents)
        self._unlocked_project_access = (self._project_root, _UnlockedProjectStatus(remember))
        await self._project_document_reset_worker.wait()
        self._rendered_candidates.clear()
        self._last_candidate_id = None
        await self._restore_notebook(snapshot)
        self._refresh_basket_from_engine()
        self._project_ready = True
        required_id = setup.manual_unlock_project_id(self._repo_root())
        if manual and existing and (required_id is None or existing == required_id):
            try:
                setup.set_manual_unlock_required(False, self._repo_root())
                self._manual_unlock_required = False
            except OSError:
                self._set_status("Project unlocked. Manual authentication will still be required next time because settings could not be saved.")
        self._sync_workspace_availability()
        self._start_project_indexing()
        return True

    async def action_project_security(self) -> None:
        adapter = self._engine_adapter
        if not adapter.has_open_project:
            try:
                existing = project_envelope_id(self._project_root) if self._project_root.exists() else None
            except ValueError:
                self._set_status("Project security metadata is invalid. Existing files were preserved.")
                return
            if existing:
                await self._open_project_interactively(self._current_project_name, created=False, project_slug=self._current_project_slug)
            else:
                self._set_status("Open a project first.")
            return
        try:
            forget_target = await self._trust_io(adapter.capture_project_credential_target)
        except (OSError, RuntimeError, ValueError):
            forget_target = None
        actions = {action: lambda selected=action: self._handle_project_security_choice(selected, adapter)
                   for action in ("password", "recovery", "lock")}
        actions["forget"] = lambda: self._forget_saved_project_password(adapter, forget_target)
        picker = SettingsPickerModal("Project Security",
            "The project password and recovery key are independent of provider API keys. "
            "Forget saved password removes the remembered password from this device's keyring. "
            "It does not lock the current session or change your password or recovery key.",
            (("password", "Change password"), ("recovery", "Rotate recovery key"),
             ("forget", "Forget saved password"), ("lock", "Lock project"), ("close", "Cancel")), actions)
        picker.add_class("project-security")
        await self.push_screen_wait(picker)

    async def _handle_project_security_choice(self, choice, adapter) -> None:
        if choice == "lock":
            await self.dispatch_app_action("lock_project", source="button")
        if choice == "password":
            await self._change_authenticated_project_password()
        if choice == "recovery":
            unlocker = _project_unlocker(self)
            original_access = self._unlocked_project_access
            try:
                if self._engine_adapter is not adapter or not self._project_ready:
                    raise PermissionError("The selected project is no longer open.")
                target = await self._trust_io(adapter.capture_recovery_key_rotation_target)
                approved = await unlocker.rotation_credentials(adapter, target)
                if approved is None:
                    return
                credentials, approved_target = approved
                if (self._engine_adapter is not adapter or not self._project_ready
                        or (approved_target == target and self._unlocked_project_access is not original_access)):
                    raise PermissionError("The selected project is no longer open.")
                key = await unlocker.rotate_recovery_key(adapter, approved_target, credentials)
                cached = self._unlocked_project_access
                if self._engine_adapter is adapter and cached and cached[0] == self._project_root:
                    self._unlocked_project_access = (self._project_root, replace(cached[1]))
                await self.push_screen_wait(RecoveryKeyModal(key))
                self._set_status("Recovery key rotated. The previous recovery key no longer unlocks this project.")
            except Exception:
                await unlocker.report_rotation_failure()
    async def _forget_saved_project_password(self, adapter, target: ProjectCredentialTarget | None) -> None:
        if target is None or not self._project_ready or self._engine_adapter is not adapter:
            self.notify("The selected project changed. Reopen Project Security and retry.", severity="error")
            return
        cached = self._unlocked_project_access
        if not await _project_unlocker(self).forget(adapter, target):
            return
        if self._project_ready and self._engine_adapter is adapter and self._unlocked_project_access is cached:
            if cached and cached[0] == self._project_root:
                self._unlocked_project_access = (cached[0], replace(cached[1], remember=False))
            self.notify("Saved password removed. This project remains unlocked.")

    async def _settle_project_workers(self) -> None:
        # Settle existing writers before releasing the authenticated store.
        pending = []
        for group in ("startup", "settings", "model-settings-open", "model-settings", "project-security",
                      "project-opening", "project-import", "project-relocation", "project-delete",
                      "project", "document-tabs", "workflow-restore", "generated-ui"):
            pending.extend(self.workers.cancel_group(self, group))
        pending.extend(worker for worker in self.workers if worker.node is self and worker.group == "index-initialization")
        if pending:
            await asyncio.gather(*(worker.wait() for worker in pending), return_exceptions=True)
        while self.screen is not self.default_screen:
            await self.pop_screen()
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        await self.query_one(WorkflowPane).stop_project_requests()
        if self._index_runtime is not None:
            await self._trust_io(self._index_runtime.close)
            self._index_runtime = None
        if self._trust_io_tasks:
            await asyncio.gather(*self._trust_io_tasks)

    async def _lock_project(self) -> None:
        if self._locking_project:
            return
        self._locking_project = True
        self.query_one("#shell-body").disabled = True
        self.query_one("#shell-body").display = False
        try:
            await self._settle_project_workers()
            self._save_dirty_documents()
            if self._dirty_document_slugs:
                self._set_status("Project could not be locked: save failed. Your unsaved edits are still open.")
                self.notify("Could not lock: save failed. Your unsaved edits are still open.", severity="error")
                return
            await self._persist_notebook()
            adapter = self._engine_adapter
            setup.set_manual_unlock_required(True, self._repo_root(),
                project_id=adapter.project_id() if adapter.has_open_project and not self._manual_unlock_required else None)
            self._manual_unlock_required = True
            await self._clear_locked_project()
            await self._show_locked_project_browser()
        except Exception:
            self._set_status("Project lock could not finish. Check storage and retry; do not leave the app unattended.")
            self.notify("Project lock could not finish. Check storage and retry; do not leave the app unattended.", severity="error")
        finally:
            self._locking_project = False
            self._sync_workspace_availability()

    async def _show_locked_project_browser(self) -> None:
        from exegesis_textual.layout.modals import OpenProjectModal
        self._refresh_project_names(include_fallback=False)
        await self.push_screen(OpenProjectModal(self._project_records), callback=self._handle_open_project_result)

    async def _clear_locked_project(self) -> None:
        from exegesis_textual.panes.document_pane import DocumentPane
        from exegesis_textual.panes.project_pane import ProjectPane
        from exegesis_textual.panes.basket_pane import BasketPane
        from exegesis_textual.workflow.workflow_pane import WorkflowPane
        pane = self.query_one(WorkflowPane)
        self._project_ready = False
        self._unlocked_project_access = None
        self.query_one("#shell-body").disabled = True
        self.query_one("#shell-body").display = False
        if self._index_runtime is not None:
            await self._trust_io(self._index_runtime.close)
            self._index_runtime = None
        await pane.reset_for_project()
        document_pane = self.query_one(DocumentPane)
        document_pane.clear_document_contents()
        await document_pane.reset_for_project()
        self.query_one(ProjectPane).reset_project_entries(())
        self.query_one(BasketPane).clear_entries()
        self._engine_adapter.service.close()
        self._engine_adapter = ShellEngineAdapter(trusted_ui_boundary=True)
        self._rewrite_adapter = ShellEngineRewriteAdapter(self._engine_adapter)
        self._document_id_by_slug.clear()
        self._trash_id_by_slug.clear()
        self._trash_metadata_by_slug.clear()
        self._hydrated_documents = {}
        self._rendered_candidates.clear()
        self._last_candidate_id = None
        self._show_subject("Project locked", "", (), None)
        self._set_index_indicator("Locked", "index-checking")
        self._set_status("Project locked. Choose a project and enter its password to continue.")
        self._sync_workspace_availability()

    async def action_document_history(self) -> None:
        from exegesis_textual.layout.history_view import format_history
        from exegesis_textual.panes.document_pane import DocumentPane
        pane = self.query_one(DocumentPane)
        document_id = self._inspector_history_document_id
        retained = self._inspector_history_retained
        if not document_id and not retained:
            snapshot_id = pane.snapshot_source_document_id(pane.active_document.slug)
            document_id = snapshot_id or self._document_id_by_slug.get(pane.active_document.slug)
            retained = snapshot_id is not None
        if not document_id:
            self._set_status("Open a saved document to inspect history.")
            return
        self._set_status("Loading document history...")
        history, decisions, source_status = await self._trust_io(
            self._engine_adapter.inspector_document_history, document_id, retained=retained,
        )
        content = format_history(history, decisions=decisions)
        await self.push_screen_wait(ReadOnlyTextModal("Document History", content, formatted=True, source_status=source_status))

    async def _read_document_history_for_model(self):
        from exegesis_textual.actions.registry import AppActionResult
        from exegesis_textual.layout.history_view import format_history_text, format_remote_history_text
        from exegesis_textual.panes.document_pane import DocumentPane
        pane = self.query_one(DocumentPane)
        document = pane.active_document
        document_id = self._document_id_by_slug.get(document.slug)
        is_transcript = (
            document.is_transcript
            or document.document_type == "transcript"
            or bool(getattr(pane, "active_document_is_transcript", False))
            or is_transcript_document_path(getattr(document, "location", None))
            or is_transcript_document_path(document_id)
        )
        if is_transcript and not self._current_project_is_confidential():
            return AppActionResult("refused", "Transcript history is withheld. Use a confidential local model to read it.")
        if not document_id:
            return AppActionResult("refused", "Open a saved document to inspect history.")
        history, decisions = await self._trust_io(self._engine_adapter.document_history_view, document_id)
        return AppActionResult("completed", f"Read history for {document.title}. Historical versions cannot be revised.",
                               data={"document_id": document_id, "read_only": True},
                               provider_context=format_history_text(history, decisions=decisions),
                               local_only=is_transcript,
                               remote_provider_context=(
                                   None if is_transcript else format_remote_history_text(history, decisions=decisions)
                               ))
