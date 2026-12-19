"""Project, settings and application-lifecycle actions."""

from __future__ import annotations

from textual.worker import NoActiveWorker, get_current_worker

from exegesis_engine.api import is_model_or_provider_source
from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.action_handlers.core import ActionCall, MANUAL_SOURCES, conflict_card_result, handles, manual_only_refusal
from exegesis_textual.layout.modals import RenameActiveProjectModal
from exegesis_textual.workflow.status import cancelled_action_message


class ProjectActionsMixin:
    async def _dispatch_rename_project_from_payload(
        self, payload: dict[str, object], *, source: str, confirmed: bool, confirmation_source: str,
    ) -> AppActionResult:
        duplicate_action = str(payload.get("duplicate_action") or "").strip().casefold()
        if duplicate_action == "replace" and (source not in MANUAL_SOURCES or not confirmed):
            return AppActionResult("refused", "Replacing another project must be done manually. Choose a different project name.")
        if duplicate_action == "rename" and not str(payload.get("duplicate_name") or "").strip():
            return AppActionResult("failed", "Rename needs an alternate project name.")
        requested_name = str(payload.get("duplicate_name") or payload.get("name") or "").strip()
        if not requested_name:
            return AppActionResult("failed", "Project rename needs a new project name.")
        if duplicate_action == "cancel":
            return AppActionResult("refused", cancelled_action_message("rename_project"))
        new_root = self._project_root_for_name(requested_name)
        try:
            same_root = self._project_root.resolve() == new_root.resolve()
        except OSError:
            same_root = self._project_root == new_root
        if new_root.exists() and not same_root and duplicate_action != "replace":
            result = conflict_card_result(
                action_id="rename_project",
                label="Rename project",
                message=(f"Project folder already exists for {requested_name}. Choose a different name; replacing projects is manual-only."
                         if is_model_or_provider_source(source) else
                         f"Project folder already exists for {requested_name}. Replace it or enter a different name."),
                payload={"name": requested_name, "_reviewed_project": str(self._project_root)},
                input_name="duplicate_name",
                input_placeholder="Alternate project name",
            )
            if is_model_or_provider_source(source):
                result.card["options"] = [option for option in result.card["options"]
                                          if option["payload"].get("duplicate_action") != "replace"]
            return result
        if not confirmed or confirmation_source not in MANUAL_SOURCES:
            return AppActionResult("refused", "Review and confirm the project name before renaming.")
        replace_existing = duplicate_action == "replace"
        reviewed_replacement = payload.get("_reviewed_rename_destination")
        if replace_existing and not self._project_rename_replacement_is_current(new_root, reviewed_replacement):
            return AppActionResult("failed", "The reviewed replacement folder changed. Open Rename Project again.")
        with self._engine_adapter.confirmation_context(confirmed, source, confirmation_source):
            renamed = await self._rename_project_when_quiet(requested_name,
                replace_existing=replace_existing, reviewed_replacement=reviewed_replacement, allow_conflict_modal=False)
        return AppActionResult("completed" if renamed else "failed",
            f"Renamed project to {requested_name}." if renamed else "Project rename did not complete. Stop active requests, check the name and retry.",
            data={"project_name": self._current_project_name})


@handles("rename_project")
async def _rename_project(app, call: ActionCall) -> AppActionResult:
    if call.payload.get("name") or call.from_model:
        return await app._dispatch_rename_project_from_payload(
            call.payload, source=call.source, confirmed=call.confirmed, confirmation_source=call.confirmation_source,
        )
    app.push_screen(
        RenameActiveProjectModal(app._current_project_name),
        callback=app._bind_project_rename_callback(app._handle_active_project_rename_result),
    )
    return AppActionResult("completed", "Project rename opened.")


@handles("new_project")
async def _new_project(app, call: ActionCall) -> AppActionResult:
    await app.action_new_project()
    return AppActionResult("completed", "New project setup opened.")


@handles("delete_project")
async def _delete_project(app, call: ActionCall) -> AppActionResult:
    if call.source not in MANUAL_SOURCES:
        return manual_only_refusal(call)
    if call.confirmed:
        reviewed = call.payload.get("_reviewed_removal")
        if not app._consume_project_removal_confirmation(reviewed):
            return AppActionResult("refused", "Review the same project again before removing it.")
        removed = await app._delete_project(reviewed, source=call.source)
        return AppActionResult("completed" if removed else "failed",
            "Project removed. Encrypted data retained." if removed else "Project removal did not complete.")

    slug = call.payload.get("project_slug")
    if slug is None and app._project_ready:
        slug = app._current_project_slug
    project = app._project_record_for_slug(slug) if isinstance(slug, str) else None
    if project is None:
        return AppActionResult("refused", "Choose an available project to remove.")
    if not app._project_ready or project.slug != app._current_project_slug:
        return AppActionResult("refused", "Open the project before removing it.")
    reviewed = app._review_project_removal(project)
    if reviewed is None:
        return AppActionResult("refused", "Choose an available project to remove.")
    app.run_worker(app._confirm_project_removal(reviewed, from_browser="project_slug" in call.payload),
        group="project-removal", exclusive=True)
    return AppActionResult("completed", "Opening project removal confirmation.")


@handles("open_project_browser")
async def _open_project_browser(app, call: ActionCall) -> AppActionResult:
    await app.action_open_project_browser()
    return AppActionResult("completed", "Project browser opened.")


@handles("change_projects_directory")
async def _change_projects_directory(app, call: ActionCall) -> AppActionResult:
    if call.source not in MANUAL_SOURCES:
        return manual_only_refusal(call)
    if call.confirmed:
        reviewed = call.payload.get("_reviewed_projects_move")
        if not app._consume_projects_move_confirmation(reviewed):
            return AppActionResult("refused", "Review the same projects folders again before moving them.")
        moved = await app._relocate_projects_directory(reviewed, source=call.source)
        return AppActionResult(
            "completed" if moved else "failed",
            "Moved all projects to the new folder." if moved else "The projects folder move did not complete.",
        )
    opened = await app.action_change_projects_directory()
    return AppActionResult("completed" if opened else "failed", "Projects directory chooser opened." if opened else "Unsaved edits could not be saved; the projects folder was not changed.")


@handles("lock_project")
async def _lock_project(app, call: ActionCall) -> AppActionResult:
    app.run_worker(app._lock_project(), group="project-lock", exclusive=True)
    return AppActionResult("completed", "Locking the project.")


@handles("settings", "model_settings", "local_search_settings", "privacy_settings", "project_security", "support_bundle")
async def _open_settings(app, call: ActionCall) -> AppActionResult:
    action_id = call.action_id

    async def open_settings_action():
        if action_id == "model_settings":
            await app._open_model_settings(first_launch=False)
        else:
            await getattr(app, f"action_{action_id}")()
    try:
        get_current_worker()
    except NoActiveWorker:
        app.run_worker(open_settings_action(), group=f"settings:{action_id}", exclusive=True)
    else:
        await open_settings_action()
    return AppActionResult("completed", "Opening settings.")


@handles("document_history")
async def _document_history(app, call: ActionCall) -> AppActionResult:
    if call.payload:
        return AppActionResult("refused", "Saved versions cannot be changed. You can only read history for the open document.", status_label="History is read-only")
    if call.from_model:
        return await app._read_document_history_for_model()
    return await _open_settings(app, call)


@handles("reset_stock_fixture")
async def _reset_stock_fixture(app, call: ActionCall) -> AppActionResult:
    app.run_worker(app._confirm_stock_fixture_reset(), group="stock-fixture-reset", exclusive=True)
    return AppActionResult("completed", "Stock fixture reset check started.")


@handles("restart_exegesis")
async def _restart_exegesis(app, call: ActionCall) -> AppActionResult:
    if call.from_model:
        return manual_only_refusal(call)
    app.action_restart_exegesis()
    return AppActionResult("completed", "Restarting Exegesis.")


@handles("quit")
async def _quit(app, call: ActionCall) -> AppActionResult:
    if call.from_model:
        return manual_only_refusal(call)
    app.action_quit()
    return AppActionResult("completed", "Quitting Exegesis.")
