"""Move-to-trash, restore and permanent-delete actions."""

from __future__ import annotations

from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.action_handlers.core import MANUAL_SOURCES, ActionCall, conflict_card_result, handles
from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG
from exegesis_textual.panes.project_pane import ProjectBrowserTree
from exegesis_textual.workflow.status import action_confirmation_message, cancelled_action_message


class TrashActionsMixin:
    async def _dispatch_move_to_trash_from_payload(
        self,
        payload: dict[str, object],
        *,
        confirmed: bool = False,
        source: str = "system",
        confirmation_source: str | None = None,
    ) -> AppActionResult:
        slug = str(payload.get("document") or "")
        if slug not in self._document_id_by_slug:
            return AppActionResult("failed", "Select or name a project document to move to trash.")
        if slug == CURRENT_DRAFT_SLUG:
            return AppActionResult("refused", "The anchor draft cannot be moved to trash.")
        binding = self._move_to_trash_binding(slug)
        if binding is None or payload.get("_reviewed_move_to_trash") not in (binding, list(binding)):
            return AppActionResult("failed", "The reviewed document changed. Request a new confirmation.")
        info = self.query_one(ProjectBrowserTree)._entry_info_for_slug(slug)
        if info is None:
            return AppActionResult("failed", "Select or name a project document to move to trash.")
        with self._engine_adapter.confirmation_context(
            confirmed, source, confirmation_source or source
        ):
            moved = await self._move_project_document_to_trash(info, canonical_id=binding[2])
        return AppActionResult(
            "completed" if moved else "failed",
            f"Moved {info.title} to trash." if moved else f"Could not move {info.title} to trash.",
            audit_metadata={"action_id": "move_document_to_trash", "source": source},
        )

    def _dispatch_restore_trash_from_payload(
        self,
        payload: dict[str, object],
        *,
        source: str,
        confirmation_source: str,
        from_model: bool,
    ) -> AppActionResult:
        target = (
            payload.get("trash_item")
            or payload.get("document")
            or payload.get("document_title")
            or payload.get("title")
            or payload.get("filename")
            or payload.get("file")
            or payload.get("path")
            or payload.get("original_id")
        )
        reviewed_trash_item = payload.get("_reviewed_trash_item")
        slug = str(target) if reviewed_trash_item is not None else self._find_trash_slug(target, allow_selected=False)
        trash_id = self._trash_id_by_slug.get(slug)
        action_id = "restore_trash_item"
        if not trash_id:
            return AppActionResult("failed", "Select or name a trash item to restore.")
        duplicate_action = str(payload.get("duplicate_action") or "").strip().casefold()
        new_title = str(payload.get("duplicate_title") or "").strip()
        if duplicate_action == "cancel":
            return AppActionResult("refused", cancelled_action_message(action_id))
        if duplicate_action and duplicate_action not in {"replace", "rename"}:
            return AppActionResult("failed", "Unknown restore conflict action.")
        if duplicate_action and reviewed_trash_item is None:
            return AppActionResult("failed", "Review the restore conflict before resolving it.")
        if duplicate_action == "rename" and not new_title:
            return AppActionResult("failed", "Rename needs an alternate restored file name.")

        metadata = self._trash_metadata_by_slug.get(slug, {})
        original_id = str(metadata.get("original_id") or "")
        replacement_label = None
        if duplicate_action == "replace":
            expected = payload.get("_reviewed_restore_replacement")
            current = self._active_document_identity_at_label(original_id)
            if current is None or not isinstance(expected, (tuple, list)) or tuple(expected) != current:
                return AppActionResult("failed", "The document to replace changed. Review the restore conflict again.")
            replacement_label = current[0]
        elif not duplicate_action and original_id and self._project_document_exists(original_id):
            conflict_payload = {
                "trash_item": slug,
                "_reviewed_project": str(self._project_root),
                "_reviewed_trash_item": (str(self._project_root), trash_id),
                "_reviewed_restore_replacement": self._active_document_identity_at_label(original_id),
            }
            if not from_model:
                self._prompt_duplicate_restore(slug, original_id, conflict_payload)
                return AppActionResult("pending_confirmation", f"Restore conflict: {original_id} already exists.")
            return conflict_card_result(
                action_id=action_id,
                label="Restore trash item",
                message=f"{original_id} already exists. Replace it or enter a different restored name.",
                payload=conflict_payload,
                input_name="duplicate_title",
                input_placeholder="Alternate restored file name",
            )

        with self._engine_adapter.confirmation_context(True, source, confirmation_source):
            if duplicate_action:
                self._handle_duplicate_restore_result(
                    slug, (duplicate_action, new_title or None), replacement_label=replacement_label,
                )
            else:
                self._handle_trash_document_result(slug, "restore")
        restored = slug not in self._trash_id_by_slug
        return AppActionResult(
            "completed" if restored else "failed",
            "Restore completed." if restored else "Trash item was not restored.",
            data={"trash_slug": slug},
            audit_metadata={"action_id": action_id, "source": source},
        )

    def _dispatch_permanent_delete_from_payload(
        self,
        payload: dict[str, object],
        *,
        confirmed: bool = False,
        source: str = "system",
        confirmation_source: str | None = None,
    ) -> AppActionResult:
        slug = self._find_trash_slug(
            payload.get("trash_item")
            or payload.get("document")
            or payload.get("document_title")
            or payload.get("title")
            or payload.get("filename")
            or payload.get("file")
            or payload.get("path")
            or payload.get("original_id")
        )
        if slug is None:
            return AppActionResult("failed", "Select or name a trash item to permanently delete.")
        with self._engine_adapter.confirmation_context(
            confirmed, source, confirmation_source or source
        ):
            deleted = self._permanently_delete_trash_item(slug)
        return AppActionResult(
            "completed" if deleted else "failed",
            "Permanently deleted trash item. Audit trail retained." if deleted else "Trash item was not permanently deleted.",
            audit_metadata={"action_id": "permanently_delete_trash_item", "source": source},
        )


@handles("move_document_to_trash")
async def _move_document_to_trash(app, call: ActionCall) -> AppActionResult:
    if call.from_model or call.payload.get("document"):
        if not call.confirmed:
            return AppActionResult("pending_confirmation", action_confirmation_message(call.action_id))
        if "_reviewed_move_to_trash" not in call.payload:
            return AppActionResult("failed", "Review the exact document before confirming trash.")
        return await app._dispatch_move_to_trash_from_payload(
            call.payload, confirmed=call.confirmed, source=call.source, confirmation_source=call.confirmation_source
        )
    if call.source not in MANUAL_SOURCES:
        return AppActionResult("pending_confirmation", action_confirmation_message(call.action_id))
    await app._delete_selected_project_document()
    return AppActionResult("completed", "Move to trash initiated.")


@handles("restore_trash_item")
async def _restore_trash_item(app, call: ActionCall) -> AppActionResult:
    payload = call.payload
    manual_gesture = (
        call.source in MANUAL_SOURCES and call.source != "user_ui"
        and not any(key in payload for key in ("duplicate_action", "duplicate_title"))
    )
    if not call.confirmed and not manual_gesture:
        return AppActionResult("pending_confirmation", action_confirmation_message(call.action_id))
    if call.from_model and "_reviewed_trash_item" not in payload:
        return AppActionResult("failed", "Review the exact trash item before confirming restore.")
    if payload:
        return app._dispatch_restore_trash_from_payload(
            payload, source=call.source, confirmation_source=call.confirmation_source, from_model=call.from_model,
        )
    return app._restore_selected_trash_items(source=call.source, confirmation_source=call.confirmation_source)


@handles("permanently_delete_trash_item")
async def _permanently_delete_trash_item(app, call: ActionCall) -> AppActionResult:
    payload = call.payload
    if call.source == "button" and payload.get("trash_item") and not call.confirmed:
        slug = app._find_trash_slug(payload["trash_item"])
        if slug is None:
            return AppActionResult("failed", "Trash item is no longer available.")
        app._confirm_permanent_delete_trash_items((slug,))
        return AppActionResult("completed", "Permanent deletion confirmation opened.")
    if call.from_model or payload.get("trash_item"):
        return app._dispatch_permanent_delete_from_payload(
            payload, confirmed=call.confirmed, source=call.source, confirmation_source=call.confirmation_source
        )
    app.action_permanently_delete_selected_trash_item()
    return AppActionResult("completed", "Permanent deletion confirmation opened.")
