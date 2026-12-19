"""App-action dispatch boundary for the shell.

``dispatch_app_action`` is the single entry point for buttons, shortcuts, the
palette, notebook tools and generated cards. It applies the workspace gates,
turns unconfirmed model requests into confirmation cards (``preflight``), checks
that a confirmed card still names the target the user reviewed, and then runs
the handler registered for the action id.

Handlers are module-level functions keyed by ``AppActionSpec.id`` in the
``action_handlers`` domain modules, next to the payload helpers they call. They
receive the app as their first argument, so they only touch the app attributes
that the action itself needs.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import hashlib
from pathlib import Path
import sqlite3
from typing import Callable

from exegesis_engine.api import is_model_or_provider_source
from exegesis_textual.actions.registry import (
    CONFIRMATION_ONLY_ARGUMENTS,
    AppActionResult,
    AppActionSource,
    AppActionSpec,
    get_app_action_spec,
)
from exegesis_textual.layout.action_handlers import (
    CREATE_CATEGORIES,
    ActionCall,
    app_action_handler_ids,
    handler_for,
)
from exegesis_textual.layout.action_handlers.core import MANUAL_SOURCES
from exegesis_textual.layout.inspector_controller import InspectorSummarySource
from exegesis_textual.layout.modals import DEFAULT_IMPORT_CATEGORY, IMPORTABLE_PROJECT_CATEGORIES
from exegesis_textual.panes.document_pane import CURRENT_DRAFT_SLUG, DocumentPane, fixture_is_transcript
from exegesis_textual.services.projects import is_local_developer_mode
from exegesis_textual.workflow.status import action_confirmation_message, action_description, manual_action_message
from exegesis_textual.workflow.workflow_pane import PROPOSAL_FEEDBACK_PATCH_KEY, WorkflowPane

__all__ = ["AppActionDispatcherMixin", "REVIEWED_ACTION_TARGETS", "ReviewedActionTarget", "app_action_handler_ids"]


# Actions allowed before data handling and sharing preferences are recorded.
_ALWAYS_AVAILABLE_ACTIONS = frozenset({"quit", "restart_exegesis"})
# Actions allowed before a project is open and unlocked.
_NO_PROJECT_ACTIONS = frozenset({
    "settings", "model_settings", "local_search_settings", "privacy_settings",
    "new_project", "open_project_browser", "change_projects_directory", "show_palette", "quit", "project_security",
    "restart_exegesis", "lock_project", "focus_project", "delete_project",
})
_BASKET_ACTIONS = frozenset({"add_document_to_basket", "add_excerpt_to_basket"})
_SUMMARY_ACTIONS = frozenset({
    "save_summary", "save_short_summary", "save_medium_summary", "save_long_summary",
})
_NAMED_CONSENT_ACTIONS = _BASKET_ACTIONS | _SUMMARY_ACTIONS | frozenset(CREATE_CATEGORIES)
_MODEL_PROPOSAL_ACTIONS = frozenset({"draft_into_document", "rewrite_selection"})
_NOTEBOOK_ARCHIVE_ACTIONS = frozenset({"save_transcript", "compact_chat"})
# Actions that act on the active document tab rather than a named document.
_ACTIVE_TAB_ACTIONS = frozenset({"close_document_tab", "save_current_document"})
# Explicit human commands; a basket add from one of these is the approval.
_HUMAN_COMMAND_SOURCES = frozenset({"button", "shortcut", "palette"})


def _strip_unconfirmed_binding_keys(payload: dict[str, object]) -> None:
    """Drop conflict choices and private confirmation-binding keys from an unconfirmed request."""
    for key in (*sorted(CONFIRMATION_ONLY_ARGUMENTS), *(k for k in tuple(payload) if str(k).startswith("_"))):
        payload.pop(key, None)


@dataclass(frozen=True)
class ReviewedActionTarget:
    """A target a confirmation card records under ``key`` and execution re-checks.

    ``current`` returns the binding as it stands now, or ``None`` when the target
    is no longer available; a confirmed action whose recorded binding differs is
    refused so the user has to review the new target.
    """

    key: str
    noun: str
    current: Callable[[object, str, dict[str, object]], tuple[str, ...] | None]

    def is_stale(self, app: object, action_id: str, payload: dict[str, object]) -> bool:
        current = self.current(app, action_id, payload)
        return current is None or current != tuple(payload[self.key])

    def changed_result(self) -> AppActionResult:
        return AppActionResult("failed", f"The reviewed {self.noun} changed. Request a new confirmation.")


def _reviewed_document_now(app, action_id: str, payload: dict[str, object]) -> tuple[str, str] | None:
    slug = str(payload.get("document") or "")
    current = app._document_id_by_slug.get(slug)
    if current is None or (action_id in _ACTIVE_TAB_ACTIONS and app.query_one(DocumentPane).active_document.slug != slug):
        return None
    return str(app._project_root), current


def _reviewed_trash_item_now(app, action_id: str, payload: dict[str, object]) -> tuple[str, str] | None:
    current = app._trash_id_by_slug.get(str(payload.get("trash_item") or ""))
    return None if current is None else (str(app._project_root), current)


def _reviewed_update_source_now(app, action_id: str, payload: dict[str, object]) -> tuple[str, ...] | None:
    label = app._document_id_by_slug.get(str(payload.get("document") or ""))
    return app._active_document_identity_at_label(label)


def _reviewed_chat_now(app, action_id: str, payload: dict[str, object]) -> tuple[str, ...] | None:
    binding = (str(app._project_root), app.query_one(WorkflowPane).active_chat.slug)
    if action_id not in _NOTEBOOK_ARCHIVE_ACTIONS:
        return binding
    try:
        project_id = app._engine_adapter.project_id()
    except (OSError, RuntimeError, sqlite3.Error):
        return None
    return (*binding, project_id)


def _reviewed_proposal_now(app, action_id: str, payload: dict[str, object]) -> tuple[str, ...] | None:
    return app._model_proposal_binding(action_id, payload)


REVIEWED_ACTION_TARGETS = (
    ReviewedActionTarget("_reviewed_document", "document", _reviewed_document_now),
    ReviewedActionTarget("_reviewed_update_source", "source document", _reviewed_update_source_now),
    ReviewedActionTarget("_reviewed_trash_item", "trash item", _reviewed_trash_item_now),
    ReviewedActionTarget("_reviewed_chat", "chat", _reviewed_chat_now),
    ReviewedActionTarget("_reviewed_proposal", "proposal target", _reviewed_proposal_now),
)


def _stale_confirmation_result(app, action_id: str, payload: dict[str, object]) -> AppActionResult | None:
    project_root = str(app._project_root)
    if payload.get("_reviewed_project", project_root) != project_root:
        return AppActionResult("failed", "The reviewed project changed. Request a new confirmation.")
    for target in REVIEWED_ACTION_TARGETS:
        if target.key in payload and target.is_stale(app, action_id, payload):
            return target.changed_result()
    if action_id in _BASKET_ACTIONS and "_basket_source" in payload:
        current = app._document_confirmation_source(str(payload.get("document") or ""))
        if current is None or current != payload["_basket_source"]:
            return AppActionResult("failed", "The basket source changed. Request a new confirmation.")
    return None


class _DefaultRequestSource(StrEnum):
    # Keep the implicit system source for actions that allow it.
    OMITTED = "system"


class AppActionDispatcherMixin:
    async def dispatch_app_action(
        self,
        action_id: str,
        payload: dict[str, object] | None = None,
        source: AppActionSource | str = _DefaultRequestSource.OMITTED,
        conversation_turn_id: str | None = None,
        *,
        confirmed: bool | None = None,
    ) -> AppActionResult:
        payload = dict(payload or {})
        if self._locking_project:
            return AppActionResult("refused", "A project operation is in progress.")
        if not self._data_handling_acknowledged and action_id not in _ALWAYS_AVAILABLE_ACTIONS:
            return AppActionResult("refused", "Acknowledge data handling before continuing.")
        if not self._sharing_choice_recorded and action_id not in _ALWAYS_AVAILABLE_ACTIONS:
            return AppActionResult("refused", "Complete the sharing preferences before continuing.")
        try:
            spec = get_app_action_spec(action_id, include_local_developer=is_local_developer_mode())
        except KeyError:
            return AppActionResult("failed", f"Unknown app action: {action_id}", status_label="Action unavailable")
        source_str = str(source) if source is not None else "unknown"
        unnamed_requester = source is _DefaultRequestSource.OMITTED or source_str.strip().casefold() in {
            "", "unknown", "unspecified",
        }
        if action_id == "save_current_document" and unnamed_requester:
            source_str = "unspecified"
            confirmed = False
        from_model = is_model_or_provider_source(source_str)
        if from_model and (spec.safety == "system_only" or not spec.tool_visible):
            return AppActionResult(
                "refused",
                manual_action_message(spec.id),
                audit_metadata={"action_id": action_id, "source": source_str},
            )
        if not self._project_ready and action_id not in _NO_PROJECT_ACTIONS:
            return AppActionResult("refused", "Open and unlock a project first.")
        if action_id in _NAMED_CONSENT_ACTIONS:
            if action_id in _SUMMARY_ACTIONS and source_str in MANUAL_SOURCES and confirmed is None:
                confirmed = True
            if unnamed_requester or (
                not from_model and (confirmed is False or (action_id in _SUMMARY_ACTIONS and confirmed is None))
            ):
                return AppActionResult(
                    "pending_confirmation",
                    action_confirmation_message(spec.id),
                    audit_metadata={"action_id": action_id, "source": "unspecified" if unnamed_requester else source_str},
                )
        folder_submission = action_id == "create_folder" and bool(payload.get("name"))
        if unnamed_requester and (
            folder_submission
            or action_id in {"move_document_to_trash", "permanently_delete_trash_item", "restore_trash_item"}
            or (action_id == "update_selected_project_item" and payload)
        ):
            return AppActionResult(
                "pending_confirmation",
                action_confirmation_message(spec.id),
                audit_metadata={"action_id": action_id, "source": "unspecified"},
            )
        # A named manual command is affirmative unless the caller explicitly declined.
        if action_id in _NOTEBOOK_ARCHIVE_ACTIONS and not from_model and (
            source_str not in MANUAL_SOURCES or confirmed is False
        ):
            return AppActionResult(
                "pending_confirmation",
                action_confirmation_message(spec.id),
                audit_metadata={"action_id": action_id, "source": source_str},
            )
        # A draft or rewrite a person typed into the Notebook is read from their text, so it is
        # reviewed on the approval card before generation, like a model's request.
        typed_notebook_proposal = (
            action_id in _MODEL_PROPOSAL_ACTIONS and source_str == "user_ui" and confirmed is False
            and isinstance(payload.get("instruction"), str)
        )
        # Feedback typed on a pending proposal names that proposal; only the person's own request may.
        typed_feedback_patch_id = payload.get(PROPOSAL_FEEDBACK_PATCH_KEY) if typed_notebook_proposal else None
        confirmed = False if confirmed is None else confirmed
        if (
            spec.safety == "confirm_required"
            and not confirmed
            and (action_id == "save_current_document" or folder_submission or from_model or typed_notebook_proposal)
        ):
            # Replacement is a user choice on the conflict card, never a model preauthorization,
            # and private confirmation-binding keys must never be accepted from unconfirmed payloads.
            _strip_unconfirmed_binding_keys(payload)
            if typed_feedback_patch_id is not None:
                payload[PROPOSAL_FEEDBACK_PATCH_KEY] = typed_feedback_patch_id
            preflight = self._preflight_confirm_required_action(
                spec,
                payload,
                source=source_str,
                conversation_turn_id=conversation_turn_id,
            )
            if preflight is not None:
                return preflight
            project_root = getattr(self, "_project_root", None)
            if project_root is not None:
                payload.setdefault("_reviewed_project", str(project_root))
            return AppActionResult(
                "pending_confirmation",
                action_confirmation_message(spec.id),
                card={
                    "type": "action_request",
                    "action_id": action_id,
                    "payload": payload,
                    "conversation_turn_id": conversation_turn_id,
                },
                audit_metadata={"action_id": action_id, "source": source_str},
            )
        try:
            return await self._execute_app_action(spec, payload, source=source_str, confirmed=confirmed)
        except Exception as exc:
            return AppActionResult(
                "failed",
                f"Could not {action_description(spec.id)}: {exc}",
                audit_metadata={"action_id": action_id, "source": source_str},
            )

    def _preflight_confirm_required_action(
        self,
        spec: AppActionSpec,
        payload: dict[str, object],
        *,
        source: str,
        conversation_turn_id: str | None,
    ) -> AppActionResult | None:
        if spec.id in _MODEL_PROPOSAL_ACTIONS:
            for key in ("confirm", "confirmed", "confirmation_source"):
                payload.pop(key, None)
            binding = self._model_proposal_binding(spec.id, payload)
            if PROPOSAL_FEEDBACK_PATCH_KEY in payload:
                return self._preflight_proposal_feedback(spec, payload, binding, source, conversation_turn_id)
            if binding is None:
                # A named heading that does not exist is reported by name, as the handler reports it.
                if spec.id == "draft_into_document":
                    heading = self._draft_heading_from_payload(payload)
                    if heading and self._draft_target_range_from_payload(payload) is None:
                        return AppActionResult("failed", f"Draft target heading not found: {heading}")
                else:
                    heading = self._rewrite_heading_from_payload(payload)
                    if heading and self._model_rewrite_target(payload) is None:
                        return AppActionResult("failed", f"Rewrite target heading not found or empty: {heading}")
                return AppActionResult("failed", "Name a valid target and instruction for the proposal.")
            payload["_reviewed_proposal"] = binding
            document = self.query_one(DocumentPane).active_document
            heading = (self._draft_heading_from_payload(payload) if spec.id == "draft_into_document"
                       else self._rewrite_heading_from_payload(payload))
            location = f" under the heading {heading}" if heading else ""
            payload["_reviewed_proposal_note"] = (
                f"Exegesis will generate a {spec.label.lower()} proposal for {document.title}{location}.\n"
                f"Instruction: {str(payload['instruction']).strip()}"
            )
            return AppActionResult(
                "pending_confirmation", action_confirmation_message(spec.id),
                card={"type": "action_request", "action_id": spec.id, "payload": payload,
                      "conversation_turn_id": conversation_turn_id},
                audit_metadata={"action_id": spec.id, "source": source},
            )
        if spec.id == "save_summary":
            slug = self.query_one(DocumentPane).active_document.slug
            target = self._notebook_summary_target(slug)
            if target is None:
                return AppActionResult("failed", "Open an available project document before requesting a summary.")
            summary_source, binding = target
            if summary_source.document_type == "transcript" and not self._current_project_is_confidential():
                return AppActionResult("refused", "Whole-transcript summaries require a configured local model. Anonymize excerpts in a memo or summary first.")
            length = self._notebook_summary_length(payload.get("length"))
            return AppActionResult(
                "pending_confirmation", f"Exegesis will generate a {length} summary of {summary_source.title} and save it to Summaries.",
                card={"type": "action_request", "action_id": spec.id,
                      "payload": {"length": length, "_summary_slug": slug, "_summary_source": binding},
                      "conversation_turn_id": conversation_turn_id},
                audit_metadata={"action_id": spec.id, "source": source},
            )
        if spec.id not in _BASKET_ACTIONS:
            return self._preflight_named_confirmation(spec, payload, source, conversation_turn_id)
        excerpt_requested = spec.id == "add_excerpt_to_basket" or self._payload_requests_basket_excerpt(payload)
        source_ref = (
            payload.get("document")
            or payload.get("document_slug")
            or payload.get("document_title")
            or payload.get("source_document")
            or payload.get("source_document_slug")
            or payload.get("source_document_title")
            or payload.get("source_title")
            or payload.get("title")
            or payload.get("location")
        )
        slug = self._find_project_document_slug(source_ref)
        fixture = self.document_registry.get(slug or "")
        if slug is None or fixture is None:
            return AppActionResult("failed", "Name an available project document before adding it to the basket.")
        if fixture_is_transcript(fixture) and not self._current_project_is_confidential():
            return AppActionResult(
                "refused",
                "Transcripts and transcript excerpts require a confidential local model. Anonymize and save excerpts in a memo or summary first.",
                audit_metadata={"action_id": spec.id, "source": source},
                status_label="Transcript admission denied",
            )
        action_id = "add_excerpt_to_basket" if excerpt_requested else "add_document_to_basket"
        bound = {**payload, "document": slug,
                 "_basket_source": self._document_confirmation_source(slug)}
        if excerpt_requested:
            excerpt = self._resolve_basket_excerpt(slug, payload, exact=True)
            if excerpt is None:
                return AppActionResult("failed", "Select text or name the passage to add before requesting confirmation.")
            if excerpt[2] <= excerpt[1]:
                return self._unverifiable_excerpt_refusal(fixture, {"action_id": action_id, "source": source})
            bound["_basket_excerpt"] = excerpt
        target = fixture.title
        if fixture.location and fixture.location != target:
            target += f" ({fixture.location})"
        subject = f"an excerpt from {target}" if excerpt_requested else f"the whole document {target}"
        return AppActionResult(
            "pending_confirmation", f"Exegesis will add {subject} to the basket.",
            card={"type": "action_request", "action_id": action_id, "label": get_app_action_spec(action_id).label,
                  "payload": bound, "conversation_turn_id": conversation_turn_id},
            audit_metadata={"action_id": action_id, "source": source},
        )

    def _preflight_proposal_feedback(
        self, spec: AppActionSpec, payload: dict[str, object], binding: tuple[str, ...] | None,
        source: str, conversation_turn_id: str | None,
    ) -> AppActionResult:
        """Hold feedback typed on the pending proposal for review on an approval card."""
        proposal = self._pending_feedback_proposal(spec.id, payload[PROPOSAL_FEEDBACK_PATCH_KEY])
        if binding is None or proposal is None:
            return AppActionResult(
                "refused", "The pending proposal changed. Review the current proposal before sending feedback.",
                status_label="Proposal changed", audit_metadata={"action_id": spec.id, "source": source},
            )
        payload["_reviewed_proposal"] = binding
        payload["_reviewed_proposal_note"] = (
            f"Exegesis will revise the pending {spec.label.lower()} proposal for {proposal.document_title} "
            f"using your feedback.\nFeedback: {str(payload['instruction']).strip()}"
        )
        return AppActionResult(
            "pending_confirmation", action_confirmation_message(spec.id),
            card={"type": "action_request", "action_id": spec.id, "payload": payload,
                  "conversation_turn_id": conversation_turn_id},
            audit_metadata={"action_id": spec.id, "source": source},
        )

    def _preflight_named_confirmation(
        self, spec: AppActionSpec, payload: dict[str, object], source: str, conversation_turn_id: str | None,
    ) -> AppActionResult | None:
        action = spec.id
        message = ""
        if action in {"move_document_to_trash", "update_selected_project_item", *_ACTIVE_TAB_ACTIONS}:
            active_tab = action in _ACTIVE_TAB_ACTIONS
            slug = self.query_one(DocumentPane).active_document.slug if active_tab else self._find_project_document_slug(payload.get("document"))
            document_id = self._document_id_by_slug.get(slug or "")
            if not document_id:
                return AppActionResult("failed", f"Name an available project document before requesting to {action_description(action)}.")
            if slug == CURRENT_DRAFT_SLUG and action == "move_document_to_trash":
                return AppActionResult("refused", "The anchor draft cannot be moved to trash.")
            if action == "move_document_to_trash":
                binding = self._move_to_trash_binding(slug)
                if binding is None:
                    return AppActionResult("failed", "The document is no longer available to move to trash.")
                payload.update(document=slug, _reviewed_move_to_trash=binding)
                message = f"Exegesis will move {document_id} to the project trash."
            elif action == "update_selected_project_item":
                binding = self._active_document_identity_at_label(document_id)
                if binding is None:
                    return AppActionResult("failed", "The document is no longer available to update.")
                payload["_reviewed_update_source"] = binding
                title = str(payload.get("title") or "").strip()
                folder = payload.get("folder")
                changes = [f"rename it to {title}"] if title else []
                category = self._category_for_document_id(document_id)
                if folder is not None and category is not None:
                    try:
                        resolved_folder = self._resolve_model_move_folder(category, folder)
                    except ValueError as exc:
                        return AppActionResult("failed", str(exc))
                    payload["_reviewed_folder"] = resolved_folder
                    destination = f"{self._category_folder(category)}/{resolved_folder}" if resolved_folder else "the top level of its category"
                    changes.append(f"move it to {destination}")
                message = f"Exegesis will update {document_id}."
                if changes:
                    message = f"Exegesis will update {document_id} to " + " and ".join(changes) + "."
            else:
                message = f"Exegesis will {'close the tab for' if action == 'close_document_tab' else 'save'} {document_id}."
            if action != "move_document_to_trash":
                payload.update(document=slug, _reviewed_document=(str(self._project_root), document_id))
        elif action in {"restore_trash_item", "permanently_delete_trash_item"}:
            target = next((payload[key] for key in ("trash_item", "document", "document_title", "title", "filename", "file", "path", "original_id")
                           if payload.get(key)), "")
            slug = self._find_trash_slug(target, allow_selected=not bool(target))
            trash_id = self._trash_id_by_slug.get(slug or "")
            if not trash_id:
                return AppActionResult("failed", "Specify the exact original project path of the trash item.")
            original_id = self._trash_metadata_by_slug.get(slug, {}).get("original_id") or Path(trash_id).name
            payload.update(trash_item=slug, _reviewed_trash_item=(str(self._project_root), trash_id))
            message = (f"Exegesis will restore {original_id} from the project trash."
                       if action == "restore_trash_item" else f"Exegesis will permanently remove {original_id} from the project trash.")
        elif action in _NOTEBOOK_ARCHIVE_ACTIONS or action == "close_chat":
            chat = self.query_one(WorkflowPane).active_chat
            binding = _reviewed_chat_now(self, action, payload)
            if binding is None:
                return AppActionResult("refused", "Open and unlock the Notebook's project before requesting an archive.")
            payload["_reviewed_chat"] = binding
            message = {
                "save_transcript": f"Exegesis will save the full transcript of {chat.title} to Transcripts.",
                "compact_chat": f"Exegesis will compact {chat.title} and save its full transcript to Compacted Conversations.",
                "close_chat": f"Exegesis will close {chat.title}.",
            }[action]
        elif action == "rename_project" and payload.get("name"):
            payload["_reviewed_project"] = str(self._project_root)
            message = f"Exegesis will rename {self._current_project_name} to {payload['name']}."
        elif action == "create_folder" and payload.get("name"):
            category = str(payload.get("category") or self._selected_project_category()).strip()
            if category not in IMPORTABLE_PROJECT_CATEGORIES:
                category = DEFAULT_IMPORT_CATEGORY
            folder = self._resolve_model_folder_creation_path(category, str(payload["name"]).strip(), payload.get("parent_folder"))
            if not folder.parts:
                return AppActionResult("failed", "Folder creation needs a valid folder name.")
            payload.update(category=category, _reviewed_folder=folder.as_posix(),
                           _reviewed_project=str(self._project_root))
            message = f"Exegesis will create the folder {self._category_folder(category)}/{folder.as_posix()}."
        elif action in CREATE_CATEGORIES:
            category = CREATE_CATEGORIES[action]
            folder = self._resolve_model_document_folder_path(category, payload.get("folder"))
            payload.update(_reviewed_folder=folder, _reviewed_project=str(self._project_root))
            if payload.get("title"):
                title = str(payload["title"]).strip()
                message = f"Exegesis will create {self._target_document_id(category, title, folder)}."
        if not message:
            return None
        return AppActionResult(
            "pending_confirmation", message,
            card={"type": "action_request", "action_id": action, "payload": payload,
                  "conversation_turn_id": conversation_turn_id},
            audit_metadata={"action_id": action, "source": source},
        )

    def _document_confirmation_source(self, slug: str) -> tuple[str, str, str] | None:
        fixture = self.document_registry.get(slug)
        document_id = self._document_id_by_slug.get(slug)
        if fixture is None or not document_id:
            return None
        return str(self._project_root), document_id, hashlib.sha256(fixture.content.encode("utf-8")).hexdigest()

    @staticmethod
    def _notebook_summary_length(value: object) -> str:
        length = str(value or "").casefold()
        return length if length in {"short", "medium", "long"} else "medium"

    def _notebook_summary_target(self, slug: str) -> tuple[InspectorSummarySource, tuple[str, str, str]] | None:
        binding = self._document_confirmation_source(slug)
        if binding is None or self.query_one(DocumentPane).document_view_status(slug) in {"trashed", "source_deleted"}:
            return None
        fixture = self.document_registry[slug]
        document_type = "transcript" if fixture.is_transcript else fixture.document_type
        return InspectorSummarySource(fixture.title, document_type, fixture.content, document_slug=slug), binding

    async def _execute_app_action(
        self,
        spec: AppActionSpec,
        payload: dict[str, object],
        *,
        source: str,
        confirmed: bool,
    ) -> AppActionResult:
        action_id = spec.id
        confirmation_source = "user_ui" if confirmed and is_model_or_provider_source(source) else source
        if confirmed:
            if action_id in _NOTEBOOK_ARCHIVE_ACTIONS and is_model_or_provider_source(source):
                binding = payload.get("_reviewed_chat")
                if type(binding) is not tuple or not all(type(value) is str for value in binding):
                    return AppActionResult("failed", "Review the Notebook chat before confirming the archive.")
            if (
                action_id in _MODEL_PROPOSAL_ACTIONS
                and (is_model_or_provider_source(source) or "instruction" in payload)
                and "_reviewed_proposal" not in payload
            ):
                return AppActionResult("failed", "Review the proposal target before confirming generation.")
            stale = _stale_confirmation_result(self, action_id, payload)
            if stale is not None:
                return stale
            if action_id in _BASKET_ACTIONS and is_model_or_provider_source(source):
                if "_basket_source" not in payload:
                    return AppActionResult("failed", "Review the basket source before confirming the addition.")
                missing_excerpt = action_id == "add_excerpt_to_basket" and not isinstance(payload.get("_basket_excerpt"), tuple)
                changed_action = action_id == "add_document_to_basket" and self._payload_requests_basket_excerpt(payload)
                if missing_excerpt or changed_action:
                    return AppActionResult("failed", "Review the exact excerpt before confirming the addition.")
        # Explicit human basket-add commands are approval; model requests still use preflight.
        if action_id in _BASKET_ACTIONS and source in _HUMAN_COMMAND_SOURCES:
            confirmed = True
        handler = handler_for(action_id)
        if handler is None:
            return AppActionResult("failed", f"No dispatcher implementation for {action_id}.")
        return await handler(self, ActionCall(spec, payload, source, confirmed, confirmation_source))
