from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Iterator, Protocol, get_args

from exegesis_engine.api.app_service_support import (
    _PATCH_DECISION_ACTIONS,
    _is_revision_target_range,
    _require_text_argument,
    _validate_basket_item_arguments,
)
from exegesis_engine.api.patch_results import PatchDecision, PatchResolution
from exegesis_engine.audit.confirmation_sources import is_trusted_confirmation_source
from exegesis_engine.audit.event_log import AuditLog
from exegesis_engine.audit.payload_sanitizer import (
    format_redacted_error,
    payload_fingerprint,
    redact_decision_reason_fields,
    sanitize_untrusted_identifier,
    sanitize_with_redactions,
)
from exegesis_engine.audit.redaction import (
    GENERATED_SURFACE_LIFECYCLE_ACTION_IDS,
    PRODUCTION_EXECUTABLE_ACTION_IDS as _PRODUCTION_EXECUTABLE_ACTION_IDS,
    PROVENANCE_RECORD_ACTION_IDS,
    is_safe_action_syntax as _is_safe_action_syntax,
    is_safe_canonical_event_action_id as _is_safe_canonical_event_action_id,
)
from exegesis_engine.patches.patch_model import _is_patch_proposal_range
from exegesis_engine.services.a2ui_surface_identity import _error_reference_fingerprint
from exegesis_engine.services.policy_gate import PolicyGate
from exegesis_engine.state.models import DocumentState, WorkflowCard
from exegesis_engine.storage.sqlite_store import TrustStoreDB
from exegesis_engine.workflow.metadata_keys import (
    MODEL_STATE_METADATA_KEYS,
    _CALLER_INSTRUCTION_TEXT_KEYS,
    _DRAFT_GENERATION_TEXT_KEYS,
    _DOCUMENT_CALLER_METADATA_TYPES,
    _SAVE_TO_PROJECT_CALLER_METADATA_TYPES,
    _WORKFLOW_CALLER_METADATA_KEYS,
    _WORKFLOW_MESSAGE_VERSION_KEYS,
    _WORKFLOW_TEXT_REFERENCE_KEYS,
    _document_caller_metadata,
    _draft_registration_metadata,
    _patch_decision_metadata,
)
from exegesis_shared.contracts.actions import is_policy_sensitive_action

if TYPE_CHECKING:
    from exegesis_engine.api.mutation_checkpoint import _MutationCheckpoint

UTC = timezone.utc
_executor_depth_var: contextvars.ContextVar[int] = contextvars.ContextVar("_executor_depth_var", default=0)


def current_executor_depth() -> int:
    """Return the number of AppAction executions active in this context."""
    return _executor_depth_var.get()


PATCH_DECISION_ACTIONS = frozenset(_PATCH_DECISION_ACTIONS)
_DECISION_TO_TERMINAL_OUTCOME = {"accepted": "applied", "rejected": "rejected"}
CONFIRMATION_REQUIRED_ACTIONS = frozenset({
    *PATCH_DECISION_ACTIONS,
    "save_document",
    "save_to_project",
    "create_document",
    "delete_document",
    "move_document",
    "rename_document",
    "permanently_delete_trash_document",
    "restore_trash_document",
    "restore_trash_document_as",
    "merge_document",
    "notebook",
    "add_basket_item",
    "review_generated_a2ui_promotion",
})
_CONFIRMATION_REQUIRED_ACTIONS = CONFIRMATION_REQUIRED_ACTIONS
_ACTIONS_REQUIRING_NAMED_CONFIRMATION_SOURCE = frozenset({
    "add_basket_item",
    "create_document",
    "delete_document",
    "merge_document",
    "move_document",
    "permanently_delete_trash_document",
    "rename_document",
    "restore_trash_document",
    "restore_trash_document_as",
    "save_document",
    "save_to_project",
})
_MODEL_CONFIRMATION_REQUIRED_ACTIONS = frozenset({
    "remove_basket_item",
    "clear_basket",
    "import_markdown_document",
    "draft_from_basket",
    "register_draft_proposal",
    "revise_selection",
    "revise_from_basket",
})


def _requires_named_confirmation_source(action_id: str, payload: dict[str, Any]) -> bool:
    patch_action = _PATCH_DECISION_ACTIONS.get(action_id)
    if patch_action is not None:
        return (
            patch_action.require_named_confirmation
            or (patch_action.allow_saved_target and payload.get("persist") is True)
            or (patch_action.require_named_confirmation_for_rejection and payload.get("decision") == "rejected")
        )
    return action_id in _ACTIONS_REQUIRING_NAMED_CONFIRMATION_SOURCE or (
        action_id == "import_markdown_document" and payload.get("replace_existing") is True
    )


# The request handlers define the action arguments. Confirmation is
# a separate executor contract shared by these actions.
_ACTION_CONFIRMATION_FIELDS = frozenset({"confirm", "confirmed", "confirmation_source"})
_PATCH_DECISION_FIELDS = frozenset({"patch_id", "persist", "reason", "metadata"})
_TRASH_DECISION_FIELDS = frozenset({"trash_id", "metadata"})
# Both the merge gate and the merge handler use these arguments.
_MERGE_DOCUMENT_REQUEST_ARGUMENTS = (
    "document_id",
    "content",
    "parent_version_ids",
    "causal_parent_event_ids",
    "merge_policy",
    "merge_policy_version",
    "decisions",
    "model_run_id",
    "producing_model_id",
    "producing_provider",
    "producing_runtime",
    "instruction_message_id",
    "initiator",
    "metadata",
)


def _validate_merge_request_arguments(payload: dict[str, Any]) -> None:
    for field in ("document_id", "content"):
        if not isinstance(payload.get(field), str):
            raise TypeError(f"{field} must be a string")
    for field in ("merge_policy", "merge_policy_version"):
        if field in payload and not isinstance(payload[field], str):
            raise TypeError(f"{field} must be a string")
    for field in (
        "model_run_id", "producing_model_id", "producing_provider",
        "producing_runtime", "instruction_message_id", "initiator",
    ):
        value = payload.get(field)
        if value is not None and not isinstance(value, str):
            raise TypeError(f"{field} must be a string or None")
    for field in ("parent_version_ids", "causal_parent_event_ids"):
        value = payload.get(field)
        if value is None and field == "causal_parent_event_ids":
            continue
        if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
            raise TypeError(f"{field} must contain strings")
    decisions = payload.get("decisions")
    if decisions is not None and not isinstance(decisions, (dict, list)):
        raise TypeError("decisions must be a dictionary, list, or None")


_DOCUMENT_METADATA_OPERATIONS = {
    "create_document": "create",
    "save_document": "save",
    "save_to_project": "save to project",
    "delete_document": "delete",
    "move_document": "relabel",
    "rename_document": "relabel",
    "restore_trash_document": "restore",
    "restore_trash_document_as": "restore as",
    "permanently_delete_trash_document": "permanent deletion",
}
_DOCUMENT_LIFECYCLE_TEXT_FIELDS = {
    "delete_document": ("document_id", "display_label"),
    "move_document": ("document_id", "new_relative_path"),
    "rename_document": ("document_id", "new_relative_path"),
    "restore_trash_document": ("trash_id",),
    "restore_trash_document_as": ("trash_id", "new_title"),
    "permanently_delete_trash_document": ("trash_id",),
}
_DECLARED_ACTION_FIELDS = {
    "save_document": frozenset({"content", "document_id", "metadata"}),
    "save_to_project": frozenset({"card_id", "category", "title", "relative_path", "metadata"}),
    "save_session_snapshot": frozenset({"session_id"}),
    "create_document": frozenset({
        "category", "title", "content", "document_type", "relative_path", "metadata", "model_run_id",
    }),
    "delete_document": frozenset({"document_id", "display_label", "metadata"}),
    "restore_trash_document": _TRASH_DECISION_FIELDS,
    "restore_trash_document_as": _TRASH_DECISION_FIELDS | {"new_title"},
    "permanently_delete_trash_document": _TRASH_DECISION_FIELDS,
    "merge_document": frozenset(_MERGE_DOCUMENT_REQUEST_ARGUMENTS),
    "move_document": frozenset({"document_id", "new_relative_path", "metadata"}),
    "rename_document": frozenset({"document_id", "new_relative_path", "metadata"}),
    "import_markdown_document": frozenset({"source_path", "category", "relative_path", "replace_existing"}),
    "add_basket_item": frozenset({"item_id", "item_type", "label", "payload"}),
    "remove_basket_item": frozenset({"item_id"}),
    "clear_basket": frozenset(),
    "register_draft_proposal": frozenset({
        "patch_id", "document_id", "target_range", "original_text", "proposed_text",
        "instruction", "metadata", "generation",
    }),
    "preview_patch": frozenset({"patch_id"}),
    "apply_patch": _PATCH_DECISION_FIELDS,
    "reject_patch": _PATCH_DECISION_FIELDS,
    "resolve_patch": _PATCH_DECISION_FIELDS | {"decision"},
    "resolve_patch_and_save_session": _PATCH_DECISION_FIELDS | {"decision", "session_id"},
    "capture_generated_a2ui_surface": frozenset({"card", "surface_origin", "review_version"}),
    "validate_a2ui_candidates": frozenset({"candidate_file"}),
    "acknowledge_generated_a2ui_surface_rendered": frozenset({"candidate_id"}),
    "acknowledge_generated_a2ui_surface_action": frozenset({"candidate_id", "surface_action_id"}),
    "dismiss_generated_a2ui_surface": frozenset({"candidate_id"}),
    "acknowledge_generated_a2ui_surface_feedback": frozenset({"candidate_id", "feedback"}),
    "review_generated_a2ui_promotion": frozenset({"candidate_id", "decision", "reviewer_label"}),
    "plan_from_basket": frozenset({"prompt", "instruction", "metadata"}),
    "draft_from_basket": frozenset({"prompt", "instruction", "metadata", "initiator"}),
    "revise_selection": frozenset({
        "proposed_text", "prompt", "instruction", "metadata", "initiator", "generation",
        "document_id", "target_range",
    }),
    "revise_from_basket": frozenset({"proposed_text", "prompt", "instruction", "metadata", "initiator"}),
    # These source-restricted handlers pass the payload as exact writer arguments.
    "record_instruction_message": frozenset({
        "instruction", "instruction_message_id", "origin", "session_id", "conversation_id", "message_version", "metadata",
    }),
    "record_model_request_event": frozenset({"phase", "metadata"}),
    "record_model_run": frozenset({
        "model_run_id", "model_id", "instruction_message_id", "session_id",
        "instruction_hash", "output_text", "output_hash", "metadata",
    }),
    "record_proposal": frozenset({
        "proposal_id", "document_id", "base_version_id", "instruction_message_id", "model_run_id", "status",
        "proposal_type", "diff_text", "proposed_content", "affected_start_char", "affected_end_char", "metadata",
    }),
    "record_proposal_decision": frozenset({
        "proposal_id", "decision", "decision_actor", "decision_reason", "resulting_version_id", "metadata",
    }),
}


_PROVENANCE_TRACKED_ACTIONS = _PRODUCTION_EXECUTABLE_ACTION_IDS


def is_model_or_provider_source(source: str | None) -> bool:
    """Fail-closed check: any source that is not an explicitly trusted confirmation
    source is classified as untrusted/model/provider."""
    return not is_trusted_confirmation_source(source)


# Result data is JSON-shaped; no legitimate one nests this deep, and a bound
# keeps a cyclic or hostile value from recursing until the interpreter gives
# up. Request payloads are bounded by MAX_REQUEST_PAYLOAD_DEPTH before their
# walk.
_MAX_VALIDATED_NESTING = 100


def _candidate_audit_reference(candidate_id: object) -> dict[str, str]:
    if type(candidate_id) is str and candidate_id:
        fingerprint = _error_reference_fingerprint(candidate_id)
        if fingerprint != "unavailable":
            return {"candidate_ref_sha256": fingerprint}
    return {}


@dataclass(frozen=True)
class _PrerequisiteSaveConsent:
    action_id: str
    document: DocumentState = field(repr=False, compare=False)
    document_id: str
    confirmation_source: str


class _PrerequisiteSavePending(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Action pending user confirmation: save_document")


class _DefaultRequestSource(StrEnum):
    OMITTED = "unspecified"


@dataclass(frozen=True)
class AppActionRequest:
    action_id: str
    payload: dict[str, Any]
    source: str = _DefaultRequestSource.OMITTED
    principal: str | None = None
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    confirmed: bool | None = None
    _prerequisite_save_consent: _PrerequisiteSaveConsent | None = field(
        default=None, repr=False, compare=False, kw_only=True,
    )

    def __post_init__(self) -> None:
        if not isinstance(self.action_id, str):
            raise TypeError("action_id must be a string")
        if not self.action_id.strip():
            raise ValueError("action_id cannot be empty or whitespace only")
        if "\x00" in self.action_id:
            raise ValueError("action_id cannot contain null bytes")
        if self.principal is not None:
            if not isinstance(self.principal, str):
                raise TypeError("principal must be a string")
            if "\x00" in self.principal:
                raise ValueError("principal cannot contain null bytes")
        if not isinstance(self.payload, dict):
            raise TypeError("payload must be a dictionary")
        if self.confirmed is not None and not isinstance(self.confirmed, bool):
            raise TypeError("confirmed must be a bool or None")

        # Every later pass over the payload (this check, the sanitizer, the
        # fingerprint and the action trace) recurses through its nesting.
        if request_payload_exceeds_depth(self.payload):
            raise ValueError(
                f"payload cannot nest more than {MAX_REQUEST_PAYLOAD_DEPTH} levels deep"
            )

        def _check_payload_value(val: Any) -> None:
            if isinstance(val, str):
                if "\x00" in val:
                    raise ValueError("payload values cannot contain null bytes")
            elif isinstance(val, dict):
                for k, v in val.items():
                    if not isinstance(k, str):
                        raise TypeError("payload keys must be string types")
                    if not k.strip():
                        raise ValueError("payload keys cannot be empty or whitespace only")
                    if "\x00" in k:
                        raise ValueError("payload keys cannot contain null bytes")
                    _check_payload_value(v)
            elif isinstance(val, (list, tuple)):
                for item in val:
                    _check_payload_value(item)

        _check_payload_value(self.payload)
        if self.source is _DefaultRequestSource.OMITTED:
            source = (
                _DefaultRequestSource.OMITTED.value
                if _requires_named_confirmation_source(self.action_id, self.payload)
                else "system"
            )
            object.__setattr__(self, "source", source)
        if not isinstance(self.source, str):
            raise TypeError("source must be a string")
        if not self.source.strip():
            raise ValueError("source cannot be empty or whitespace only")
        if "\x00" in self.source:
            raise ValueError("source cannot contain null bytes")
        if not isinstance(self.request_id, str):
            raise TypeError("request_id must be a string")
        if not self.request_id.strip():
            raise ValueError("request_id cannot be empty or whitespace only")
        if "\x00" in self.request_id:
            raise ValueError("request_id cannot contain null bytes")
        if not isinstance(self.timestamp, str):
            raise TypeError("timestamp must be a string")
        if not self.timestamp.strip():
            raise ValueError("timestamp cannot be empty or whitespace only")
        if "\x00" in self.timestamp:
            raise ValueError("timestamp cannot contain null bytes")
        try:
            ts_to_parse = self.timestamp
            if ts_to_parse.endswith("Z"):
                ts_to_parse = ts_to_parse[:-1] + "+00:00"
            parsed_dt = datetime.fromisoformat(ts_to_parse)
            if parsed_dt.tzinfo is None:
                raise ValueError("timestamp must be timezone-aware UTC format")
            if parsed_dt.utcoffset() != timezone.utc.utcoffset(parsed_dt):
                raise ValueError("timestamp must be in UTC timezone")
        except ValueError as e:
            raise ValueError(f"invalid timestamp format, must be timezone-aware UTC: {e}")

    def for_audit(self) -> AppActionRequest:
        """Remove private content before constructing an action audit payload."""
        if self.action_id == "capture_generated_a2ui_surface":
            keys = ("surface_origin", "review_version")
            payload = {key: self.payload[key] for key in keys if key in self.payload}
            return replace(self, payload=payload)
        if self.action_id == "validate_a2ui_candidates" or self.action_id in PROVENANCE_RECORD_ACTION_IDS:
            return replace(self, payload={})
        if self.action_id in PATCH_DECISION_ACTIONS:
            # The engine records these fields from the active principal.
            identity_aliases = {"actor", "decision_maker"}
            payload = {key: value for key, value in self.payload.items() if key not in identity_aliases}
            metadata = payload.get("metadata")
            if isinstance(metadata, dict):
                payload["metadata"] = {key: value for key, value in metadata.items() if key not in identity_aliases}
            return replace(self, payload=payload)
        if self.action_id in GENERATED_SURFACE_LIFECYCLE_ACTION_IDS:
            return replace(self, payload=_candidate_audit_reference(self.payload.get("candidate_id")))
        return self


@dataclass(frozen=True)
class _GeneratedRevisionRegistrationRequest(AppActionRequest):
    """A registered draft action constructed for an executing revision."""


@dataclass(frozen=True)
class _ApplicationAutosaveRequest(AppActionRequest):
    """A save of the application's open editor buffer, created only by the service."""

    document: DocumentState = field(kw_only=True, repr=False, compare=False)
    document_id: str = field(kw_only=True, repr=False)

    def matches_dirty_editor(self, current: DocumentState | None) -> bool:
        return (
            self.action_id == "save_document"
            and self.source == "autosave"
            and not self.payload
            and self.confirmed is None
            and current is not None
            and current is self.document
            and current.current_document_id == self.document_id
            and current.dirty
            and bool(current.dirty_hand_authors)
        )


@dataclass(frozen=True)
class AppActionResult:
    status: str  # "completed" | "failed" | "refused" | "pending_confirmation"
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    _failure_cause: BaseException | None = field(default=None, kw_only=True, repr=False, compare=False)

    @classmethod
    def _failed(
        cls, message: str, *, cause: Exception | None, rollback_failed: bool = False
    ) -> AppActionResult:
        # The existing result data is also used to fingerprint action audit output.
        data: dict[str, Any] = {"exception": cause} if cause is not None else {}
        if rollback_failed:
            data["terminal_outcome"] = "rollback_failed"
        return cls(status="failed", message=message, data=data, error=message, _failure_cause=cause)

    def __post_init__(self) -> None:
        if not isinstance(self.status, str):
            raise TypeError("status must be a string")
        if self.status not in {"completed", "failed", "refused", "pending_confirmation"}:
            raise ValueError(f"invalid status: {self.status}")
        if not isinstance(self.message, str):
            raise TypeError("message must be a string")
        if not self.message.strip():
            raise ValueError("message cannot be empty or whitespace only")
        if "\x00" in self.message:
            raise ValueError("message cannot contain null bytes")
        if not isinstance(self.data, dict):
            raise TypeError("data must be a dictionary")

        def _check_data_value(val: Any, depth: int = 0) -> None:
            if depth > _MAX_VALIDATED_NESTING:
                raise ValueError("data nesting is too deep")
            if isinstance(val, str):
                if "\x00" in val:
                    raise ValueError("data values cannot contain null bytes")
            elif isinstance(val, dict):
                for k, v in val.items():
                    if not isinstance(k, str):
                        raise TypeError("data keys must be string types")
                    if not k.strip():
                        raise ValueError("data keys cannot be empty or whitespace only")
                    if "\x00" in k:
                        raise ValueError("data keys cannot contain null bytes")
                    _check_data_value(v, depth + 1)
            elif isinstance(val, (list, tuple)):
                for item in val:
                    _check_data_value(item, depth + 1)

        _check_data_value(self.data)
        if self.status != "completed" and self._failure_cause is None:
            # Handlers registered through the executor can still return the
            # original result form. Normalize it at the result boundary.
            cause = self.data.get("exception")
            if isinstance(cause, BaseException):
                object.__setattr__(self, "_failure_cause", cause)
        if self.error is not None:
            if not isinstance(self.error, str):
                raise TypeError("error must be a string or None")
            if not self.error.strip():
                raise ValueError("error cannot be empty or whitespace only")
            if "\x00" in self.error:
                raise ValueError("error cannot contain null bytes")


def _handler_error_text(exc: BaseException) -> str:
    """The text of a handler's exception in a form AppActionResult accepts.

    A result's error may not be blank or hold a null byte, and an exception's
    text can be either, or fail to render at all. By then the handler has run,
    so the executor must still build its failed result and audit the response.
    """
    try:
        text = str(exc).replace("\x00", "")
    except Exception:
        text = ""
    return text if text.strip() else type(exc).__name__


class ActionHandler(Protocol):
    def execute(self, request: AppActionRequest) -> AppActionResult:
        ...

# A request's audit payload cannot claim the engine's model state, instruction
# link or patch decision.
_ENGINE_OWNED_METADATA_FIELDS = MODEL_STATE_METADATA_KEYS | frozenset({
    "instruction_message_id", "patch_id", "proposal_id",
    "decision", "decision_reason", "decision_fingerprint",
    "decision_timestamp", "resulting_version_id", "source_run_id",
})

# Keys of a provider's own call or response envelope (OpenAI tool_calls and
# function_call, Anthropic tool_use and tool_result, raw responses and
# vendor payloads), compared with underscores and hyphens removed. The
# provider adapter turns a model's tool call into plain action arguments
# before it reaches the executor, so none of these is an action argument;
# they are removed at any depth before a handler, the policy gate or the
# audit sees the payload.
_PROVIDER_ENVELOPE_KEYS = frozenset({
    "toolcall", "toolcalls",
    "functioncall", "functioncalls",
    "tooluse", "tooluses",
    "toolresult", "toolresults",
    "rawresponse", "llmrawresponse",
    "rawproviderresponse", "providerrawresponse",
    "rawproviderpayload", "providerpayload",
    "rawproviderjson", "rawprovidercontent", "providercontent",
    "openaipayload", "anthropicpayload", "claudepayload",
    "mistralpayload", "geminipayload",
})


def _is_provider_envelope_key(key: str) -> bool:
    return key.lower().replace("_", "").replace("-", "") in _PROVIDER_ENVELOPE_KEYS


def _without_provider_envelopes(val: Any, path: tuple[str, ...] = ()) -> tuple[Any, list[str]]:
    """Return ``val`` without provider envelope keys, and the removed paths.

    The value is returned as given when nothing is removed. Request payloads
    are already bounded in depth and free of cycles by AppActionRequest.
    """
    removed: list[str] = []
    if isinstance(val, dict):
        kept: dict[Any, Any] = {}
        changed = False
        for key, item in val.items():
            if isinstance(key, str) and _is_provider_envelope_key(key):
                removed.append(".".join(path + (key,)))
                changed = True
                continue
            clean, inner = _without_provider_envelopes(item, path + (str(key),))
            removed.extend(inner)
            changed = changed or clean is not item
            kept[key] = clean
        return (kept if changed else val), removed
    if isinstance(val, (list, tuple)):
        items = []
        changed = False
        for index, item in enumerate(val):
            clean, inner = _without_provider_envelopes(item, path + (str(index),))
            removed.extend(inner)
            changed = changed or clean is not item
            items.append(clean)
        if not changed:
            return val, removed
        return (type(val)(items) if isinstance(val, tuple) else items), removed
    return val, removed


# Both the service wrapper and direct executor preserve the engine requester
# when recording a workflow card or proposal.
_AUTHENTICATED_WORKFLOW_REQUEST_ACTION_IDS = frozenset({
    "draft_from_basket",
    "revise_selection",
    "revise_from_basket",
    "register_draft_proposal",
})


# Workflow actions the policy gate treats as sensitive beyond the shared
# contract's own list.
_POLICY_SENSITIVE_WORKFLOW_ACTIONS = frozenset({
    "plan_from_basket",
    "draft_from_basket",
    "revise_selection",
    "revise_from_basket",
    "revise",
    "resolve_patch",
    "resolve_patch_and_save_session",
    "notebook",
})

# Action-id prefixes whose durable audit events carry a provenance type, in
# addition to the tracked production actions.
_PROVENANCE_TRACKED_PREFIXES = ("save_", "plan", "draft", "revise", "import_")


@dataclass(frozen=True)
class _RequestAuditContext:
    """What every audit event of one execute call says about its request."""

    request: "AppActionRequest"
    action_id_metadata: str
    action_fp: str
    sanitized_payload: Any
    input_fingerprint: str
    payload_redactions: list[dict[str, object]]
    is_known_action: bool


@dataclass(frozen=True)
class _BackgroundPatchPublication:
    request: AppActionRequest
    project_db: Any
    project_id: str
    patch_id: str


_background_patch_publication: contextvars.ContextVar[_BackgroundPatchPublication | None] = contextvars.ContextVar(
    "_background_patch_publication", default=None,
)


@dataclass(frozen=True)
class _ReviewedNotebookPublication:
    request: AppActionRequest
    project_db: Any
    project_id: str


_reviewed_notebook_publication: contextvars.ContextVar[_ReviewedNotebookPublication | None] = contextvars.ContextVar(
    "_reviewed_notebook_publication", default=None,
)


def _owns_reviewed_notebook_publication(request: AppActionRequest, project_db: Any) -> bool:
    scope = _reviewed_notebook_publication.get()
    return (
        scope is not None and request is scope.request and project_db is scope.project_db
        and project_db.current_transaction_mode() == "write"
        and project_db.get_project_id() == scope.project_id
    )


def _is_confirmed_interactive_patch_apply(request: AppActionRequest | None) -> bool:
    return (
        request is not None and request.action_id == "apply_patch"
        and request.source in {"button", "shortcut"} and request.confirmed is True
        and request.payload.get("persist") is True
        and request.payload.get("confirmation_source") in (None, request.source)
    )


def _owns_background_patch_publication(
    request: AppActionRequest | None, project_db: Any, *, action: str, patch_id: str,
) -> bool:
    """Authenticate the registered handler's exact request against its live write scope."""
    scope = _background_patch_publication.get()
    return (
        scope is not None and request is not None and request is scope.request and request.action_id == action
        and project_db is scope.project_db and patch_id == scope.patch_id
        and project_db.current_transaction_mode() == "write"
        and project_db.get_project_id() == scope.project_id
    )


class _TerminalFailureAuditWriter(Protocol):
    def __call__(self, event_name: str, payload: dict[str, object], *, event_id: str) -> None: ...


class _DecisionAuditVersionVerifier(Protocol):
    def __call__(self, version_id: str, *, target_document_id: str | None, exact: bool) -> str | None: ...


class _SavedTargetPatchReadiness(Protocol):
    def __call__(self, patch_id: str, project_db: TrustStoreDB, *, allow_foreground: bool) -> bool: ...


@dataclass(frozen=True)
class _AppActionServiceOwner:
    service: object
    mutation_lock: Callable[[], contextlib.AbstractContextManager[object]]
    is_current_executor: Callable[[AppActionExecutor], bool]
    ambient_request_id: Callable[[], str | None]
    execution_principal: Callable[[], str]
    principal_context: Callable[[str | None], contextlib.AbstractContextManager[None]]
    request_context: Callable[[str], contextlib.AbstractContextManager[None]]
    action_trace_context: Callable[[AppActionRequest], contextlib.AbstractContextManager[None]]
    action_trace_depth: Callable[[], int]
    active_request_checkpoints: Callable[[str], list[_MutationCheckpoint]]
    matches_application_autosave: Callable[[_ApplicationAutosaveRequest], bool]
    owns_project_db: Callable[[TrustStoreDB], bool]
    basket_publication_can_defer: Callable[[], bool]
    has_stored_deferred_acceptance: Callable[[TrustStoreDB], bool]
    has_deferred_acceptance_for_patch: Callable[[str, TrustStoreDB], bool]
    has_saved_target_patch_preview: _SavedTargetPatchReadiness
    record_terminal_failure: _TerminalFailureAuditWriter
    verify_decision_version: _DecisionAuditVersionVerifier


class HandlerServiceHooks:
    """The one place the executor reads a handler's service.

    A handler's service may lend the executor its mutation lock, ambient
    request id, principal, request and principal contexts, action trace,
    checkpoints, audit sink and version lookup. Each is optional: a service
    without one gets the executor's own fallback. ``HOOK_NAMES`` lists every
    attribute read here, so the application service can be checked against
    it and a rename on either side shows up as a missing hook instead of a
    silent fallback to no lock, no trace or no rollback.
    """

    HOOK_NAMES: frozenset[str] = frozenset({
        "_mutation_lock",
        "_current_request_id",
        "execution_principal",
        "_request_context",
        "execution_principal_context",
        "action_trace_context",
        "action_trace_depth",
        "_action_trace_for_request",
        "_current_action_trace_var",
        "_action_trace_stack_var",
        "_action_trace_stack",
        "_active_checkpoints_for_request",
        "_active_checkpoints",
        "_active_checkpoints_lock",
        "_record_audit_event",
        "_verify_version_exists",
        "_project_store",
        "_durable_basket_load_degraded",
        "_has_stored_deferred_acceptance",
        "_has_deferred_acceptance_for_patch",
        "_has_saved_target_patch_preview",
        "_matches_application_autosave",
    })

    __slots__ = ("_service",)

    def __init__(self, service: Any) -> None:
        self._service = service

    def _has(self, name: str) -> bool:
        return self._service is not None and hasattr(self._service, name)

    # --- what the ambient service lends ---------------------------------

    def mutation_lock(self) -> Any:
        """The service's mutation lock, or a no-op context."""
        if self._has("_mutation_lock"):
            return self._service._mutation_lock
        return contextlib.nullcontext()

    def ambient_request_id(self) -> Any:
        """The request id already running on the service, if any."""
        if not self._service or not hasattr(self._service, "_current_request_id"):
            return None
        req_id = self._service._current_request_id
        if callable(req_id):
            req_id = req_id()
        return req_id

    def execution_principal(self) -> Any:
        """The service's own principal, or None when it has none."""
        if self._has("execution_principal"):
            return getattr(self._service, "execution_principal")
        return None

    # --- what the request's own handler service runs --------------------

    def matches_application_autosave(self, request: _ApplicationAutosaveRequest) -> bool:
        """Ask the handler's service to verify its own live editor buffer."""
        return (
            self._has("_matches_application_autosave")
            and self._service._matches_application_autosave(request) is True
        )

    def request_context(self, request_id: str) -> Any:
        if self._service and hasattr(self._service, "_request_context"):
            return self._service._request_context(request_id)
        return contextlib.nullcontext()

    def principal_context(self, principal: Any) -> Any:
        if self._has("execution_principal_context") and principal:
            return self._service.execution_principal_context(principal)
        return contextlib.nullcontext()

    @contextlib.contextmanager
    def action_trace_context(self, request: AppActionRequest) -> Iterator[None]:
        if self._has("action_trace_context"):
            with self._service.action_trace_context(request, reuse_current=True):
                yield
            return
        # Standalone handler services may still supply trace variables directly.
        trace_token, stack_token = self.push_action_trace(request)
        try:
            yield
        finally:
            self.pop_action_trace(trace_token, stack_token)

    def push_action_trace(self, request: Any) -> tuple[Any, Any]:
        """Enter the request's action trace unless it is already current.

        Returns the (trace, stack) context-variable tokens to hand back to
        ``pop_action_trace``; either is None when nothing was set.
        """
        if not (self._has("_action_trace_for_request") and hasattr(self._service, "_current_action_trace_var")):
            return None, None
        current_trace = self._service._current_action_trace_var.get()
        if current_trace and current_trace.get("request_id") == request.request_id:
            return None, None
        trace = self._service._action_trace_for_request(request)
        stack_token = None
        if hasattr(self._service, "_action_trace_stack_var"):
            stack_before = self._service._action_trace_stack_var.get()
            stack_token = self._service._action_trace_stack_var.set(stack_before + (trace,))
        try:
            trace_token = self._service._current_action_trace_var.set(dict(trace))
        except BaseException:
            # The caller never sees the stack token, so it is handed back here.
            if stack_token is not None:
                self._service._action_trace_stack_var.reset(stack_token)
            raise
        return trace_token, stack_token

    def pop_action_trace(self, trace_token: Any, stack_token: Any) -> None:
        if trace_token is not None and self._has("_current_action_trace_var"):
            self._service._current_action_trace_var.reset(trace_token)
        if stack_token is not None and self._has("_action_trace_stack_var"):
            self._service._action_trace_stack_var.reset(stack_token)

    def action_trace_depth(self) -> int:
        if self._has("action_trace_depth"):
            return self._service.action_trace_depth()
        return len(getattr(self._service, "_action_trace_stack", []))

    @property
    def tracks_checkpoints(self) -> bool:
        return self._has("_active_checkpoints_for_request") or self._has("_active_checkpoints")

    def active_request_checkpoints(self, request_id: str) -> list[Any]:
        """The service's active checkpoints that belong to one request."""
        if self._has("_active_checkpoints_for_request"):
            return self._service._active_checkpoints_for_request(request_id)
        # Standalone handler services may still supply a registry directly.
        if not self._has("_active_checkpoints"):
            return []
        lock = getattr(self._service, "_active_checkpoints_lock", None)
        with (lock if lock is not None else contextlib.nullcontext()):
            return [
                cp for cp in list(self._service._active_checkpoints)
                if getattr(cp, "_is_active", False) and getattr(cp, "request_id", None) == request_id
            ]

    @property
    def records_audit_events(self) -> bool:
        return self._has("_record_audit_event")

    def record_audit_event(self, event_name: str, payload: dict[str, object], *, event_id: str) -> None:
        self._service._record_audit_event(event_name, payload, event_id=event_id)

    @property
    def verifies_versions(self) -> bool:
        return self._has("_verify_version_exists")

    def verify_version_exists(self, version_id: str, target_document_id: str | None, *, exact: bool) -> Any:
        if exact:
            return self._service._verify_version_exists(version_id, target_document_id=target_document_id, exact=True)
        return self._service._verify_version_exists(version_id, target_document_id=target_document_id)

    def project_store(self) -> Any:
        """The service's project store, or None."""
        if not self._has("_project_store"):
            return None
        return self._service._project_store

    def owns_project_db(self, project_db: Any) -> bool:
        return getattr(self.project_store(), "db", None) is project_db

    def basket_publication_can_defer(self) -> bool:
        """Keep a degraded Basket refusal's diagnostic outside the mutation transaction."""
        return getattr(self._service, "_durable_basket_load_degraded", None) is False

    def has_stored_deferred_acceptance(self, project_db: Any) -> bool:
        return (
            self._has("_has_stored_deferred_acceptance")
            and self._service._has_stored_deferred_acceptance(project_db) is True
        )

    def has_deferred_acceptance_for_patch(self, patch_id: str, project_db: Any) -> bool:
        return (
            self._has("_has_deferred_acceptance_for_patch")
            and self._service._has_deferred_acceptance_for_patch(patch_id, project_db) is True
        )

    def has_saved_target_patch_preview(
        self, patch_id: str, project_db: Any, *, allow_foreground: bool,
    ) -> bool:
        return (
            self._has("_has_saved_target_patch_preview")
            and self.owns_project_db(project_db)
            and self._service._has_saved_target_patch_preview(patch_id, allow_foreground=allow_foreground) is True
        )


class AppActionExecutor:
    """
    Canonical executor for all engine mutations.

    A request that a gate stops (policy refusal, invalid or pending
    confirmation) is recorded at that gate; one that passes is recorded
    before its handler runs and again with its outcome. If an audit write
    fails, execute raises instead of returning a result, and a failed
    outcome record first rolls back the request's checkpoints.

    Only the production executable action ids can be registered or run. A
    subclass may name further ids in ``_extra_action_ids``; the engine never
    does, so the engine's executor accepts the production set alone.
    """

    _extra_action_ids: frozenset[str] = frozenset()

    def _sanitize_with_redactions(
        self,
        val: Any,
        *,
        key_context: str = "",
        path: tuple[str, ...] = (),
        in_content_context: bool = False,
    ) -> tuple[Any, list[dict[str, object]]]:
        return sanitize_with_redactions(
            val,
            key_context=key_context,
            path=path,
            in_content_context=in_content_context,
        )

    def _sanitize(self, val: Any, *, in_content_context: bool = False) -> Any:
        sanitized, _redactions = self._sanitize_with_redactions(
            val,
            in_content_context=in_content_context,
        )
        return sanitized

    def _payload_fingerprint(self, val: Any) -> str:
        return payload_fingerprint(val)

    def _error_redaction_summary(self, error: str | None) -> dict[str, object]:
        if error is None:
            return {"has_error": False, "error_fingerprint": None}
        return {
            "has_error": True,
            "error_fingerprint": self._payload_fingerprint(error),
        }

    def _failed_result_redaction_summary(self, result: AppActionResult) -> dict[str, object]:
        return {
            "redacted_failed_result": True,
            "message_fingerprint": self._payload_fingerprint(result.message),
            "data_fingerprint": self._payload_fingerprint(result.data),
        }

    def _execution_fingerprint(
        self,
        *,
        request: AppActionRequest,
        status: str,
        input_fingerprint: str,
        output_fingerprint: str,
        error_fingerprint: str | None,
    ) -> str:
        return self._payload_fingerprint(
            {
                "request_id": request.request_id,
                "action_id": request.action_id,
                "status": status,
                "input_fingerprint": input_fingerprint,
                "output_fingerprint": output_fingerprint,
                "error_fingerprint": error_fingerprint,
            }
        )

    def __init__(
        self,
        audit_log: AuditLog,
        policy_gate: PolicyGate | None = None,
        project_db: Any = None,
        execution_principal: str | None = None,
        *,
        require_policy_gate: bool = False,
        _app_action_service_owner: _AppActionServiceOwner | None = None,
    ):
        """
        Initialize the executor.

        Args:
            audit_log: Central in-memory/file event log delegate. Required and non-null.
            policy_gate: Optional policy gate for local confidential profiling.
            project_db: SQLite trust store database target for durable provenance log audit events.
            execution_principal: Engine-authoritative default execution principal.
            require_policy_gate: Refuse sensitive actions if the application has no policy gate.
            _app_action_service_owner: Explicit request scopes and audit operations for the owning application's handlers.
        """
        if audit_log is None:
            raise ValueError("audit_log is required and cannot be None")
        if not hasattr(audit_log, "record") or not callable(getattr(audit_log, "record")):
            raise TypeError("audit_log must provide a callable 'record' method")
        self._audit = audit_log
        self._handlers: dict[str, ActionHandler] = {}
        self._policy_gate = policy_gate
        self._require_policy_gate = require_policy_gate
        self._project_db = project_db
        self._execution_principal = execution_principal
        self._app_action_service_owner = _app_action_service_owner
        self._extra_registrable_action_ids = frozenset(type(self)._extra_action_ids)

    @property
    def execution_principal(self) -> str | None:
        return self._execution_principal

    @execution_principal.setter
    def execution_principal(self, principal: str | None) -> None:
        self._execution_principal = principal

    @property
    def project_db(self) -> Any:
        """The trust store database that receives durable audit events, or None."""
        return self._project_db

    @project_db.setter
    def project_db(self, project_db: Any) -> None:
        self._project_db = project_db

    @property
    def _action_audit_publication(self) -> Callable[[], contextlib.AbstractContextManager[None]]:
        project_db = self._project_db
        if isinstance(project_db, TrustStoreDB):
            return project_db.action_audit_publication
        # Standalone executors may still be given a store implementing the existing lock hook.
        return project_db._project_store_lock

    @property
    def policy_gate(self) -> PolicyGate | None:
        return self._policy_gate

    @policy_gate.setter
    def policy_gate(self, gate: PolicyGate | None) -> None:
        self._policy_gate = gate

    def register_handler(self, action_id: str, handler: ActionHandler) -> None:
        if not isinstance(action_id, str):
            raise TypeError("action_id must be a string")
        action_id_clean = action_id.strip()
        if not action_id_clean:
            raise ValueError(f"Invalid action_id for handler registration: {action_id!r}")
        if not _is_safe_action_syntax(action_id_clean):
            raise ValueError(f"Cannot register handler for noncanonical action_id: {action_id!r}")
        if not self._extra_registrable_action_ids:
            if not _is_safe_canonical_event_action_id(action_id_clean) or action_id_clean not in _PRODUCTION_EXECUTABLE_ACTION_IDS:
                raise ValueError(
                    f"Cannot register noncanonical or test action_id in production: {action_id!r}"
                )
        else:
            allowed = _PRODUCTION_EXECUTABLE_ACTION_IDS | self._extra_registrable_action_ids
            if action_id_clean not in allowed:
                raise ValueError(
                    f"Cannot register unapproved action_id {action_id!r} (must be in the production or extra action set)"
                )
        self._handlers[action_id_clean] = handler

    @staticmethod
    def _requires_confirmation(
        action_id: str, payload: dict[str, Any], *, is_model_source: bool = False
    ) -> bool:
        """The engine's confirmation rule, kept in one place.

        A request for one of these actions runs only when confirmed; one that
        is not confirmed is held pending. A request from a model or provider
        source cannot confirm itself through its payload or metadata.
        """
        if action_id == "save_session_snapshot":
            return False
        if action_id in _CONFIRMATION_REQUIRED_ACTIONS:
            return True
        if is_model_source and action_id in _MODEL_CONFIRMATION_REQUIRED_ACTIONS:
            return True
        if action_id == "import_markdown_document":
            return isinstance(payload, dict) and payload.get("replace_existing") is True
        return action_id.startswith(("save_", "delete_", "restore_"))

    @staticmethod
    def _is_mutating_action(action_id: str) -> bool:
        if action_id in {"retrieve_context", "gather_basket", "preview_patch"}:
            return False
        # The set names only the mutating actions no prefix below covers.
        return action_id in {
            *GENERATED_SURFACE_LIFECYCLE_ACTION_IDS,
            *PROVENANCE_RECORD_ACTION_IDS,
            "apply_patch",
            "reject_patch",
            "resolve_patch",
            "resolve_patch_and_save_session",
            "move_document",
            "rename_document",
            "register_draft_proposal",
            "capture_generated_a2ui_surface",
            "validate_a2ui_candidates",
            "permanently_delete_trash_document",
            "notebook",
            "clear_basket",
            "remove_basket_item",
            "add_basket_item",
            "create_document",
            "merge_document",
        } or action_id.startswith(("save_", "plan", "draft", "revise", "import_", "delete_", "restore_"))

    @staticmethod
    def _confirmation_type_error(
        *,
        payload: dict[str, Any],
        metadata: Any,
        request_confirmed: bool | None = None,
        is_model_source: bool = False,
    ) -> str | None:
        def _check_val(val: Any, path: str) -> str | None:
            if isinstance(val, dict):
                for k, v in val.items():
                    if k in ("confirm", "confirmed") and v is None:
                        # Service callers use None to mean omitted confirmation.
                        # Preserve that convention for direct executor requests.
                        continue
                    if k in ("confirm", "confirmed", "persist") and not isinstance(v, bool):
                        return f"{path}.{k} must be a boolean" if path else f"{k} must be a boolean"
                    err = _check_val(v, f"{path}.{k}" if path else k)
                    if err:
                        return err
            elif isinstance(val, (list, tuple)):
                for idx, item in enumerate(val):
                    err = _check_val(item, f"{path}[{idx}]")
                    if err:
                        return err
            return None

        for key in ("confirm", "confirmed"):
            if key in payload and payload[key] is not None and not isinstance(payload[key], bool):
                return f"{key} must be a boolean"
        if "persist" in payload and not isinstance(payload["persist"], bool):
            return "persist must be a boolean"

        err = _check_val(payload, "")
        if err:
            return err

        if isinstance(metadata, dict):
            err = _check_val(metadata, "metadata")
            if err:
                return err

        # Check for contradictory confirmation inputs
        bool_confirmations: list[bool] = []
        if request_confirmed is not None:
            if not isinstance(request_confirmed, bool):
                return "confirmed must be a boolean"
            bool_confirmations.append(request_confirmed)

        if not is_model_source:
            if "confirm" in payload and isinstance(payload["confirm"], bool):
                bool_confirmations.append(payload["confirm"])
            if "confirmed" in payload and isinstance(payload["confirmed"], bool):
                bool_confirmations.append(payload["confirmed"])

            meta_sources = []
            if isinstance(metadata, dict):
                meta_sources.append(metadata)
            if isinstance(payload.get("metadata"), dict) and payload.get("metadata") is not metadata:
                meta_sources.append(payload["metadata"])

            for meta_dict in meta_sources:
                if "confirm" in meta_dict and isinstance(meta_dict["confirm"], bool):
                    bool_confirmations.append(meta_dict["confirm"])
                if "confirmed" in meta_dict and isinstance(meta_dict["confirmed"], bool):
                    bool_confirmations.append(meta_dict["confirmed"])

        if True in bool_confirmations and False in bool_confirmations:
            return "contradictory confirmation inputs"

        return None


    def _provenance_type_for_action(self, action_id: str) -> str:
        if action_id in PATCH_DECISION_ACTIONS:
            return "decision_record"
        if action_id == "preview_patch":
            return "patch_preview"
        if action_id in {"restore_trash_document", "restore_trash_document_as"}:
            return "restore_record"
        if action_id in {"move_document", "rename_document"}:
            return "save_record"
        if action_id in {"register_draft_proposal", "capture_generated_a2ui_surface"} or action_id in PROVENANCE_RECORD_ACTION_IDS:
            return "output_generation"
        if action_id in GENERATED_SURFACE_LIFECYCLE_ACTION_IDS:
            return "a2ui_surface_lifecycle"
        if action_id in {"delete_document", "permanently_delete_trash_document", "clear_basket", "remove_basket_item"}:
            return "delete_record"
        if (
            action_id in {"save_to_project", "save_document", "merge_document", "save_session_snapshot", "import_markdown_document", "add_basket_item", "create_document"}
            or action_id == "validate_a2ui_candidates"
            or action_id.startswith("save_")
            or action_id.startswith("import_")
        ):
            return "save_record"
        if action_id in {
            "plan_from_basket", "draft_from_basket", "revise_selection", "revise_from_basket", "revise",
            "retrieve_context", "gather_basket", "notebook"
        } or action_id.startswith(("plan", "draft", "revise")):
            return "output_generation"
        return "validation_failure"

    @staticmethod
    def _workflow_outcome_event_name(action_id: str, outcome: str) -> str:
        # One rule names every workflow failure event. The audit vocabulary
        # registers this name for each production action; an unregistered name
        # would be stored under an opaque fingerprint nobody can search for.
        return f"workflow.{action_id}.{outcome}"

    @staticmethod
    def _action_failure_event_name(action_id: str) -> str:
        return AppActionExecutor._workflow_outcome_event_name(action_id, "failed")

    @staticmethod
    def _action_rollback_failure_event_name(action_id: str) -> str:
        return AppActionExecutor._workflow_outcome_event_name(action_id, "rollback_failed")

    def _decision_request_actor(self, request: AppActionRequest, handler_service: Any = None) -> str:
        raw = request.principal
        if raw is None:
            owner = self._registered_service_owner(handler_service)
            raw = owner.execution_principal() if owner is not None else HandlerServiceHooks(handler_service).execution_principal()
        if raw is None and self._execution_principal is not None:
            raw = self._execution_principal
        if isinstance(raw, str) and raw.strip():
            return sanitize_untrusted_identifier(raw.strip(), prefix="principal") or "user"
        return "user"

    @staticmethod
    def _resulting_version_from_version_link(version_link: Any) -> str | None:
        if not isinstance(version_link, dict):
            return None
        for key in ("resulting_version_id", "version_id"):
            value = version_link.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return None

    @staticmethod
    def _extract_decision_resolution_metadata(result: AppActionResult) -> dict[str, object] | None:
        if not isinstance(result.data, dict):
            return None
        resolution = result.data.get("resolution")
        if resolution is None:
            snapshot = result.data.get("snapshot")
            if snapshot is not None:
                if hasattr(snapshot, "resolution"):
                    resolution = getattr(snapshot, "resolution")
                elif isinstance(snapshot, dict):
                    resolution = snapshot.get("resolution")
        if isinstance(resolution, dict):
            return resolution
        if resolution is not None:
            metadata = getattr(resolution, "metadata", None)
            if isinstance(metadata, dict):
                return dict(metadata)
        return None

    @staticmethod
    def _extract_decision_outcome(
        request: AppActionRequest,
        result: AppActionResult,
        terminal_outcome: str | None,
    ) -> str | None:
        if request.action_id not in PATCH_DECISION_ACTIONS:
            return None
        if terminal_outcome in {"not_applied", "rollback_failed", "failed"}:
            return terminal_outcome
        resolution_metadata = AppActionExecutor._extract_decision_resolution_metadata(result)
        if resolution_metadata is not None:
            decision = resolution_metadata.get("decision")
            if isinstance(decision, str) and decision.strip():
                return _DECISION_TO_TERMINAL_OUTCOME.get(decision, decision)
        if terminal_outcome is not None:
            return terminal_outcome
        return None

    def _registered_service_owner(self, handler_service: object) -> _AppActionServiceOwner | None:
        owner = self._app_action_service_owner
        if owner is not None and owner.service is handler_service:
            return owner
        return None

    def _verify_version_exists(
        self,
        version_id: str | None,
        target_document_id: str | None = None,
        handler_service: Any = None,
        *,
        exact: bool = False,
    ) -> str | None:
        if not isinstance(version_id, str) or not version_id.strip():
            return None
        v_id = version_id.strip()
        owner = self._registered_service_owner(handler_service)
        if owner is not None:
            try:
                return owner.verify_decision_version(v_id, target_document_id=target_document_id, exact=exact)
            except Exception:
                return None
        hooks = HandlerServiceHooks(handler_service)
        if hooks.verifies_versions:
            try:
                return hooks.verify_version_exists(v_id, target_document_id, exact=exact)
            except Exception:
                pass
        ver_info = None
        service_store = hooks.project_store()
        if service_store is not None:
            try:
                ver_info = service_store.db.get_document_version(v_id)
            except Exception:
                pass
        if ver_info is None and self._project_db is not None:
            try:
                ver_info = self._project_db.get_document_version(v_id)
            except Exception:
                pass
        if ver_info is not None:
            if target_document_id is not None and ver_info.get("document_id") != target_document_id:
                return None
            return v_id
        return None

    def _decision_resulting_version_id(
        self,
        result: AppActionResult,
        target_document_id: str | None = None,
        handler_service: Any = None,
    ) -> str | None:
        if not isinstance(result.data, dict):
            return None
        metadata = self._extract_decision_resolution_metadata(result)
        decision_val = (
            (metadata.get("decision") if isinstance(metadata, dict) else None)
            or (result.data.get("outcome") if isinstance(result.data, dict) else None)
            or (result.data.get("version_link", {}).get("decision") if isinstance(result.data.get("version_link"), dict) else None)
        )
        if decision_val in ("rejected", "not_applied", "failed"):
            return None
        candidate: str | None = None
        if metadata is not None:
            value = metadata.get("resulting_version_id")
            if isinstance(value, str) and value.strip():
                candidate = value.strip()
        if candidate is None:
            version_link = result.data.get("version_link")
            version_id = self._resulting_version_from_version_link(version_link)
            if version_id is not None:
                candidate = version_id

        if candidate is None:
            return None
        resolution = result.data.get("resolution")
        if isinstance(resolution, PatchResolution):
            return self._verify_version_exists(
                candidate, target_document_id=resolution.target_document_id, handler_service=handler_service, exact=True,
            )
        return self._verify_version_exists(candidate, target_document_id=target_document_id, handler_service=handler_service)

    def _decision_audit_metadata(
        self,
        request: AppActionRequest,
        result: AppActionResult,
        terminal_outcome: str | None,
        handler_service: Any = None,
    ) -> dict[str, object]:
        if request.action_id not in PATCH_DECISION_ACTIONS:
            return {}
        metadata: dict[str, object] = {}
        actor = self._decision_request_actor(request, handler_service=handler_service)
        metadata["actor"] = actor
        metadata["decision_maker"] = actor
        outcome = self._extract_decision_outcome(request, result, terminal_outcome)
        if outcome is not None:
            metadata["outcome"] = outcome
        target_doc_id: str | None = None
        resolution_meta = self._extract_decision_resolution_metadata(result)
        if resolution_meta:
            doc_id_val = resolution_meta.get("document_id") or resolution_meta.get("target_document_id") or resolution_meta.get("continuation_document_id")
            if isinstance(doc_id_val, str) and doc_id_val.strip():
                target_doc_id = doc_id_val.strip()
            if "initiator" in resolution_meta and resolution_meta["initiator"]:
                metadata["initiator"] = resolution_meta["initiator"]
            if "decision_maker" in resolution_meta and resolution_meta["decision_maker"]:
                metadata["decision_maker"] = resolution_meta["decision_maker"]
            if "producing_model_id" in resolution_meta and resolution_meta["producing_model_id"]:
                metadata["producing_model_id"] = resolution_meta["producing_model_id"]
            if "instruction_message_id" in resolution_meta and resolution_meta["instruction_message_id"]:
                metadata["instruction_message_id"] = resolution_meta["instruction_message_id"]
            if "target_range" in resolution_meta and resolution_meta["target_range"]:
                metadata["target_range"] = resolution_meta["target_range"]
                metadata["affected_segments"] = [{"start": resolution_meta["target_range"][0], "end": resolution_meta["target_range"][1]}]
        if target_doc_id is None and isinstance(request.payload, dict):
            doc_id_val = request.payload.get("document_id") or request.payload.get("target_document_id")
            if isinstance(doc_id_val, str) and doc_id_val.strip():
                target_doc_id = doc_id_val.strip()
        version_id = self._decision_resulting_version_id(
            result,
            target_document_id=target_doc_id,
            handler_service=handler_service,
        )
        if version_id is not None:
            metadata["resulting_version_id"] = version_id
        return metadata

    def _active_request_checkpoints(self, handler_service: Any, request_id: str) -> list[Any]:
        """The handler service's active checkpoints that belong to one request."""
        owner = self._registered_service_owner(handler_service)
        if owner is not None:
            return owner.active_request_checkpoints(request_id)
        return HandlerServiceHooks(handler_service).active_request_checkpoints(request_id)

    def _rollback_request_checkpoints(
        self, handler_service: Any, request_id: str, *, discarded_basket_db: object | None = None,
    ) -> tuple[bool, Exception | None]:
        """Roll back a request's active checkpoints, newest first.

        Returns whether any checkpoint was attempted and the last rollback
        error, if one failed.
        """
        active_cps = self._active_request_checkpoints(handler_service, request_id)
        rollback_err: Exception | None = None
        for cp in reversed(active_cps):
            try:
                if discarded_basket_db is not None:
                    mark_discarded = getattr(cp, "_mark_basket_store_discarded", None)
                    if callable(mark_discarded):
                        mark_discarded(discarded_basket_db)
                cp.rollback()
            except Exception as e:
                rollback_err = e
        return bool(active_cps), rollback_err

    def _failure_decision_metadata(
        self,
        request: AppActionRequest,
        result: AppActionResult,
        terminal_outcome: str,
        handler_service: Any,
    ) -> dict[str, object]:
        # The failure record is written after something already went wrong,
        # possibly while reading this same decision data; it is kept without
        # the decision fields rather than lost.
        try:
            return self._decision_audit_metadata(
                request,
                result,
                terminal_outcome,
                handler_service=handler_service,
            )
        except Exception:
            return {}

    # --- execute and the steps it is built from ---------------------------

    @staticmethod
    def _service_of(handler: Any) -> Any:
        return getattr(handler, "service", None) if handler else None

    def _ambient_service(self, handler: Any) -> Any:
        """The service that supplies the mutation lock, ambient request id and principal.

        It is the request's own handler's service, or, when that handler has
        none (or there is no handler), the first registered handler's service,
        so an unknown or unhandled request still serializes with mutations.
        """
        service = self._service_of(handler)
        if service is None:
            for h in self._handlers.values():
                service = self._service_of(h)
                if service is not None:
                    break
        return service

    @staticmethod
    def _tracks_provenance(action_id: str, is_known_action: bool) -> bool:
        return is_known_action and (
            action_id in _PROVENANCE_TRACKED_ACTIONS or action_id.startswith(_PROVENANCE_TRACKED_PREFIXES)
        )

    @staticmethod
    def _durable_payload(metadata: dict[str, Any] | None, provenance_type: str, tracked: bool) -> dict[str, Any]:
        """The durable sink's copy of an event: tracked actions carry a provenance type."""
        if tracked:
            return {**(metadata or {}), "provenance_type": provenance_type}
        return metadata or {}

    @staticmethod
    def _payload_redaction(redactions: list[dict[str, object]]) -> dict[str, object]:
        return {
            "redacted_field_count": len(redactions),
            "redacted_fields": redactions,
        }

    @staticmethod
    def _strip_engine_owned_metadata(sanitized_payload: Any) -> None:
        """Drop metadata fields only the engine may set from a request's audited payload."""
        if isinstance(sanitized_payload, dict) and isinstance(sanitized_payload.get("metadata"), dict):
            sanitized_payload["metadata"] = {
                k: v for k, v in sanitized_payload["metadata"].items() if k not in _ENGINE_OWNED_METADATA_FIELDS
            }

    def _record_gate_event(
        self,
        ctx: _RequestAuditContext,
        *,
        event_name: str,
        status: str,
        reason: str,
        provenance_type: str,
        error: str | None,
    ) -> None:
        """Record a request the executor stopped before its handler, in both sinks."""
        request = ctx.request
        output_fingerprint = self._payload_fingerprint({})
        error_redaction = self._error_redaction_summary(error)
        evt = self._audit.record(
            name=event_name,
            metadata={
                "request_id": request.request_id,
                "status": status,
                "source": request.source,
                "action_id": ctx.action_id_metadata,
                "action_fingerprint": ctx.action_fp,
                "payload": ctx.sanitized_payload,
                "input_fingerprint": ctx.input_fingerprint,
                "output_fingerprint": output_fingerprint,
                "execution_fingerprint": self._execution_fingerprint(
                    request=request,
                    status=status,
                    input_fingerprint=ctx.input_fingerprint,
                    output_fingerprint=output_fingerprint,
                    error_fingerprint=error_redaction["error_fingerprint"],
                ),
                "payload_redaction": self._payload_redaction(ctx.payload_redactions),
                "error_redaction": error_redaction,
                "reason": reason,
            }
        )
        if self._project_db is not None:
            self._project_db.log_audit_event(
                event_id=evt.event_id,
                event_type=event_name,
                payload=self._durable_payload(
                    evt.metadata,
                    provenance_type,
                    self._tracks_provenance(request.action_id, ctx.is_known_action),
                ),
            )

    def _reject_action_payload(
        self, ctx: _RequestAuditContext, payload_error: TypeError | ValueError | None
    ) -> AppActionResult:
        error = str(payload_error) if payload_error is not None else "Action payload contains undeclared fields"
        action_id = ctx.request.action_id if ctx.is_known_action else "unknown"
        self._record_gate_event(
            ctx,
            event_name=f"action.failed.{action_id}",
            status="failed",
            reason="action_payload_invalid",
            provenance_type="validation_failure",
            error=error,
        )
        return AppActionResult._failed(error, cause=payload_error)

    def _record_request_event(
        self,
        ctx: _RequestAuditContext,
        *,
        event_name: str,
        confirmation_audit_metadata: dict[str, Any],
    ) -> None:
        request = ctx.request
        evt = self._audit.record(
            name=event_name,
            metadata={
                "request_id": request.request_id,
                "source": request.source,
                **confirmation_audit_metadata,
                "action_id": ctx.action_id_metadata,
                "action_fingerprint": ctx.action_fp,
                "payload": ctx.sanitized_payload,
                "input_fingerprint": ctx.input_fingerprint,
                "payload_redaction": self._payload_redaction(ctx.payload_redactions),
            }
        )
        if self._project_db is not None:
            self._project_db.log_audit_event(
                event_id=evt.event_id,
                event_type=event_name,
                payload=self._durable_payload(
                    evt.metadata,
                    "input_assembly",
                    self._tracks_provenance(request.action_id, ctx.is_known_action),
                ),
            )

    def _reserve_response_audit(self, ctx: _RequestAuditContext, *, event_name: str) -> str:
        """Reserve a mutating action's response audit before its handler runs."""
        request = ctx.request
        reservation_metadata = {
            "request_id": request.request_id,
            "status": "audit_reserved",
            "source": request.source,
            "action_id": ctx.action_id_metadata,
            "action_fingerprint": ctx.action_fp,
            "input_fingerprint": ctx.input_fingerprint,
            "output_fingerprint": self._payload_fingerprint({}),
            "execution_fingerprint": self._execution_fingerprint(
                request=request,
                status="audit_reserved",
                input_fingerprint=ctx.input_fingerprint,
                output_fingerprint=self._payload_fingerprint({}),
                error_fingerprint=self._error_redaction_summary(None)["error_fingerprint"],
            ),
            "payload_redaction": self._payload_redaction(ctx.payload_redactions),
            "reason": "Mutating action response audit reserved before handler execution",
        }
        evt_res = self._audit.record(
            name=event_name,
            metadata=reservation_metadata,
        )
        self._project_db.log_audit_event(
            event_id=evt_res.event_id,
            event_type=event_name,
            payload=reservation_metadata,
        )
        return evt_res.event_id

    def _resolve_confirmation(
        self,
        request: AppActionRequest,
        meta: Any,
        *,
        requires_confirmation: bool,
        is_model_source: bool,
    ) -> bool:
        """Whether the request counts as confirmed.

        An explicit request.confirmed wins. A model or provider source cannot
        confirm itself through its payload or metadata.
        """
        if request.action_id == "review_generated_a2ui_promotion":
            return request.confirmed is True
        if request.confirmed is not None:
            return request.confirmed
        default_confirm = not requires_confirmation
        if is_model_source:
            return default_confirm
        for container in (request.payload, meta if isinstance(meta, dict) else {}):
            for key in ("confirm", "confirmed"):
                if key in container and isinstance(container[key], bool):
                    return container[key]
        return default_confirm

    def _response_output(
        self,
        request: AppActionRequest,
        result: AppActionResult,
    ) -> tuple[Any, list[dict[str, object]], Any, dict[str, object]]:
        """The response event's data, redactions, message and failed-result summary."""
        if result.status == "failed":
            output_redactions: list[dict[str, object]] = [
                {
                    "path": "message",
                    "value_fingerprint": self._payload_fingerprint(result.message),
                },
                {
                    "path": "data",
                    "value_fingerprint": self._payload_fingerprint(result.data),
                },
            ]
            return {}, output_redactions, "Action failed", self._failed_result_redaction_summary(result)
        audit_data = result.data
        if request.action_id == "capture_generated_a2ui_surface":
            # The validated card stays private to the caller.
            audit_data = {key: result.data[key] for key in ("candidate_id", "mutated") if key in result.data}
        elif request.action_id == "validate_a2ui_candidates":
            audit_data = {key: result.data[key] for key in ("candidate_count", "mutated") if key in result.data}
        elif request.action_id in GENERATED_SURFACE_LIFECYCLE_ACTION_IDS:
            audit_data = _candidate_audit_reference(result.data.get("candidate_id"))
        elif request.action_id in PROVENANCE_RECORD_ACTION_IDS:
            audit_data = {"mutated": result.data.get("mutated") is True}
        sanitized_data, output_redactions = self._sanitize_with_redactions(audit_data)
        if request.action_id in PATCH_DECISION_ACTIONS:
            sanitized_data, decision_reason_redactions = redact_decision_reason_fields(sanitized_data)
            output_redactions.extend(decision_reason_redactions)
        sanitized_message, message_redactions = self._sanitize_with_redactions(
            result.message,
            key_context="message",
            path=("message",),
        )
        output_redactions.extend(message_redactions)
        return sanitized_data, output_redactions, sanitized_message, {
            "redacted_failed_result": False,
            "message_fingerprint": None,
            "data_fingerprint": None,
        }

    @staticmethod
    def _terminal_outcome(request: AppActionRequest, result: AppActionResult) -> str | None:
        if (
            isinstance(result.data, dict) and result.data.get("terminal_outcome") == "rollback_failed"
        ) or (result.error and "Mutation rollback failed:" in str(result.error)):
            return "rollback_failed"
        patch_action = _PATCH_DECISION_ACTIONS.get(request.action_id)
        if patch_action is None:
            return None
        if result.status == "failed":
            return "not_applied"
        if result.status != "completed":
            return None
        decision_val = None
        if isinstance(result.data, dict):
            res_obj = result.data.get("resolution")
            if res_obj is not None:
                decision_val = getattr(res_obj, "decision", None)
                if decision_val is None and isinstance(res_obj, dict):
                    decision_val = res_obj.get("decision")
        if decision_val in ("applied", "accepted") or patch_action.fixed_decision == "accepted":
            return "applied"
        if decision_val == "rejected" or patch_action.fixed_decision == "rejected":
            return "rejected"
        if decision_val is not None:
            return str(decision_val)
        return None

    def _record_response_audit_failure(
        self,
        *,
        request: AppActionRequest,
        result: AppActionResult,
        handler_service: Any,
        audit_err: BaseException,
        rollback_err: BaseException | None,
    ) -> int:
        """Record that the response audit failed and what became of the mutation.

        The record goes to the handler service's audit path when it has one,
        otherwise to both of the executor's sinks, sanitized for each. Returns
        how many sinks took it.
        """
        if rollback_err is not None:
            terminal_outcome = "rollback_failed"
            event_name = self._action_rollback_failure_event_name(request.action_id)
        else:
            terminal_outcome = "not_applied" if request.action_id in PATCH_DECISION_ACTIONS else "failed"
            event_name = self._action_failure_event_name(request.action_id)
        payload: dict[str, Any] = {
            "request_id": request.request_id,
            "action_id": request.action_id,
            "error": format_redacted_error(audit_err, default_type="AuditError"),
            "error_fingerprint": hashlib.sha256(str(audit_err).encode("utf-8", errors="replace")).hexdigest()[:16],
        }
        if rollback_err is not None:
            payload["rollback_error"] = format_redacted_error(rollback_err, default_type="RollbackError")
            payload["rollback_error_fingerprint"] = hashlib.sha256(
                str(rollback_err).encode("utf-8", errors="replace")
            ).hexdigest()[:16]
        payload["terminal_outcome"] = terminal_outcome
        payload["provenance_type"] = self._provenance_type_for_action(request.action_id)
        if request.action_id in PATCH_DECISION_ACTIONS:
            payload.update(self._failure_decision_metadata(request, result, terminal_outcome, handler_service))

        shared_event_id = str(uuid.uuid4())
        sinks_succeeded = 0
        owner = self._registered_service_owner(handler_service)
        record_terminal: _TerminalFailureAuditWriter | None
        if owner is not None:
            record_terminal = owner.record_terminal_failure
        else:
            hooks = HandlerServiceHooks(handler_service)
            record_terminal = hooks.record_audit_event if hooks.records_audit_events else None
        if record_terminal is not None:
            try:
                record_terminal(event_name, payload, event_id=shared_event_id)
                sinks_succeeded += 1
            except Exception:
                pass
        if sinks_succeeded == 0:
            clean_payload = self._sanitize(payload)
            try:
                self._audit.record(name=event_name, event_id=shared_event_id, metadata=clean_payload)
                sinks_succeeded += 1
            except Exception:
                pass
            if self._project_db is not None:
                try:
                    self._project_db.log_audit_event(
                        event_id=shared_event_id,
                        event_type=event_name,
                        payload=clean_payload,
                    )
                    sinks_succeeded += 1
                except Exception:
                    pass
        return sinks_succeeded

    def _release_request_checkpoints(self, handler_service: Any, request_id: str) -> None:
        """Release a completed request's checkpoints, unless it runs nested in another action."""
        owner = self._registered_service_owner(handler_service)
        if owner is not None:
            trace_depth = owner.action_trace_depth()
        else:
            hooks = HandlerServiceHooks(handler_service)
            if not hooks.tracks_checkpoints:
                return
            trace_depth = hooks.action_trace_depth()
        if trace_depth <= 1 and current_executor_depth() <= 1:
            for checkpoint in self._active_request_checkpoints(handler_service, request_id):
                checkpoint.release()

    def execute(self, request: AppActionRequest) -> AppActionResult:
        handler = self._handlers.get(request.action_id)
        ambient_service = self._ambient_service(handler)
        ambient_owner = self._registered_service_owner(ambient_service)
        ambient = HandlerServiceHooks(ambient_service)
        with (
            ambient_owner.mutation_lock() if ambient_owner is not None else ambient.mutation_lock(),
            contextlib.ExitStack() as store_scope,
            contextlib.ExitStack() as publication_scope,
            contextlib.ExitStack() as trace_scope,
        ):
            project_db = self._project_db
            if ambient_owner is not None and (
                not ambient_owner.is_current_executor(self) or project_db is None or not ambient_owner.owns_project_db(project_db)
            ):
                return AppActionResult(status="refused", message="The action's project opening is no longer current.")

            # Take the store lock after the service lock so another service cannot change
            # the same record before its audit disposition.
            if request.action_id in PROVENANCE_RECORD_ACTION_IDS and project_db is not None:
                store_scope.enter_context(self._action_audit_publication())

            application_autosave = False
            if isinstance(request, _ApplicationAutosaveRequest):
                autosave_service = self._service_of(handler)
                autosave_owner = self._registered_service_owner(autosave_service)
                autosave_authority = autosave_owner if autosave_owner is not None else HandlerServiceHooks(autosave_service)
                application_autosave = autosave_authority.matches_application_autosave(request) is True
            ambient_req_id = ambient_owner.ambient_request_id() if ambient_owner is not None else ambient.ambient_request_id()
            effective_request_id = ambient_req_id if ambient_req_id is not None else request.request_id
            clean_req_id = sanitize_untrusted_identifier(effective_request_id, prefix="req") or str(uuid.uuid4())
            request = replace(request, request_id=clean_req_id)

            # A provider's own envelope never reaches the gate, the handler or
            # the audit; the audit records only where one was removed.
            action_payload, provider_envelope_paths = _without_provider_envelopes(request.payload)
            if provider_envelope_paths:
                request = replace(request, payload=action_payload)

            is_model_source = is_model_or_provider_source(request.source)
            declared_fields = _DECLARED_ACTION_FIELDS.get(request.action_id)
            if declared_fields is not None:
                if request.action_id == "review_generated_a2ui_promotion" and request.confirmed is not True:
                    # Only request.confirmed can pass the review's confirmation gate.
                    declared_fields |= _ACTION_CONFIRMATION_FIELDS
                elif (
                    request.action_id not in PROVENANCE_RECORD_ACTION_IDS
                    and request.action_id not in GENERATED_SURFACE_LIFECYCLE_ACTION_IDS
                    and request.action_id != "validate_a2ui_candidates"
                ):
                    declared_fields = declared_fields | _ACTION_CONFIRMATION_FIELDS if is_model_source else None
            invalid_action_payload = declared_fields is not None and not request.payload.keys() <= declared_fields
            payload_error: TypeError | ValueError | None = None
            post_confirmation_payload_error: TypeError | ValueError | None = None
            invalid_patch_confirmation = False
            if (
                not invalid_action_payload
                and is_model_source
                and request.action_id in _DOCUMENT_METADATA_OPERATIONS
            ):
                operation = _DOCUMENT_METADATA_OPERATIONS[request.action_id]
                metadata_fields = _DOCUMENT_CALLER_METADATA_TYPES
                if request.action_id == "save_to_project":
                    metadata_fields = _SAVE_TO_PROJECT_CALLER_METADATA_TYPES
                    for field in ("category", "title", "relative_path"):
                        value = request.payload.get(field)
                        if value is not None and not isinstance(value, str):
                            payload_error = TypeError(f"{field} must be a string")
                            break
                elif request.action_id == "save_document":
                    for field in ("content", "document_id"):
                        if not isinstance(request.payload.get(field), (str, type(None))):
                            payload_error = TypeError(f"{field} must be a string or None")
                            break
                elif request.action_id == "create_document":
                    for field in ("category", "title", "content", "document_type"):
                        if not isinstance(request.payload.get(field), str):
                            payload_error = TypeError(f"{field} must be a string")
                            break
                    if payload_error is None:
                        for field in ("relative_path", "model_run_id"):
                            value = request.payload.get(field)
                            if value is not None and not isinstance(value, str):
                                payload_error = TypeError(f"{field} must be a string")
                                break
                else:
                    for field in _DOCUMENT_LIFECYCLE_TEXT_FIELDS.get(request.action_id, ()):
                        if field not in request.payload:
                            if field != "display_label" and post_confirmation_payload_error is None:
                                post_confirmation_payload_error = TypeError(f"{field} must be a string")
                            continue
                        value = request.payload[field]
                        if field == "display_label" and value is None:
                            continue
                        if not isinstance(value, str):
                            payload_error = TypeError(f"{field} must be a string")
                            break
                if payload_error is None:
                    try:
                        caller_metadata = _document_caller_metadata(
                            request.payload.get("metadata"), operation=operation, fields=metadata_fields,
                        )
                    except (TypeError, ValueError) as exc:
                        payload_error = exc
                    else:
                        if request.action_id == "save_to_project":
                            try:
                                _require_text_argument(request.payload.get("card_id"), "card_id")
                            except (TypeError, ValueError) as exc:
                                post_confirmation_payload_error = exc
                        if caller_metadata is not None:
                            request = replace(request, payload={**request.payload, "metadata": caller_metadata})
                            # Declared metadata values are scalars. Deeper paths
                            # could only come from discarded engine-owned fields.
                            provider_envelope_paths = [
                                path for path in provider_envelope_paths
                                if not path.startswith("metadata.")
                                or _is_provider_envelope_key(path.removeprefix("metadata."))
                            ]
            elif (
                not invalid_action_payload
                and is_model_source
                and request.action_id == "capture_generated_a2ui_surface"
            ):
                if not isinstance(request.payload.get("card"), WorkflowCard):
                    payload_error = TypeError("Generated surface capture requires an engine workflow card")
                elif type(request.payload.get("surface_origin")) is not str:
                    payload_error = TypeError("surface_origin must be a string")
                elif type(request.payload.get("review_version")) is not int:
                    payload_error = TypeError("review_version must be an integer")
            elif (
                not invalid_action_payload
                and is_model_source
                and request.action_id == "save_session_snapshot"
                and "session_id" in request.payload
                and not isinstance(request.payload["session_id"], str)
            ):
                payload_error = TypeError("session_id must be a string")
            elif (
                not invalid_action_payload
                and is_model_source
                and request.action_id in {"add_basket_item", "remove_basket_item"}
            ):
                try:
                    item_id = request.payload.get("item_id")
                    if request.action_id == "add_basket_item":
                        _validate_basket_item_arguments(
                            item_id,
                            request.payload.get("item_type", "excerpt"),
                            request.payload.get("label"),
                            request.payload.get("payload"),
                        )
                    else:
                        _require_text_argument(item_id, "item_id")
                except (TypeError, ValueError) as exc:
                    post_confirmation_payload_error = exc
            elif (
                not invalid_action_payload
                and is_model_source
                and (request.action_id in {"merge_document", "preview_patch"} or request.action_id in PATCH_DECISION_ACTIONS)
            ):
                metadata = request.payload.get("metadata")
                try:
                    if request.action_id == "merge_document":
                        # Keep the original claims for the handler's producing-run verification.
                        _document_caller_metadata(metadata, operation="merge")
                    else:
                        for field in ("patch_id", "decision", "session_id"):
                            if field in request.payload and not isinstance(request.payload[field], str):
                                raise TypeError(f"{field} must be a string")
                        if request.action_id in PATCH_DECISION_ACTIONS:
                            if not isinstance(request.payload.get("reason"), (str, type(None))):
                                raise TypeError("reason must be a string")
                            _patch_decision_metadata(metadata)
                except (TypeError, ValueError) as exc:
                    payload_error = exc
                    if request.action_id != "merge_document":
                        # Keep invalid confirmation in the existing confirmation gate.
                        # The failed input contract still keeps its payload out of audit.
                        invalid_patch_confirmation = self._confirmation_type_error(
                            payload=request.payload, metadata=metadata,
                            request_confirmed=request.confirmed, is_model_source=True,
                        ) is not None
                else:
                    if request.action_id == "merge_document":
                        try:
                            _validate_merge_request_arguments(request.payload)
                        except TypeError as exc:
                            post_confirmation_payload_error = exc
                    elif (
                        request.action_id in {"resolve_patch", "resolve_patch_and_save_session"}
                        and "decision" in request.payload
                        and request.payload["decision"] not in get_args(PatchDecision)
                    ):
                        post_confirmation_payload_error = ValueError("patch decision must be accepted or rejected")
                    elif "patch_id" not in request.payload:
                        post_confirmation_payload_error = TypeError("patch_id must be a string")
                    elif (
                        request.action_id in {"resolve_patch", "resolve_patch_and_save_session"}
                        and "decision" not in request.payload
                    ):
                        post_confirmation_payload_error = TypeError("decision must be a string")
            elif (
                not invalid_action_payload
                and is_model_source
                and (
                    request.action_id == "register_draft_proposal"
                    or (request.action_id == "revise_selection" and request.payload.get("generation") is not None)
                )
            ):
                generation = request.payload.get("generation")
                if generation is not None and type(generation) is not dict:
                    payload_error = TypeError("generation must be a plain dictionary")
                elif generation is not None and not isinstance(generation.get("instruction_text"), (str, type(None))):
                    payload_error = TypeError("generation instruction_text must be a string")
                elif generation is not None and not isinstance(generation.get("producing_model_id"), (str, type(None))):
                    payload_error = TypeError("generation producing_model_id must be a string")
                else:
                    instruction_fields = (
                        ("instruction",)
                        if request.action_id == "register_draft_proposal"
                        else _CALLER_INSTRUCTION_TEXT_KEYS
                    )
                    for field in instruction_fields:
                        if not isinstance(request.payload.get(field), (str, type(None))):
                            payload_error = TypeError(f"{field} must be a string")
                            break
                    if payload_error is None and generation is not None:
                        # Keep the existing instruction and producer refusal priority.
                        for field in _DRAFT_GENERATION_TEXT_KEYS:
                            if not isinstance(generation.get(field), (str, type(None))):
                                payload_error = TypeError(f"generation {field} must be a string")
                                break
                        if payload_error is None and any(field not in _DRAFT_GENERATION_TEXT_KEYS for field in generation):
                            payload_error = TypeError("generation contains undeclared fields")
                    proposed_text_default = None if request.action_id == "register_draft_proposal" else ""
                    if payload_error is None and not isinstance(request.payload.get("proposed_text", proposed_text_default), str):
                        payload_error = TypeError("proposed_text must be a string")
                    if payload_error is None and request.action_id == "register_draft_proposal":
                        for field in ("patch_id", "document_id", "original_text"):
                            if not isinstance(request.payload.get(field), str):
                                payload_error = TypeError(f"{field} must be a string")
                                break
                        if payload_error is None and not _is_patch_proposal_range(request.payload.get("target_range")):
                            payload_error = TypeError("target_range must be a pair of integers")
                    if payload_error is None:
                        try:
                            _draft_registration_metadata(
                                request.payload.get("metadata"),
                                generated_revision=(
                                    request.action_id == "revise_selection"
                                    or isinstance(request, _GeneratedRevisionRegistrationRequest)
                                ),
                            )
                        except (TypeError, ValueError) as exc:
                            payload_error = exc
            elif (
                not invalid_action_payload
                and is_model_source
                and (
                    request.action_id in {"plan_from_basket", "draft_from_basket", "revise_from_basket"}
                    # Existing generated output is handled by the registered
                    # proposal continuation and uses its own metadata contract.
                    or (request.action_id == "revise_selection" and request.payload.get("generation") is None)
                )
            ):
                operation = request.action_id.removesuffix("_from_basket")
                for key in _CALLER_INSTRUCTION_TEXT_KEYS:
                    if not isinstance(request.payload.get(key), (str, type(None))):
                        payload_error = TypeError(f"{key} must be a string")
                        break
                metadata = request.payload.get("metadata")
                if payload_error is None and metadata is not None:
                    if not isinstance(metadata, dict):
                        payload_error = TypeError(f"{operation} metadata must be a dictionary or None")
                    elif any(not isinstance(metadata.get(key), (str, type(None))) for key in _CALLER_INSTRUCTION_TEXT_KEYS):
                        payload_error = TypeError(f"{operation} metadata instruction and prompt must be strings")
                    elif not metadata.keys() <= _WORKFLOW_CALLER_METADATA_KEYS:
                        payload_error = TypeError(f"{operation} metadata contains undeclared fields")
                    else:
                        for field in _WORKFLOW_TEXT_REFERENCE_KEYS:
                            if not isinstance(metadata.get(field), (str, type(None))):
                                payload_error = TypeError(f"{operation} metadata {field} must be a string")
                                break
                        if payload_error is None:
                            for field in _WORKFLOW_MESSAGE_VERSION_KEYS:
                                value = metadata.get(field)
                                if value is not None and not isinstance(value, str) and type(value) is not int:
                                    payload_error = TypeError(f"{operation} metadata {field} must be a string or integer")
                                    break
                if (
                    payload_error is None
                    and request.action_id in {"revise_selection", "revise_from_basket"}
                    and not isinstance(request.payload.get("proposed_text", ""), str)
                ):
                    payload_error = TypeError("proposed_text must be a string")
            if (
                not invalid_action_payload and payload_error is None
                and is_model_source and request.action_id == "revise_selection"
            ):
                document_id = request.payload.get("document_id")
                target_range = request.payload.get("target_range")
                if document_id is not None and not isinstance(document_id, str):
                    payload_error = TypeError("document_id must be a string")
                elif target_range is not None and not _is_revision_target_range(target_range):
                    payload_error = TypeError("target_range must contain two integers")
            if (
                not invalid_action_payload
                and payload_error is None
                and is_model_source
                and request.action_id in {"draft_from_basket", "revise_selection", "revise_from_basket"}
                and not isinstance(request.payload.get("initiator"), (str, type(None)))
            ):
                payload_error = TypeError("initiator must be a string or None")
            if invalid_action_payload or payload_error is not None or post_confirmation_payload_error is not None:
                # A rejected request can carry private data in field names and
                # in paths to removed provider envelopes.
                sanitized_payload, payload_redactions = {}, []
            else:
                sanitized_payload, payload_redactions = self._sanitize_with_redactions(request.for_audit().payload)
                payload_redactions.extend(
                    {"path": removed_path, "redacted": True} for removed_path in provider_envelope_paths
                )
            self._strip_engine_owned_metadata(sanitized_payload)
            if request.action_id in PATCH_DECISION_ACTIONS:
                sanitized_payload, decision_reason_redactions = redact_decision_reason_fields(sanitized_payload)
                payload_redactions.extend(decision_reason_redactions)
            input_fingerprint = self._payload_fingerprint(sanitized_payload)

            # Signed document changes and workflow requester evidence use the active principal.
            if (
                request.principal is None
                or request.action_id in {"merge_document", "save_document"}
                or request.action_id in _AUTHENTICATED_WORKFLOW_REQUEST_ACTION_IDS
                or request.action_id in PATCH_DECISION_ACTIONS
            ):
                ambient_principal = ambient_owner.execution_principal() if ambient_owner is not None else ambient.execution_principal()
                if ambient_principal:
                    authoritative_principal = ambient_principal
                elif self._execution_principal is not None:
                    authoritative_principal = self._execution_principal
                else:
                    authoritative_principal = "user"
                request = replace(request, principal=authoritative_principal)
            else:
                request = replace(
                    request,
                    principal=sanitize_untrusted_identifier(request.principal, prefix="principal") or "user",
                )

            # Classify action as registered or unknown before any audit emission
            action_fp = hashlib.sha256(str(request.action_id).encode("utf-8", errors="replace")).hexdigest()[:16]
            if not self._extra_registrable_action_ids:
                is_known_action = (
                    _is_safe_canonical_event_action_id(request.action_id)
                    and request.action_id in _PRODUCTION_EXECUTABLE_ACTION_IDS
                )
            else:
                is_known_action = (
                    _is_safe_action_syntax(request.action_id)
                    and (
                        request.action_id in _PRODUCTION_EXECUTABLE_ACTION_IDS
                        or request.action_id in self._extra_registrable_action_ids
                    )
                )
            canonical_action_id = request.action_id if is_known_action else "unknown"
            request_event_name = f"action.request.{canonical_action_id}"
            response_event_name = f"action.response.{canonical_action_id}"
            ctx = _RequestAuditContext(
                request=request,
                action_id_metadata=canonical_action_id if is_known_action else f"action_fp_{action_fp}",
                action_fp=action_fp,
                sanitized_payload=sanitized_payload,
                input_fingerprint=input_fingerprint,
                payload_redactions=payload_redactions,
                is_known_action=is_known_action,
            )

            if invalid_action_payload or (payload_error is not None and not invalid_patch_confirmation):
                return self._reject_action_payload(ctx, payload_error)

            # 1. Policy Gate / Confidentiality Guardrails Check
            policy_sensitive = (
                is_policy_sensitive_action(request.action_id)
                or request.action_id in _POLICY_SENSITIVE_WORKFLOW_ACTIONS
            )
            policy_gate = self._policy_gate
            refusal_error = None
            if policy_gate is None:
                if self._require_policy_gate and policy_sensitive:
                    refusal_error = "This action requires a policy gate."
            elif not policy_gate.allow_action(
                request.action_id,
                request.payload,
                policy_sensitive=policy_sensitive,
            ):
                refusal_error = "Policy violation: localhost LLM endpoint or local OCR required for confidential profiles"
            if refusal_error is not None:
                self._record_gate_event(
                    ctx,
                    event_name=f"action.refused.{canonical_action_id}",
                    status="refused",
                    reason="policy_refusal",
                    provenance_type="policy_refusal",
                    error=refusal_error,
                )
                return AppActionResult(
                    status="refused",
                    message=f"Action refused by policy gate: {canonical_action_id}" if is_known_action else f"Action refused by policy gate: [action_fp:{action_fp}]",
                    error=refusal_error,
                )

            # 2. Confirmation
            requires_confirmation = not application_autosave and self._requires_confirmation(
                request.action_id, request.payload, is_model_source=is_model_source
            )
            source_omitted = (
                _requires_named_confirmation_source(request.action_id, request.payload)
                and request.source == _DefaultRequestSource.OMITTED.value
            )
            meta = request.payload.get("metadata")
            if isinstance(meta, str) and meta.strip().startswith("{") and meta.strip().endswith("}"):
                try:
                    meta = json.loads(meta)
                except Exception:
                    pass

            confirmation_error = self._confirmation_type_error(
                payload=request.payload,
                metadata=meta,
                request_confirmed=request.confirmed,
                is_model_source=is_model_source and not source_omitted,
            )
            if isinstance(request, _ApplicationAutosaveRequest) and not application_autosave:
                confirmation_error = "Application autosave requires the active authored editor buffer"
            if confirmation_error is not None:
                self._record_gate_event(
                    ctx,
                    event_name=f"action.failed.{canonical_action_id}",
                    status="failed",
                    reason="confirmation_invalid",
                    provenance_type="validation_failure",
                    error=confirmation_error,
                )
                return AppActionResult(
                    status="failed",
                    message=f"Action failed confirmation validation: {canonical_action_id}" if is_known_action else f"Action failed confirmation validation: [action_fp:{action_fp}]",
                    error=confirmation_error,
                )

            confirmed = not source_omitted and self._resolve_confirmation(
                request,
                meta,
                requires_confirmation=requires_confirmation,
                is_model_source=is_model_source,
            )
            if requires_confirmation and not confirmed:
                self._record_gate_event(
                    ctx,
                    event_name=f"action.unconfirmed.{canonical_action_id}",
                    status="pending_confirmation",
                    reason="confirmation_pending",
                    provenance_type="pending_confirmation",
                    error=None,
                )
                return AppActionResult(
                    status="pending_confirmation",
                    message=f"Action pending user confirmation: {canonical_action_id}" if is_known_action else f"Action pending user confirmation: [fingerprint:{action_fp}]",
                )

            # These malformed requests retain the normal consent response.
            if post_confirmation_payload_error is not None:
                return self._reject_action_payload(ctx, post_confirmation_payload_error)

            # 3. Pre-execution Audit (Provenance)
            confirmation_audit_metadata: dict[str, Any] = {}
            if requires_confirmation:
                confirmation_audit_metadata["confirmed"] = confirmed
                confirmation_source = sanitized_payload.get("confirmation_source")
                if is_trusted_confirmation_source(confirmation_source):
                    confirmation_audit_metadata["confirmation_source"] = confirmation_source
            self._record_request_event(
                ctx,
                event_name=request_event_name,
                confirmation_audit_metadata=confirmation_audit_metadata,
            )

            response_event_id = str(uuid.uuid4())
            reservation_event_id: str | None = None
            if self._project_db is not None and is_known_action and self._is_mutating_action(request.action_id):
                reservation_event_id = self._reserve_response_audit(
                    ctx, event_name=f"action.audit_reserved.{canonical_action_id}"
                )

            # Only the request's own handler's service runs the request
            # context, the action trace and the checkpoints; the ambient
            # service above only lent its lock, request id and principal.
            handler = handler if is_known_action else None
            handler_service = self._service_of(handler)
            hooks = HandlerServiceHooks(handler_service)
            service_owner = self._registered_service_owner(handler_service)
            readiness = service_owner if service_owner is not None else hooks
            deferred_write: contextlib.ExitStack | None = None
            basket_write_pending = False
            background_patch_id = None
            deferred_save = deferred_patch = deferred_confirmed_mutation = reviewed_notebook = False
            may_defer_mutation = (
                current_executor_depth() == 0
                and reservation_event_id is not None
                and self._project_db is not None
            )
            may_defer_confirmed = may_defer_mutation and requires_confirmation and confirmed
            if may_defer_confirmed and request.action_id == "create_document":
                opt_in = getattr(handler, "_accepts_reviewed_notebook_publication", None)
                reviewed_notebook = callable(opt_in) and opt_in(request, self._project_db) is True
            if may_defer_confirmed and not is_model_source:
                patch_id = request.payload.get("patch_id")
                channel = request.payload.get("confirmation_source")
                if channel is None:
                    channel = request.source
                if (
                    request.confirmed is True and isinstance(patch_id, str)
                    and request.payload.get("persist") is True
                    and request.source.strip().lower() != "cli"
                    and isinstance(channel, str) and is_trusted_confirmation_source(channel)
                    and channel.strip().lower() != "cli"
                    and (request.action_id == "apply_patch" or (
                        request.action_id == "resolve_patch" and request.payload.get("decision") == "accepted"
                    ))
                ):
                    if readiness.has_saved_target_patch_preview(
                        patch_id, self._project_db, allow_foreground=_is_confirmed_interactive_patch_apply(request),
                    ) is True:
                        background_patch_id = patch_id
                    else:
                        deferred_patch = readiness.has_deferred_acceptance_for_patch(patch_id, self._project_db) is True
                deferred_save = (
                    request.action_id == "save_document"
                    and request.payload.get("cli_document_selector") is None
                    and readiness.has_stored_deferred_acceptance(self._project_db) is True
                )
                deferred_confirmed_mutation = (
                    request.action_id == "merge_document"
                    and readiness.owns_project_db(self._project_db)
                )
            # Synchronous Basket and session writes need the same project lock
            # through terminal audit or compensation.
            lock_synchronous_mutation = (
                may_defer_mutation
                and request.action_id in {
                    "add_basket_item", "remove_basket_item", "clear_basket", "save_session_snapshot",
                }
                and readiness.owns_project_db(self._project_db)
                and callable(getattr(self._project_db, "current_transaction_mode", None))
                and callable(getattr(self, "_action_audit_publication", None))
            )
            # Keep the synchronous publication boundary for system removal
            # and for a degraded Basket refusal that must retain its diagnostic.
            deferred_basket_mutation = (
                lock_synchronous_mutation
                and (
                    (
                        request.action_id in {"remove_basket_item", "clear_basket"}
                        and request.source.strip().lower() in {"button", "palette", "shortcut"}
                    )
                    or (request.action_id == "add_basket_item" and may_defer_confirmed and not is_model_source)
                )
                and readiness.basket_publication_can_defer()
                and callable(getattr(self._project_db, "document_write_transaction", None))
            )
            defer_mutation = (
                background_patch_id is not None
                or deferred_save
                or deferred_patch
                or deferred_confirmed_mutation
                or reviewed_notebook
                or deferred_basket_mutation
            )
            if (
                self._project_db is not None
                and (defer_mutation or lock_synchronous_mutation)
                and self._project_db.current_transaction_mode() is None
            ):
                # Keep the request and reservation durable. Hold the store lock
                # through publication or rollback, after the service lock.
                publication_scope.enter_context(self._action_audit_publication())
                if defer_mutation:
                    deferred_write = publication_scope.enter_context(contextlib.ExitStack())
            else:
                background_patch_id = None
                reviewed_notebook = False
            depth_token = _executor_depth_var.set(current_executor_depth() + 1)
            try:
                request_context = service_owner.request_context if service_owner is not None else hooks.request_context
                action_trace_context = service_owner.action_trace_context if service_owner is not None else hooks.action_trace_context
                req_ctx = request_context(request.request_id)
                principal_context = service_owner.principal_context if service_owner is not None else hooks.principal_context
                princ_ctx = principal_context(request.principal)
                trace_scope.enter_context(action_trace_context(request))
                with req_ctx, princ_ctx:
                    if not handler:
                        msg = (
                            f"No handler registered for action: {request.action_id}"
                            if is_known_action
                            else f"No handler registered for unknown action [action_fp:{action_fp}]"
                        )
                        result = AppActionResult(
                            status="failed",
                            message=msg,
                        )
                    else:
                        try:
                            if deferred_write is not None:
                                deferred_write.enter_context(self._project_db.document_write_transaction())
                                basket_write_pending = (
                                    deferred_basket_mutation and self._project_db.current_transaction_mode() == "write"
                                )
                            # A handler sees confirmed=True only for a request the
                            # confirmation rule held and the caller confirmed. For
                            # an action the rule does not cover, the field stays
                            # what the caller sent, so it never reads as a
                            # confirmation nobody gave.
                            exec_request = (
                                replace(request, confirmed=confirmed)
                                if requires_confirmation and request.confirmed is None and confirmed is not None
                                else request
                            )
                            publication = None
                            if background_patch_id is not None:
                                publication = _BackgroundPatchPublication(
                                    exec_request, self._project_db, self._project_db.get_project_id(), background_patch_id,
                                )
                            archive_publication = (
                                _ReviewedNotebookPublication(exec_request, self._project_db, self._project_db.get_project_id())
                                if reviewed_notebook else None
                            )
                            token = _background_patch_publication.set(publication)
                            archive_token = _reviewed_notebook_publication.set(archive_publication)
                            try:
                                result = handler.execute(exec_request)
                            finally:
                                _reviewed_notebook_publication.reset(archive_token)
                                _background_patch_publication.reset(token)
                            if not isinstance(result, AppActionResult):
                                raise TypeError(f"Handler returned {type(result)} instead of AppActionResult")
                        except Exception as e:
                            result = AppActionResult(
                                status="failed",
                                message="Internal execution error",
                                error=_handler_error_text(e),
                            )

                # 4. Post-execution Audit (Provenance)
                # Everything between the handler's return and the response
                # audit runs inside this guard: if any of it raises, the
                # request's checkpoints are rolled back and its failure is
                # recorded, instead of leaving a mutation with no outcome.
                evt = None
                try:
                    if deferred_write is not None and result.status != "completed":
                        # Nested store calls have no savepoint. Discard their
                        # writes before recording a failed handler outcome.
                        discarded = RuntimeError("Document action did not complete")
                        basket_write_pending = False
                        deferred_write.__exit__(type(discarded), discarded, None)
                        # Building the handler result can fail after Save
                        # returns, while its editor checkpoint is still live.
                        _, rollback_err = self._rollback_request_checkpoints(handler_service, request.request_id)
                        if rollback_err is not None:
                            failure = f"Mutation rollback failed: {_handler_error_text(rollback_err)}"
                            result = AppActionResult(status="failed", message=failure, error=failure)
                    if (
                        result.status == "completed"
                        and isinstance(result.data, dict)
                        and result.data.get("mutated") is True
                        and reservation_event_id is None
                    ):
                        # A mutation without a reservation is refused, and what
                        # it changed is put back so the failed result is true.
                        unreserved_error = "MutationReservationError"
                        _attempted, unreserved_rb_err = self._rollback_request_checkpoints(handler_service, request.request_id)
                        if unreserved_rb_err is not None:
                            unreserved_error = f"Mutation rollback failed: {_handler_error_text(unreserved_rb_err)}"
                        result = AppActionResult(
                            status="failed",
                            message=f"Unreserved mutation detected for action {request.action_id!r}: mutating action completed without mutation audit reservation",
                            error=unreserved_error,
                        )

                    returned_result = result
                    if request.action_id == "save_document" and result.status == "completed":
                        document = result.data.get("document_state")
                        if isinstance(document, DocumentState):
                            # The audit fingerprints the engine-owned state. Give callers
                            # a frozen view while the editor lock still holds.
                            returned_result = replace(
                                result, data={**result.data, "document_state": document.snapshot()}
                            )

                    sanitized_data, output_redactions, audit_message, failed_result_redaction = self._response_output(request, result)
                    output_fingerprint = self._payload_fingerprint(sanitized_data)
                    error_redaction = self._error_redaction_summary(result.error)
                    terminal_outcome = self._terminal_outcome(request, result)
                    decision_audit_metadata = self._decision_audit_metadata(
                        request,
                        result,
                        terminal_outcome,
                        handler_service=handler_service,
                    )
                    response_metadata = {
                        "request_id": request.request_id,
                        "status": result.status,
                        "source": request.source,
                        "message": audit_message,
                        "data": sanitized_data,
                        "action_id": ctx.action_id_metadata,
                        "action_fingerprint": action_fp,
                        "input_fingerprint": input_fingerprint,
                        "output_fingerprint": output_fingerprint,
                        "execution_fingerprint": self._execution_fingerprint(
                            request=request,
                            status=result.status,
                            input_fingerprint=input_fingerprint,
                            output_fingerprint=output_fingerprint,
                            error_fingerprint=error_redaction["error_fingerprint"],
                        ),
                        "output_redaction": self._payload_redaction(output_redactions),
                        "error_redaction": error_redaction,
                        "failed_result_redaction": failed_result_redaction,
                    }
                    if request.action_id in PATCH_DECISION_ACTIONS:
                        response_metadata.update(decision_audit_metadata)
                    if reservation_event_id is not None:
                        response_metadata["reservation_event_id"] = reservation_event_id
                    if terminal_outcome is not None:
                        response_metadata["terminal_outcome"] = terminal_outcome
                    if (
                        lock_synchronous_mutation
                        and request.action_id == "save_session_snapshot"
                        and result.status == "completed"
                    ):
                        for checkpoint in self._active_request_checkpoints(handler_service, request.request_id):
                            capture_response = getattr(checkpoint, "capture_terminal_response", None)
                            if callable(capture_response):
                                capture_response(response_event_id)
                    evt = self._audit.record(
                        name=response_event_name,
                        event_id=response_event_id,
                        metadata=response_metadata,
                    )
                    if self._project_db is not None:
                        self._project_db.log_audit_event(
                            event_id=evt.event_id,
                            event_type=response_event_name,
                            payload={
                                **evt.metadata,
                                "provenance_type": self._provenance_type_for_action(request.action_id) if is_known_action else "unrecognized_action",
                            },
                        )
                    if deferred_write is not None:
                        # Publication may already have replaced the image when
                        # close raises. Keep normal compensation in that case.
                        basket_write_pending = False
                        deferred_write.close()
                except Exception as audit_err:
                    if deferred_write is not None:
                        deferred_write.__exit__(type(audit_err), audit_err, audit_err.__traceback__)
                    discarded_basket_db = (
                        self._project_db
                        if basket_write_pending and self._project_db.current_transaction_mode() is None
                        else None
                    )
                    if (evt is not None or reviewed_notebook) and getattr(self, "_audit", None) is not None:
                        try:
                            # The reviewed archive's mirror may have appended
                            # the reserved response ID before reporting a failure.
                            self._audit.delete_events([evt.event_id if evt is not None else response_event_id])
                        except Exception:
                            pass
                    checkpoints_attempted, rollback_err = self._rollback_request_checkpoints(
                        handler_service, request.request_id,
                        discarded_basket_db=discarded_basket_db,
                    )
                    if rollback_err is not None or checkpoints_attempted:
                        sinks_succeeded = self._record_response_audit_failure(
                            request=request,
                            result=result,
                            handler_service=handler_service,
                            audit_err=audit_err,
                            rollback_err=rollback_err,
                        )
                        if rollback_err is not None:
                            if sinks_succeeded == 0:
                                raise RuntimeError(
                                    f"Mutation rollback failed: {rollback_err} (audit emission failed across all sinks)"
                                ) from audit_err
                            raise RuntimeError(f"Mutation rollback failed: {rollback_err}") from audit_err
                    raise audit_err
                else:
                    self._release_request_checkpoints(handler_service, request.request_id)

                return returned_result
            finally:
                _executor_depth_var.reset(depth_token)


# The request check, redaction, fingerprint and trace passes walk a request's
# payload by recursion, so a payload nested deeper than the interpreter's stack
# would end the action with a RecursionError instead of a refused request.
MAX_REQUEST_PAYLOAD_DEPTH = 64


def request_payload_exceeds_depth(val: Any, limit: int = MAX_REQUEST_PAYLOAD_DEPTH) -> bool:
    """Whether ``val`` nests containers more than ``limit`` levels deep.

    The walk keeps its own stack, so it answers for any depth (a container
    that holds itself counts as too deep) without recursing.
    """
    stack: list[tuple[Any, int]] = [(val, 0)]
    while stack:
        current, depth = stack.pop()
        if isinstance(current, dict):
            children: Any = current.values()
        elif isinstance(current, (list, tuple, set, frozenset)):
            children = current
        else:
            continue
        if depth >= limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False
