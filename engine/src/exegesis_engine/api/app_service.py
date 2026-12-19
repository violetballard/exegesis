from __future__ import annotations

import copy
import hashlib
import inspect
import json
import logging
import re
import secrets
import sqlite3
import stat
import uuid
import threading
import weakref
import contextlib
import contextvars
import functools
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Literal, Iterator, NamedTuple

if TYPE_CHECKING:
    from exegesis_engine.api.local_search import LocalSearchIndexRuntime
    from exegesis_engine.retrieval import RetrievalService
    from exegesis_engine.services.policy_gate import PolicyGate
    from exegesis_engine.storage.project_store import ProjectStore
    from exegesis_engine.storage.sqlite_store import TrustStoreDB, _ImportReplacementBinding
    from exegesis_engine.workflow.executor.executor import AppActionExecutor

from exegesis_engine.api.document_merge import merge_document as _merge_document_in_session
from exegesis_engine.api.document_restore import publish_renamed_restore, publish_restored_document
from exegesis_engine.api.history_records import (
    history_parent_ids,
    is_model_authored,
    link_accepted_proposals,
    rejected_decision_record,
    rejection_is_verified,
    same_document_display_parent,
)
from exegesis_engine.api.patch_audit import build_patch_resolution_audit
from exegesis_engine.api.patch_preview import build_patch_preview
from exegesis_engine.api.patch_publication import (
    bind_patch_result_version,
    model_storage_metadata,
    publish_patch_resolution_decision,
    publish_pending_patch_decision,
    read_rejected_editor_version,
    save_accepted_editor_patch,
    write_saved_patch_version,
)
from exegesis_engine.api.patch_targets import (
    SavedPatchTarget,
    admit_foreground_patch_target,
    admit_saved_patch_decision,
    named_save_target_matches,
    patch_save_confirmation_channel,
    patch_targets_editor,
    read_active_editor_owner,
    read_pending_stored_patch,
    read_revision_target,
    read_saved_document_head,
    read_saved_patch_target,
    require_fresh_foreground_patch_preview,
)
from exegesis_engine.api.patch_resolution import resolve_patch as _resolve_patch_in_session
from exegesis_engine.api.project_manifest import _publish_renamed_project_manifest
from exegesis_engine.api.proposal_generation import (
    generate_basket_draft,
    generate_revision,
    publish_generated_revision,
    revise_proposal as _revise_proposal_in_session,
)
from exegesis_engine.api.workflow_card_publication import WorkflowCardPublication
from exegesis_engine.drafting import service as drafting_service
from exegesis_engine.patches.patch_model import PatchMetadataKey, PatchProposal
from exegesis_engine.patches.patch_service import PatchService
from exegesis_engine.services.confidentiality_profile import parse_confidentiality_profile
from exegesis_engine.services.policy_gate import DEFAULT_LOCAL_LLM_BASE_URL
from exegesis_engine.state.models import (
    AppState,
    BasketItem,
    BasketState,
    DocumentSelection,
    DocumentSnapshot,
    DocumentState,
    ProjectItem,
    ProjectState,
    ReadOnlyMetadata,
    WorkflowActionRecord,
    WorkflowCard,
    WorkflowState,
)
from exegesis_engine.storage._block_identity import split_canonical_paragraphs
from exegesis_engine.storage.sqlite_store import _reuse_history_model_run_read
from exegesis_engine.workflow.metadata_keys import (  # noqa: F401
    # Tests read the two allow-lists through this module.
    ALLOWED_CONTENT_FREE_BASKET_PAYLOAD_KEYS as _ALLOWED_CONTENT_FREE_BASKET_PAYLOAD_KEYS,
    ALLOWED_CONTENT_FREE_SOURCE_METADATA_KEYS as _ALLOWED_CONTENT_FREE_SOURCE_METADATA_KEYS,
    DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY as _DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY,
    _DRAFT_GENERATION_TEXT_KEYS,
)
from exegesis_engine.workflow.plan_service import PlanService
from exegesis_engine.workflow.revise_service import ReviseProjectBinding, ReviseService
from exegesis_shared.contracts.generation_limits import validate_proposal_text_size
from exegesis_engine.audit.event_log import AuditEvent, AuditLog
from exegesis_engine.audit.payload_sanitizer import sanitize_untrusted_identifier
from exegesis_engine.audit.redaction import (
    GENERATED_SURFACE_LIFECYCLE_ACTION_IDS,
    MODEL_REQUEST_OBSERVATION_PHASES,
    NOTEBOOK_MODEL_REQUEST_MODES,
    PROJECT_RENAME_FAILURE_EVENT,
    PROJECT_RENAME_OBSERVATION_EVENT,
    PROJECT_RENAME_REQUEST_EVENT,
    PROJECT_RENAME_RESPONSE_EVENT,
    PROVENANCE_RECORD_ACTION_IDS,
    audit_fingerprint,
    identifier_fingerprint,
    is_opaque_structural_identifier,
    sanitize_audit_event_id,
)
from exegesis_engine.api.durable_basket import (
    DurableBasketMixin,
    # Tests import these two basket constants from this module.
    _DURABLE_BASKET_ITEM_ENVELOPE_KEY,
    _DURABLE_PROMOTION_CAPTURED_VERSION_KEY,
    _PromotionBasketBasis,
)
from exegesis_engine.api.context_assembly import ContextAssemblyMixin
from exegesis_engine.api.project_credentials import (
    CreatedProjectRecovery,
    ProjectCredentialTarget,
    ProjectRelocationReopener,
)
from exegesis_engine.api.notebook_metadata import load_shared_notebook, save_shared_notebook
from exegesis_engine.api.provenance_records import (
    ProvenanceRecordsMixin,
    WorkflowProvenanceMixin,
    _WorkflowRecordFields,
)
from exegesis_engine.api.instruction_messages import (
    InstructionMessageMixin,
    _is_notebook_request_source,
)
from exegesis_engine.api.generated_surfaces import (
    GeneratedSurfaceMixin,
    # Callers import these two from this module.
    _ProjectConnectionA2UICandidateStore,
    _a2ui_reference_fingerprint,
)
from exegesis_engine.workflow.executor.executor import (
    ActionHandler,
    AppActionExecutor,
    AppActionRequest,
    _AUTHENTICATED_WORKFLOW_REQUEST_ACTION_IDS,
    _ApplicationAutosaveRequest,
    _DefaultRequestSource,
    _GeneratedRevisionRegistrationRequest,
    _PrerequisiteSaveConsent,
    _PrerequisiteSavePending,
    is_model_or_provider_source,
    is_trusted_confirmation_source,
    current_executor_depth,
    _is_confirmed_interactive_patch_apply,
)
# The checkpoint lives in its own module. The names this module does not use
# itself stay importable from here for the callers that import them from it.
from exegesis_engine.api.mutation_checkpoint import (  # noqa: F401
    CheckpointRelayMixin,
    MutationRollbackError,
    _FAILURE_AUDIT_EVENTS,
    _PUBLICATION_PRUNE_MINIMUM,
    _REJECTION_DECISION_AUDIT_EVENTS,
    _BasketCheckpoint,
    _CreateOnSaveCheckpoint,
    _DEFAULT_SESSION_ID,
    _DeleteDocumentCheckpoint,
    _MutationCheckpoint,
    _RelabelDocumentCheckpoint,
    _RestoreAsDocumentCheckpoint,
    _RestoreDocumentCheckpoint,
    _RevisionAfterSaveCheckpoint,
    _RevisionPrerequisiteSaveCheckpoint,
    _RollbackScope,
    _SessionSnapshotCheckpoint,
    _SaveDocumentCheckpoint,
    _SaveToProjectCheckpoint,
    _current_request_id_var,
    _is_failure_audit_event,
    _patch_id_audit_spellings,
    _path_relative_to_project_root,
    _payload_matches_target,
    _read_connection,
    _retrieval_document_id,
)
# The handlers live in their own module. The names this module does not use
# itself stay importable from here for the callers that import them from it.
from exegesis_engine.api.app_action_handlers import (  # noqa: F401
    _roll_back_failed_action,
    _sanitize_caller_action_metadata,
    AddBasketItemHandler,
    ApplyPatchHandler,
    CaptureGeneratedA2UISurfaceHandler,
    ClearBasketHandler,
    CreateDocumentHandler,
    DeleteDocumentHandler,
    DraftFromBasketHandler,
    GeneratedSurfaceLifecycleHandler,
    ImportMarkdownDocumentHandler,
    MergeDocumentHandler,
    PermanentlyDeleteTrashDocumentHandler,
    PlanFromBasketHandler,
    PreviewPatchHandler,
    RecordProvenanceHandler,
    RegisterDraftProposalHandler,
    RejectPatchHandler,
    RelabelDocumentHandler,
    RemoveBasketItemHandler,
    ResolvePatchAndSaveSessionHandler,
    ResolvePatchHandler,
    RestoreTrashDocumentAsHandler,
    RestoreTrashDocumentHandler,
    ReviseFromBasketHandler,
    ReviseSelectionHandler,
    SaveDocumentHandler,
    SaveSessionSnapshotHandler,
    SaveToProjectHandler,
    ValidateA2UICandidatesHandler,
    _ClientTemplateCreateRequest,
    _ReviewedNotebookArchiveRequest,
    require_model_excerpt_in_source,
)
# The redaction passes, digests, caller-metadata policies and the key sets they
# protect; the service's methods of the same names delegate to them.
# _KNOWN_FALLBACK_ATTEMPT_STATUSES and _MODEL_STATE_PROTECTED_KEYS are also read
# through this module by tests.
from exegesis_engine.api import audit_metadata as _audit_metadata
from exegesis_engine.api import state_manifests as _state_manifests
from exegesis_engine.api.audit_metadata import (
    _KNOWN_FALLBACK_ATTEMPT_STATUSES,
    _MODEL_STATE_PROTECTED_KEYS,
    _HASHES_AND_COUNTS_ONLY,
    _PATCH_STATISTIC_KEYS,
    short_text_fingerprint as _short_text_fingerprint,
)
from exegesis_shared.utils.document_names import (
    DOCUMENT_CATEGORY_FOLDERS,
    DOCUMENT_CATEGORY_TYPES,
    document_category_for_label,
    document_label,
    document_label_folder,
    safe_document_filename,
)
# The patch result types and the service helpers live in their own modules.
# Keep their existing app_service import paths for callers that use them.
from exegesis_engine.api.patch_results import (
    PatchDecision,
    PatchPreview,
    PatchPreviewResolutionSnapshot,
    PatchResolution,
    PatchResolutionSnapshot,
    StalePatchPreviewError as StalePatchPreviewError,
)
from exegesis_engine.api.app_service_support import (
    _ACTOR_KIND_LINEAGE_KEYS,
    _BasketCardRequest,
    _CALLER_INSTRUCTION_TEXT_KEYS,
    _CANONICAL_ACTION_INSTRUCTIONS,
    _ContextDictAttribute,
    _DOCUMENT_CATEGORY_DIRS,
    _EXECUTOR_OPTIONAL_ACTIONS,
    _GENERATED_DRAFT_INSTRUCTION_TEXT_KEYS,
    _MODEL_ONLY_SEGMENT_LINEAGE_KEYS,
    _MODEL_ORIGIN_ATTRIBUTION_KEYS,
    _PATCH_DECISION_ACTIONS,
    _SEGMENT_LINEAGE_KEYS,
    _STANDARD_TRANSCRIPT_ADMISSION_REFUSALS,
    _VERSION_LINK_COPIED_KEYS,
    _VERSION_LINK_TARGET_KEYS,
    _instruction_link_origin,
    _patch_card_actions,
    _patch_preview_diffs_shared_per_call,
    _require_text_argument,
    _validate_basket_item_arguments,
)


class PatchPreviewBase(NamedTuple):
    """The reviewed document digest and version for a patch preview."""

    content_sha256: str
    version_id: str | None


@dataclass(frozen=True, slots=True)
class _PendingAcceptance:
    document_id: str | None
    expected_content: str
    mutation_metadata: dict[str, Any]
    proposal_id: str
    patch_id: str
    resolution_actor: str
    reason: str | None
    defer_proposal_finalization: bool
    accepted_range: tuple[int, int]
    earlier_acceptances: tuple[_PendingAcceptance, ...] = ()
    decision_metadata: dict[str, Any] | None = None


class _ManualSaveReplay(NamedTuple):
    retained: tuple[_PendingAcceptance, ...]
    reversion: tuple[str, SavedPatchTarget] | None


class _HistoryProposalReader(NamedTuple):
    store: ProjectStore
    document_id: str
    read: Callable[[], list[dict[str, Any]]]


_history_proposal_reader: contextvars.ContextVar[_HistoryProposalReader | None] = contextvars.ContextVar(
    "_history_proposal_reader", default=None,
)


def _bound_opening(opening: ProjectStore | None) -> dict[str, ProjectStore]:
    """The keyword that hands a registered action's opening to a writer, or none."""
    return {} if opening is None else {"opening": opening}


class ProjectRenamePublicationUncertain(RuntimeError):
    """The project folder must be preserved until rename publication is verified."""


class ExegesisAppService(
    GeneratedSurfaceMixin,
    DurableBasketMixin,
    CheckpointRelayMixin,
    InstructionMessageMixin,
    ProvenanceRecordsMixin,
    WorkflowProvenanceMixin,
    ContextAssemblyMixin,
):
    """Engine-facing contract that the Textual client and the CLI commands call."""

    _MAX_BUFFERED_AUDIT_EVENTS: ClassVar[int] = 100

    def __init__(
        self,
        *,
        project_store: ProjectStore | None = None,
        confidentiality_profile: str = "confidential",
        model_adapter: Any = None,
        execution_principal: str | None = None,
    ) -> None:
        profile = parse_confidentiality_profile(confidentiality_profile)
        self.state = AppState()
        if project_store is not None and getattr(project_store, "database_only", False) is not True:
            raise TypeError("Project storage must use the canonical encrypted SQLite adapter")
        self._project_store = project_store
        self._confidentiality_profile = profile
        self._execution_principal: str = execution_principal or "user"
        # Set only inside a call wrapped by _patch_preview_diffs_shared_per_call.
        self._patch_preview_diff_memo: dict[int, tuple[PatchProposal, str]] | None = None
        self._last_context_assembly_policy: dict[str, object] = {}
        self._plan_service = PlanService()
        audit_sink = lambda name, metadata: self._record_audit_event(name, metadata)
        self._patch_service = PatchService(
            audit_sink=audit_sink,
            document_resolver=self._canonical_document_id,
        )
        self._model_adapter: Any = model_adapter
        self._revise_service = ReviseService(
            patch_service=self._patch_service,
            audit_sink=audit_sink,
            model_adapter=model_adapter,
        )
        self._retrieval_service: RetrievalService | None = None
        self._audit_log: AuditLog | None = None
        self._buffered_audit_events: list[tuple[str, dict[str, object] | None, datetime]] = []
        # Set by close(): the store, executor and project state stay in place,
        # but no action may reach them until a project is opened again.
        self._project_closed = False
        self._project_opening: tuple[object, ProjectState] | None = None
        inst_id = id(self)
        self._current_request_id_var: contextvars.ContextVar[str | None] = _current_request_id_var
        self._current_execution_principal_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(f"_current_execution_principal_var_{inst_id}", default=None)
        self._action_trace_stack_var: contextvars.ContextVar[tuple[dict[str, Any], ...]] = contextvars.ContextVar(f"_action_trace_stack_var_{inst_id}", default=())
        self._current_action_trace_var: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(f"_current_action_trace_var_{inst_id}", default={})
        self._last_workflow_provenance_var: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(f"_last_workflow_provenance_var_{inst_id}", default={})
        self._last_version_link_var: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(f"_last_version_link_var_{inst_id}", default={})
        self._pending_commit_file_audit_ids_var: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(f"_pending_commit_file_audit_ids_var_{inst_id}", default=None)
        self._last_post_commit_integrity_var: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(f"_last_post_commit_integrity_var_{inst_id}", default={})
        self._active_checkpoint_stack_var: contextvars.ContextVar[tuple[_MutationCheckpoint, ...]] = contextvars.ContextVar(f"_active_checkpoint_stack_var_{inst_id}", default=())
        self._trusted_preview_enforcement_var: contextvars.ContextVar[bool | None] = contextvars.ContextVar(f"_trusted_preview_enforcement_var_{inst_id}", default=None)
        self._unpersisted_applied_patches: list[tuple[PatchProposal, PatchResolution]] = []

        self._pending_patches: dict[str, PatchProposal] = {}
        self._resolved_patches: dict[str, PatchResolution] = {}
        self._action_executor: AppActionExecutor | None = None
        # Lock order, outermost first:
        # 1. Mutation lock (_mutation_lock) - taken by every executor action
        #    (_execute_action), which includes a draft registration, and by
        #    the public provenance writers (record_instruction_message,
        #    record_model_run, record_proposal, record_proposal_decision) and
        #    generated-surface lifecycle writers (capture, rendered, action,
        #    dismissal, feedback, promotion review), before any store work.
        #    Project open, close and scoped folder moves use the same lock.
        # 2. Project store lock (_project_store._project_store_lock()) -
        #    serializes the project's database operations.
        # 3. Active checkpoints lock (_active_checkpoints_lock) - protects
        #    checkpoint registration and event routing. It MUST always be the
        #    innermost and is NEVER held across file or SQLite I/O.
        self._active_checkpoints_lock = threading.RLock()
        self._active_checkpoints: list[_MutationCheckpoint] = []
        # Monotonic ledger of durable publications, used by rollback to tell
        # another request's committed save from an unregistered local mutation.
        # Every checkpoint alive holds the ledger sequence it snapshotted at, and
        # entries no holder can read are pruned once the map passes
        # _publication_prune_at (see CheckpointRelayMixin).
        self._publication_seq: int = 0
        self._durable_publications: dict[tuple[str, str], tuple[int, str | None, Any]] = {}
        self._publication_floor_holders: weakref.WeakSet[_MutationCheckpoint] = weakref.WeakSet()
        self._publication_prune_at: int = _PUBLICATION_PRUNE_MINIMUM
        self._mutation_lock = threading.RLock()
        self._notebook_archive_authority = object()
        self._client_template_authority = object()
        self._relocation_reopen_access: tuple[object, str | bytes | None, str | None, Path | None] | None = None
        self._durable_basket_load_degraded: bool = False
        self._manual_basket_load_degraded: bool = False
        self._manual_basket_basis: dict[str, bytes] | None = None
        self._manual_basket_batch: list[dict[str, bytes]] | None = None
        self._promotion_basket_basis: _PromotionBasketBasis | None = None
        self._promotion_basket_batch: list[_PromotionBasketBasis] | None = None
        self._last_validated_card: WorkflowCard | None = None
        self._pending_document_mutation_metadata: _PendingAcceptance | None = None
        # The id of the project open_project last installed.
        self._open_project_id: str | None = None

    @property
    def execution_principal(self) -> str:
        ambient = self._current_execution_principal_var.get()
        if ambient is not None and str(ambient).strip():
            return sanitize_untrusted_identifier(str(ambient).strip(), prefix="principal") or "user"
        if self._execution_principal:
            return sanitize_untrusted_identifier(str(self._execution_principal).strip(), prefix="principal") or "user"
        return "user"

    @execution_principal.setter
    def execution_principal(self, principal: str | None) -> None:
        if principal is not None and str(principal).strip():
            self._execution_principal = sanitize_untrusted_identifier(str(principal).strip(), prefix="principal") or "user"
        else:
            self._execution_principal = "user"
        if self._action_executor is not None:
            self._action_executor.execution_principal = self._execution_principal

    def resolve_execution_principal(self, explicit: str | None = None) -> str:
        if explicit is not None:
            if not isinstance(explicit, str):
                raise TypeError(f"principal must be a string or None, got {type(explicit).__name__}")
            if explicit.strip():
                return sanitize_untrusted_identifier(explicit.strip(), prefix="principal") or "user"
        return self.execution_principal

    @contextlib.contextmanager
    def execution_principal_context(self, principal: str | None) -> Any:
        token = self._current_execution_principal_var.set(principal)
        try:
            yield
        finally:
            self._current_execution_principal_var.reset(token)

    @staticmethod
    def _extract_adapter_url(adapter: Any) -> str | None:
        from exegesis_engine.services.policy_gate import declared_adapter_url

        return declared_adapter_url(adapter)

    @property
    def model_adapter(self) -> Any:
        """The installed model adapter. It is read-only: set_model_adapter installs one."""
        return self._model_adapter

    def set_model_adapter(self, adapter: Any) -> None:
        """Install a model adapter, with a policy gate built for its endpoint.

        This is the only way to install one, so every adapter passes the
        open project's gate checks: a refused endpoint or adapter is recorded
        and raised, and the adapter in use keeps its gate.
        """
        if self._action_executor is not None:
            active_profile = self.active_confidentiality_profile
            # The gate describes the adapter being installed. The adapter it
            # replaces is still self._model_adapter here, so its address must
            # not stand in for one the new adapter does not name.
            try:
                effective_url = self._extract_adapter_url(adapter) or DEFAULT_LOCAL_LLM_BASE_URL
            except PermissionError as exc:
                self._record_audit_event(
                    "system.model_adapter.refused",
                    self._model_endpoint_refusal_metadata(
                        active_profile, None, "remote_adapter_refused", exc
                    ),
                )
                raise
            try:
                new_gate = self._policy_gate_for_endpoint(active_profile, effective_url)
            except (ValueError, TypeError) as val_err:
                self._record_audit_event(
                    "system.model_adapter.refused",
                    self._model_endpoint_refusal_metadata(
                        active_profile, effective_url, "invalid_model_endpoint", val_err
                    ),
                )
                # The endpoint itself stays out of the text: it can carry a
                # credential, and the audit record holds its redacted form.
                raise PermissionError(
                    f"Confidential profile rejects invalid model endpoint: {val_err}"
                ) from val_err
            if active_profile == "confidential" and adapter is not None:
                try:
                    new_gate.enforce_adapter_locality(adapter)
                except PermissionError as exc:
                    self._record_audit_event(
                        "system.model_adapter.refused",
                        self._model_endpoint_refusal_metadata(
                            active_profile, effective_url, "remote_adapter_refused", exc
                        ),
                    )
                    raise
            self._model_adapter = adapter
            if self._revise_service is not None:
                self._revise_service.install_model_adapter(adapter, project_gate=new_gate)
            self._action_executor.policy_gate = new_gate
        else:
            self._model_adapter = adapter
            if self._revise_service is not None:
                self._revise_service.install_model_adapter(adapter)

    @staticmethod
    def _policy_gate_for_endpoint(profile: str, url: str) -> PolicyGate:
        """A policy gate for a profile and model endpoint.

        Under 'confidential' an invalid endpoint raises the gate's ValueError or
        TypeError. Under 'standard' it gives a gate for the default local
        address: that profile's gate enforces nothing by its address.
        """
        from exegesis_engine.services.policy_gate import PolicyGate

        try:
            return PolicyGate(confidentiality_profile=profile, llm_base_url=url)
        except (ValueError, TypeError):
            if profile == "confidential":
                raise
            return PolicyGate(confidentiality_profile=profile, llm_base_url=DEFAULT_LOCAL_LLM_BASE_URL)

    def _model_endpoint_refusal_metadata(
        self, profile: str, url: str | None, reason: str, exc: BaseException
    ) -> dict[str, Any]:
        """The audit record of a refused model endpoint: its redacted form and a fingerprint of the error."""
        return {
            "confidentiality_profile": profile,
            "llm_base_url": self._redact_model_base_url(url) if url else None,
            "reason": reason,
            "error_type": type(exc).__name__,
            "error_fingerprint": _short_text_fingerprint(str(exc)),
        }

    @property
    def _action_trace_stack(self) -> list[dict[str, Any]]:
        return [dict(t) for t in self._action_trace_stack_var.get()]

    @_action_trace_stack.setter
    def _action_trace_stack(self, val: list[dict[str, Any]] | None) -> None:
        if val is None:
            self._action_trace_stack_var.set(())
        else:
            self._action_trace_stack_var.set(tuple(dict(x) for x in val))

    @contextlib.contextmanager
    def action_trace_context(self, request: AppActionRequest, *, reuse_current: bool = False) -> Iterator[None]:
        """Own the action trace, allowing the executor to reuse its wrapper's frame."""
        current = self._current_action_trace_var.get()
        if reuse_current and current and current.get("request_id") == request.request_id:
            yield
            return
        trace = self._action_trace_for_request(request)
        stack_token = self._action_trace_stack_var.set(self._action_trace_stack_var.get() + (trace,))
        try:
            trace_token = self._current_action_trace_var.set(dict(trace))
            try:
                yield
            finally:
                self._current_action_trace_var.reset(trace_token)
        finally:
            self._action_trace_stack_var.reset(stack_token)

    def action_trace_depth(self) -> int:
        """Count active action frames without copying their audit data."""
        return len(self._action_trace_stack_var.get())

    # Each of these lives in the service's context variable of the same name
    # plus ``_var``, so concurrent actions do not see one another's values.
    _current_action_trace = _ContextDictAttribute()
    _last_workflow_provenance = _ContextDictAttribute()
    _last_version_link = _ContextDictAttribute()
    _last_post_commit_integrity = _ContextDictAttribute()

    @property
    def last_post_commit_integrity(self) -> dict[str, Any]:
        """Return structured outcome of the most recent post-commit integrity/lifecycle check."""
        return self._last_post_commit_integrity

    @property
    def is_post_commit_integrity_degraded(self) -> bool:
        """Return True if the last post-commit operation resulted in a degraded integrity state."""
        return bool(self._last_post_commit_integrity.get("degraded", False))

    @property
    def active_confidentiality_profile(self) -> str:
        if self._action_executor is not None:
            gate = getattr(self._action_executor, "policy_gate", None)
            if gate is not None and hasattr(gate, "confidentiality_profile"):
                return gate.confidentiality_profile
        return self._confidentiality_profile

    def _resolve_llm_url(self) -> str | None:
        """The endpoint the installed model adapter names, if any; open_project builds its gate from it."""
        return self._extract_adapter_url(self._model_adapter)

    @property
    def action_executor(self) -> AppActionExecutor | None:
        return self._action_executor

    @action_executor.setter
    def action_executor(self, executor: AppActionExecutor | None) -> None:
        self._action_executor = executor
        if executor is not None:
            if getattr(executor, "execution_principal", None) is None:
                executor.execution_principal = self.execution_principal
            self._register_action_handlers()
            project_db = self._open_trust_db()
            if project_db is not None:
                executor.project_db = project_db

    def _enclosing_action_source(self) -> str | None:
        """The source of the action this call is nested in, or None at the top level."""
        enclosing = self._action_trace_stack_var.get()
        if not enclosing:
            return None
        source = enclosing[-1].get("source")
        if isinstance(source, str) and source.strip():
            return source
        return None

    def _prepare_action_dispatch(self, action_id: str) -> None:
        if self._project_closed:
            raise RuntimeError(f"The project was closed; open it again before running {action_id}")
        # Provenance and generated surface actions preserve the workflow output already shown.
        if (
            action_id != "capture_generated_a2ui_surface"
            and action_id not in GENERATED_SURFACE_LIFECYCLE_ACTION_IDS
            and action_id not in PROVENANCE_RECORD_ACTION_IDS
            and not self._action_trace_stack_var.get()
        ):
            self._last_workflow_provenance = {}
            self._last_version_link = {}

    def _execute_action(
        self,
        action_id: str,
        payload: dict[str, Any],
        result_key: str,
        *,
        source: str | None = None,
        principal: str | None = None,
        confirmed: bool | None = None,
        enforce_preview: bool | None = None,
        _prerequisite_save_consent: _PrerequisiteSaveConsent | None = None,
        _autosave_document: DocumentState | None = None,
        _require_generated_candidate: bool = False,
        _generated_revision_registration: bool = False,
        _reviewed_notebook_action: str | None = None,
        _reviewed_archive_replacement: tuple[str, str, str] | None = None,
        _client_template: str | None = None,
    ) -> Any:
        """Run one registered action through the executor and return result_key of its data.

        The payload is the action's only argument list. The keywords are the
        request's own fields, which no payload value can state:

        - source: who asked; None inherits the enclosing action's source and is
          recorded as "system" at the top level.
        - principal: who the request runs as; None falls back to the
          service's execution principal. Draft and revision actions and proposal
          registration always use the service's execution principal.
        - confirmed: the caller's confirmation. Only for a trusted source does a
          missing value fall back to the payload's confirmed or confirm.
        - enforce_preview: for a patch decision, False skips the
          matching-preview check, which otherwise always runs.
        - _prerequisite_save_consent: the trusted parent decision for an internal save.
        - _autosave_document: the editor buffer bound to an application save.
        - _require_generated_candidate: the client invoked this decision from a
          generated card, so a verified rendered candidate must bind the action.
        - _generated_revision_registration: the nested action registers an
          already-produced revision bound to the active parent request.
        - _reviewed_notebook_action: the confirmed Notebook action whose
          internally assembled transcript this Create request archives.
        - _client_template: the heading template the client itself wrote for
          the name a Create request supplied; see _create_client_template_document.
        """
        self._prepare_action_dispatch(action_id)
        if self._action_executor is not None:
            project_db = self._open_trust_db()
            if self._action_executor.project_db is None and project_db is not None:
                self._action_executor.project_db = project_db
            current_req_id = _current_request_id_var.get()
            req_id = current_req_id if current_req_id is not None else str(uuid.uuid4())
            effective_action_principal = self.resolve_execution_principal(
                principal or self.execution_principal
            )
            if action_id in _AUTHENTICATED_WORKFLOW_REQUEST_ACTION_IDS:
                effective_action_principal = self.execution_principal
            if source is None:
                # A call made while another action runs is part of that action.
                # Recording it as "system" would name a trusted source that
                # nobody chose and lose who asked for the outer action.
                source = self._enclosing_action_source()
            source_val = "system" if source is None else str(source)
            if (
                source is None
                and confirmed is False
                and "confirmation_source" in payload
                and payload["confirmation_source"] is None
            ):
                # The wrapper validated these aliases and found no authority
                # for them. Forward its decision without re-reading the hints.
                metadata = payload.get("metadata")
                if isinstance(metadata, dict):
                    payload = {
                        **payload,
                        "metadata": {
                            key: value for key, value in metadata.items()
                            if key not in ("confirm", "confirmed")
                        },
                    }
            is_trusted_source = is_trusted_confirmation_source(source_val)
            req_confirm = confirmed
            if is_trusted_source:
                if req_confirm is None and isinstance(payload, dict):
                    req_confirm = payload.get("confirmed")
                if req_confirm is None and isinstance(payload, dict):
                    req_confirm = payload.get("confirm")
            req: AppActionRequest
            if _autosave_document is not None:
                document_id = _autosave_document.current_document_id
                if document_id is None:
                    raise RuntimeError("Document must be opened before autosave")
                req = _ApplicationAutosaveRequest(
                    action_id=action_id,
                    payload=payload,
                    source=source_val,
                    principal=effective_action_principal,
                    request_id=req_id,
                    confirmed=req_confirm,
                    document=_autosave_document,
                    document_id=document_id,
                )
            elif _reviewed_notebook_action is not None:
                req = _ReviewedNotebookArchiveRequest(
                    action_id=action_id,
                    payload=payload,
                    source=source_val,
                    principal=effective_action_principal,
                    request_id=req_id,
                    confirmed=req_confirm,
                    notebook_action_id=_reviewed_notebook_action,
                    replacement=_reviewed_archive_replacement,
                    archive_authority=self._notebook_archive_authority,
                )
            elif _client_template is not None:
                req = _ClientTemplateCreateRequest(
                    action_id=action_id,
                    payload=payload,
                    source=source_val,
                    principal=effective_action_principal,
                    request_id=req_id,
                    confirmed=req_confirm,
                    template_content=_client_template,
                    template_authority=self._client_template_authority,
                )
            else:
                request_type = (
                    _GeneratedRevisionRegistrationRequest if _generated_revision_registration else AppActionRequest
                )
                req = request_type(
                    action_id=action_id,
                    payload=payload,
                    source=source_val,
                    principal=effective_action_principal,
                    request_id=req_id,
                    confirmed=req_confirm,
                    _prerequisite_save_consent=_prerequisite_save_consent,
                )
            return self._dispatch_app_action_request(
                req,
                result_key,
                enforce_preview=enforce_preview,
                require_generated_candidate=_require_generated_candidate,
            )
        raise RuntimeError(f"AppAction executor is required to execute {action_id}")

    def _dispatch_app_action_request(
        self,
        request: AppActionRequest,
        result_key: str,
        *,
        enforce_preview: bool | None,
        require_generated_candidate: bool,
    ) -> Any:
        with (
            self._mutation_lock,
            self._request_context(request.request_id),
            self.execution_principal_context(request.principal),
            contextlib.ExitStack() as trace_scope,
        ):
            pre_checkpoint_ids = {id(cp) for cp in self._active_checkpoints_for_request(request.request_id)}
            trace_scope.enter_context(self.action_trace_context(request))
            trusted_preview_token = self._trusted_preview_enforcement_var.set(enforce_preview)
            try:
                lifecycle_binding = self._prevalidate_generated_a2ui_action(
                    request.action_id, request.payload, candidate_required=require_generated_candidate
                )
                if enforce_preview is not False:
                    self._enforce_patch_decision_preview(request)
                executor = self._action_executor
                if executor is None:
                    raise RuntimeError(f"AppAction executor is required to execute {request.action_id}")
                res = executor.execute(request)
                if res.status != "completed":
                    if res._failure_cause is not None:
                        raise res._failure_cause
                    raise RuntimeError(res.message)
                if isinstance(res.data, dict):
                    if "output_provenance" in res.data:
                        self._last_workflow_provenance = res.data["output_provenance"]
                    if "version_link" in res.data:
                        self._last_version_link = res.data["version_link"]
                post_commit_outcome: dict[str, Any] | None = None
                if lifecycle_binding is not None:
                    candidate_id, surface_action_id = lifecycle_binding
                    try:
                        post_commit_outcome = self._record_generated_a2ui_action_after_mutation(candidate_id, surface_action_id)
                    except Exception as unhandled_post_commit_err:
                        post_commit_outcome = self._handle_unpersisted_a2ui_reconciliation_failure(
                            candidate_id,
                            surface_action_id,
                            lifecycle_failure_type="UnhandledException",
                            queue_failure_type=type(unhandled_post_commit_err).__name__,
                            queue_error=unhandled_post_commit_err,
                        )
                result_val = res.data[result_key]
                if post_commit_outcome and post_commit_outcome.get("degraded"):
                    result_val = self._attach_post_commit_integrity_to_result(result_val, post_commit_outcome)
                return result_val
            finally:
                # Release only checkpoints created *during this frame's* execute()
                # call (i.e. absent from the pre-call snapshot). This scopes
                # release to both the outermost and any nested dispatch, so a
                # nested action's own checkpoint is released at the nested frame
                # boundary instead of being left active to shield its captured
                # audit/provenance event ids from an outer rollback's delete set.
                try:
                    for checkpoint in self._active_checkpoints_for_request(request.request_id):
                        if id(checkpoint) not in pre_checkpoint_ids:
                            checkpoint.release()
                finally:
                    self._trusted_preview_enforcement_var.reset(trusted_preview_token)

    def _enforce_patch_decision_preview(self, request: AppActionRequest) -> None:
        """Refuse a patch decision whose patch has no matching preview.

        Does nothing for an action that is not a patch decision. The decision
        is fixed by apply_patch and reject_patch and read from the payload by
        the resolve actions. resolve_patch checks freshness later, inside the
        audited failure boundary; a missing or mismatched preview still
        refuses it here, before any write.
        """
        action = _PATCH_DECISION_ACTIONS.get(request.action_id)
        if action is None:
            return
        payload = request.payload
        decision = action.fixed_decision or str(payload.get("decision", ""))
        self._enforce_matching_patch_preview(
            str(payload.get("patch_id", "")),
            decision=decision,
            check_freshness=action.check_preview_freshness,
            allow_saved_target=action.allow_saved_target and payload.get("persist") is True,
            allow_foreground_saved_target=_is_confirmed_interactive_patch_apply(request),
        )

    def _has_saved_target_patch_preview(self, patch_id: str, *, allow_foreground: bool = False) -> bool:
        preview = self.state.workflow.last_patch_preview
        if not preview or preview.get("patch_id") != patch_id or self.state.workflow.last_previewed_patch_id != patch_id:
            return False
        if preview.get("status") == "saved_target_preview":
            return True
        patch = self._pending_patches.get(patch_id)
        return (
            allow_foreground and preview.get("status") == "ready_to_apply" and preview.get("can_apply") is True
            and patch is not None and not patch.metadata.get("is_draft")
            and not self._patch_targets_current_document(patch)
        )

    def _release_checkpoint_outside_executor(self, checkpoint: Any) -> None:
        """Release an operation's checkpoint when no action run will release it.

        Inside the executor, or inside an action run that _execute_action is
        tracing, the checkpoint stays active until that run ends, so an outer
        failure can still roll the operation back.
        """
        if current_executor_depth() > 0:
            return
        if self._action_executor is None or not self._action_trace_stack_var.get():
            checkpoint.release()

    def _rollback_checkpoint(
        self, checkpoint: Any, err: BaseException, action: str, context: dict[str, Any] | None = None
    ) -> None:
        """Roll an operation back after err; a failed rollback is recorded and raised.

        The failure event is named workflow.<action>.rollback_failed and names
        the operation's context, the error and the rollback error. When the
        rollback succeeds the caller re-raises err.
        """
        try:
            checkpoint.rollback()
        except Exception as rollback_err:
            self._record_audit_event(
                f"workflow.{action}.rollback_failed",
                {
                    **(context or {}),
                    "error": str(err),
                    "rollback_error": str(rollback_err),
                    "terminal_outcome": "rollback_failed",
                },
            )
            raise MutationRollbackError(rollback_err) from rollback_err

    def _ensure_project_open(self) -> None:
        if self._project_closed:
            raise RuntimeError("The project was closed; open it again before performing workflow actions")
        if self.state.project.current_project_id_or_path is None or self._project_store is None or getattr(self._project_store, "database_only", False) is not True:
            raise RuntimeError("An encrypted SQLite project must be opened before performing workflow actions")

    def _open_trust_db(self) -> Any | None:
        """The open project's trust store, or None when no project store is open.

        A public read with no store answers the empty value of its own return
        type (None, False, or a DAG marked invalid), which never reads as
        verified; a write calls _require_trust_db instead and is refused.
        """
        return getattr(self._project_store, "db", None)

    def _require_trust_db(self, purpose: str | None = None) -> Any:
        """The open project's trust store; refuse the call when none is open."""
        db = self._open_trust_db()
        if db is None:
            suffix = f" for {purpose}" if purpose else ""
            raise RuntimeError(f"An open encrypted project store is required{suffix}")
        return db

    def validate_project_a2ui_candidates(self, candidate_file: str) -> tuple[str, ...]:
        """Validate and store local drafts in the authenticated CLI project."""
        return self._execute_action(
            "validate_a2ui_candidates", {"candidate_file": candidate_file}, "handles", source="cli"
        )

    def _register_action_handlers(
        self,
        executor: AppActionExecutor | None = None,
        *,
        opening: ProjectStore | None = None,
    ) -> None:
        target = executor if executor is not None else self._action_executor
        if target is None:
            return
        # An obsolete executor must not keep the previous credential-bearing store alive.
        opening_ref = weakref.ref(opening) if opening is not None else None
        opening_binding = {"opening_ref": opening_ref} if opening_ref is not None else {}
        registrations: Iterator[tuple[str, ActionHandler]] = chain(
            (
                ("plan_from_basket", PlanFromBasketHandler(self, **opening_binding)),
                ("draft_from_basket", DraftFromBasketHandler(self, **opening_binding)),
                ("revise_selection", ReviseSelectionHandler(self, **opening_binding)),
                ("revise_from_basket", ReviseFromBasketHandler(self, **opening_binding)),
                ("apply_patch", ApplyPatchHandler(self, **opening_binding)),
                ("reject_patch", RejectPatchHandler(self, **opening_binding)),
                ("resolve_patch", ResolvePatchHandler(self, **opening_binding)),
                ("resolve_patch_and_save_session", ResolvePatchAndSaveSessionHandler(self, **opening_binding)),
                ("preview_patch", PreviewPatchHandler(self, **opening_binding)),
                ("save_document", SaveDocumentHandler(self, **opening_binding)),
                ("merge_document", MergeDocumentHandler(self, **opening_binding)),
                ("save_session_snapshot", SaveSessionSnapshotHandler(self, **opening_binding)),
                ("save_to_project", SaveToProjectHandler(self, **opening_binding)),
                ("create_document", CreateDocumentHandler(self, **opening_binding)),
                ("import_markdown_document", ImportMarkdownDocumentHandler(self, **opening_binding)),
                ("add_basket_item", AddBasketItemHandler(self, **opening_binding)),
                ("remove_basket_item", RemoveBasketItemHandler(self, **opening_binding)),
                ("clear_basket", ClearBasketHandler(self, **opening_binding)),
                ("delete_document", DeleteDocumentHandler(self, **opening_binding)),
                ("move_document", RelabelDocumentHandler(self, "document.moved", **opening_binding)),
                ("register_draft_proposal", RegisterDraftProposalHandler(self, **opening_binding)),
                ("record_instruction_message", RecordProvenanceHandler(self, self._persist_instruction_message, "Instruction", **opening_binding)),
                ("record_model_request_event", RecordProvenanceHandler(self, self._persist_model_request_event, "Notebook model request phase", **opening_binding)),
                ("record_model_run", RecordProvenanceHandler(self, self._persist_model_run, "Model run", **opening_binding)),
                ("record_proposal", RecordProvenanceHandler(self, self._persist_proposal, "Proposal", **opening_binding)),
                ("record_proposal_decision", RecordProvenanceHandler(self, self._persist_proposal_decision, "Proposal decision", **opening_binding)),
                ("capture_generated_a2ui_surface", CaptureGeneratedA2UISurfaceHandler(self, **opening_binding)),
                ("validate_a2ui_candidates", ValidateA2UICandidatesHandler(self, **opening_binding)),
                ("rename_document", RelabelDocumentHandler(self, "document.renamed", **opening_binding)),
                ("restore_trash_document", RestoreTrashDocumentHandler(self, opening_ref=opening_ref)),
                ("restore_trash_document_as", RestoreTrashDocumentAsHandler(self, opening_ref=opening_ref)),
                ("permanently_delete_trash_document", PermanentlyDeleteTrashDocumentHandler(self, **opening_binding)),
            ),
            (
                (action_id, GeneratedSurfaceLifecycleHandler(self, **opening_binding))
                for action_id in GENERATED_SURFACE_LIFECYCLE_ACTION_IDS
            ),
        )
        for action_id, handler in registrations:
            target.register_handler(action_id, handler)

    @staticmethod
    def _validate_metadata(metadata: dict[str, object] | None) -> None:
        if metadata is None:
            return
        if not isinstance(metadata, dict):
            raise TypeError("metadata must be a dictionary or None")
        for key in metadata:
            if not isinstance(key, str):
                raise TypeError("metadata keys must be string types")

    @staticmethod
    def _resolve_action_confirmation(
        confirm: bool | None = None,
        metadata: dict[str, object] | None = None,
        *,
        default: bool | None = True,
        is_trusted_source: bool = True,
    ) -> bool | None:
        if metadata is not None:
            if not isinstance(metadata, dict):
                raise TypeError("metadata must be a dictionary or None")
            for key in ("confirm", "confirmed"):
                if key in metadata and metadata[key] is not None and not isinstance(metadata[key], bool):
                    raise TypeError(f"{key} must be a boolean")
            has_confirm = "confirm" in metadata and isinstance(metadata["confirm"], bool)
            has_confirmed = "confirmed" in metadata and isinstance(metadata["confirmed"], bool)
            if has_confirm and has_confirmed and metadata["confirm"] != metadata["confirmed"]:
                raise ValueError("contradictory confirmation inputs")

        if not is_trusted_source:
            return False

        if confirm is not None:
            if not isinstance(confirm, bool):
                raise TypeError("confirm must be a boolean")
            if metadata is not None and is_trusted_source:
                if "confirm" in metadata and isinstance(metadata["confirm"], bool) and metadata["confirm"] != confirm:
                    raise ValueError("contradictory confirmation inputs")
                if "confirmed" in metadata and isinstance(metadata["confirmed"], bool) and metadata["confirmed"] != confirm:
                    raise ValueError("contradictory confirmation inputs")
            return confirm

        if is_trusted_source and metadata is not None:
            if "confirm" in metadata and isinstance(metadata["confirm"], bool):
                return metadata["confirm"]
            if "confirmed" in metadata and isinstance(metadata["confirmed"], bool):
                return metadata["confirmed"]

        return default

    @classmethod
    def _resolve_wrapper_confirmation(
        cls,
        confirm: bool | None,
        metadata: dict[str, object] | None = None,
        *,
        source: str | None,
        confirmation_source: str | None = None,
        default: bool | None = True,
    ) -> tuple[bool | None, str | None]:
        """Resolve confirmation and its channel before request attribution.

        A named channel or the source supplied by the wrapper governs metadata
        and defaults. A source-free call can still supply explicit confirmation
        through the existing Python API. The executor records the request's
        source separately.
        """
        channel = confirmation_source if confirmation_source is not None else source
        if channel is None and confirm is not None:
            channel = "system"
        effective = cls._resolve_action_confirmation(
            confirm,
            metadata,
            default=default,
            is_trusted_source=is_trusted_confirmation_source(channel),
        )
        return effective, channel

    def _resolve_patch_wrapper_confirmation(
        self,
        confirm: bool | None,
        metadata: dict[str, object] | None,
        *,
        source: str | None,
        confirmation_source: str | None,
        persist: bool,
        from_generated_card: bool = False,
    ) -> tuple[bool | None, str | None]:
        if persist and source is None:
            source = self._enclosing_action_source()
        if from_generated_card or (persist and source is not None and not is_trusted_confirmation_source(source)):
            metadata = None
        return self._resolve_wrapper_confirmation(
            confirm, metadata, source=source, confirmation_source=confirmation_source,
            default=not (persist or from_generated_card),
        )

    def _resolve_durable_patch_wrapper_confirmation(
        self,
        confirm: bool | None,
        metadata: dict[str, object] | None,
        *,
        source: str | None,
        confirmation_source: str | None,
        persist: bool,
    ) -> tuple[str, bool | None, str | None, dict[str, object] | None]:
        effective_source = self._enclosing_action_source() if source is None else source
        # Inheriting the requester is distinct from supplying an affirmative decision.
        effective_confirm, channel = self._resolve_patch_wrapper_confirmation(
            confirm, metadata, source=effective_source if confirm is not None else source,
            confirmation_source=confirmation_source, persist=persist,
        )
        if effective_source is not None:
            return effective_source, effective_confirm, channel, metadata
        # Validate the original aliases above and remove their confirmation authority before dispatch.
        if metadata is not None:
            metadata = {key: value for key, value in metadata.items() if key not in ("confirm", "confirmed")}
        decline = False if effective_confirm is False else None
        return _DefaultRequestSource.OMITTED.value, decline, None, metadata

    @staticmethod
    def _resolve_patch_request_confirmation(
        request: AppActionRequest,
    ) -> tuple[bool | None, bool]:
        """Resolve normalized confirmation and explicit preview enforcement for patch requests.

        Reads request.confirmed and, only for a trusted source, payload['confirm'],
        payload['confirmed'] and the metadata confirmation fields; conflicting
        values raise. Returns the first value found (None when there is none)
        and whether to enforce the preview, which holds unless that value is
        explicitly False.
        """
        payload = request.payload if isinstance(request.payload, dict) else {}
        source = request.source if request.source is not None else "system"
        is_trusted = is_trusted_confirmation_source(source)

        bool_confirmations: list[bool] = []
        if request.confirmed is not None:
            if not isinstance(request.confirmed, bool):
                raise TypeError("confirmed must be a boolean")
            bool_confirmations.append(request.confirmed)

        meta = payload.get("metadata")
        if meta is not None and not isinstance(meta, dict):
            raise TypeError("metadata must be a dictionary or None")

        if is_trusted:
            payload_confirm = payload.get("confirm")
            if payload_confirm is not None:
                if not isinstance(payload_confirm, bool):
                    raise TypeError("confirm must be a boolean")
                bool_confirmations.append(payload_confirm)

            payload_confirmed = payload.get("confirmed")
            if payload_confirmed is not None:
                if not isinstance(payload_confirmed, bool):
                    raise TypeError("confirmed must be a boolean")
                bool_confirmations.append(payload_confirmed)

            if isinstance(meta, dict):
                for key in ("confirm", "confirmed"):
                    if key in meta and meta[key] is not None:
                        if not isinstance(meta[key], bool):
                            raise TypeError(f"{key} must be a boolean")
                        bool_confirmations.append(meta[key])

        if True in bool_confirmations and False in bool_confirmations:
            raise ValueError("contradictory confirmation inputs")

        effective = bool_confirmations[0] if bool_confirmations else None
        enforce_preview = effective is not False
        return effective, enforce_preview

    def change_unlocked_project_password(
        self, new_password: str, *, project_id: str, confirmed: bool, confirmation_source: str,
        recovery_key: str | None = None, credential_target: ProjectCredentialTarget | None = None,
    ) -> ProjectCredentialTarget:
        """Change access for the same unlocked project and return its refreshed credential target."""
        if confirmed is not True or not is_trusted_confirmation_source(confirmation_source):
            raise PermissionError("Changing the project password requires trusted confirmation.")
        with self._mutation_lock:
            self._ensure_project_open()
            if self._project_store.project_id != project_id:
                raise PermissionError("The unlocked project changed during the password prompt.")
            store = self._project_store
            db = store.db
            with db._project_store_lock():
                if credential_target is not None and not recovery_key:
                    raise ValueError("Enter the recovery key for the selected project.")
                target = credential_target or ProjectCredentialTarget.capture(store.project_root,
                    expected_project_id=project_id)
                self._require_unlocked_credential_target(target)
                if recovery_key is None and db._password:
                    db.rewrap_password(db._password, new_password)
                else:
                    proof = recovery_key if recovery_key is not None else db._recovery_key
                    if not isinstance(proof, str) or not proof:
                        raise PermissionError("Unlock the password-protected project before changing its password.")
                    db.reset_password_with_recovery_key(proof, new_password)
                return target.after_password_change()

    def capture_recovery_key_rotation_target(self) -> ProjectCredentialTarget:
        """Capture the open project and envelope presented by the rotation prompt."""
        with self.unlocked_project_credential_scope() as target:
            return target

    @contextmanager
    def unlocked_project_credential_scope(
        self, target: ProjectCredentialTarget | None = None,
    ) -> Iterator[ProjectCredentialTarget]:
        """Hold the authenticated project's identity and envelope during credential work."""
        with self._mutation_lock:
            self._ensure_project_open()
            store = self._project_store
            with store.db._project_store_lock():
                if target is None:
                    target = ProjectCredentialTarget.capture(store.project_root, expected_project_id=store.project_id)
                else:
                    self._require_unlocked_credential_target(target)
                yield target

    def _require_unlocked_credential_target(self, target: ProjectCredentialTarget) -> None:
        store = self._project_store
        if store.project_id != target.project_id or store.project_root.resolve() != target.root:
            raise PermissionError("The unlocked project changed during credential entry.")
        target.require_current()

    def rotate_unlocked_project_recovery_key(
        self, target: ProjectCredentialTarget, *, confirmed: bool, confirmation_source: str,
        password: str | None = None, recovery_key: str | None = None,
    ) -> str:
        """Rotate the selected open project's recovery key using supplied access."""
        if confirmed is not True or not is_trusted_confirmation_source(confirmation_source):
            raise PermissionError("Rotating a project recovery key requires trusted confirmation.")
        if (password is None) == (recovery_key is None):
            raise ValueError("Enter either a password or a recovery key.")
        proof = password if password is not None else recovery_key
        if not isinstance(proof, str) or not proof:
            raise ValueError("Enter either a password or a recovery key.")
        with self._mutation_lock:
            self._ensure_project_open()
            db = self._project_store.db
            with db._project_store_lock():
                self._require_unlocked_credential_target(target)
                if password is not None:
                    return db.reset_recovery_key_with_password(proof)
                return db.rotate_recovery_key(proof)

    @contextmanager
    def rename_project_reopener(
        self, original_root: Path, renamed_root: Path, *, confirmed: bool, confirmation_source: str,
    ) -> Iterator[Callable[[bool], None]]:
        """Authorize reopening the same unlocked project during one folder rename.

        The callback selects activation or rollback. Its roots and credentials
        come from this engine scope, and the callback expires when it exits.
        """
        if confirmed is not True or not is_trusted_confirmation_source(confirmation_source):
            raise PermissionError("Project rename requires trusted confirmation.")
        with self._mutation_lock:
            self._ensure_project_open()
            original = original_root.resolve()
            renamed = renamed_root.resolve()
            if (original_root.is_symlink() or renamed_root.is_symlink() or original == renamed
                    or original.parent != renamed.parent or self._project_store.project_root.resolve() != original):
                raise ValueError("Project rename requires the open project and a distinct sibling folder.")
            project_id = self._project_store.project_id
            expected_store = weakref.ref(self._project_store)
            activated = False
            finished = False

            def reopen(rollback: bool) -> None:
                nonlocal expected_store, activated, finished
                with self._mutation_lock:
                    store = self._project_store
                    if finished or self._project_closed or store is None or store is not expected_store():
                        raise PermissionError("Project rename authorization expired.")
                    if not rollback and activated:
                        raise PermissionError("Project rename activation was already attempted.")
                    root, approved = (original_root, original) if rollback else (renamed_root, renamed)
                    if root.is_symlink() or root.resolve() != approved:
                        raise PermissionError("The authorized project rename folder changed.")
                    if rollback:
                        finished = True
                    else:
                        activated = True
                    self.open_project(root, password=store.db._password, recovery_key=store.db._recovery_key,
                        expected_project_id=project_id, device_identity_path=store.db._device_identity_path,
                        existing_only=True)
                    expected_store = weakref.ref(self._project_store)

            try:
                yield reopen
            finally:
                finished = True

    @contextmanager
    def relocate_project_reopener(
        self, original_projects_root: Path, relocated_projects_root: Path, *,
        confirmed: bool, confirmation_source: str, source: str = "user_ui",
    ) -> Iterator[ProjectRelocationReopener]:
        """Suspend, reopen, and audit the project involved in a confirmed move."""
        if confirmed is not True or not is_trusted_confirmation_source(confirmation_source):
            raise PermissionError("Project relocation requires trusted confirmation.")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("A project relocation needs its action source.")
        ticket = object()
        with self._mutation_lock:
            self._ensure_project_open()
            original_base, relocated_base = original_projects_root.resolve(), relocated_projects_root.resolve()
            original = self._project_store.project_root.resolve()
            if (original_projects_root.is_symlink() or relocated_projects_root.is_symlink()
                    or original == original_base or not original.is_relative_to(original_base)
                    or relocated_base.is_relative_to(original_base) or original_base.is_relative_to(relocated_base)):
                raise ValueError("Project relocation requires the open project and separate workspace folders.")
            relative = original.relative_to(original_base)
            project_id = self._project_store.project_id
            db = self._project_store.db
            if not db._password and not db._recovery_key:
                raise ValueError("Unlock the password-protected project before relocating it.")
            scope = (ticket, db._password, db._recovery_key, db._device_identity_path)
            self.close()
            self._relocation_reopen_access = scope
            del db, scope
        activated = False
        destination_store: weakref.ReferenceType[ProjectStore] | None = None

        def reopen(rollback: bool) -> None:
            nonlocal activated, destination_store
            with self._mutation_lock:
                access = self._relocation_reopen_access
                if access is None or access[0] is not ticket:
                    raise PermissionError("Project relocation authorization expired.")
                if not rollback and activated:
                    raise PermissionError("Project relocation activation was already attempted.")
                base, approved = ((original_projects_root, original_base) if rollback
                                  else (relocated_projects_root, relocated_base))
                root = base / relative
                if base.is_symlink() or root.is_symlink() or root.resolve() != approved / relative:
                    raise PermissionError("The authorized project relocation folder changed.")
                _, password, recovery_key, device_path = access
                if rollback:
                    self._relocation_reopen_access = None
                else:
                    activated = True
                self._open_project_locked(root, password=password, recovery_key=recovery_key,
                    expected_project_id=project_id, device_identity_path=device_path, existing_only=True)
                if not rollback:
                    destination_store = weakref.ref(self._project_store)

        def complete() -> None:
            with self._mutation_lock:
                access = self._relocation_reopen_access
                store = self._project_store
                if (
                    access is None or access[0] is not ticket or self._project_closed or store is None
                    or destination_store is None or store is not destination_store()
                    or store.project_root.resolve() != relocated_base / relative
                ):
                    raise PermissionError("The confirmed project relocation is no longer available.")
                self._relocation_reopen_access = None
                self._record_audit_event("project.relocated", {"source": source, "confirmed": True})

        try:
            yield ProjectRelocationReopener(reopen, complete)
        finally:
            with self._mutation_lock:
                access = self._relocation_reopen_access
                if access is not None and access[0] is ticket:
                    self._relocation_reopen_access = None

    def create_password_protected_project(
        self, project_root: Path, *, password: str, confirmed: bool, confirmation_source: str,
        device_identity_path: Path | None = None, display_name: str | None = None,
    ) -> CreatedProjectRecovery:
        """Initialize a new project and return its generated recovery key to the approving caller."""
        if confirmed is not True or not is_trusted_confirmation_source(confirmation_source):
            raise PermissionError("Creating a protected project requires trusted confirmation.")
        if not isinstance(password, str) or not password:
            raise ValueError("Enter a password to protect the new project.")
        _require_text_argument(display_name, "display_name", optional=True)
        from exegesis_engine.storage.sqlite_store import _mint_project_id

        with self._mutation_lock:
            if self._project_store is not None:
                raise RuntimeError("Use a fresh project session to create a protected project.")
            project_id = _mint_project_id()
            recovery_key = secrets.token_hex(32)
            self._relocation_reopen_access = None
            self._open_project_locked(project_root, password=password, recovery_key=recovery_key,
                expected_project_id=project_id, device_identity_path=device_identity_path,
                existing_only=False, initial_display_name=display_name)
            try:
                store = self._project_store
                with store.db._project_store_lock():
                    target = ProjectCredentialTarget.capture(project_root, expected_project_id=project_id)
                    if store.project_id != project_id or not store.db.verify_recovery_key(recovery_key):
                        raise ValueError("The new project recovery key could not be verified.")
                    return CreatedProjectRecovery(target, recovery_key)
            except BaseException:
                self.close()
                raise

    def open_existing_project_for_unlock(
        self, project_root: Path, *, expected_project_id: str,
        password: str | None = None, recovery_key: str | None = None,
        device_identity_path: Path | None = None,
    ) -> ProjectCredentialTarget:
        """Open an existing project and bind future credential verification to that envelope."""
        if bool(password) == bool(recovery_key):
            raise ValueError("Enter either a password or a recovery key.")
        with self._mutation_lock:
            if self._project_store is not None:
                raise RuntimeError("Use a fresh project session to unlock the selected project.")
            target = ProjectCredentialTarget.capture(project_root, expected_project_id=expected_project_id)
            self.open_project(project_root, password=password, recovery_key=recovery_key,
                expected_project_id=expected_project_id, device_identity_path=device_identity_path, existing_only=True)
            try:
                with self._project_store.db._project_store_lock():
                    self._require_unlocked_credential_target(target)
                return target
            except BaseException:
                self.close()
                raise

    def open_project(
        self, project_path: str | Path, *, password: str | None = None,
        recovery_key: str | None = None,
        expected_project_id: str | None = None,
        model_cache_dir: Path | None = None,
        device_identity_path: Path | None = None,
        existing_only: bool = False,
    ) -> ProjectState:
        """Open a project, requiring canonical storage when ``existing_only`` is set.

        Return a detached view at the time of opening. ``model_cache_dir`` is
        a compatibility argument.
        """
        with self._mutation_lock:
            self._relocation_reopen_access = None
            return self._open_project_locked(
                project_path, password=password, recovery_key=recovery_key,
                expected_project_id=expected_project_id, device_identity_path=device_identity_path,
                existing_only=existing_only,
            )

    def _open_project_locked(
        self, project_path: str | Path, *, password: str | bytes | None,
        recovery_key: str | None, expected_project_id: str | None,
        device_identity_path: Path | None, existing_only: bool,
        initial_display_name: str | None = None,
    ) -> ProjectState:
        if not isinstance(project_path, (str, Path)):
            raise TypeError("project_path must be a string or Path")
        if isinstance(project_path, str):
            _require_text_argument(project_path, "project_path")
        root = Path(project_path)
        from exegesis_engine.storage.project_store import ProjectStore
        prepared_store = ProjectStore(root, password=password, recovery_key=recovery_key,
            project_id=expected_project_id, device_identity_path=device_identity_path,
            existing_only=existing_only, initial_display_name=initial_display_name)
        prepared: list[Any] = []
        try:
            temp_audit_log, temp_retrieval_service, policy_gate = self._prepare_project_open(
                prepared_store, root, prepared
            )
        except BaseException:
            # A refused or failed open installs nothing, so it releases all it
            # prepared: the store's decrypted image, the audit log and the
            # retrieval service.
            self._discard_prepared_project(prepared_store, prepared)
            raise

        # Everything a switch replaces, so a failed open can put it all back.
        previous = self._capture_project_switch_state()
        previous_project_store = previous["components"]["project_store"]
        previous_audit_log = previous["components"]["audit_log"]
        previous_retrieval_service = previous["components"]["retrieval_service"]
        previous_open_project_id = previous["open_project_id"]

        def _rollback_project_switch(temp_log: AuditLog | None, temp_store: Any | None = None) -> None:
            if temp_store is not previous_project_store:
                self._release_project_image(temp_store)
            self._restore_project_switch_state(previous)
            if temp_retrieval_service is not previous_retrieval_service:
                close_temp_retrieval = getattr(temp_retrieval_service, "close", None)
                if callable(close_temp_retrieval):
                    try:
                        close_temp_retrieval()
                    except Exception:
                        pass
            if temp_log is not None and temp_log is not previous_audit_log:
                temp_log.close()
            if temp_store is not None and hasattr(temp_store, "close") and callable(temp_store.close):
                try:
                    temp_store.close()
                except Exception:
                    pass

        temp_project_store = None
        try:
            temp_project_store = prepared_store
            from exegesis_engine.workflow.executor.executor import AppActionExecutor, _AppActionServiceOwner

            def record_terminal_failure(event_name: str, payload: dict[str, object], *, event_id: str) -> None:
                self._record_audit_event(event_name, payload, event_id=event_id)

            def verify_decision_version(version_id: str, *, target_document_id: str | None, exact: bool) -> str | None:
                return self._verify_version_exists(version_id, target_document_id=target_document_id, exact=exact)

            def has_saved_target_patch_preview(
                patch_id: str, project_db: object, *, allow_foreground: bool,
            ) -> bool:
                return (
                    self._open_trust_db() is project_db
                    and self._has_saved_target_patch_preview(patch_id, allow_foreground=allow_foreground) is True
                )

            temp_action_executor = AppActionExecutor(
                temp_audit_log,
                policy_gate=policy_gate,
                project_db=temp_project_store.db,
                require_policy_gate=True,
                _app_action_service_owner=_AppActionServiceOwner(
                    service=self,
                    mutation_lock=lambda: self._mutation_lock,
                    is_current_executor=lambda executor: self._action_executor is executor,
                    ambient_request_id=lambda: self._current_request_id,
                    execution_principal=lambda: self.execution_principal,
                    principal_context=lambda principal: self.execution_principal_context(principal),
                    request_context=lambda request_id: self._request_context(request_id),
                    action_trace_context=lambda request: self.action_trace_context(request, reuse_current=True),
                    action_trace_depth=lambda: self.action_trace_depth(),
                    active_request_checkpoints=lambda request_id: self._active_checkpoints_for_request(request_id),
                    matches_application_autosave=lambda request: self._matches_application_autosave(request),
                    owns_project_db=lambda project_db: self._open_trust_db() is project_db,
                    basket_publication_can_defer=lambda: self._durable_basket_load_degraded is False,
                    has_stored_deferred_acceptance=lambda project_db: self._has_stored_deferred_acceptance(project_db),
                    has_deferred_acceptance_for_patch=lambda patch_id, project_db: self._has_deferred_acceptance_for_patch(
                        patch_id, project_db,
                    ),
                    has_saved_target_patch_preview=has_saved_target_patch_preview,
                    record_terminal_failure=record_terminal_failure,
                    verify_decision_version=verify_decision_version,
                ),
            )
            temp_action_executor.execution_principal = self._execution_principal
            self._register_action_handlers(temp_action_executor, opening=temp_project_store)
            opened_project_id = temp_project_store.project_id

            # Reuse one decrypted image for all keyword-index hydration.
            with temp_project_store.document_write_transaction():
                temp_project_store.db.reconcile_interrupted_project_folder_actions()
                project_items = [self._with_project_metadata(item, project_id=str(root)) for item in temp_project_store.list_project_items()]
                for item in project_items:
                    if item.item_type != "document":
                        continue
                    doc_id = _retrieval_document_id(item.id, root)
                    # Database-only projects have no Markdown projections. Build
                    # keyword retrieval from canonical encrypted content on open.
                    # The application's own log is not installed yet, so a
                    # failure is recorded in the opening project's log.
                    self._index_document_text(
                        temp_retrieval_service,
                        doc_id=doc_id,
                        doc_type=self._doc_type_for_item(item),
                        title_hint=item.label,
                        read_text=lambda item_id=item.id: temp_project_store.read_document(item_id)[1],
                        record_failure=lambda metadata: temp_audit_log.record(
                            name="indexing.failed", metadata=self._redact_audit_metadata(metadata)
                        ),
                    )

            # Install the project's components now that initialization has succeeded
            audit_sink = lambda name, metadata: self._record_audit_event(name, metadata)
            self._install_project_components({
                "project_store": temp_project_store,
                "audit_log": temp_audit_log,
                "retrieval_service": temp_retrieval_service,
                "action_executor": temp_action_executor,
                "patch_audit_log": temp_audit_log,
                "patch_audit_sink": audit_sink,
                "revise_project_binding": ReviseProjectBinding(
                    temp_audit_log, audit_sink, policy_gate, self._confidentiality_profile,
                ),
            })
            self._project_closed = False

            if self._buffered_audit_events:
                buffered = list(self._buffered_audit_events)
                self._buffered_audit_events.clear()
                for buf_name, buf_meta, buf_time in buffered:
                    # A buffered event keeps the request that made it, not the
                    # request that opened the project.
                    buffered_request_id = buf_meta.get("request_id") if isinstance(buf_meta, dict) else None
                    if isinstance(buffered_request_id, str) and buffered_request_id:
                        request_token = _current_request_id_var.set(buffered_request_id)
                        try:
                            self._record_audit_event(buf_name, buf_meta, when=buf_time)
                        finally:
                            _current_request_id_var.reset(request_token)
                    else:
                        self._record_audit_event(buf_name, buf_meta, when=buf_time)

            self._reconcile_pending_generated_a2ui_actions()

            self.state.project = ProjectState(
                current_project_id_or_path=str(root),
                project_items=[item for item in project_items if item.item_type == "document"],
                open_document_id=None,
                sessions=[item for item in project_items if item.item_type == "session"],
            )
            self.state.document = DocumentState()
            self._pending_document_mutation_metadata = None
            if (
                previous_project_store is not None or previous_open_project_id is not None
            ) and previous_open_project_id != opened_project_id:
                # Another project: nothing proposed, resolved, carded or cached
                # for the previous one may stand beside this one's documents.
                # The same project reopened at a new root keeps its proposals.
                self._restore_project_session_state(self._fresh_project_session_state())
            self._open_project_id = opened_project_id
            self.state.basket = self._load_durable_basket_state()
            view = self.state.project.snapshot()
            self._record_audit_event(
                "project.opened",
                {"project_path": str(root), "document_count": len(self.state.project.project_items)},
            )
        except Exception:
            _rollback_project_switch(temp_audit_log, temp_project_store)
            raise

        self._project_opening = (object(), view)
        if previous_audit_log is not None and previous_audit_log is not temp_audit_log:
            previous_audit_log.close()
        if previous_retrieval_service is not None and previous_retrieval_service is not temp_retrieval_service:
            close_retrieval = getattr(previous_retrieval_service, "close", None)
            if callable(close_retrieval):
                close_retrieval()
        if previous_project_store is not temp_project_store:
            self._release_project_image(previous_project_store)
        return view

    def _prepare_project_open(
        self, prepared_store: Any, root: Path, prepared: list[Any],
    ) -> tuple[AuditLog, Any, Any]:
        """The audit log, retrieval service and policy gate of a project being opened.

        Each resource is added to prepared as soon as it exists, so the caller
        can release what was built when this raises, including when the policy
        refuses the open.
        """
        temp_audit_log = AuditLog(
            root / ".exegesis-ui-audit",
            encryption_key=prepared_store.db.domain_subkey("ui_audit_v1"),
            project_id=prepared_store.get_project_id(),
        )
        prepared.append(temp_audit_log)
        temp_audit_log.record = functools.partial(  # type: ignore[assignment]
            self._record_routed_to_checkpoints, temp_audit_log.record
        )
        from exegesis_engine.retrieval.trust_service import TrustRetrievalService
        temp_retrieval_service = TrustRetrievalService(prepared_store, audit_log=temp_audit_log)
        prepared.append(temp_retrieval_service)

        profile = self._confidentiality_profile
        llm_url: str | None = None
        try:
            llm_url = self._resolve_llm_url() or DEFAULT_LOCAL_LLM_BASE_URL
            policy_gate = self._policy_gate_for_endpoint(profile, llm_url)
            policy_gate.enforce_localhost_llm()
            if self._model_adapter is not None:
                policy_gate.enforce_adapter_locality(self._model_adapter)
        except (ValueError, TypeError, PermissionError) as exc:
            reason_code = (
                "invalid_model_endpoint"
                if isinstance(exc, (ValueError, TypeError))
                else "locality_policy_violation"
            )
            temp_audit_log.record(
                name="system.project_open.refused",
                metadata=self._redact_audit_metadata(
                    self._model_endpoint_refusal_metadata(profile, llm_url, reason_code, exc)
                ),
            )
            if isinstance(exc, PermissionError):
                raise
            raise PermissionError(f"Confidential profile requires valid localhost endpoint: {exc}") from exc
        return temp_audit_log, temp_retrieval_service, policy_gate

    def _record_routed_to_checkpoints(
        self, orig_record: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """Record through an opened project's audit log and route the event id.

        open_project installs this over the log's own record. It fixes the
        event id, adds the ambient request id, and adds the event to the
        active checkpoints that claim it so a rollback can remove it.
        """
        raw_target_id = kwargs.get("event_id")
        if raw_target_id is None and len(args) > 1 and isinstance(args[1], dict):
            raw_target_id = args[1].get("event_id")
        elif raw_target_id is None and "metadata" in kwargs and isinstance(kwargs["metadata"], dict):
            raw_target_id = kwargs["metadata"].get("event_id")
        target_event_id = sanitize_audit_event_id(raw_target_id)
        kwargs["event_id"] = target_event_id
        name = kwargs.get("name") if "name" in kwargs else (args[0] if args else "")
        metadata = kwargs.get("metadata") if "metadata" in kwargs else (args[1] if len(args) > 1 else {})
        if isinstance(metadata, dict):
            metadata = dict(metadata)
            eff_req = _current_request_id_var.get()
            if eff_req:
                metadata["request_id"] = eff_req
            if "event_id" in metadata:
                metadata["event_id"] = target_event_id
            if "metadata" in kwargs:
                kwargs["metadata"] = metadata
            elif len(args) > 1:
                args = (args[0], metadata) + args[2:]

        if self._active_checkpoints:
            lock = self._active_checkpoints_lock
            with (lock or nullcontext()):
                checkpoints = [
                    cp
                    for cp in list(self._active_checkpoints)
                    if getattr(cp, "_is_active", False)
                ]
                has_request_id = bool(metadata and metadata.get("request_id"))
                if has_request_id:
                    for cp in checkpoints:
                        if cp.belongs_to_target(name, metadata or {}):
                            cp.captured_audit_event_ids.add(target_event_id)
                else:
                    # An event without a request id belongs to the innermost
                    # checkpoint that claims it. Capturing it in every active
                    # checkpoint would let one operation's rollback delete
                    # provenance owned by a concurrent operation.
                    for cp in reversed(self._operation_active_checkpoints()):
                        if cp.belongs_to_target(name, metadata or {}):
                            cp.captured_audit_event_ids.add(target_event_id)
                            break

        return orig_record(*args, **kwargs)

    def _project_components(self) -> dict[str, Any]:
        """The objects open_project installs for a project, as installed now."""
        patch_service = self._patch_service
        revise_service = self._revise_service
        return {
            "project_store": self._project_store,
            "audit_log": self._audit_log,
            "retrieval_service": self._retrieval_service,
            "action_executor": self._action_executor,
            "patch_audit_log": patch_service.audit_log if patch_service is not None else None,
            "patch_audit_sink": patch_service.audit_sink if patch_service is not None else None,
            "revise_project_binding": revise_service.project_binding() if revise_service is not None else None,
        }

    def _install_project_components(self, components: dict[str, Any]) -> None:
        """Install every object of _project_components at once."""
        self._project_store = components["project_store"]
        self._audit_log = components["audit_log"]
        self._retrieval_service = components["retrieval_service"]
        self._action_executor = components["action_executor"]
        patch_service = self._patch_service
        revise_service = self._revise_service
        if patch_service is not None and (revise_service is None or not revise_service.uses_patch_service(patch_service)):
            patch_service.audit_log = components["patch_audit_log"]
            patch_service.audit_sink = components["patch_audit_sink"]
        if revise_service is not None and components["revise_project_binding"] is not None:
            revise_service.install_project_binding(components["revise_project_binding"])

    def _capture_project_switch_state(self) -> dict[str, Any]:
        """Everything open_project replaces, for _restore_project_switch_state."""
        return {
            "components": self._project_components(),
            "project_closed": self._project_closed,
            "project": self.state.project,
            "document": self.state.document,
            "basket": self.state.basket,
            "pending_document_mutation_metadata": self._pending_document_mutation_metadata,
            "durable_basket_load_degraded": self._durable_basket_load_degraded,
            "manual_basket_load_degraded": self._manual_basket_load_degraded,
            "manual_basket_basis": self._manual_basket_basis,
            "promotion_basket_basis": self._promotion_basket_basis,
            "buffered_audit_events": list(self._buffered_audit_events),
            "open_project_id": self._open_project_id,
            "session": self._project_session_state(),
        }

    def _restore_project_switch_state(self, snapshot: dict[str, Any]) -> None:
        self._project_closed = snapshot["project_closed"]
        self._install_project_components(snapshot["components"])
        self.state.project = snapshot["project"]
        self.state.document = snapshot["document"]
        self.state.basket = snapshot["basket"]
        self._pending_document_mutation_metadata = snapshot["pending_document_mutation_metadata"]
        self._durable_basket_load_degraded = snapshot["durable_basket_load_degraded"]
        self._manual_basket_load_degraded = snapshot["manual_basket_load_degraded"]
        self._manual_basket_basis = snapshot["manual_basket_basis"]
        self._promotion_basket_basis = snapshot["promotion_basket_basis"]
        self._buffered_audit_events.clear()
        self._buffered_audit_events.extend(snapshot["buffered_audit_events"])
        self._open_project_id = snapshot["open_project_id"]
        self._restore_project_session_state(snapshot["session"])

    def _project_session_state(self) -> dict[str, Any]:
        """The in-memory state that belongs to the open project's session."""
        return {
            "pending_patches": self._pending_patches,
            "resolved_patches": self._resolved_patches,
            "unpersisted_applied_patches": self._unpersisted_applied_patches,
            "durable_publications": self._durable_publications,
            "workflow": self.state.workflow,
            "last_validated_card": self._last_validated_card,
        }

    @staticmethod
    def _fresh_project_session_state() -> dict[str, Any]:
        return {
            "pending_patches": {},
            "resolved_patches": {},
            "unpersisted_applied_patches": [],
            "durable_publications": {},
            "workflow": WorkflowState(),
            "last_validated_card": None,
        }

    def _restore_project_session_state(self, session_state: dict[str, Any]) -> None:
        self._pending_patches = session_state["pending_patches"]
        self._resolved_patches = session_state["resolved_patches"]
        self._unpersisted_applied_patches = session_state["unpersisted_applied_patches"]
        self._durable_publications = session_state["durable_publications"]
        self.state.workflow = session_state["workflow"]
        self._last_validated_card = session_state["last_validated_card"]

    def _discard_prepared_project(self, prepared_store: Any, prepared: list[Any]) -> None:
        """Release what an open prepared before it was refused or failed."""
        for resource in reversed(prepared):
            close = getattr(resource, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        self._release_project_image(prepared_store)

    @staticmethod
    def _release_project_image(store) -> None:
        clear = getattr(getattr(store, "db", None), "clear_decrypted_cache", None)
        if callable(clear):
            clear()

    def close(self) -> None:
        """Release the open project's resources and drop the service's hold on them.

        The service refuses workflow actions afterwards until a project is opened
        again, so a reference kept past the close cannot change the project
        without the application's own audit log. The store, which holds the
        project's password, recovery key and derived keys, is dropped with the
        executor, retrieval service and audit log, so after a lock the service
        no longer keeps that key material reachable. Python cannot erase the
        bytes; only the references are dropped. The open project's id and its
        session state stay, so reopening the same project (a rename or a
        relocation) keeps its proposals.
        """
        with self._mutation_lock:
            self._relocation_reopen_access = None
            self._project_closed = True
            self._project_opening = None
            self._manual_basket_basis = None
            self._promotion_basket_basis = None
            project_store = self._project_store
            retrieval_service = self._retrieval_service
            audit_log = self._audit_log
            # The sinks, policy gate and profile hold no key material and stay, so
            # the revise service keeps enforcing the gate it was given.
            components = self._project_components()
            revise_binding = components["revise_project_binding"]
            self._install_project_components({
                **components,
                "project_store": None,
                "audit_log": None,
                "retrieval_service": None,
                "action_executor": None,
                "patch_audit_log": None,
                "revise_project_binding": replace(revise_binding, audit_log=None) if revise_binding is not None else None,
            })
            close_retrieval = getattr(retrieval_service, "close", None)
            if callable(close_retrieval):
                close_retrieval()
            if audit_log is not None:
                audit_log.close()
            self._release_project_image(project_store)

    def shutdown(self) -> None:
        """Explicit application shutdown hook for project-scoped resources."""
        self.close()

    def list_project_items(self) -> list[ProjectItem]:
        if self._project_store is None:
            return []
        existing_session_metadata = {
            item.id: dict(item.metadata)
            for item in self.state.project.sessions
            if item.metadata
        }
        items = [self._with_project_metadata(item) for item in self._project_store.list_project_items()]
        self.state.project.project_items = [item for item in items if item.item_type == "document"]
        self.state.project.sessions = [
            self._state_project_item(item, existing_session_metadata.get(item.id, item.metadata))
            for item in items
            if item.item_type == "session"
        ]
        return [replace(item, metadata=ReadOnlyMetadata(item.metadata)) for item in items]

    @staticmethod
    def _state_project_item(item: Any, metadata: dict[str, Any]) -> ProjectItem:
        """The app state's ``ProjectItem`` for ``item`` with ``metadata``.

        ``item`` is the store's ``ProjectItem`` (a separate class with the same
        fields) or an app-state one. Its identity fields are copied; the
        metadata is the caller's, so each caller states what the item carries.
        """
        return ProjectItem(
            id=item.id,
            label=item.label,
            item_type=item.item_type,
            path=item.path,
            metadata=metadata,
        )

    def _with_project_metadata(self, item: ProjectItem, project_id: str | None = None) -> ProjectItem:
        project_id = project_id or self.state.project.current_project_id_or_path
        metadata = dict(item.metadata)
        if project_id is not None:
            metadata.setdefault("project_id_or_path", project_id)
        return self._state_project_item(item, metadata)

    def _normalize_open_document_id(self, document_id: str, *, project_root: Path | None = None) -> str:
        """Map an absolute in-project path to its project-root-relative document id.

        The candidate is deliberately never ``resolve()``d: following symlinks here
        would hand ``ProjectStore`` the *target* id, so the store's own symlink
        guards would inspect a path the caller never named. Only the project root
        is resolved, to absorb platform aliases such as macOS ``/var`` ->
        ``/private/var``; ``ProjectStore.__init__`` already rejects a project root
        that uses any non-platform symlink alias.
        """
        candidate = Path(document_id)
        if not candidate.is_absolute():
            return document_id
        if project_root is None:
            project_root = self._project_store.project_root
        relative = _path_relative_to_project_root(candidate, project_root)
        if relative is None:
            raise ValueError(
                f"document path must remain inside the open project: {document_id!r}"
            )
        if ".." in relative.parts:
            raise ValueError(
                f"document path contains non-canonical segments: {document_id!r}"
            )
        return relative.as_posix()

    @contextmanager
    def proposal_editor_staging(self, *, retain_on_success: bool = True) -> Iterator[None]:
        """Stage editor state for synchronous workflows, restoring it on failure."""
        with self._mutation_lock:
            project = self.state.project
            open_document_id = project.open_document_id
            editor = self.state.document
            before = copy.deepcopy(editor)
            pending_acceptance = self._pending_document_mutation_metadata
            succeeded = False
            try:
                yield
                succeeded = True
            finally:
                if (not succeeded or not retain_on_success) and self.state.project is project:
                    self.state.document = editor if editor == before else before
                    project.open_document_id = open_document_id
                    self._pending_document_mutation_metadata = pending_acceptance

    def open_document(self, document_id: str, *, discard_unsaved: bool = False) -> DocumentSnapshot:
        """Open an active document and return a snapshot, preserving edits until saved or discarded."""
        return self._open_document_locked(document_id, discard_unsaved=discard_unsaved)

    def _open_document_locked(
        self,
        document_id: str,
        *,
        discard_unsaved: bool = False,
        opening: ProjectStore | None = None,
    ) -> DocumentSnapshot:
        """Open a document from the given opening, or from the service store when none is given."""
        _require_text_argument(document_id, "document_id")
        if not isinstance(discard_unsaved, bool):
            raise TypeError("discard_unsaved must be a boolean")
        with self._mutation_lock:
            self._ensure_project_open()
            document_id = self._normalize_open_document_id(
                document_id, project_root=None if opening is None else opening.project_root,
            )
            current = self.state.document
            current_id = current.current_document_id
            deferred = [
                (patch, resolution)
                for patch, resolution in self._unpersisted_applied_patches
                if (resolution is None or resolution.decision == "accepted")
                and self._document_identities_match(
                    patch.target_document_id or current_id, current_id, opening=opening,
                )
            ]
            unsaved = current.dirty or self._pending_document_mutation_metadata is not None or bool(deferred)
            store = self._project_store if opening is None else opening
            with store._project_store_lock():
                _, content = store.read_document(document_id)
                if unsaved and not discard_unsaved:
                    # Read and version lookup both follow current-label intent.
                    # The saved version binds the active buffer when a label is reused.
                    if self._stored_version_id(current.last_saved_version_id, document_id, opening=opening):
                        return current.snapshot()
                    raise RuntimeError("The current document has unsaved changes. Save or discard them before switching.")

                history = store.db.get_document_history(document_id, limit=1)
                next_document = DocumentState(
                    current_document_id=document_id,
                    current_document_content=content,
                    last_saved_version_id=str(history[0]["version_id"]) if history else None,
                )
                self._record_audit_event(
                    "document.opened",
                    {"doc_id": document_id, "content_length": len(content)},
                )
            self.state.project.open_document_id = document_id
            self.state.document = next_document
            self._pending_document_mutation_metadata = None
            if deferred:
                discarded_patch_ids = {patch.patch_id for patch, _ in deferred}
                self._unpersisted_applied_patches = [
                    (patch, resolution)
                    for patch, resolution in self._unpersisted_applied_patches
                    if patch.patch_id not in discarded_patch_ids
                ]
            return next_document.snapshot()

    def save_to_project(
        self,
        card_id: str,
        *,
        category: str | None = None,
        title: str | None = None,
        relative_path: str | None = None,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        _require_text_argument(card_id, "card_id")
        _require_text_argument(category, "category", optional=True)
        _require_text_argument(title, "title", optional=True)
        _require_text_argument(relative_path, "relative_path", optional=True)
        self._validate_metadata(metadata)
        self._ensure_project_open()
        caller_metadata = _sanitize_caller_action_metadata(metadata)

        effective_source = self._enclosing_action_source() if source is None else source
        if effective_source is None:
            self._resolve_action_confirmation(confirm, caller_metadata, default=False)
            effective_source = _DefaultRequestSource.OMITTED.value
            effective_confirm, confirmation_channel = None, None
        else:
            effective_confirm, confirmation_channel = self._resolve_wrapper_confirmation(
                confirm, caller_metadata, source=effective_source, confirmation_source=confirmation_source,
                default=False,
            )
            if confirm is None and not is_trusted_confirmation_source(effective_source):
                effective_confirm = False

        return self._execute_action(
            action_id="save_to_project",
            payload={
                "card_id": card_id,
                "category": category,
                "title": title,
                "relative_path": relative_path,
                "metadata": caller_metadata,
                "confirm": effective_confirm,
                "confirmed": effective_confirm,
                "confirmation_source": confirmation_channel,
            },
            result_key="project_item",
            confirmed=effective_confirm,
            source=effective_source,
        )

    def _save_to_project_internal(
        self,
        *,
        card_id: str,
        request_id: str,
        category: str | None = None,
        title: str | None = None,
        relative_path: str | None = None,
        metadata: dict[str, object] | None = None,
        opening: ProjectStore | None = None,
    ) -> ProjectItem:
        card = next((c for c in self.state.workflow.cards if c.id == card_id), None)
        if card is None:
            raise ValueError(f"workflow card not found: {card_id!r}")

        effective_category = category or ("Memos" if card.card_type == "plan" else "Drafts")
        effective_title = title or card.title or "Untitled Card"
        effective_doc_type = card.card_type

        target_path = relative_path or self._deduped_category_document_path(
            effective_category, effective_title, opening=opening,
        )
        mutation_metadata = self._trusted_workflow_card_save_metadata(
            card,
            caller_metadata=metadata,
            opening=opening,
        )

        checkpoint = _SaveToProjectCheckpoint(self, doc_id=target_path, request_id=request_id, opening=opening)
        try:
            project_item = self._create_document_internal(
                category=effective_category,
                title=effective_title,
                content=card.body,
                document_type=effective_doc_type,
                relative_path=target_path,
                trusted_metadata=mutation_metadata,
                document_event_id=checkpoint.create_event_id,
                opening=opening,
            )

            if metadata:
                project_item.metadata.update(metadata)

            provenance = {
                "action": "save_to_project",
                "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                "card_id": card.id,
                "card_type": card.card_type,
                "doc_id": project_item.id,
                "saved_document": self._text_provenance(card.body, prefix="document_content"),
            }

            self._record_workflow_action(
                action="save_to_project",
                request={
                    "card_id": card_id,
                    "category": effective_category,
                    "title": effective_title,
                    "relative_path": relative_path,
                },
                result={
                    "doc_id": project_item.id,
                    "provenance": provenance,
                }
            )

            self._record_audit_event("workflow.save_to_project", {
                "card_id": card.id,
                "doc_id": project_item.id,
                "category": effective_category,
                "document_type": effective_doc_type,
            })

            self._record_workflow_provenance("save_to_project", provenance)

            self._release_checkpoint_outside_executor(checkpoint)

            return project_item
        except Exception as err:
            self._rollback_checkpoint(checkpoint, err, "save_to_project", {"card_id": card_id})
            raise

    def _record_relayed_model_text_run(self, *, action: str, content: str) -> str:
        """Record the run behind text a model sent in a request that names no run of its own.

        A model's tool call can carry a document's text as an argument. The text
        is the model's, so it is stored as model-origin, through a run whose
        output is that text; which model produced it is not known here.
        """
        instruction_id = self.record_instruction_message(
            f"Document text sent in a model's {action} request",
            origin="app_action",
            metadata={"action": action, "model_source": "tool_argument"},
        )
        run_id = f"relay-run-{uuid.uuid4().hex[:12]}"
        self.record_model_run(
            model_run_id=run_id,
            model_id="unknown",
            instruction_message_id=instruction_id,
            output_text=content,
            metadata={"action": action, "model_source": "tool_argument"},
        )
        if not self.verify_model_run_link(run_id):
            raise ValueError("relayed model text produced an unverifiable model run")
        return run_id

    def _relayed_model_text_save_metadata(
        self, *, content: str, caller_metadata: dict[str, object] | None
    ) -> dict[str, Any]:
        """Save attribution for a model-sourced save whose text names no run: the model's, through a recorded run."""
        run_id = self._record_relayed_model_text_run(action="save_document", content=content)
        return self._trusted_workflow_card_save_metadata(
            WorkflowCard(
                id=run_id,
                card_type="draft",
                title=str(self.state.document.current_document_id or "document"),
                body=content,
                metadata={
                    "generation_mode": "model",
                    "model_outcome": "success",
                    "model_dispatched": True,
                    "model_run_id": run_id,
                },
            ),
            caller_metadata=caller_metadata,
        )

    def _trusted_workflow_card_save_metadata(
        self,
        card: WorkflowCard,
        *,
        caller_metadata: dict[str, object] | None,
        opening: ProjectStore | None = None,
    ) -> dict[str, Any]:
        """Build signed save attribution from the stored card and trust store.

        The public action payload is not an attribution source. Model authorship
        is accepted only when the internally retained card has explicit success
        markers and its producing run still resolves through the canonical
        model-run/instruction records.
        """
        project_db = self._open_trust_db() if opening is None else opening.db
        if project_db is None:
            raise RuntimeError("Project store is required before saving workflow cards")

        mutation_metadata: dict[str, Any] = dict(
            _sanitize_caller_action_metadata(caller_metadata) or {}
        )
        human_commit = project_db.local_human_mutation_metadata()
        mutation_metadata.update(human_commit)
        mutation_metadata.update(
            {
                "origin_actor_kind": "human",
                "actor_kind": "human",
                "content_origin_actor": "human",
                "decision_actor": self.execution_principal,
                "committed_by": human_commit["author_principal_id"],
            }
        )

        card_metadata = card.metadata if isinstance(card.metadata, dict) else {}
        raw_initiator = card_metadata.get("initiator")
        mutation_metadata["initiated_by"] = self.resolve_execution_principal(
            raw_initiator if isinstance(raw_initiator, str) else None
        )

        is_model_output = (
            card_metadata.get("generation_mode") == "model"
            and card_metadata.get("model_outcome") == "success"
            and card_metadata.get("model_dispatched") is True
        )
        if not is_model_output:
            return mutation_metadata

        run_ids = {
            value.strip()
            for key in ("model_run_id", "source_run_id")
            if isinstance((value := card_metadata.get(key)), str) and value.strip()
        }
        if len(run_ids) != 1:
            raise ValueError(
                "model-generated workflow card must identify exactly one producing run"
            )
        model_run_id = next(iter(run_ids))
        model_run = project_db.read_verified_model_run(model_run_id)
        if model_run is None:
            raise ValueError(
                "model-generated workflow card producing run is not linked to a verified instruction"
            )

        instruction_message_id = model_run.instruction_message_id
        if not isinstance(instruction_message_id, str) or not instruction_message_id:
            raise ValueError(
                "model-generated workflow card producing run is missing instruction linkage"
            )
        raw_card_instruction_id = (
            card_metadata.get("model_request_instruction_message_id")
            or card_metadata.get("instruction_message_id")
        )
        if raw_card_instruction_id is not None:
            if not isinstance(raw_card_instruction_id, str):
                raise TypeError("workflow card instruction_message_id must be a string")
            if (
                self._canonical_model_instruction_id(raw_card_instruction_id)
                != instruction_message_id
            ):
                raise ValueError(
                    "workflow card instruction linkage conflicts with its producing run"
                )

        producing_model_id = model_run.model_id
        if not isinstance(producing_model_id, str) or not producing_model_id:
            raise ValueError("model-generated workflow card producing run is missing model identity")
        raw_card_model_id = card_metadata.get("producing_model_id")
        if raw_card_model_id not in (None, "unknown") and raw_card_model_id != producing_model_id:
            raise ValueError(
                "workflow card model identity conflicts with its producing run"
            )

        mutation_metadata.update(
            {
                "content_origin_actor": "model",
                "model_run_id": model_run_id,
                "model_id": producing_model_id,
                "instruction_message_id": instruction_message_id,
            }
        )
        for key, value in (
            ("instruction_hash", model_run.instruction_hash),
            ("session_id", model_run.session_id),
        ):
            if isinstance(value, str) and value:
                mutation_metadata[key] = value
        return mutation_metadata

    def save_document(
        self,
        content: str | None = None,
        *,
        confirm: bool | None = None,
        metadata: dict | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
        document_id: str | None = None,
    ) -> DocumentSnapshot:
        """Save the open document with explicit confirmation from a named requester.

        A caller that names document_id is refused unless it is the open
        document, so a save cannot land in a document another caller opened
        in between.
        """
        _require_text_argument(
            content,
            "content",
            optional=True,
            allow_blank=True,
            type_message="content must be a string or None",
        )
        if document_id is not None and not isinstance(document_id, str):
            raise TypeError("document_id must be a string or None")
        self._validate_metadata(metadata)
        self._ensure_project_open()
        if self.state.document.current_document_id is None:
            raise RuntimeError("Document must be opened before saving")
        caller_metadata = _sanitize_caller_action_metadata(metadata)
        effective_source = self._enclosing_action_source() if source is None else source
        effective_confirm, confirmation_channel = self._resolve_wrapper_confirmation(
            confirm, caller_metadata, source=effective_source, confirmation_source=confirmation_source,
            default=False,
        )
        if effective_source is None:
            effective_source = _DefaultRequestSource.OMITTED.value
            effective_confirm, confirmation_channel = None, None
        # A channel label does not give model or provider metadata authority to confirm.
        elif confirm is None and not is_trusted_confirmation_source(effective_source):
            effective_confirm = False
        payload: dict[str, Any] = {
            "content": content,
            "metadata": caller_metadata,
            "confirm": effective_confirm,
            "confirmed": effective_confirm,
            "confirmation_source": confirmation_channel,
        }
        if document_id is not None:
            payload["document_id"] = document_id
        return self._execute_action(
            action_id="save_document",
            payload=payload,
            result_key="document_state",
            confirmed=effective_confirm,
            source=effective_source,
        )

    def _require_named_save_target(self, document_id: str, *, store: ProjectStore) -> None:
        """Bind the requested name and the save destination to the open buffer.

        The caller holds the mutation and project store locks through the save.
        """
        _require_text_argument(document_id, "document_id")
        error = "document_id is not the open document; open it before saving"
        try:
            requested_id = self._normalize_open_document_id(document_id, project_root=store.project_root)
        except ValueError:
            raise ValueError(error) from None
        current = self.state.document
        if not named_save_target_matches(
            store,
            requested_id=requested_id,
            editor_document_id=current.current_document_id,
            editor_version_id=current.last_saved_version_id,
        ):
            raise ValueError(error)

    def _save_reviewed_editor_buffer(
        self, content: str, *, document_id: str, source: str,
    ) -> DocumentSnapshot:
        """Save the local editor buffer on behalf of a reviewed Notebook request."""
        if not is_model_or_provider_source(source):
            raise PermissionError("The editor save requires a reviewed Notebook request.")
        with self.proposal_editor_staging():
            store = self._project_store
            if store is None:
                raise RuntimeError("Open a project before saving a document.")
            with store._project_store_lock():
                self.open_document(document_id)
                self._require_named_save_target(document_id, store=store)
                self._update_document_content(content, author=self._execution_principal)
                return self.save_document(
                    document_id=document_id, source=source, confirm=True, confirmation_source="user_ui",
                )

    def _matches_application_autosave(self, request: _ApplicationAutosaveRequest) -> bool:
        """Check the request against the live editor while the mutation lock is held."""
        return request.matches_dirty_editor(self.state.document)

    def _autosave_edited_document(self, content: str, *, document_id: str) -> DocumentSnapshot:
        """Persist buffered editor input under the application's passive save action."""
        _require_text_argument(content, "content", allow_blank=True)
        _require_text_argument(document_id, "document_id")
        with self._mutation_lock:
            self._ensure_project_open()
            if not self._document_identities_match(document_id, self.state.document.current_document_id):
                raise ValueError("document_id is not the open document; open it before autosave")
            if self._action_trace_stack_var.get():
                raise RuntimeError("Editor autosave cannot run inside another action")
            document = self._update_document_content(content)
            if not document.dirty:
                return document.snapshot()
            return self._execute_action(
                action_id="save_document",
                payload={},
                result_key="document_state",
                source="autosave",
                principal=document.dirty_author,
                _autosave_document=document,
            )

    def _write_accepted_proposal_version(
        self,
        store: ProjectStore,
        doc_id: str,
        acceptance: _PendingAcceptance,
        previous_version: tuple[str, str] | None,
        accepted_versions: dict[str, str],
    ) -> tuple[str, str]:
        """Write the version an earlier unsaved acceptance left, and close its proposal.

        Called inside the admitted store transaction, before the save's own write.
        """
        content = acceptance.expected_content
        metadata = dict(acceptance.mutation_metadata)
        proposal_id = acceptance.proposal_id
        superseded: str | None = None
        if previous_version is not None and metadata.get("proposal_id"):
            superseded = str(metadata["proposal_id"])
            metadata, proposal_id = self._rebase_proposal_onto_version(
                store, metadata, previous_version, content, accepted_range=acceptance.accepted_range,
            )
        with self._capture_document_mutation("document.written"):
            store.write_document(doc_id, content, metadata=model_storage_metadata(metadata))
        history = store.db.get_document_history(doc_id, limit=1)
        version_id = str(history[0]["version_id"])
        self._register_document_version_with_active_checkpoints(version_id)
        if proposal_id and self._close_accepted_proposal(store, acceptance, proposal_id, version_id):
            accepted_versions[acceptance.patch_id] = version_id
        if superseded:
            self._supersede_rebased_proposal(store, superseded, version_id)
        self._replace_published_patch_version(acceptance.patch_id, version_id)
        return version_id, content

    def _replace_published_patch_version(self, patch_id: str | None, version_id: str) -> None:
        patch = self._pending_patches.get(patch_id) if patch_id else None
        if patch is not None:
            self._pending_patches[patch.patch_id] = replace(
                patch, metadata={**patch.metadata, PatchMetadataKey.RESULTING_VERSION_ID: version_id}
            )

    def _rebase_proposal_onto_version(
        self,
        store: ProjectStore,
        metadata: dict[str, Any],
        previous_version: tuple[str, str],
        new_content: str,
        *,
        accepted_range: tuple[int, int],
    ) -> tuple[dict[str, Any], str]:
        """Record a proposal's replacement against the version just written for an earlier one.

        A proposal names the version it was made against and the span it
        replaces there. Once an earlier accepted proposal is written as its own
        version, a later one is recorded again against that version, with the
        same model run, instruction and replacement, so the store can check it.
        The reviewed range disambiguates repeated text in the previous version.
        """
        db = store.db
        original_id = str(metadata["proposal_id"])
        original = db.get_proposal(original_id)
        if original is None:
            raise ValueError(f"accepted proposal {original_id!r} is not on record")
        original_meta = original.get("metadata") if isinstance(original.get("metadata"), dict) else {}
        if original_meta.get("block_insert"):
            raise ValueError("an inserted block cannot be saved together with another accepted proposal; save after each")
        run = db.get_model_run(original["model_run_id"]) if original.get("model_run_id") else None
        replacement = original.get("proposed_content")
        if replacement is None:
            replacement = (run or {}).get("output_text")
        previous_id, previous_content = previous_version
        if not isinstance(replacement, str):
            raise ValueError(f"accepted proposal {original_id!r} has no recorded replacement")
        start, end = accepted_range
        if (
            not 0 <= start <= end <= len(previous_content)
            or end - start != original["affected_end_char"] - original["affected_start_char"]
            or previous_content[:start] + replacement + previous_content[end:] != new_content
        ):
            raise ValueError(
                f"accepted proposal {original_id!r} no longer applies to the version saved before it; save after each acceptance"
            )
        rebased_id = f"{original_id}-on-{previous_id[:12]}"
        recorded = self._persist_proposal(
            rebased_id,
            original["document_id"],
            base_version_id=previous_id,
            instruction_message_id=original.get("instruction_message_id"),
            model_run_id=original.get("model_run_id"),
            status="pending",
            proposal_type=original.get("proposal_type") or "patch",
            proposed_content=replacement,
            affected_start_char=start,
            affected_end_char=end,
            metadata={**original_meta, "rebased_from_proposal_id": original_id},
            opening=store,
        )
        self._register_proposal_mutation_with_active_checkpoints(rebased_id, recorded)
        return {**metadata, "proposal_id": rebased_id}, rebased_id

    def _supersede_rebased_proposal(self, store: ProjectStore, original_id: str, version_id: str) -> None:
        original = store.db.get_proposal(original_id)
        if original is None or original.get("status") != "pending":
            return
        self._persist_proposal_decision(
            proposal_id=original_id,
            decision="superseded",
            decision_actor="system",
            decision_reason=f"recorded again against version {version_id}",
            opening=store,
        )

    def _has_stored_deferred_acceptance(self, project_db: Any) -> bool:
        """Whether the editor is holding an acceptance for this encrypted project."""
        return (
            self._open_trust_db() is project_db
            and self.state.document.current_document_id is not None
            and any(
                isinstance(resolution, PatchResolution)
                and resolution.decision == "accepted"
                and not resolution.persisted
                and patch.metadata.get("proposal_id")
                for patch, resolution in self._unpersisted_applied_patches
            )
        )

    def _has_deferred_acceptance_for_patch(self, patch_id: str, project_db: Any) -> bool:
        """Whether this editor patch can publish with the prior accepted edit."""
        patch = self._pending_patches.get(patch_id)
        earlier = self._pending_document_mutation_metadata
        return (
            earlier is not None and not earlier.defer_proposal_finalization and patch is not None
            and self._has_stored_deferred_acceptance(project_db)
            and self._patch_targets_current_document(patch)
            and self._document_identities_match(earlier.document_id, self.state.document.current_document_id)
            and earlier.expected_content == self.state.document.current_document_content
        )

    def _save_document_internal(
        self,
        content: str | None = None,
        metadata: dict | None = None,
        *,
        request_id: str | None = None,
        _compound_checkpoint: _SaveDocumentCheckpoint | _CreateOnSaveCheckpoint | None = None,
        _save_request: AppActionRequest | None = None,
        opening: ProjectStore | None = None,
        **kwargs: Any,
    ) -> DocumentState:
        if opening is not None and opening is not self._project_store:
            raise RuntimeError("The action's project opening is no longer current.")
        self._ensure_project_open()
        store = opening if opening is not None else self._project_store
        doc_id = self.state.document.current_document_id
        checkpoint = (
            _compound_checkpoint
            or self._take_revision_prerequisite_save(_save_request, opening)
            or _SaveDocumentCheckpoint.for_save(
                self, doc_id, request_id=_save_request.request_id if _save_request is not None else request_id,
            )
        )
        try:
            pre_content = ""
            if doc_id is not None:
                try:
                    _, pre_content = store.read_document(doc_id)
                except FileNotFoundError:
                    pass
            pre_document_hash = self._sha256_text(pre_content)

            if content is not None:
                # The text the engine already holds has its authors on record:
                # whoever typed it, or the proposal it came from. Only text that
                # differs from it is this caller's own typing. Compared with the
                # stored text as well, a save that passed back an accepted
                # proposal's text was recorded as a hand edit by whoever saved.
                if content != self.state.document.current_document_content:
                    self.state.document.record_hand_author(self.resolve_execution_principal())
                self.state.document.current_document_content = content
            doc_content = self.state.document.current_document_content
            post_document_hash = self._sha256_text(doc_content)

            project_db = opening.db if opening is not None else self._open_trust_db()
            tx_boundary = store.document_write_transaction() if project_db is not None else nullcontext()
            # An outer publisher keeps replayed versions private through the action outcome.
            can_replay_acceptances = (
                _compound_checkpoint is None and project_db is not None
                and self._pending_document_mutation_metadata is not None
                and project_db.current_transaction_mode() == "write"
            )
            accepted_versions: dict[str, str] = {}
            replay: _ManualSaveReplay | None = None
            with tx_boundary:
                if _compound_checkpoint is None and isinstance(checkpoint, _SaveDocumentCheckpoint):
                    checkpoint.assert_target()
                self._validate_deferred_acceptances_for_save(doc_id, opening=opening)
                save_metadata, earlier_acceptances, saved_acceptance = self._pending_acceptance_for_save(
                    doc_id, doc_content, metadata, opening=opening,
                )
                if can_replay_acceptances:
                    replay = self._retained_acceptances_for_manual_save(
                        doc_id, doc_content, metadata, opening=opening,
                    )
                    if replay is not None:
                        earlier_acceptances = replay.retained
                version_id, canonical_mutation = self._write_saved_versions(
                    store,
                    doc_id,
                    doc_content,
                    save_metadata=save_metadata,
                    earlier_acceptances=earlier_acceptances,
                    saved_acceptance=saved_acceptance,
                    replaying_acceptances=replay is not None,
                    accepted_versions=accepted_versions,
                )
                if isinstance(checkpoint, _SaveDocumentCheckpoint):
                    checkpoint.capture_write(canonical_mutation)
                if replay is not None and replay.reversion is not None:
                    self._supersede_exact_manual_reversion(
                        replay.reversion, _save_request, version_id, canonical_mutation, opening=opening,
                    )
                self._pending_document_mutation_metadata = None
            dirty_author = self.state.document.dirty_author
            dirty_hand_authors = list(self.state.document.dirty_hand_authors)
            self.state.document.clear_dirty()
            self.state.document.last_saved_version_id = str(version_id) if version_id is not None else None

            applied_patch_ids: list[str] = []
            if version_id is not None:
                applied_patch_ids = self._link_unpersisted_patches_to_version(
                    doc_id,
                    doc_content=doc_content,
                    post_document_hash=post_document_hash,
                    version_id=str(version_id),
                    checkpoint=checkpoint,
                    accepted_versions=accepted_versions,
                    opening=opening,
                )

            if isinstance(checkpoint, _CreateOnSaveCheckpoint):
                checkpoint.indexing_started = True
            self._index_written_document_text(doc_id, doc_content)
            self._record_document_save(
                doc_id,
                doc_content=doc_content,
                pre_document_hash=pre_document_hash,
                post_document_hash=post_document_hash,
                version_id=version_id,
                applied_patch_ids=applied_patch_ids,
                dirty_author=dirty_author,
                dirty_hand_authors=dirty_hand_authors,
                canonical_mutation=canonical_mutation,
                publish_observations_together=_save_request is not None,
            )
            if _compound_checkpoint is None:
                self._release_checkpoint_outside_executor(checkpoint)
            return self.state.document
        except Exception as err:
            if _compound_checkpoint is None:
                self._rollback_checkpoint(checkpoint, err, "save_document", {"doc_id": doc_id})
            raise

    def _take_revision_prerequisite_save(
        self, request: AppActionRequest | None, opening: ProjectStore | None,
    ) -> _RevisionPrerequisiteSaveCheckpoint | None:
        trace = self._action_trace_stack_var.get()
        if request is None or len(trace) < 2 or trace[-1].get("action_id") != "save_document":
            return None
        for checkpoint in reversed(self._operation_active_checkpoints()):
            if isinstance(checkpoint, _RevisionPrerequisiteSaveCheckpoint) and checkpoint.take_save(
                request, trace[-2], opening,
            ):
                return checkpoint
        return None

    def _validate_deferred_acceptances_for_save(
        self, doc_id: str | None, *, opening: ProjectStore | None = None,
    ) -> None:
        """Recheck stored acceptances under the Save transaction before writing versions.

        Save links both coalesced acceptances and patches followed by hand edits.
        An immediate Apply already checks its proposal in the enclosing transaction.
        """
        db = opening.db if opening is not None else self._open_trust_db()
        if db is None:
            return
        for patch, resolution in self._unpersisted_applied_patches:
            if (
                resolution is None or resolution.decision != "accepted"
                or not patch.metadata.get("proposal_id")
                or not self._document_identities_match(
                    patch.target_document_id or doc_id, doc_id, opening=opening,
                )
            ):
                continue
            if self._pending_proposal_target_id(patch, opening=opening) != self._active_saved_document_id(
                self.state.document, opening=opening,
            ):
                raise ValueError("The stored proposal target has changed.")

    def _pending_acceptance_for_save(
        self,
        doc_id: str | None,
        doc_content: str,
        metadata: dict | None,
        *,
        opening: ProjectStore | None = None,
    ) -> tuple[dict | None, tuple[_PendingAcceptance, ...], _PendingAcceptance | None]:
        """Read what an unchanged accepted document leaves for Save.

        Returns the metadata the save writes under, the earlier acceptances
        that get a version each before it, and the acceptance whose exact
        content Save writes. A nested Resolve remains responsible for closing
        its own proposal.
        """
        pending = self._pending_document_mutation_metadata
        if (
            pending is None
            or not self._document_identities_match(pending.document_id, doc_id, opening=opening)
            or pending.expected_content != doc_content
        ):
            return metadata, (), None
        # The acceptance supplies authority for authorship and proposal
        # binding. Caller metadata can supplement that record.
        save_metadata = {**(metadata or {}), **pending.mutation_metadata}
        return save_metadata, pending.earlier_acceptances, pending

    @staticmethod
    def _unique_inline_patch_paragraph_index(content: str, patch: PatchProposal) -> int | None:
        start, end = patch.target_range
        before_start = content.rfind("\n\n", 0, start)
        paragraph_start = before_start + 2 if before_start >= 0 else 0
        after_start = content.find("\n\n", start - 1)
        paragraph_end = after_start if after_start >= 0 else len(content)
        if not paragraph_start < start <= end < paragraph_end:
            return None
        original = content[paragraph_start:paragraph_end].removesuffix("\n")
        accepted = content[paragraph_start:start] + patch.proposed_text + content[end:paragraph_end]
        if original == accepted.removesuffix("\n") or not original.strip() or not accepted.strip() or "\n\n" in accepted:
            return None
        originals = [p.removesuffix("\n") for p in split_canonical_paragraphs(content)]
        if originals.count(original) != 1:
            return None
        return sum(bool(p.strip()) for p in content[:paragraph_start].split("\n\n"))

    @staticmethod
    def _mixed_patch_paragraph_index(before: str, after: str, patch: PatchProposal) -> int | None:
        """Check exact same-count whole or interior ranges in one verified replay step."""
        originals = before.removesuffix("\n").split("\n\n")
        results = after.removesuffix("\n").split("\n\n")
        if len(originals) != len(results) or not all(paragraph.strip() for paragraph in (*originals, *results)):
            return None
        changed = [index for index, (old, new) in enumerate(zip(originals, results, strict=True)) if old != new]
        if len(changed) != 1:
            return None
        (index,) = changed
        if originals.count(originals[index]) != 1 or results.count(results[index]) != 1:
            return None
        paragraph_start = sum(len(paragraph) + 2 for paragraph in originals[:index])
        paragraph_end = paragraph_start + len(originals[index])
        start, end = patch.target_range
        if (start, end) == (paragraph_start, paragraph_end) or paragraph_start < start <= end < paragraph_end:
            return index
        return None

    def _retained_acceptances_for_manual_save(
        self, doc_id: str | None, content: str, metadata: dict | None,
        *, opening: ProjectStore | None = None,
    ) -> _ManualSaveReplay | None:
        """Plan independently replayable paragraph edits under the Save transaction.

        None leaves the ordinary Save path in charge. Exact reversion needs
        its own positive evidence even when there are no retained paragraphs.
        """
        pending = self._pending_document_mutation_metadata
        if (
            pending is None or pending.defer_proposal_finalization or content == pending.expected_content
            or not self._document_identities_match(pending.document_id, doc_id, opening=opening)
            or not self.state.document.dirty_hand_authors
            or (metadata or {}).get("content_origin_actor") not in (None, "human")
        ):
            return None

        latest_paragraphs = [p.removesuffix("\n") for p in split_canonical_paragraphs(pending.expected_content)]
        latest_copies_by_paragraph = Counter(latest_paragraphs)
        accepted_patches = {
            patch.patch_id: patch
            for patch, resolution in self._unpersisted_applied_patches
            if isinstance(resolution, PatchResolution) and resolution.decision == "accepted" and not resolution.persisted
        }
        sequence = (*pending.earlier_acceptances, pending)
        inline_by_patch_id = {}
        for acceptance in sequence:
            patch = accepted_patches.get(acceptance.patch_id)
            if patch is None or patch.block_insert:
                return None
            start, _ = patch.target_range
            inline_by_patch_id[patch.patch_id] = start > 0 and acceptance.expected_content[start - 2:start] != "\n\n"
        mixed = len(set(inline_by_patch_id.values())) > 1
        if mixed:
            saved_paragraphs = content.removesuffix("\n").split("\n\n")
            if not all(paragraph.strip() for paragraph in saved_paragraphs):
                return None
        else:
            saved_paragraphs = [p.removesuffix("\n") for p in split_canonical_paragraphs(content)]
        final_paragraphs = Counter(saved_paragraphs)
        base: SavedPatchTarget | None = None
        accepted_content: str | None = None
        prior_ranges: list[tuple[int, int, int]] = []
        retained: list[tuple[_PendingAcceptance, PatchProposal]] = []
        reversion: tuple[str, SavedPatchTarget] | None = None
        mixed_paragraph_indices: set[int] = set()
        accepted_block_retained: bool | None = None
        for acceptance in sequence:
            patch = accepted_patches[acceptance.patch_id]
            start, end = patch.target_range
            insertion = start == end
            if any(start < high and end > low for low, high, _ in prior_ranges):
                return None
            # Original ranges must still refer to the same text in the actual accepted snapshots.
            if sum(delta for _, high, delta in prior_ranges if high <= start) != 0:
                return None
            paragraph = patch.proposed_text.removesuffix("\n")
            if mixed or inline_by_patch_id[patch.patch_id]:
                target = self._read_saved_target_patch_preview(patch, opening=opening)
                if target is None or patch.metadata.get("proposal_id") != acceptance.proposal_id:
                    return None
                if (
                    not pending.earlier_acceptances and content == target.content
                    and target.result_content == acceptance.expected_content
                ):
                    return _ManualSaveReplay((), None)
                if mixed:
                    paragraph_index = self._mixed_patch_paragraph_index(target.content, target.result_content, patch)
                    if (
                        paragraph_index is None or paragraph_index in mixed_paragraph_indices
                        or self._mixed_patch_paragraph_index(
                            accepted_content if accepted_content is not None else target.content,
                            acceptance.expected_content,
                            patch,
                        ) != paragraph_index
                    ):
                        return None
                    mixed_paragraph_indices.add(paragraph_index)
                else:
                    paragraph_index = self._unique_inline_patch_paragraph_index(target.content, patch)
                    if accepted_content is not None and self._unique_inline_patch_paragraph_index(
                        accepted_content, patch,
                    ) != paragraph_index:
                        return None
                if paragraph_index is None or paragraph_index >= len(latest_paragraphs):
                    return None
                paragraph = latest_paragraphs[paragraph_index]
                is_retained = final_paragraphs[paragraph] == 1 and (
                    not mixed or latest_copies_by_paragraph[paragraph] == 1
                )
                if is_retained and accepted_block_retained is None:
                    # A unique affected paragraph pins the only possible start.
                    # The entire accepted sequence must remain together, with
                    # any additional paragraphs outside that sequence.
                    block_start = saved_paragraphs.index(paragraph) - paragraph_index
                    block_size = len(latest_paragraphs)
                    accepted_block_retained = (
                        block_start >= 0 and len(saved_paragraphs) > block_size
                        and saved_paragraphs[block_start:block_start + block_size] == latest_paragraphs
                    )
                is_retained = is_retained and accepted_block_retained is True
            else:
                text_end = start + len(paragraph)
                latest_copies = latest_copies_by_paragraph[paragraph]
                final_copies = final_paragraphs[paragraph]
                # Keep an insertion at the same unique end paragraph.
                if insertion and (
                    start == 0 or latest_copies != 1 or final_copies != 1
                    or not pending.expected_content.endswith(f"\n\n{patch.proposed_text}")
                    or not content.endswith(f"\n\n{patch.proposed_text}")
                ):
                    return None
                # Do not infer which copy survived a missing duplicate.
                duplicate_with_loss = latest_copies > 1 and final_copies < latest_copies
                if (
                    not paragraph.strip() or "\n\n" in paragraph
                    or acceptance.expected_content[text_end:text_end + 2] not in ("", "\n", "\n\n")
                    or (latest_copies != 1 and not duplicate_with_loss)
                ):
                    return None
                target = self._read_saved_target_patch_preview(patch, opening=opening)
                if target is None or (insertion and start != len(target.content)):
                    return None
                is_retained = not duplicate_with_loss and final_copies == 1
                if (
                    not is_retained and not duplicate_with_loss and not pending.earlier_acceptances
                    and content == target.content and target.result_content == acceptance.expected_content
                    and patch.metadata.get("proposal_id") == acceptance.proposal_id
                ):
                    original = patch.original_text.removesuffix("\n")
                    original_end = start + len(original)
                    if (
                        original.strip() and "\n\n" not in original
                        and (start == 0 or target.content[start - 2:start] == "\n\n")
                        and target.content[original_end:original_end + 2] in ("", "\n", "\n\n")
                        and final_paragraphs[original] == 1
                    ):
                        reversion = (acceptance.proposal_id, target)

            if base is None:
                base, accepted_content = target, target.content
            elif (target.document_id, target.version_id, target.content) != (base.document_id, base.version_id, base.content):
                return None
            if accepted_content is None or self._patch_service.preview_content(
                accepted_content, patch
            ) != acceptance.expected_content:
                return None
            if is_retained:
                retained.append((acceptance, patch))
            prior_ranges.append((start, end, len(patch.proposed_text) - (end - start)))
            accepted_content = acceptance.expected_content

        replayed: list[_PendingAcceptance] = []
        replayed_ranges: list[tuple[int, int]] = []
        replayed_content = base.content if base is not None else None
        for acceptance, patch in retained:
            # Only the surviving edits shift positions in the replayed model versions.
            start, end = patch.target_range
            offset = sum(delta for high, delta in replayed_ranges if high <= start)
            shifted = replace(patch, target_range=(start + offset, end + offset))
            if replayed_content is None:
                return None
            replayed_content = self._patch_service.preview_content(replayed_content, shifted)
            if replayed_content is None:
                return None
            replayed.append(replace(
                acceptance,
                expected_content=replayed_content,
                earlier_acceptances=(),
                accepted_range=shifted.target_range,
            ))
            replayed_ranges.append((end, len(patch.proposed_text) - (end - start)))
        return _ManualSaveReplay(tuple(replayed), reversion)

    def _supersede_exact_manual_reversion(
        self,
        reversion: tuple[str, SavedPatchTarget],
        request: AppActionRequest | None,
        version_id: str | None,
        receipt: dict[str, object],
        *,
        opening: ProjectStore | None = None,
    ) -> None:
        proposal_id, target = reversion
        document = self.state.document
        event_id = receipt.get("event_id")
        if (
            request is None or request.action_id != "save_document" or request.confirmed is not True
            or request.source not in {"user_ui", "button", "shortcut", "palette"}
            or not isinstance(request.payload.get("document_id"), str)
            or request.request_id != _current_request_id_var.get() or current_executor_depth() != 1
            or not request.principal or document.dirty_author != request.principal
            or document.last_saved_version_id != target.version_id
            or version_id is None or version_id == target.version_id
            or receipt.get("document_id") != target.document_id or not isinstance(event_id, str)
        ):
            return
        db = opening.db if opening is not None else self._require_trust_db()
        base_write = db.get_latest_document_mutation_event_for_version(target.version_id)
        saved_write = db.get_audit_event_payload(event_id)
        expected_hash = self._sha256_text(target.content)
        if base_write is None or saved_write is None:
            return
        base_event, base_payload = base_write
        _, saved_payload = saved_write
        if (
            base_payload.get("document_id") != target.document_id
            or base_payload.get("resulting_version_id") != target.version_id
            or base_payload.get("content_hash") != expected_hash
            or saved_payload.get("document_id") != target.document_id
            or saved_payload.get("resulting_version_id") != version_id
            or saved_payload.get("content_hash") != expected_hash
            or saved_payload.get("parent_version_ids") != [target.version_id]
            or saved_payload.get("causal_parent_event_ids") != [base_event]
            or saved_payload.get("actor_kind") != "human"
            or saved_payload.get("content_origin_actor") != "human"
            or saved_payload.get("model_run_id") is not None
            # The envelope verifies the exact linked base event as well.
            or not db.verify_causal_envelope(event_id)
        ):
            return
        self._persist_proposal_decision(
            proposal_id=proposal_id, decision="superseded", decision_actor="system",
            decision_reason="exact manual paragraph reversion", opening=opening,
        )

    def _write_saved_versions(
        self,
        store: ProjectStore,
        doc_id: str | None,
        doc_content: str,
        *,
        save_metadata: dict | None,
        earlier_acceptances: tuple[_PendingAcceptance, ...],
        saved_acceptance: _PendingAcceptance | None,
        replaying_acceptances: bool,
        accepted_versions: dict[str, str],
    ) -> tuple[str | None, dict[str, object]]:
        """Write a save's versions; called inside the save's store transaction.

        Each earlier unsaved acceptance gets its own version first, in the order
        accepted. The saved text is written last; when a version was written
        before it, its proposal is recorded again against that version and the
        original is superseded. The proposal is closed only when this save is
        the one that closes it. Returns the saved version (None when the store
        reports no history) and the store's receipt for the saved text's write.
        Records the version belonging to each proved acceptance for audit.
        """
        previous_version: tuple[str, str] | None = None
        for acceptance in earlier_acceptances:
            previous_version = self._write_accepted_proposal_version(
                store, doc_id, acceptance, previous_version, accepted_versions,
            )
        superseded_proposal_id: str | None = None
        if (
            not replaying_acceptances and previous_version is not None
            and saved_acceptance is not None
            and isinstance(save_metadata, dict) and save_metadata.get("proposal_id")
        ):
            superseded_proposal_id = str(save_metadata["proposal_id"])
            save_metadata, rebased_id = self._rebase_proposal_onto_version(
                store, save_metadata, previous_version, doc_content, accepted_range=saved_acceptance.accepted_range,
            )
            saved_acceptance = replace(saved_acceptance, proposal_id=rebased_id)
        with self._capture_document_mutation("document.written") as canonical_mutation:
            store.write_document(
                doc_id,
                doc_content,
                metadata=model_storage_metadata(save_metadata),
            )
        history = store.db.get_document_history(doc_id, limit=1)
        version_id = str(history[0]["version_id"]) if history else None
        if version_id:
            self._register_document_version_with_active_checkpoints(version_id)
        published_document_id = canonical_mutation.get("document_id")
        if isinstance(published_document_id, str):
            self._register_published_document_row_with_active_checkpoints(published_document_id)
        if version_id and saved_acceptance:
            if saved_acceptance.defer_proposal_finalization:
                # The enclosing Resolve will finalize this exact write.
                accepted_versions[saved_acceptance.patch_id] = version_id
                if superseded_proposal_id:
                    pending_patch = self._pending_patches[saved_acceptance.patch_id]
                    self._pending_patches[saved_acceptance.patch_id] = replace(
                        pending_patch, metadata={**pending_patch.metadata, "proposal_id": saved_acceptance.proposal_id},
                    )
            elif self._close_accepted_proposal(store, saved_acceptance, saved_acceptance.proposal_id, version_id):
                accepted_versions[saved_acceptance.patch_id] = version_id
                self._replace_published_patch_version(saved_acceptance.patch_id, version_id)
        if version_id and superseded_proposal_id:
            self._supersede_rebased_proposal(store, superseded_proposal_id, version_id)
        return version_id, canonical_mutation

    def _close_accepted_proposal(
        self, store: ProjectStore, acceptance: _PendingAcceptance, proposal_id: str, version_id: str,
    ) -> bool:
        """Record an unsaved acceptance's proposal as accepted into ``version_id``.

        The decision's actor, reason and statistics are those the acceptance
        recorded. Returns whether the proposal was still pending and is now
        decided.
        """
        return publish_pending_patch_decision(
            store.db,
            proposal_id,
            decision="accepted",
            decision_actor=acceptance.resolution_actor,
            reason=acceptance.reason,
            resulting_version_id=version_id,
            metadata=acceptance.decision_metadata or None,
            write_decision=functools.partial(self._persist_proposal_decision, opening=store),
        )

    @staticmethod
    def _decision_time_document_text(patch: PatchProposal, resolution: Any) -> str | None:
        """The document text recorded when the patch was decided, if any."""
        text = getattr(resolution, "document_content", None)
        if text is None and isinstance(getattr(resolution, "metadata", None), dict):
            text = resolution.metadata.get("document_content")
        if text is None and isinstance(patch.metadata, dict):
            decision_record = patch.metadata.get("decision_record")
            if isinstance(decision_record, dict) and isinstance(decision_record.get("resolved_document"), dict):
                text = decision_record["resolved_document"].get("text")
        return text

    @staticmethod
    def _decision_time_document_sha256(patch: PatchProposal, resolution: Any) -> str | None:
        """The decision record's hash of the text the patch was decided on."""
        decision_record = None
        if isinstance(getattr(resolution, "metadata", None), dict):
            decision_record = resolution.metadata.get("decision_record")
        if decision_record is None and isinstance(patch.metadata, dict):
            decision_record = patch.metadata.get("decision_record")
        if isinstance(decision_record, dict) and isinstance(decision_record.get("resolved_document"), dict):
            return decision_record["resolved_document"].get("document_content_sha256")
        return None

    @staticmethod
    def _backfill_patch_audit_version(
        target: Any,
        patch_id: str,
        version_id: str,
        modified_ids: Any,
    ) -> None:
        """Link a patch's audit events to the version that persisted it.

        ``modified_ids`` is passed only to an implementation that accepts it.
        The signature is inspected rather than probed with a call, so a
        ``TypeError`` raised inside the method is not mistaken for the older
        signature and the backfill is not repeated.
        """
        backfill = getattr(target, "backfill_patch_audit_version", None)
        if backfill is None:
            return
        try:
            parameters = inspect.signature(backfill).parameters.values()
        except (TypeError, ValueError):
            accepts_modified_ids = True
        else:
            accepts_modified_ids = any(
                param.name == "modified_ids" or param.kind is inspect.Parameter.VAR_KEYWORD
                for param in parameters
            )
        if accepts_modified_ids:
            backfill(patch_id, version_id, modified_ids=modified_ids)
        else:
            backfill(patch_id, version_id)

    def _link_unpersisted_patches_to_version(
        self,
        doc_id: str | None,
        *,
        doc_content: str,
        post_document_hash: str,
        version_id: str,
        checkpoint: "_MutationCheckpoint",
        accepted_versions: dict[str, str],
        opening: ProjectStore | None,
    ) -> list[str]:
        """Link stored acceptances only to their proved versions.

        Returns the ids of the accepted patches the version persists. A
        rejection decided on other text than the saved text is dropped
        without a link; patches of other documents stay pending.
        """
        store = opening if opening is not None else self._project_store
        applied_patch_ids: list[str] = []
        remaining_unpersisted: list[tuple[PatchProposal, Any]] = []
        for p, res in self._unpersisted_applied_patches:
            if not self._document_identities_match(p.target_document_id or doc_id, doc_id, opening=opening):
                remaining_unpersisted.append((p, res))
                continue
            decision = getattr(res, "decision", None) or p.metadata.get("decision", "accepted")
            linked_version = version_id
            if decision == "accepted" and (
                res is None or (isinstance(res, PatchResolution) and p.metadata.get("proposal_id"))
            ):
                accepted_version = accepted_versions.get(p.patch_id)
                if accepted_version is None:
                    continue
                linked_version = accepted_version
            if decision == "rejected":
                decided_text = self._decision_time_document_text(p, res)
                if decided_text is not None and decided_text != doc_content:
                    continue
                decided_sha = self._decision_time_document_sha256(p, res)
                if decided_sha and decided_sha != post_document_hash:
                    continue

            if isinstance(res, PatchResolution):
                checkpoint.deferred_resolution_versions.append((res, linked_version))
            if decision == "accepted":
                applied_patch_ids.append(p.patch_id)
            if store is not None:
                self._backfill_patch_audit_version(
                    store.db, p.patch_id, linked_version, checkpoint.modified_audit_event_ids
                )
            if self._audit_log is not None:
                self._backfill_patch_audit_version(
                    self._audit_log, p.patch_id, linked_version, checkpoint.modified_audit_event_ids
                )
            self._record_audit_event(
                "patch.version_linked",
                {
                    "patch_id": p.patch_id,
                    **self._version_fields(linked_version),
                    "doc_id": doc_id,
                    "decision": decision,
                },
            )
            last_link = self._last_version_link
            if last_link and last_link.get("patch_id") == p.patch_id:
                self._last_version_link = {**last_link, **self._version_fields(linked_version)}
        self._unpersisted_applied_patches = remaining_unpersisted
        return applied_patch_ids

    @staticmethod
    def _version_fields(version_id: object) -> dict[str, object]:
        """A record's version under both of the names its readers look up.

        ``resulting_version_id`` and ``version_id`` carry one value; building
        them here keeps them from differing within a record. Dropping either
        name needs its readers, and the stored records they read, changed first.
        """
        return {"resulting_version_id": version_id, "version_id": version_id}

    @staticmethod
    def _mutation_principal_fields(principal: str, mutation_kind: str) -> dict[str, object]:
        """Who a document mutation is attributed to, under each name readers use.

        ``actor``, ``authoritative_principal`` and ``mutation_actor`` carry one
        principal; building them here keeps them from differing within a record.
        """
        return {
            "actor": principal,
            "authoritative_principal": principal,
            "mutation_kind": mutation_kind,
            "mutation_actor": principal,
        }

    def _record_document_save(
        self,
        doc_id: str | None,
        *,
        doc_content: str,
        pre_document_hash: str,
        post_document_hash: str,
        version_id: Any,
        applied_patch_ids: list[str],
        dirty_author: str | None,
        dirty_hand_authors: list[str],
        canonical_mutation: dict[str, object],
        publish_observations_together: bool = False,
    ) -> None:
        """Record who a save attributes its text to: audit events and provenance."""
        is_content_mutation = pre_document_hash != post_document_hash
        has_applied_patches = len(applied_patch_ids) > 0
        has_hand_edits = len(dirty_hand_authors) > 0 or ((not has_applied_patches) and is_content_mutation)
        is_hand_edit = bool(has_hand_edits)
        if has_applied_patches and has_hand_edits:
            mutation_kind = "patch_and_hand_edit"
            authoritative_principal = self.resolve_execution_principal(dirty_author)
        elif has_applied_patches:
            mutation_kind = "patch_persist"
            authoritative_principal = self.resolve_execution_principal()
        elif has_hand_edits:
            mutation_kind = "hand_edit"
            authoritative_principal = self.resolve_execution_principal(dirty_author)
        else:
            mutation_kind = "unchanged"
            authoritative_principal = self.resolve_execution_principal()
        resulting_version_id = str(version_id) if version_id is not None else None
        # The saved event and the save's provenance record state the same
        # attribution; both are built from this one record.
        saved_fields: dict[str, object] = {
            "pre_document_hash": pre_document_hash,
            "post_document_hash": post_document_hash,
            **self._mutation_principal_fields(authoritative_principal, mutation_kind),
            "is_hand_edit": is_hand_edit,
        }
        if resulting_version_id is not None:
            saved_fields.update(self._version_fields(resulting_version_id))
        # Group registered Save observations after the signed mutation boundary.
        tx_boundary = (
            self._project_store.document_write_transaction()
            if publish_observations_together and self._open_trust_db() is not None
            else nullcontext()
        )
        with tx_boundary:
            self._record_document_observation_event(
                "document.saved",
                {"doc_id": doc_id, "content_length": len(doc_content), **saved_fields},
                canonical_event_type="document.written",
                canonical_mutation=canonical_mutation,
            )
            if has_hand_edits:
                raw_hand_authors = dirty_hand_authors if dirty_hand_authors else ([dirty_author] if dirty_author else None)
                effective_hand_authors = [self.resolve_execution_principal(a) for a in raw_hand_authors] if raw_hand_authors else [self.resolve_execution_principal()]
                for hand_author in effective_hand_authors:
                    self._record_document_observation_event(
                        "document.hand_edited",
                        {
                            "doc_id": doc_id,
                            **self._version_fields(resulting_version_id),
                            **self._mutation_principal_fields(hand_author, "hand_edit"),
                            "is_hand_edit": True,
                            "pre_document_hash": pre_document_hash,
                            "post_document_hash": post_document_hash,
                        },
                        canonical_event_type="document.written",
                        canonical_mutation=canonical_mutation,
                    )
            self._record_workflow_provenance(
                "save_document",
                {
                    "action": "save_document",
                    "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                    "doc_id": doc_id,
                    **saved_fields,
                },
            )

    def create_document(
        self,
        *,
        category: str,
        title: str,
        content: str,
        document_type: str,
        relative_path: str | None = None,
        metadata: dict[str, object] | None = None,
        model_run_id: str | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        return self._create_document_request(
            category=category, title=title, content=content, document_type=document_type,
            relative_path=relative_path, metadata=metadata, model_run_id=model_run_id,
            confirm=confirm, source=source, confirmation_source=confirmation_source,
        )

    def _create_client_template_document(
        self,
        *,
        category: str,
        title: str,
        content: str,
        document_type: str,
        relative_path: str | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        """Create a document whose only text is the heading template the client wrote for a requested name.

        A model's create tool call can ask only for a name. The client then
        writes a fixed level-one heading of that name and a blank line; that
        text is not the model's, so the handler records no relayed model run
        for it. The mark travels in the request type, never in the payload,
        and the handler honours it only for exactly that template. Any other
        content keeps the ordinary create rules.
        """
        return self._create_document_request(
            category=category, title=title, content=content, document_type=document_type,
            relative_path=relative_path, metadata=None, model_run_id=None,
            confirm=confirm, source=source, confirmation_source=confirmation_source,
            client_template=content,
        )

    def _create_document_request(
        self,
        *,
        category: str,
        title: str,
        content: str,
        document_type: str,
        relative_path: str | None,
        metadata: dict[str, object] | None,
        model_run_id: str | None,
        confirm: bool | None,
        source: str | None,
        confirmation_source: str | None,
        client_template: str | None = None,
    ) -> ProjectItem:
        self._ensure_project_open()
        if self._project_store is None:
            raise RuntimeError("Project store is required before creating documents")
        self._validate_document_lifecycle_inputs(
            category=category,
            title=title,
            content=content,
            document_type=document_type,
        )
        self._validate_metadata(metadata)
        caller_metadata = _sanitize_caller_action_metadata(metadata)
        effective_source = self._enclosing_action_source() if source is None else source
        if effective_source is None:
            # Keep omitted Create requests from inheriting top-level system authority.
            self._resolve_action_confirmation(confirm, caller_metadata, default=False)
            effective_source = _DefaultRequestSource.OMITTED.value
            effective_confirm, confirmation_channel = None, None
        else:
            effective_confirm, confirmation_channel = self._resolve_wrapper_confirmation(
                confirm, caller_metadata, source=effective_source, confirmation_source=confirmation_source,
                default=False,
            )
            if confirm is None and not is_trusted_confirmation_source(effective_source):
                effective_confirm = False
        return self._execute_action(
            action_id="create_document",
            payload={
                "category": category,
                "title": title,
                "content": content,
                "document_type": document_type,
                "relative_path": relative_path,
                "metadata": caller_metadata,
                "model_run_id": model_run_id,
                "confirmed": effective_confirm,
                "confirmation_source": confirmation_channel,
            },
            result_key="item",
            confirmed=effective_confirm,
            source=effective_source,
            _client_template=client_template,
        )

    @contextlib.contextmanager
    def _reviewed_notebook_archive_project(self, expected_project_id: str) -> Iterator[None]:
        with self._mutation_lock:
            try:
                project_id = self.read_open_project_id()
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                project_id = None
            if project_id is None or project_id != expected_project_id:
                raise PermissionError("The reviewed Notebook project changed. Request a new confirmation.")
            yield

    def _create_reviewed_notebook_archive(
        self, *, title: str, content: str, relative_path: str,
        expected_project_id: str, compacted: bool, source: str, replacement: tuple[str, str, str] | None = None,
    ) -> ProjectItem:
        folder = "transcripts/Compacted Conversations" if compacted else "transcripts"
        manual_replacement = replacement is not None and source in {"button", "shortcut", "palette", "user_ui"}
        if Path(relative_path).parent != Path(folder) or not (manual_replacement or is_model_or_provider_source(source)):
            raise PermissionError("The Notebook archive requires a reviewed confirmation.")
        self._validate_document_lifecycle_inputs(
            category="Transcripts", title=title, content=content, document_type="transcript",
        )
        with self._reviewed_notebook_archive_project(expected_project_id):
            if self._require_trust_db().current_transaction_mode() is not None:
                raise RuntimeError("Reviewed Notebook archives require an independent project write.")
            item = self._execute_action(
                action_id="create_document",
                payload={
                    "category": "Transcripts", "title": title, "content": content,
                    "document_type": "transcript", "relative_path": relative_path,
                    "confirmed": True, "confirmation_source": "user_ui",
                },
                result_key="item", confirmed=True, source=source,
                _reviewed_notebook_action="compact_chat" if compacted else "save_transcript",
                _reviewed_archive_replacement=replacement,
            )
            # Refresh projections after completion. Indexing locks the cache
            # before opening the project store, and the signed job is already
            # durable if that refresh fails.
            try:
                self.list_project_items()
                self._index_document_item(item, content)
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                logging.getLogger(__name__).warning(
                    "Reviewed Notebook archive saved; projection refresh failed (%s)", type(exc).__name__,
                )
            return item

    def _create_document_internal(
        self,
        *,
        category: str,
        title: str,
        content: str,
        document_type: str,
        relative_path: str | None = None,
        trusted_metadata: dict[str, object] | None = None,
        model_run_id: str | None = None,
        document_event_id: str | None = None,
        reviewed_notebook_archive: _ReviewedNotebookArchiveRequest | None = None,
        opening: ProjectStore | None = None,
        **kwargs: Any,
    ) -> ProjectItem:
        """Create a document with metadata established behind a private boundary."""
        self._ensure_project_open()
        store = self._project_store if opening is None else opening
        if store is None:
            raise RuntimeError("Project store is required before creating documents")
        self._validate_document_lifecycle_inputs(category=category, title=title, content=content, document_type=document_type)
        self._validate_metadata(trusted_metadata)
        if model_run_id is not None:
            producing_run = store.db.get_model_run(model_run_id)
            expected_hash = str((producing_run or {}).get("output_hash") or "").removeprefix("sha256:")
            if expected_hash != hashlib.sha256(content.encode("utf-8")).hexdigest():
                raise ValueError("Generated document does not match its producing model output.")
            trusted_metadata = self._trusted_workflow_card_save_metadata(
                WorkflowCard(id=model_run_id, card_type="draft", title=title, body=content,
                    metadata={"generation_mode": "model", "model_outcome": "success",
                              "model_dispatched": True, "model_run_id": model_run_id}),
                caller_metadata=trusted_metadata,
                opening=opening,
            )
        self._require_label_in_category(category, relative_path)
        target_path = relative_path or self._deduped_category_document_path(category, title, opening=opening)
        writer = store.create_document
        if reviewed_notebook_archive is not None:
            writer = store._create_notebook_archive
            replacement = reviewed_notebook_archive.replacement
            if replacement is not None:
                if (reviewed_notebook_archive.notebook_action_id != "save_transcript"
                        or self.active_document_version_at_label(target_path) != replacement):
                    raise ValueError("The reviewed transcript destination changed. Save the transcript again.")
                writer = store._replace_notebook_archive
            principal_db = self._require_trust_db() if opening is None else opening.db
            principal = principal_db.local_human_mutation_metadata()["author_principal_id"]
            trusted_metadata = {
                "initiated_by": "model" if is_model_or_provider_source(reviewed_notebook_archive.source) else "human",
                "decision_actor": principal,
                "action_id": reviewed_notebook_archive.notebook_action_id,
                "request_id": reviewed_notebook_archive.request_id,
                "source": reviewed_notebook_archive.source,
                "confirmed": True,
                "confirmation_source": "user_ui",
            }
        if document_event_id is not None:
            trusted_metadata = {**(trusted_metadata or {}), "event_id": document_event_id}
        project_db = opening.db if opening is not None else None
        with self._capture_document_mutation("document.written", project_db=project_db) as canonical_mutation:
            item = writer(
                target_path,
                content,
                metadata=trusted_metadata,
            )
            if reviewed_notebook_archive is not None:
                self.mark_notebook_transcript(item.id)
        project_item = self._state_project_item(item, {"category": category, "document_type": document_type})
        if reviewed_notebook_archive is None:
            self.list_project_items()
            self._index_document_item(project_item, content)
        self._record_document_observation_event(
            "document.created",
            {"doc_id": project_item.id, "category": category, "document_type": document_type, "content_length": len(content)},
            canonical_event_type="document.written",
            canonical_mutation=canonical_mutation,
        )
        self._record_workflow_provenance(
            "create_document",
            {
                "action": "create_document",
                "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                "doc_id": project_item.id,
                "saved_document": self._text_provenance(content, prefix="document_content"),
            },
        )
        return project_item

    def import_markdown_document(
        self,
        *,
        source_path: str | Path,
        category: str,
        relative_path: str | None = None,
        replace_existing: bool = False,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        if not isinstance(replace_existing, bool):
            raise TypeError("replace_existing must be a boolean")
        source = self._enclosing_action_source() if source is None else source
        model_origin = source is not None and not is_trusted_confirmation_source(source)
        options: dict[str, bool | str | None] = {"replace_existing": True} if replace_existing else {}
        confirmed = None
        if replace_existing or (model_origin and confirm is not None):
            confirmed, channel = self._resolve_wrapper_confirmation(
                confirm, source=source, confirmation_source=confirmation_source, default=False
            )
            if replace_existing and not model_origin and (source is None or confirmed is not True):
                raise PermissionError("Replacing an imported document requires trusted confirmation.")
            options.update(confirmed=confirmed, confirmation_source=channel)
        return self._execute_action(
            action_id="import_markdown_document",
            payload={"source_path": str(source_path), "category": category, "relative_path": relative_path, **options},
            result_key="item",
            confirmed=confirmed,
            source=source,
        )

    def _import_markdown_document_internal(
        self,
        *,
        source_path: str | Path,
        category: str,
        relative_path: str | None = None,
        replace_existing: bool = False,
        replacement_confirmed: bool = False,
        _manual_markdown_event_id: str | None = None,
        _replacement_binding: _ImportReplacementBinding | None = None,
        opening: ProjectStore | None = None,
        **kwargs: Any,
    ) -> ProjectItem:
        self._ensure_project_open()
        store = self._project_store if opening is None else opening
        if store is None:
            raise RuntimeError("Project store is required before importing documents")
        if not isinstance(replace_existing, bool):
            raise TypeError("replace_existing must be a boolean")
        if replace_existing and replacement_confirmed is not True:
            raise PermissionError("Import replacement was not confirmed.")
        source = Path(source_path).expanduser()
        if source.suffix.lower() not in {".md", ".markdown", ".mdown"}:
            raise ValueError("only markdown files can be imported")
        title = source.name
        self._require_label_in_category(category, relative_path)
        target_path = relative_path or self._deduped_category_document_path(category, title, opening=opening)
        project_db = opening.db if opening is not None else None
        with self._capture_document_mutation("document.written", project_db=project_db) as canonical_mutation:
            item = store.import_document(
                source, target_path, replace_existing=replace_existing, _manual_markdown_event_id=_manual_markdown_event_id,
                _replacement_binding=_replacement_binding,
            )
        content = store.read_document(item.id)[1]
        project_item = self._state_project_item(
            item,
            {
                "category": category,
                "document_type": self._category_document_type(category),
                "source_path": str(source),
            },
        )
        self.list_project_items()
        self._index_document_item(project_item, content)
        self._record_document_observation_event(
            "document.imported",
            {"doc_id": project_item.id, "category": category, "source_path": str(source), "content_length": len(content)},
            canonical_event_type="document.written",
            canonical_mutation=canonical_mutation,
        )
        self._record_workflow_provenance(
            "import_markdown_document",
            {
                "action": "import_markdown_document",
                "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                "doc_id": project_item.id,
                "imported_document": self._text_provenance(content, prefix="document_content"),
            },
        )
        return project_item

    @staticmethod
    def _document_label_category(label: str) -> str | None:
        """The folder a label places its document in: its first segment, or None without a folder."""
        return document_label_folder(label)

    @staticmethod
    def _category_of_label(label: str) -> str | None:
        """The category a label places its document in, or None when its folder is not a category's."""
        return document_category_for_label(label)

    @classmethod
    def _require_label_in_category(cls, category: str, relative_path: str | None) -> None:
        """Refuse a caller's label that does not put the document in the category it declares.

        The first segment of a label is the document's category in the store,
        and the item returned for a new document reports the declared one. A
        label in another folder, or in none, would store a document under one
        category while the caller and the returned metadata name another.
        """
        if not relative_path:
            return
        if not isinstance(relative_path, str):
            raise TypeError("relative_path must be a string")
        folder = _DOCUMENT_CATEGORY_DIRS.get(category) if isinstance(category, str) else None
        if folder is None:
            raise ValueError(f"unknown document category: {category!r}")
        if cls._category_of_label(relative_path) != category:
            raise ValueError(f"relative_path must name a document under {folder}/ for category {category!r}")

    def _require_unchanged_document_category(self, document_id: str, new_relative_path: str) -> None:
        """Refuse a new label that would put the document in another category.

        The first segment of a label is the document's category, and the
        category decides whether its text may reach a model that is not on the
        local host. A move or a rename may change the rest of the label only.
        """
        if not isinstance(document_id, str) or not isinstance(new_relative_path, str):
            raise TypeError("document id and new label must be strings")
        current_label = self._store_canonical_label(document_id)
        if current_label is None:
            current_label = document_id
        if self._document_label_category(current_label) != self._document_label_category(new_relative_path):
            raise PermissionError("A document cannot be moved to another category.")

    def move_document(
        self,
        document_id: str,
        new_relative_path: str,
        *,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        self._ensure_project_open()
        if self._project_store is None:
            raise RuntimeError("Project store is required before moving documents")
        self._validate_metadata(metadata)
        caller_metadata = _sanitize_caller_action_metadata(metadata)
        self._require_unchanged_document_category(document_id, new_relative_path)
        return self._execute_relabel_action(
            "move_document", document_id, new_relative_path, caller_metadata,
            confirm=confirm, source=source, confirmation_source=confirmation_source,
        )

    def rename_document(
        self,
        document_id: str,
        new_title: str,
        *,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        self._ensure_project_open()
        if self._project_store is None:
            raise RuntimeError("Project store is required before renaming documents")
        if not isinstance(new_title, str) or not new_title.strip():
            raise ValueError("new_title is required")
        self._validate_metadata(metadata)
        caller_metadata = _sanitize_caller_action_metadata(metadata)
        current = Path(document_id)
        new_filename = self._safe_document_filename(
            new_title,
            default_stem=current.stem or "document",
            allow_extensionless=True,
        )
        new_relative_path = document_label(*current.parts[:-1], new_filename)
        # The new label is built from the id the caller passed. That id can be
        # the document's row id, which need not carry the folder of its label.
        self._require_unchanged_document_category(document_id, new_relative_path)
        return self._execute_relabel_action(
            "rename_document", document_id, new_relative_path, caller_metadata,
            confirm=confirm, source=source, confirmation_source=confirmation_source,
        )

    def _execute_relabel_action(
        self,
        action_id: str,
        document_id: str,
        new_relative_path: str,
        caller_metadata: dict[str, object] | None,
        *,
        confirm: bool | None,
        source: str | None,
        confirmation_source: str | None,
    ) -> ProjectItem:
        """Run a rename or move as a registered action, so it is confirmed, locked, checkpointed and recorded."""
        effective_source = self._enclosing_action_source() if source is None else source
        if effective_source is None:
            # A named confirmation channel alone does not name the request source.
            self._resolve_action_confirmation(confirm, caller_metadata, default=False)
            effective_source = _DefaultRequestSource.OMITTED.value
            effective_confirm, confirmation_channel = None, None
        else:
            effective_confirm, confirmation_channel = self._resolve_wrapper_confirmation(
                confirm, caller_metadata, source=effective_source, confirmation_source=confirmation_source,
                default=False,
            )
            if confirm is None and not is_trusted_confirmation_source(effective_source):
                effective_confirm = False
        return self._execute_action(
            action_id=action_id,
            payload={
                "document_id": document_id,
                "new_relative_path": new_relative_path,
                "metadata": caller_metadata,
                "confirm": effective_confirm,
                "confirmed": effective_confirm,
                "confirmation_source": confirmation_channel,
            },
            result_key="item",
            confirmed=effective_confirm,
            source=effective_source,
        )

    def _relabel_document_internal(
        self,
        document_id: str,
        new_relative_path: str,
        *,
        observation_event: str,
        request_id: str | None = None,
        metadata: dict[str, object] | None = None,
        opening: ProjectStore | None = None,
        _compound_checkpoint: _SaveDocumentCheckpoint | None = None,
    ) -> ProjectItem:
        store = self._project_store if opening is None else opening
        if store is None:
            raise RuntimeError("Project store is required before renaming documents")
        action = "move_document" if observation_event == "document.moved" else "rename_document"
        checkpoint = _compound_checkpoint or _RelabelDocumentCheckpoint(
            self, document_id, new_relative_path, action, observation_event, request_id=request_id, opening=opening,
        )
        try:
            # Compared before the rename, while both names still resolve.
            relabels_open_document = self._document_identities_match(
                self.state.document.current_document_id, document_id, opening=opening,
            )
            relabels_project_open_document = self._document_identities_match(
                self.state.project.open_document_id, document_id, opening=opening,
            )
            project_db = opening.db if opening is not None else None
            with self._capture_document_mutation("document.renamed", project_db=project_db) as canonical_mutation:
                with store.document_write_transaction() if _compound_checkpoint is None else nullcontext():
                    if _compound_checkpoint is None:
                        checkpoint.assert_target()
                    item = store.rename_document(document_id, new_relative_path, metadata=metadata)
                    checkpoint.capture_rename(canonical_mutation)
            content = store.read_document(item.id)[1]
            project_item = self._state_project_item(item, {})
            if relabels_open_document:
                self.state.document.current_document_id = project_item.id
                # Unsaved text stays with its dirty flag and authors; only a
                # clean document takes the stored text.
                if not self.state.document.dirty:
                    self.state.document.current_document_content = content
            if relabels_project_open_document:
                self.state.project.open_document_id = project_item.id
            self.list_project_items()
            if isinstance(checkpoint, _RelabelDocumentCheckpoint):
                checkpoint.indexing_started = True
            self._index_document_item(project_item, content)
            self._record_document_observation_event(
                observation_event,
                {
                    "old_doc_id": document_id,
                    "new_doc_id": project_item.id,
                    "doc_id": project_item.id,
                    "document_id": project_item.id,
                },
                canonical_event_type="document.renamed",
                canonical_mutation=canonical_mutation,
            )
            if _compound_checkpoint is None:
                self._release_checkpoint_outside_executor(checkpoint)
            return project_item
        except Exception as err:
            if _compound_checkpoint is None:
                self._rollback_checkpoint(checkpoint, err, action, {"doc_id": document_id})
            raise

    def delete_document(
        self,
        document_id: str,
        *,
        display_label: str | None = None,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        _require_text_argument(document_id, "document_id")
        _require_text_argument(display_label, "display_label", optional=True)
        self._validate_metadata(metadata)
        self._ensure_project_open()
        caller_metadata = _sanitize_caller_action_metadata(metadata)
        effective_source = self._enclosing_action_source() if source is None else source
        if effective_source is None:
            # A named confirmation channel alone does not name the request source.
            self._resolve_action_confirmation(confirm, caller_metadata, default=False)
            effective_source = _DefaultRequestSource.OMITTED.value
            effective_confirm, confirmation_channel = None, None
        else:
            effective_confirm, confirmation_channel = self._resolve_wrapper_confirmation(
                confirm, caller_metadata, source=effective_source, confirmation_source=confirmation_source,
                default=False,
            )
            if confirm is None and not is_trusted_confirmation_source(effective_source):
                effective_confirm = False
        return self._execute_action(
            action_id="delete_document",
            payload={
                "document_id": document_id,
                "display_label": display_label,
                "metadata": caller_metadata,
                "confirm": effective_confirm,
                "confirmed": effective_confirm,
                "confirmation_source": confirmation_channel,
            },
            result_key="item",
            confirmed=effective_confirm,
            source=effective_source,
        )

    def _delete_document_internal(
        self,
        document_id: str,
        *,
        request_id: str,
        display_label: str | None = None,
        metadata: dict[str, object] | None = None,
        opening: ProjectStore | None = None,
    ) -> ProjectItem:
        store = self._project_store if opening is None else opening
        if store is None:
            raise RuntimeError("Project store is required before deleting documents")
        checkpoint = _DeleteDocumentCheckpoint(self, doc_id=document_id, request_id=request_id, opening=opening)
        checkpoint.trash_display_label = display_label
        try:
            # Compared before the trash, while the name still resolves, and by
            # identity as the save compares, not by the spelling of the id.
            trashes_open_document = self._document_identities_match(
                self.state.document.current_document_id, document_id, opening=opening,
            )
            trashes_project_open_document = self._document_identities_match(
                self.state.project.open_document_id, document_id, opening=opening,
            )
            project_db = opening.db if opening is not None else None
            with self._capture_document_mutation("document.trashed", project_db=project_db) as canonical_mutation:
                item = store.trash_document(
                    document_id,
                    display_label=display_label,
                    metadata={**(metadata or {}), "event_id": checkpoint.trash_event_id},
                )
            published_document_id = canonical_mutation.get("document_id")
            if isinstance(published_document_id, str):
                self._register_published_document_row_with_active_checkpoints(published_document_id)
            self._mark_retrieval_document_lifecycle(document_id, "trashed")
            trashed_item = self._state_project_item(item, dict(item.metadata))
            if trashes_project_open_document:
                self.state.project.open_document_id = None
                checkpoint.cleared_open_document = True
            if trashes_open_document:
                self.state.document = DocumentState()
                checkpoint.cleared_editor = self.state.document
            self.list_project_items()
            self._record_document_observation_event(
                "document.deleted",
                {"doc_id": document_id, "trash_path": trashed_item.path},
                canonical_event_type="document.trashed",
                canonical_mutation=canonical_mutation,
            )
            self._record_workflow_provenance(
                "delete_document",
                {
                    "action": "delete_document",
                    "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                    "doc_id": document_id,
                    "trash_path": trashed_item.path,
                },
            )
            self._release_checkpoint_outside_executor(checkpoint)
            return trashed_item
        except Exception as err:
            self._rollback_checkpoint(checkpoint, err, "delete_document", {"doc_id": document_id})
            raise

    def list_trash_items(self) -> list[ProjectItem]:
        self._ensure_project_open()
        if self._project_store is None:
            raise RuntimeError("Project store is required before listing trash")
        return [
            self._state_project_item(item, ReadOnlyMetadata(item.metadata))
            for item in self._project_store.list_trash_items()
        ]

    def read_trash_document(self, trash_id: str) -> DocumentSnapshot:
        """Read retained content without replacing the active editor state."""
        self._ensure_project_open()
        if self._project_store is None:
            raise RuntimeError("Project store is required before opening trash")
        _path, content, _metadata = self._project_store.read_trash_document(trash_id)
        return DocumentSnapshot(
            current_document_id=trash_id,
            current_document_content=content,
        )

    def restore_trash_document(
        self,
        trash_id: str,
        *,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        _require_text_argument(trash_id, "trash_id")
        self._validate_metadata(metadata)
        self._ensure_project_open()
        caller_metadata = _sanitize_caller_action_metadata(metadata)
        effective_source = self._enclosing_action_source() if source is None else source
        if effective_source is None:
            # A named confirmation channel alone does not name the request source.
            self._resolve_action_confirmation(confirm, caller_metadata, default=False)
            effective_source = _DefaultRequestSource.OMITTED.value
            effective_confirm, confirmation_channel = None, None
        else:
            effective_confirm, confirmation_channel = self._resolve_wrapper_confirmation(
                confirm, caller_metadata, source=effective_source, confirmation_source=confirmation_source,
                default=False,
            )
            if confirm is None and not is_trusted_confirmation_source(effective_source):
                effective_confirm = False
        return self._execute_action(
            action_id="restore_trash_document",
            payload={
                "trash_id": trash_id,
                "metadata": caller_metadata,
                "confirm": effective_confirm,
                "confirmed": effective_confirm,
                "confirmation_source": confirmation_channel,
            },
            result_key="item",
            confirmed=effective_confirm,
            source=effective_source,
        )

    def _restore_trash_document_internal(
        self,
        trash_id: str,
        *,
        opening: ProjectStore,
        request_id: str,
        metadata: dict[str, object] | None = None,
    ) -> ProjectItem:
        if opening is not self._project_store:
            raise RuntimeError("The action's project opening is no longer current.")
        with publish_restored_document(
            opening,
            trash_id,
            metadata=metadata,
            take_checkpoint=functools.partial(
                _RestoreDocumentCheckpoint, self, trash_id=trash_id, request_id=request_id,
            ),
            rollback=functools.partial(
                self._rollback_checkpoint, action="restore_trash_document", context={"trash_id": trash_id},
            ),
        ) as publication:
            project_item = self._state_project_item(publication.item, {})
            self.list_project_items()
            publication.checkpoint.indexing_started = True
            self._index_document_item(project_item, publication.content)
            self._mark_retrieval_document_lifecycle(project_item.id, "current")
            pre_post_hash = self._sha256_text(publication.content)
            self._record_document_observation_event(
                "document.restored",
                {
                    "trash_id": trash_id,
                    "doc_id": project_item.id,
                    "pre_document_hash": pre_post_hash,
                    "post_document_hash": pre_post_hash,
                },
                canonical_event_type="document.restored",
                canonical_mutation=publication.receipt,
            )
            self._record_workflow_provenance(
                "restore_trash_document",
                {
                    "action": "restore_trash_document",
                    "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                    "trash_id": trash_id,
                    "doc_id": project_item.id,
                    "pre_document_hash": pre_post_hash,
                    "post_document_hash": pre_post_hash,
                },
            )
            self._release_checkpoint_outside_executor(publication.checkpoint)
            return project_item

    def restore_trash_document_as(
        self,
        trash_id: str,
        new_title: str,
        *,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        _require_text_argument(trash_id, "trash_id")
        _require_text_argument(new_title, "new_title")
        self._validate_metadata(metadata)
        self._ensure_project_open()
        caller_metadata = _sanitize_caller_action_metadata(metadata)
        effective_source = self._enclosing_action_source() if source is None else source
        if effective_source is None:
            # A named confirmation channel alone does not name the request source.
            self._resolve_action_confirmation(confirm, caller_metadata, default=False)
            effective_source = _DefaultRequestSource.OMITTED.value
            effective_confirm, confirmation_channel = None, None
        else:
            effective_confirm, confirmation_channel = self._resolve_wrapper_confirmation(
                confirm, caller_metadata, source=effective_source, confirmation_source=confirmation_source,
                default=False,
            )
            if confirm is None and not is_trusted_confirmation_source(effective_source):
                effective_confirm = False
        return self._execute_action(
            action_id="restore_trash_document_as",
            payload={
                "trash_id": trash_id,
                "new_title": new_title,
                "metadata": caller_metadata,
                "confirm": effective_confirm,
                "confirmed": effective_confirm,
                "confirmation_source": confirmation_channel,
            },
            result_key="item",
            confirmed=effective_confirm,
            source=effective_source,
        )

    def _restore_trash_document_as_internal(
        self,
        trash_id: str,
        new_title: str,
        *,
        opening: ProjectStore,
        request_id: str,
        metadata: dict[str, object] | None = None,
    ) -> ProjectItem:
        if opening is not self._project_store:
            raise RuntimeError("The action's project opening is no longer current.")
        with publish_renamed_restore(
            opening,
            trash_id,
            metadata=metadata,
            filename_for=lambda stem: self._safe_document_filename(new_title, default_stem=stem),
            take_checkpoint=lambda relative_path: _RestoreAsDocumentCheckpoint(
                self, trash_id=trash_id, new_doc_id=relative_path, request_id=request_id,
            ),
            rollback=functools.partial(
                self._rollback_checkpoint, action="restore_trash_document_as", context={"trash_id": trash_id},
            ),
        ) as publication:
            checkpoint = publication.checkpoint
            project_item = self._state_project_item(publication.item, {})
            self.list_project_items()
            checkpoint.indexing_started = True
            self._index_document_item(project_item, publication.content)
            with opening._project_store_lock():
                if opening.resolve_active_document_id(publication.original_id) is None:
                    checkpoint.source_indexing_started = True
                    self._mark_retrieval_document_lifecycle(publication.original_id, "logically_deleted")
            self._mark_retrieval_document_lifecycle(project_item.id, "current")
            pre_post_hash = self._sha256_text(publication.content)
            self._record_document_observation_event(
                "document.restored",
                {
                    "trash_id": trash_id,
                    "doc_id": project_item.id,
                    "restore_mode": "rename",
                    "pre_document_hash": pre_post_hash,
                    "post_document_hash": pre_post_hash,
                },
                canonical_event_type="document.written",
                canonical_mutation=publication.destination_receipt,
            )
            self._record_workflow_provenance(
                "restore_trash_document",
                {
                    "action": "restore_trash_document",
                    "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                    "trash_id": trash_id,
                    "restore_mode": "rename",
                    "doc_id": project_item.id,
                    "pre_document_hash": pre_post_hash,
                    "post_document_hash": pre_post_hash,
                },
            )
            self._release_checkpoint_outside_executor(checkpoint)
            return project_item

    def permanently_delete_trash_document(
        self,
        trash_id: str,
        *,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> ProjectItem:
        _require_text_argument(trash_id, "trash_id")
        self._validate_metadata(metadata)
        self._ensure_project_open()
        caller_metadata = _sanitize_caller_action_metadata(metadata)
        effective_source = self._enclosing_action_source() if source is None else source
        if effective_source is None:
            # Validate the caller inputs without assigning a trusted source to
            # them. The executor records its normal pending confirmation.
            self._resolve_action_confirmation(confirm, caller_metadata, default=False)
            effective_source = _DefaultRequestSource.OMITTED.value
            effective_confirm, confirmation_channel = None, None
        else:
            effective_confirm, confirmation_channel = self._resolve_wrapper_confirmation(
                confirm, caller_metadata, source=effective_source, confirmation_source=confirmation_source,
                default=False,
            )
            if confirm is None and not is_trusted_confirmation_source(effective_source):
                effective_confirm = False
        return self._execute_action(
            action_id="permanently_delete_trash_document",
            payload={
                "trash_id": trash_id,
                "metadata": caller_metadata,
                "confirm": effective_confirm,
                "confirmed": effective_confirm,
                "confirmation_source": confirmation_channel,
            },
            result_key="item",
            confirmed=effective_confirm,
            source=effective_source,
        )

    def _permanently_delete_trash_document_internal(
        self,
        trash_id: str,
        *,
        request_id: str,
        metadata: dict[str, object] | None = None,
        opening: ProjectStore | None = None,
    ) -> ProjectItem:
        store = self._project_store if opening is None else opening
        if store is None:
            raise RuntimeError("Project store is required before permanently deleting trash")
        checkpoint = _MutationCheckpoint(self, trash_id=trash_id, request_id=request_id, opening=opening)
        try:
            with store._project_store_lock():
                with self._capture_document_mutation(
                    "document.permanently_deleted", project_db=opening.db if opening is not None else None,
                ) as canonical_mutation:
                    item = store.permanently_delete_trash_document(
                        trash_id,
                        metadata=metadata,
                    )
                deleted_item = self._state_project_item(item, dict(item.metadata))
                original_id = deleted_item.metadata.get("original_id")
                if (
                    isinstance(original_id, str)
                    and original_id.strip()
                    and not store.exists(original_id)
                ):
                    self._mark_retrieval_document_lifecycle(
                        original_id, "logically_deleted"
                    )
            doc_identifier = (
                deleted_item.metadata.get("internal_id")
                or deleted_item.metadata.get("original_id")
                or deleted_item.id
                or trash_id
            )
            self._record_document_observation_event(
                "document.permanently_deleted",
                {
                    "trash_id": trash_id,
                    "original_id": deleted_item.metadata.get("original_id", ""),
                    "label": deleted_item.label,
                    "doc_id": doc_identifier,
                    "document_id": doc_identifier,
                },
                canonical_event_type="document.permanently_deleted",
                canonical_mutation=canonical_mutation,
            )
            self._record_workflow_provenance(
                "permanently_delete_trash_document",
                {
                    "action": "permanently_delete_trash_document",
                    "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                    "trash_id": trash_id,
                    "original_id": deleted_item.metadata.get("original_id", ""),
                },
            )
            self._release_checkpoint_outside_executor(checkpoint)
            return deleted_item
        except Exception as err:
            self._rollback_checkpoint(checkpoint, err, "permanently_delete_trash_document", {"trash_id": trash_id})
            raise

    @property
    def has_project_store(self) -> bool:
        """Whether a project's encrypted store is open on this service."""
        return self._project_store is not None

    def read_open_project_id(self) -> str:
        """Read the immutable identity of the currently authenticated project."""
        with self._mutation_lock:
            db = self._open_trust_db()
            if db is None:
                raise RuntimeError("Open a project first.")
            return db.get_project_id()

    def read_open_project_name(self, project_root: Path, *, expected_project_id: str) -> str:
        """Read the canonical display name of the reviewed and authenticated project."""
        with self._mutation_lock:
            store = self._project_store
            if store is None or project_root.is_symlink() or store.project_root.resolve() != project_root.resolve():
                raise RuntimeError("The reviewed project is no longer open.")
            with store.db.store_transaction(readonly=True) as transaction:
                if store.db.get_project_id(conn=transaction.conn) != expected_project_id:
                    raise RuntimeError("The reviewed project is no longer open.")
                return store.get_project_name()

    def read_open_project_document_ids(
        self, project_root: Path, *, expected_opening: object | None,
    ) -> tuple[str, ...]:
        """Read active document IDs from the exact authenticated project opening."""
        with self._mutation_lock:
            store = self._project_store
            if store is None:
                raise RuntimeError("Open an encrypted project before browsing its folders.")
            if (
                expected_opening is None
                or self.current_project_opening is not expected_opening
                or project_root.is_symlink()
                or store.project_root.resolve() != project_root.resolve()
            ):
                raise RuntimeError("The reviewed project is no longer open.")
            with store.db.store_transaction(readonly=True):
                return tuple(item.id for item in store.list_documents())

    @property
    def current_project_opening(self) -> object | None:
        """Return an opaque identity for the installed opening, if any."""
        opening = self._project_opening
        return opening[0] if opening is not None else None

    def _matches_project_opening(self, reviewed: object) -> bool:
        """Match a reviewed reference while the project mutation lock is held."""
        opening = self._project_opening
        return opening is not None and (
            reviewed is opening[0] or reviewed is opening[1] or reviewed is self.state.project
        )

    def export_project_support_bundle(
        self,
        project: object,
        write_bundle: Callable[[Path, str, dict[str, Any]], Path],
        *,
        diagnostics: dict[str, str] | None = None,
    ) -> Path:
        """Collect and publish redacted diagnostics for the same reviewed project."""
        from exegesis_engine.storage.redaction import redact_local_support_bundle

        with self._mutation_lock:
            store = self._project_store
            if store is None or not self._matches_project_opening(project):
                raise RuntimeError("Review the current project before exporting diagnostics.")
            bundle_id = f"support-{uuid.uuid4().hex}"
            db = store.db
            with db.document_write_transaction():
                db.store_support_bundle(bundle_id, {"schema_version": 1})
                sources = []
                # Each collector replaces its sources, so publish their union.
                for collect in (db.store_indexing_queue_support_bundle_sources,
                                db.store_document_version_support_bundle_sources,
                                db.store_basket_lifecycle_support_bundle_sources):
                    collect(bundle_id)
                    sources.extend({
                        "source_kind": row["source_kind"],
                        "source_status": row["source_status"],
                        "data": row["redacted_data"],
                    } for row in db.get_support_bundle_sources(bundle_id))
                db.store_support_bundle_sources(bundle_id, sources)
                exported: dict[str, Any] = {
                    "bundle": db.get_support_bundle(bundle_id),
                    "sources": db.get_support_bundle_sources(bundle_id),
                }
                if diagnostics is not None:
                    exported["diagnostics"] = diagnostics
                payload = redact_local_support_bundle(exported)
            return write_bundle(store.project_root, bundle_id, payload)

    @contextmanager
    def project_read_snapshot(self) -> Iterator[None]:
        """Keep a group of synchronous project reads on one encrypted read-only snapshot."""
        with self._mutation_lock:
            db = self._open_trust_db()
            if db is None:
                yield
                return
            with db.store_transaction(readonly=True):
                yield

    def is_transcript_basket_item(self, item: BasketItem) -> bool:
        """Classify a basket item using the project's transcript policy."""
        return self._is_transcript_basket_item(item)

    def basket_snapshot(self) -> BasketState:
        """Read the current basket, including retained display items, without sharing state."""
        with self._mutation_lock:
            return self.state.basket.snapshot()

    @contextmanager
    def document_write_transaction(self, *, replacement_label: str | None = None) -> Iterator[None]:
        """Publish every document mutation made inside this block in one store transaction.

        The service mutation lock is taken before the store's write transaction,
        the same order every engine mutation uses, so a client grouping several
        actions (a replacing move deletes one document and moves another) cannot
        deadlock against an action running on a worker thread. Do not await
        worker IO inside it.

        A replacement at a single label also preserves its derived retrieval
        metadata if the encrypted store transaction rolls back.
        """
        with self._mutation_lock:
            store = self._project_store
            if store is None:
                raise RuntimeError("Open a project before changing its documents.")
            retrieval = self._retrieval_service
            if replacement_label is None or retrieval is None:
                with store.document_write_transaction():
                    yield
                return

            from exegesis_engine.retrieval.cache_storage import (
                restore_checkpoint_retrieval_keyword_rows,
                restore_checkpoint_retrieval_metadata,
                snapshot_checkpoint_retrieval,
            )

            project_path = self.state.project.current_project_id_or_path
            retrieval_id = _retrieval_document_id(replacement_label, project_path)
            shared_index = getattr(retrieval, "project_store", None) is store
            snapshot = None
            with store._project_store_lock():
                try:
                    with store.db.store_transaction(readonly=False) as transaction:
                        snapshot = snapshot_checkpoint_retrieval(
                            retrieval, [(replacement_label, retrieval_id)],
                            shared_connection=transaction.conn if shared_index else None,
                        ).get(replacement_label)
                        yield
                except BaseException:
                    if snapshot is not None:
                        restore_checkpoint_retrieval_metadata(retrieval, retrieval_id, snapshot)
                        if not shared_index:
                            restore_checkpoint_retrieval_keyword_rows(retrieval, retrieval_id, snapshot)
                    raise

    @contextmanager
    def basket_admission_transaction(self) -> Iterator[None]:
        """Publish every basket admission made inside this block in one store transaction.

        The service mutation lock is taken before the store's write transaction,
        the same order every engine mutation uses, so a client batch cannot
        deadlock against another thread mutating service state and storage. If
        the block raises, the live basket and workflow state are restored and the
        store transaction publishes nothing. Do not await worker IO inside it.
        """
        with self._mutation_lock:
            store = self._project_store
            if store is None:
                raise RuntimeError("Open a project before admitting basket material.")
            basket_before = copy.deepcopy(self.state.basket)
            workflow_before = copy.deepcopy(self.state.workflow)
            batch = self._manual_basket_batch
            owns_batch = batch is None and store.db.current_transaction_mode() is None
            if owns_batch:
                batch = []
                self._manual_basket_batch = batch
                self._promotion_basket_batch = []
            try:
                with store.db.document_write_transaction():
                    yield
            except BaseException:
                self.state.basket = basket_before
                self.state.workflow = workflow_before
                raise
            else:
                if owns_batch and self._project_store is store:
                    if batch:
                        self._manual_basket_basis = batch[-1]
                    if self._promotion_basket_batch:
                        self._promotion_basket_basis = self._promotion_basket_batch[-1]
            finally:
                if owns_batch:
                    self._manual_basket_batch = None
                    self._promotion_basket_batch = None

    def _can_run_projectless_basket_action(self, action_id: str) -> bool:
        return (
            self._action_executor is None
            and self._project_store is None
            and action_id in _EXECUTOR_OPTIONAL_ACTIONS
        )

    def add_basket_item(
        self,
        item_id: str,
        *,
        item_type: str = "excerpt",
        label: str | None = None,
        payload: dict[str, object] | None = None,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> BasketState:
        _validate_basket_item_arguments(item_id, item_type, label, payload)
        self._admit_retrieval_promotion_claim(item_id, item_type, payload)
        basket_payload = payload
        effective_source = self._enclosing_action_source() if source is None else source
        effective_confirm, confirmation_channel = self._resolve_wrapper_confirmation(
            confirm, source=effective_source, confirmation_source=confirmation_source,
            default=False,
        )

        with self._mutation_lock:
            if self._can_run_projectless_basket_action("add_basket_item"):
                self._prepare_action_dispatch("add_basket_item")
                if effective_confirm is not True:
                    raise RuntimeError("Action pending user confirmation: add_basket_item")
                requested = None
                if effective_source is not None:
                    admitted_label, admitted_payload = require_model_excerpt_in_source(
                        self, source=effective_source, item_id=item_id, item_type=item_type,
                        payload=basket_payload, opening=None, label=label,
                    )
                    if admitted_payload is not basket_payload or admitted_label != label:
                        requested = (label, basket_payload)
                    label, basket_payload = admitted_label, admitted_payload
                return self._add_basket_item_internal(
                    item_id, item_type=item_type, label=label, payload=basket_payload, requested=requested,
                )

        if effective_source is None and self._action_executor is not None:
            # The registered request needs a named requester.
            effective_source = _DefaultRequestSource.OMITTED.value
            confirmation_channel = confirmation_source

        return self._execute_action(
            action_id="add_basket_item",
            payload={
                "item_id": item_id,
                "item_type": item_type,
                "label": label,
                "payload": basket_payload,
                "confirm": effective_confirm,
                "confirmed": effective_confirm,
                "confirmation_source": confirmation_channel,
            },
            result_key="basket",
            confirmed=effective_confirm,
            source=effective_source,
        )

    def _admit_retrieval_promotion_claim(
        self, item_id: str, item_type: str, payload: dict[str, object] | None
    ) -> dict[str, object] | None:
        """Run retrieval's admission contract on a payload that claims a promotion.

        Returns the validated payload, or None when the item makes no claim.
        A retrieval claim enters durable lifecycle metadata, unlike a legacy
        label-only item that merely borrows the namespace, so it is admitted
        before the item can be used in-session or persisted; restart
        reconstruction must never be the first place an invalid claim is
        rejected.

        The import is function-local by design.  Importing the shared engine
        must never pull `exegesis_engine.retrieval` in with it —
        `test_fts_durable_promotion_without_retrieval_import.py` pins that:
        installing this seam from a retrieval-owned module at import time would
        pull retrieval into every engine import.  Only a caller that already
        claims a promotion pays the import.
        """
        if not (
            self._is_retrieval_promotion_item_id(item_id)
            and payload is not None
            and self._payload_claims_retrieval_promotion(payload)
        ):
            return None
        from exegesis_engine.retrieval.service import (
            basket_item_add_kwargs_from_promotion_item,
        )

        try:
            validated = basket_item_add_kwargs_from_promotion_item(payload)
        except ValueError as exc:
            raise ValueError(
                "retrieval promotion payload failed basket admission: "
                f"{exc}"
            ) from exc
        if validated["item_id"] != item_id:
            raise ValueError(
                "retrieval promotion payload item_id must match basket item_id"
            )
        if validated["item_type"] != item_type:
            raise ValueError(
                "retrieval promotion payload item_type must match basket item_type"
            )
        return validated["payload"]

    def _add_basket_item_internal(
        self,
        item_id: str,
        *,
        item_type: str = "excerpt",
        label: str | None = None,
        payload: dict[str, object] | None = None,
        opening: ProjectStore | None = None,
        requested: tuple[str | None, dict[str, object] | None] | None = None,
        **kwargs: Any,
    ) -> BasketState:
        """Add one basket item.

        ``requested`` is the caller's own label and payload when the engine
        admits different ones (a model's item whose display names the engine
        set); provenance then records both what was asked and what was stored.
        """
        store = self._project_store if opening is None else opening
        _validate_basket_item_arguments(item_id, item_type, label, payload)
        # Under 'standard' a transcript excerpt and a whole transcript document
        # are both refused at admission, as the client refuses them; neither
        # waits for the context filter to withhold it.
        refused_message = _STANDARD_TRANSCRIPT_ADMISSION_REFUSALS.get(item_type.casefold().strip())
        if (
            refused_message is not None
            and self.active_confidentiality_profile == "standard"
            and self._is_transcript_basket_item(
                BasketItem(id=item_id, item_type=item_type, label=label or item_id, payload=payload or {}),
                opening=opening,
            )
        ):
            raise PermissionError(refused_message)
        admitted_payload = self._admit_retrieval_promotion_claim(item_id, item_type, payload)
        if admitted_payload is not None:
            # Canonical capture binding adds an engine-owned durable field.
            # Keep it off the retrieval-issued caller object so a persistence
            # failure can be retried with the original admission payload.
            payload = dict(admitted_payload)
            self._bind_promotion_to_canonical_source(item_id, payload, opening=opening)
        basket_items = (
            self._manual_basket_items_for_add(item_id, opening=opening)
            if admitted_payload is None else self.state.basket.items
        )
        existing = next((i for i in basket_items if i.id == item_id), None)
        if existing is not None:
            is_incoming_promotion = self._is_retrieval_promotion_item(item_id, payload)
            is_existing_promotion = self._is_retrieval_promotion_item(existing.id, existing.payload)
            if is_incoming_promotion != is_existing_promotion:
                kind = "retrieval promotion" if is_incoming_promotion else "basket item"
                other_kind = "non-promotion basket item" if is_incoming_promotion else "retrieval promotion"
                raise ValueError(
                    f"cannot add {kind}: item ID '{item_id}' collides with an existing {other_kind}"
                )
            if existing.item_type != item_type:
                raise ValueError(
                    f"cannot add basket item: item ID '{item_id}' collides with an existing item of type '{existing.item_type}'"
                )
        check_promotion_basis = (
            admitted_payload is not None and store is not None and not self._durable_basket_load_degraded
        )
        if existing is not None:
            if check_promotion_basis:
                self._require_current_promotion_basket_basis(existing.id, operation="adding", opening=opening)
            published = BasketState(self.state.basket.items, item_id).snapshot()
            self.state.basket.selected_basket_item_id = item_id
            # A deduplicated add is still a recorded user action, named as a
            # dedup so a reader can tell it from a first add.
            self._record_basket_item_added_provenance(
                existing,
                requested_label=label,
                requested_payload=payload,
                requested=requested,
                deduplicated=True,
            )
            return published
        previous_items = list(self.state.basket.items)
        previous_selected_basket_item_id = self.state.basket.selected_basket_item_id
        item = BasketItem(
            id=item_id,
            item_type=item_type,
            label=label or item_id,
            payload=dict(payload) if payload else {},
        )
        next_promotion_id = (
            self._require_current_promotion_basket_basis(
                None, operation="adding", incoming_item=item, opening=opening,
            )
            if check_promotion_basis else None
        )
        insertion_index = len(basket_items)
        if next_promotion_id is not None:
            insertion_index = next(index for index, entry in enumerate(basket_items) if entry.id == next_promotion_id)
        published_items = list(basket_items)
        published_items.insert(insertion_index, item)
        published = BasketState(published_items, item_id).snapshot()
        basket_items.insert(insertion_index, item)
        self.state.basket.items = basket_items
        self.state.basket.selected_basket_item_id = item_id
        try:
            if self._is_retrieval_promotion_item(item_id, item.payload):
                self._persist_durable_basket_item_link_and_membership(item, opening=opening)
            elif store is not None:
                self._save_manual_basket_items(opening=opening)
        except Exception:
            self.state.basket.items = previous_items
            self.state.basket.selected_basket_item_id = previous_selected_basket_item_id
            raise
        self._record_basket_item_added_provenance(
            item,
            requested_label=label,
            requested_payload=payload,
            requested=requested,
            deduplicated=False,
        )
        return published

    def _record_basket_item_added_provenance(
        self,
        item: BasketItem,
        *,
        requested_label: str | None,
        requested_payload: dict[str, object] | None,
        deduplicated: bool,
        requested: tuple[str | None, dict[str, object] | None] | None = None,
    ) -> None:
        """Record one ``add_basket_item`` call in the audit and provenance trail.

        Both outcomes of the call are recorded here so a dedup can never become
        an unlogged mutation attempt; ``deduplicated`` names which one happened.

        When the engine stored a label and payload other than the caller's
        (``requested`` holds the caller's), ``label_sha256`` and ``payload``
        keep describing the request and ``stored_label_sha256`` and
        ``stored_payload`` describe what was stored, reduced the same way.
        """
        stored_label: str | None = None
        stored_payload: dict[str, object] | None = None
        if requested is not None:
            stored_label, stored_payload = requested_label, requested_payload
            requested_label, requested_payload = requested

        self._record_audit_event(
            "basket.item_added",
            {
                "item_id": item.id,
                "item_type": item.item_type,
                "basket_size": len(self.state.basket.items),
                "deduplicated": deduplicated,
            },
        )
        # Provenance: the record says hashes-and-counts-only, and this record
        # is also returned to the caller as output provenance, so every string
        # value of the payload (a short quotation or a title as much as a long
        # text) is kept only as its digest and length. A payload key that is
        # not an identifier is named by its fingerprint, as the redaction
        # passes name it, and what it holds is kept as content.
        def reduced(source_payload: dict[str, object] | None) -> dict[str, object]:
            redacted_payload: dict[str, object] = {}
            for k, v in (source_payload or {}).items():
                key_is_identifier = _audit_metadata.redaction_key_is_identifier(str(k))
                name = k if key_is_identifier else _audit_metadata.redaction_key_fingerprint(str(k))
                if isinstance(v, str) or (not key_is_identifier and isinstance(v, (int, float, bool))):
                    text = v if isinstance(v, str) else str(v)
                    redacted_payload[f"{name}_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    redacted_payload[f"{name}_char_count"] = len(text)
                elif isinstance(v, (int, float, bool)) or v is None:
                    redacted_payload[name] = v
                elif isinstance(v, list):
                    redacted_payload[f"{name}_count"] = len(v)
                    redacted_payload[f"{name}_digest"] = self._stable_mapping_digest({k: v})
                elif isinstance(v, dict):
                    redacted_payload[f"{name}_keys"] = sorted(
                        key
                        if _audit_metadata.redaction_key_is_identifier(str(key))
                        else _audit_metadata.redaction_key_fingerprint(str(key))
                        for key in v
                    )
            return redacted_payload

        redacted_payload = reduced(requested_payload)
        provenance = {
            "action": "add_basket_item",
            "redaction_policy": _HASHES_AND_COUNTS_ONLY,
            "item_id": item.id,
            "item_type": item.item_type,
            "label_sha256": hashlib.sha256(
                (requested_label or item.id).encode("utf-8")
            ).hexdigest(),
            "payload": redacted_payload,
            "basket_size": len(self.state.basket.items),
            "deduplicated": deduplicated,
        }
        if requested is not None:
            provenance["stored_label_sha256"] = hashlib.sha256(
                (stored_label or item.id).encode("utf-8")
            ).hexdigest()
            provenance["stored_payload"] = reduced(stored_payload)
        self._record_workflow_provenance("add_basket_item", provenance)

    def remove_basket_item(
        self,
        item_id: str,
        *,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> BasketState:
        _require_text_argument(item_id, "item_id")
        return self._execute_basket_removal_action(
            "remove_basket_item",
            {"item_id": item_id},
            confirm=confirm,
            source=source,
            confirmation_source=confirmation_source,
        )

    def _remove_basket_item_internal(
        self, item_id: str, *, require_current_basis: bool = False, opening: ProjectStore | None = None,
    ) -> BasketState:
        """Remove one basket item, retiring its durable promotion record with it.

        The rollback contract is all-or-nothing: the durable membership rewrite
        and the lifecycle row's retirement are one store transaction, so the
        in-memory restore below hands the caller a basket durable truth still
        agrees with.
        """

        _require_text_argument(item_id, "item_id")
        store = self._project_store if opening is None else opening
        previous_items = list(self.state.basket.items)
        previous_selected_basket_item_id = self.state.basket.selected_basket_item_id
        removed_item = next(
            (item for item in previous_items if item.id == item_id), None
        )
        retire_promotion = removed_item is not None and self._durable_promotion_link_is_recorded(
            removed_item, opening=opening,
        )
        if require_current_basis and removed_item is not None and store is not None:
            if retire_promotion:
                if not self._durable_basket_load_degraded:
                    self._require_current_promotion_basket_basis(item_id, operation="removing", opening=opening)
            elif not self._manual_basket_load_degraded:
                self._require_current_manual_basket_basis(opening=opening)
        remaining = [item for item in previous_items if item.id != item_id]
        selected = previous_selected_basket_item_id
        if selected == item_id:
            selected = remaining[0].id if remaining else None
        published = BasketState(remaining, selected).snapshot()
        self.state.basket.items = remaining
        self.state.basket.selected_basket_item_id = selected
        try:
            if retire_promotion:
                self._retire_durable_retrieval_promotions([item_id], opening=opening)
            elif removed_item is not None and store is not None:
                self._save_manual_basket_items(opening=opening)
        except Exception:
            self.state.basket.items = previous_items
            self.state.basket.selected_basket_item_id = previous_selected_basket_item_id
            raise
        self._record_audit_event(
            "basket.item_removed",
            {"item_id": item_id, "basket_size": len(self.state.basket.items)},
        )
        return published

    def clear_basket(
        self,
        *,
        confirm: bool | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> BasketState:
        return self._execute_basket_removal_action(
            "clear_basket",
            {},
            confirm=confirm,
            source=source,
            confirmation_source=confirmation_source,
        )

    def _execute_basket_removal_action(
        self,
        action_id: str,
        payload: dict[str, Any],
        *,
        confirm: bool | None,
        source: str | None,
        confirmation_source: str | None,
    ) -> BasketState:
        source = self._enclosing_action_source() if source is None else source
        with self._mutation_lock:
            if self._action_executor is None and source is not None and not is_trusted_confirmation_source(source):
                raise RuntimeError(f"AppAction executor is required to execute {action_id}")
            confirmed = None
            if confirm is not None:
                confirmed, channel = self._resolve_wrapper_confirmation(
                    confirm, source=source, confirmation_source=confirmation_source, default=None,
                )
                payload.update(confirm=confirmed, confirmed=confirmed, confirmation_source=channel)
            if self._can_run_projectless_basket_action(action_id):
                self._prepare_action_dispatch(action_id)
                if action_id == "remove_basket_item":
                    return self._remove_basket_item_internal(payload["item_id"])
                if action_id == "clear_basket":
                    return self._clear_basket_internal()
        return self._execute_action(
            action_id=action_id,
            payload=payload,
            result_key="basket",
            confirmed=confirmed,
            source=source,
        )

    def _clear_basket_internal(self, *, opening: ProjectStore | None = None, **kwargs: Any) -> BasketState:
        """Empty the basket, retiring every durable promotion record with it.

        The rollback contract is all-or-nothing: emptying durable membership and
        retiring the lifecycle rows it named are one store transaction, so a
        failure leaves both intact and the in-memory restore below is a true
        statement about the store rather than a guess that a restart would
        contradict.
        """

        prev_size = len(self.state.basket.items)
        previous_basket = self.state.basket
        # Emptying the basket empties membership, so every promotion id
        # membership names is retired with it -- including one whose payload
        # stopped claiming a promotion, and one this session could not use.
        # Rewriting membership to ``[]`` while leaving those rows behind is what
        # orphans them: nothing would name them again.
        removed_promotion_ids = sorted(
            self._durably_recorded_promotion_ids(opening=opening)
            | {
                item.id for item in previous_basket.items
                if self._is_retrieval_promotion_item(item.id, item.payload)
            }
        )
        basket = BasketState()
        published = basket.snapshot()
        self.state.basket = basket
        try:
            self._retire_durable_retrieval_promotions(removed_promotion_ids, persist_manual=True, opening=opening)
            self._stage_manual_basket_basis({})
        except Exception:
            self.state.basket = previous_basket
            raise
        self._record_audit_event(
            "basket.cleared",
            {
                "cleared_item_count": prev_size,
                # The lifecycle rows for these ids are gone, and the store's
                # enumeration surface is driven by that table, so their
                # lifecycle history is reachable only by id from here on.  A
                # count alone would strand it.
                "retired_promotion_item_ids": removed_promotion_ids,
            },
        )
        return published

    _NOTEBOOK_TRANSCRIPT_METADATA_PREFIX: ClassVar[str] = "notebook_transcript_v1:"

    def read_document_content(self, document_id: str) -> str:
        """Canonical content of one document, leaving the active document unchanged."""
        if self._project_store is None:
            raise RuntimeError("Open a project first.")
        return self._project_store.read_document(document_id)[1]

    def load_project_document_contents(self) -> dict[str, str]:
        """Read saved active documents by current label for workspace hydration."""
        with self._mutation_lock:
            db = self._require_trust_db("loading project documents")
            return {row["document_id"]: row["content"] for row in db.list_documents()}

    @staticmethod
    def _read_history_proposals(store: ProjectStore, document_id: str, *, exact: bool = False) -> list[dict[str, Any]]:
        reader = _history_proposal_reader.get()
        if reader is not None and reader.store is store and reader.document_id == document_id:
            return reader.read()
        if exact:
            return store.db.get_proposals_for_document(document_id, exact=True)
        return store.db.get_proposals_for_document(document_id)

    def read_document_history(self, document_id: str, *, exact: bool = False) -> list[dict[str, Any]]:
        """Read saved versions with verified model and proposal authorship."""
        store = self._project_store
        if store is None:
            return []
        # Keep versions and verified attribution in one immutable store snapshot.
        with store.db.store_transaction(readonly=True):
            read_versions = store.get_exact_document_history if exact else store.get_document_history
            history = read_versions(document_id, limit=100)
            for version in history:
                version["authorship"] = self.get_mutation_authorship_evidence(version["version_id"])
            model_versions = [row for row in history if is_model_authored(row)]
            if model_versions:
                proposals = self._read_history_proposals(store, document_id, exact=exact)
                for version in model_versions:
                    link_accepted_proposals(version, proposals, self.verify_proposal_link)
        return history

    def read_document_history_decisions(self, document_id: str) -> list[dict[str, Any]]:
        """Read rejected proposals separately from immutable saved versions."""
        store = self._project_store
        if store is None:
            return []
        db = store.db
        with db.store_transaction(readonly=True) as transaction:
            decisions = []
            for proposal in self._read_history_proposals(store, document_id):
                if proposal.get("status") != "rejected":
                    continue
                run_id = proposal.get("model_run_id")
                with _reuse_history_model_run_read(db, transaction.conn):
                    run = self.get_model_run(run_id) if run_id else None
                    verified = rejection_is_verified(proposal, self.verify_proposal_link)
                decisions.append(rejected_decision_record(proposal, run, verified=verified))
        return decisions

    def read_document_history_view(
        self, document_id: str, *, exact: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Read saved history, optional parent content and rejected decisions in one snapshot."""
        store = self._project_store
        if store is None:
            return [], []
        db = store.db
        with db.store_transaction(readonly=True), contextlib.ExitStack() as history_scope:
            # The combined view uses the same decoded proposals for both projections.
            query_proposals = db.get_proposals_for_document
            if exact:
                query_proposals = functools.partial(query_proposals, exact=True)
            read_proposals = functools.cache(lambda: query_proposals(document_id))
            token = _history_proposal_reader.set(_HistoryProposalReader(store, document_id, read_proposals))
            history_scope.callback(_history_proposal_reader.reset, token)
            history = self.read_document_history(document_id, exact=exact)
            known = {row["version_id"] for row in history}
            projected = []
            for row in history:
                item = dict(row)
                parents = history_parent_ids(row)
                if len(parents) == 1 and parents[0] not in known:
                    parent = same_document_display_parent(
                        db.get_document_version(parents[0]), db.get_document_version(row["version_id"])
                    )
                    if parent is not None:
                        item["history_display_parent"] = parent
                projected.append(item)
            return projected, self.read_document_history_decisions(document_id)

    def read_inspector_document_history(
        self, document_id: str, *, retained: bool,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
        """Read the displayed versions and lifecycle of one Inspector subject."""
        with self._mutation_lock:
            store = self._project_store
            if store is None:
                return [], [], None
            with store.db.store_transaction(readonly=True):
                identity = document_id if retained else store.db.resolve_document_history_id(document_id)
                if identity is None:
                    return [], [], None
                history, decisions = self.read_document_history_view(identity, exact=True)
                return history, decisions, store.db.get_document_deletion_state(identity) if history else None

    def document_label_exists(self, label: str) -> bool:
        """Whether the exact project-relative name is occupied by a live item."""
        store = self._project_store
        if store is None:
            raise RuntimeError("Open a project first.")
        return store.exists(label)

    def resolve_active_document_id(self, document_id: str) -> str | None:
        """Resolve a document ID or label to an active document in the open project."""
        store = self._project_store
        return store.resolve_active_document_id(document_id) if store is not None else None

    def active_document_label(self, document_id: str) -> str | None:
        """Return the current label of an active document."""
        store = self._project_store
        if store is None or not document_id:
            return None
        with store.db.store_transaction(readonly=True):
            identity = store.resolve_active_document_id(document_id)
            classification = store.db.get_document_classification(identity) if identity is not None else None
            label = classification[1] if classification is not None else None
            return label if label and label.strip() else None

    def active_document_version_at_label(self, label: str | None) -> tuple[str, str, str] | None:
        """Return the exact current label, document ID and version for a reviewed target."""
        store = self._project_store
        if store is None or not label:
            return None
        db = store.db
        with db.store_transaction(readonly=True):
            identity = store.resolve_active_document_id(label)
            classification = db.get_document_classification(label)
            if identity is None or classification is None or classification[1] != label:
                return None
            history = db.get_exact_document_history(identity, limit=1, include_content=False)
            return (label, identity, str(history[0]["version_id"])) if history else None

    def read_search_source_heads(
        self, project: object, labels: tuple[str, ...], *, include_content: bool = False,
    ) -> dict[str, tuple[str | None, str | None]]:
        """Return saved heads at the requested current labels in the reviewed project."""
        with self._mutation_lock:
            store = self._project_store
            if store is None or not self._matches_project_opening(project):
                return {}
            db = store.db
            heads = {}
            with db.store_transaction(readonly=True):
                for label in dict.fromkeys(labels):
                    document_id = db.resolve_active_document_id(label)
                    if document_id is None:
                        continue
                    classification = db.get_document_classification(label)
                    if classification is None or classification[1] != label:
                        continue
                    history = db.get_exact_document_history(document_id, limit=1, include_content=include_content)
                    if not history:
                        heads[label] = (None, None)
                        continue
                    current = history[0]
                    heads[label] = (current["version_id"], current.get("content"))
            return heads

    def document_deletion_state(self, document_id: str) -> str | None:
        """Durable deletion state of one document, or None when no project is open.

        Storage faults propagate so callers fail closed instead of reading
        "could not read" as "not deleted".
        """
        if self._project_store is None:
            return None
        return self._document_deletion_state(document_id)

    def load_project_notebook(self) -> dict[str, Any] | None:
        """Load the validated conversation snapshot for the current project."""
        with self._mutation_lock:
            store = self._project_store
            if store is None:
                raise RuntimeError("Open a project first.")
            return load_shared_notebook(
                store.db, prefer_confidential=self.active_confidentiality_profile == "confidential",
            )

    def save_project_notebook(self, snapshot: dict[str, object]) -> None:
        """Persist the Notebook conversation snapshot for the open project."""
        with self._mutation_lock:
            store = self._project_store
            if store is None:
                raise RuntimeError("Open a project first.")
            save_shared_notebook(store.db, snapshot)

    def mark_notebook_transcript(self, document_id: str) -> None:
        """Record that an active document holds a stored notebook transcript."""
        if self._project_store is None:
            raise RuntimeError("Open a project first.")
        identity = self._project_store.db.resolve_active_document_id(document_id)
        if identity is None:
            raise ValueError("Notebook transcript is not active.")
        self._project_store.db.set_project_metadata(self._NOTEBOOK_TRANSCRIPT_METADATA_PREFIX + identity, True)

    def is_notebook_transcript(self, document_id: str) -> bool:
        """Whether an active document was recorded as a stored notebook transcript."""
        if self._project_store is None:
            return False
        identity = self._project_store.db.resolve_active_document_id(document_id)
        return (
            identity is not None
            and self._project_store.db.get_project_metadata(self._NOTEBOOK_TRANSCRIPT_METADATA_PREFIX + identity) is True
        )

    def pending_patch(self, patch_id: str) -> PatchProposal | None:
        """The pending (not yet applied or rejected) proposal with this id, if any."""
        return self._pending_patches.get(patch_id)

    def has_workflow_card(self, card_id: str) -> bool:
        """Return whether the active workflow remembers this exact card ID."""
        return any(card.id == card_id for card in self.state.workflow.cards)

    def patch_preview_base(self, patch_id: str) -> PatchPreviewBase | None:
        """Return the base of the matching remembered preview, even after a decision."""
        with self._mutation_lock:
            preview = self.state.workflow.last_patch_preview
            if preview is None or preview.get("patch_id") != patch_id:
                return None
            return PatchPreviewBase(preview["preview_document_content_sha256"], preview["preview_document_version_id"])

    def activate_trust_retrieval(self, downloader: Any = None) -> None:
        """Rebuild trust retrieval over every document in the open project.

        ``downloader`` is a compatibility argument. The project index runtime
        owns embedding readiness.
        """
        from exegesis_engine.retrieval.trust_service import TrustRetrievalService

        store = self._project_store
        if store is None:
            raise RuntimeError("Open a project first.")
        retrieval = TrustRetrievalService(store, audit_log=self._audit_log)
        for item in self.list_project_items():
            if item.item_type == "document":
                history = store.get_document_history(item.id, limit=1)
                retrieval.add_or_update_document(item.id, self._doc_type_for_item(item),
                    self.read_document_content(item.id), title_hint=item.label,
                    metadata={"doc_version": history[0]["version_id"]} if history else None)
        self._retrieval_service = retrieval

    def attach_project_index_runtime(
        self, runtime: LocalSearchIndexRuntime, *, developer_model_override: Path | None = None
    ) -> bool:
        """Attach an index runtime only to the same, still-open project."""
        with self._mutation_lock:
            retrieval = self._retrieval_service
            if self._project_store is None or runtime.store is not self._project_store or retrieval is None:
                return False
            runtime.attach_retrieval(retrieval, developer_model_override=developer_model_override)
            return True

    def search_project(self, query_text: str, *, max_results: int = 10):
        return self._search(query_text=query_text, scope="vault", max_results=max_results)

    def search_project_for_display(self, query_text: str, *, max_results: int = 10):
        """Run the project search for a client rendering the hit list."""
        return self._search(
            query_text=query_text, scope="vault", max_results=max_results, display_only=True,
        )

    def plan_from_basket(
        self,
        *,
        prompt: str | None = None,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
        source: str | None = None,
    ) -> WorkflowCard:
        if prompt is not None and not isinstance(prompt, str):
            raise TypeError("prompt must be a string")
        if instruction is not None and not isinstance(instruction, str):
            raise TypeError("instruction must be a string")
        self._validate_metadata(metadata)
        self._ensure_project_open()
        payload: dict[str, object] = {"metadata": metadata}
        if prompt is not None:
            payload["prompt"] = prompt
        if instruction is not None:
            payload["instruction"] = instruction
        return self._execute_action(
            action_id="plan_from_basket",
            payload=payload,
            result_key="card",
            source=source,
        )

    def _prepare_basket_card_request(
        self,
        *,
        run_prefix: str,
        metadata: dict[str, object] | None,
        record_initiator: bool = False,
        principal: str | None = None,
        opening: ProjectStore | None = None,
    ) -> _BasketCardRequest:
        """Gather the basket, the run, the target and the card metadata of a plan or draft.

        The card metadata names the target first, then takes the caller's
        untrusted metadata, which cannot replace what follows: the initiator
        (only when ``record_initiator``, as a draft does, resolved from
        ``principal``), the caller run, the action and source runs, the target
        again and the basket item ids. The basket context is read from
        ``opening``, the project opening a registered action admitted, or from
        the service's store without one.
        """
        context_items, context_snippets = self._basket_context_items_and_snippets(opening=opening)
        trace_req_id = self._current_action_trace.get("request_id")
        user_meta = metadata or {}
        action_run_id = self._extract_canonical_source_run_id(
            default_prefix=run_prefix,
            trace_req_id=trace_req_id,
        )
        intended_target = self._resolve_intended_target(
            user_meta,
            self.state.document.current_document_id or "new_document",
        )
        caller_run_id = self._resolve_caller_run_id(user_meta)
        card_metadata: dict[str, object] = {
            "intended_target": intended_target,
            "target_document_id": intended_target,
        }
        if metadata is not None:
            card_metadata.update(self._workflow_untrusted_metadata(metadata))
        if record_initiator:
            card_metadata["initiator"] = self.resolve_execution_principal(principal)
        if caller_run_id is not None:
            card_metadata["caller_run_id"] = caller_run_id
        card_metadata["action_run_id"] = action_run_id
        card_metadata["source_run_id"] = action_run_id
        card_metadata["intended_target"] = intended_target
        card_metadata["target_document_id"] = intended_target
        card_metadata["basket_item_ids"] = [item.id for item in context_items]
        return _BasketCardRequest(
            context_items=context_items,
            context_snippets=context_snippets,
            action_run_id=action_run_id,
            intended_target=intended_target,
            caller_run_id=caller_run_id,
            card_metadata=card_metadata,
        )

    @contextmanager
    def _basket_card_checkpoint(
        self, action: str, request_id: str | None, *, opening: ProjectStore | None = None,
    ) -> Iterator[None]:
        if opening is not None and opening is not self._project_store:
            raise RuntimeError("The action's project opening is no longer current.")
        checkpoint = _MutationCheckpoint(
            self, doc_id=self.state.document.current_document_id, request_id=request_id,
        )
        try:
            yield
            self._release_checkpoint_outside_executor(checkpoint)
        except Exception as err:
            self._rollback_checkpoint(checkpoint, err, action)
            raise

    def _plan_from_basket_internal(
        self,
        *,
        opening: ProjectStore | None = None,
        request_id: str | None = None,
        prompt: str | None = None,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> WorkflowCard:
        with self._basket_card_checkpoint("plan_from_basket", request_id, opening=opening):
            request = self._prepare_basket_card_request(run_prefix="plan", metadata=metadata, opening=opening)
            plan_meta = request.card_metadata

            instruction_id, instruction_text = self._prepare_plan_instruction(
                opening.db if opening is not None else self._require_trust_db(),
                prompt=prompt,
                instruction=instruction,
                metadata=metadata,
                prior_context_summary=self.state.workflow.compacted_context_summary,
            )
            plan_meta["instruction_message_id"] = instruction_id
            for key in _CALLER_INSTRUCTION_TEXT_KEYS:
                plan_meta.pop(key, None)

            card = self._plan_service.plan_from_basket(
                request.context_items,
                prompt=instruction_text,
                instruction=instruction_text,
                context_snippets=request.context_snippets,
                prior_context_summary=self.state.workflow.compacted_context_summary,
                metadata=plan_meta,
            )
            if isinstance(card.metadata, dict):
                card.metadata["intended_target"] = request.intended_target
                card.metadata["target_document_id"] = request.intended_target
            card = self._remember_workflow_card(card, basket_continuation=True)
            authoritative_source_run = (
                (card.metadata.get("source_run_id") if isinstance(card.metadata, dict) and card.metadata.get("source_run_id") else None)
                or request.action_run_id
            )
            self._record_basket_card_action(
                action="plan_from_basket",
                card=card,
                request=request,
                metadata=metadata,
                source_run_id=authoritative_source_run,
                instruction_reference={"instruction_message_id": instruction_id},
                reference_after_shared_fields=False,
                opening=opening,
            )
            return card

    def draft_from_basket(
        self,
        *,
        prompt: str | None = None,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
        initiator: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        confirm: bool | None = None,
        confirmation_source: str | None = None,
    ) -> WorkflowCard:
        if prompt is not None and not isinstance(prompt, str):
            raise TypeError("prompt must be a string")
        if instruction is not None and not isinstance(instruction, str):
            raise TypeError("instruction must be a string")
        self._validate_metadata(metadata)
        self._ensure_project_open()
        payload: dict[str, object] = {"metadata": metadata}
        if prompt is not None:
            payload["prompt"] = prompt
        if instruction is not None:
            payload["instruction"] = instruction
        if initiator is not None:
            payload["initiator"] = initiator
        elif actor is not None:
            payload["initiator"] = actor
        confirmed = self._record_model_proposal_confirmation(
            payload, confirm=confirm, source=source, confirmation_source=confirmation_source,
        )
        return self._execute_action(
            action_id="draft_from_basket",
            payload=payload,
            result_key="card",
            source=source,
            principal=initiator or actor,
            confirmed=confirmed,
        )

    def _draft_from_basket_internal(
        self,
        *,
        opening: ProjectStore | None = None,
        request_id: str | None = None,
        prompt: str | None = None,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
        initiator: str | None = None,
        actor: str | None = None,
    ) -> WorkflowCard:
        with self._basket_card_checkpoint("draft_from_basket", request_id, opening=opening):
            request = self._prepare_basket_card_request(
                run_prefix="draft",
                metadata=metadata,
                record_initiator=True,
                principal=initiator or actor,
                opening=opening,
            )
            prepared_instruction = self._prepare_basket_draft_instruction(
                request=request.card_metadata,
                metadata=metadata,
                has_model_adapter=self._revise_service.model_adapter is not None,
                prompt=prompt,
                instruction=instruction,
            )
            card, authoritative_source_run = generate_basket_draft(
                self._revise_service,
                request,
                prior_context_summary=self.state.workflow.compacted_context_summary,
                instruction=prepared_instruction,
                persist_producing_run=self._persist_producing_model_run_for_dispatch,
            )
            card = self._remember_workflow_card(card, basket_continuation=True)
            self._record_basket_card_action(
                action="draft_from_basket",
                card=card,
                request=request,
                metadata=metadata,
                source_run_id=authoritative_source_run,
                instruction_reference=prepared_instruction.reference,
                reference_after_shared_fields=True,
                dispatched_model_request=prepared_instruction.dispatch_binding,
                opening=opening,
            )
            return card

    def register_draft_proposal(
        self,
        *,
        patch_id: str,
        document_id: str,
        target_range: tuple[int, int],
        original_text: str,
        proposed_text: str,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
        generation: dict[str, object] | None = None,
        initiator: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        confirm: bool | None = None,
        confirmation_source: str | None = None,
        _parent_revision: AppActionRequest | None = None,
    ) -> PatchProposal:
        """Register a proposal under the executor's lock with its request origin."""
        payload = {
            "patch_id": patch_id,
            "document_id": document_id,
            "target_range": target_range,
            "original_text": original_text,
            "proposed_text": proposed_text,
            "instruction": instruction,
            "metadata": metadata,
            "generation": generation,
        }
        confirmed = self._record_model_proposal_confirmation(
            payload, confirm=confirm, source=source, confirmation_source=confirmation_source,
        )
        if _parent_revision is not None:
            # Only the active revision can register this output as a revision.
            document = self.state.document
            selection = document.current_selection
            trace = self._current_action_trace
            if not (
                source is None
                and confirm is None
                and confirmation_source is None
                and _parent_revision.action_id == trace.get("action_id") == "revise_selection"
                and _parent_revision.request_id == trace.get("request_id")
                and _parent_revision.source == trace.get("source")
                and generation is not None
                and generation is _parent_revision.payload.get("generation")
                and proposed_text == _parent_revision.payload.get("proposed_text")
                and document_id == document.current_document_id
                and selection is not None
                and target_range == (selection.start, selection.end)
                and original_text == selection.selected_text
            ):
                raise ValueError("generated revision does not match the active request")
            if not is_trusted_confirmation_source(_parent_revision.source):
                confirmed = _parent_revision.confirmed is True
        return self._execute_action(
            action_id="register_draft_proposal",
            payload=payload,
            result_key="proposal",
            source=source,
            principal=initiator or actor,
            confirmed=confirmed,
            _generated_revision_registration=_parent_revision is not None,
        )

    def _register_draft_proposal_locked(
        self,
        *,
        request_id: str,
        patch_id: str,
        document_id: str,
        target_range: tuple[int, int],
        original_text: str,
        proposed_text: str,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
        generation: dict[str, object] | None = None,
        initiator: str | None = None,
        source: str,
        generated_revision: bool,
        opening: ProjectStore | None = None,
    ) -> PatchProposal:
        self._ensure_project_open()
        validate_proposal_text_size(original_text, proposed_text)
        if self.state.document.current_document_id != document_id:
            opened = (
                self.open_document(document_id)
                if opening is None
                else self._open_document_locked(document_id, opening=opening)
            )
            document_id = opened.current_document_id or document_id
        store = self._project_store if opening is None else opening

        draft_meta = dict(metadata or {})
        draft_meta["source"] = "revise_selection" if generated_revision else source
        draft_meta["is_draft"] = not generated_revision
        proposal_type = "patch" if generated_revision else "draft"
        if generated_revision:
            draft_meta["proposal_type"] = proposal_type
            draft_meta["model_dispatched"] = True
            draft_meta["document_slug"] = document_id
        if instruction:
            draft_meta["instruction"] = instruction
        clean_initiator = self.resolve_execution_principal(
            initiator or self.execution_principal
        )
        draft_meta["initiator"] = clean_initiator
        draft_meta["requested_by_principal_id"] = clean_initiator
        draft_meta["target_document_id"] = document_id
        draft_meta["intended_target"] = document_id
        draft_meta["proposal_id"] = patch_id

        # The client dispatches drafting, so the engine cannot rediscover which
        # model produced this text. Generated drafts are attributed to the
        # producing run; only genuinely human-typed drafts keep human authorship.
        generation_record = self._normalize_draft_generation(generation)
        if generation_record is not None:
            # The client called the model and hands over its reply.
            self._record_model_dispatch(
                action="register_draft_proposal",
                producing_model_id=generation_record.get("producing_model_id"),
                provider=generation_record.get("provider"),
                generation_request_id=generation_record.get("request_id"),
            )
        model_generated = generation_record is not None or self._draft_claims_model_origin(
            draft_meta
        )
        for claim in ("action_run_id", "model_id", "producing_model", "producing_model_id", "content_origin_actor"):
            draft_meta.pop(claim, None)
        if model_generated:
            self._attribute_generated_draft(draft_meta, generation_record, opening=opening)
        else:
            draft_meta["origin_actor_kind"] = "human"
            draft_meta["actor_kind"] = "human"
            db = self._open_trust_db() if opening is None else opening.db
            if db is not None:
                # A failed read of the local identity fails the registration,
                # as it does for every other human mutation, rather than
                # attributing the typed text to the initiator.
                local_meta = db.local_human_mutation_metadata()
                if local_meta and "author_principal_id" in local_meta:
                    draft_meta.setdefault("author_principal_id", local_meta["author_principal_id"])
            draft_meta.setdefault("author_principal_id", clean_initiator)

        checkpoint = _MutationCheckpoint(
            self, doc_id=document_id, patch_id=patch_id, request_id=request_id, opening=opening,
        )
        trust_db = self._open_trust_db() if opening is None else opening.db
        tx_boundary = (
            store.document_write_transaction()
            if trust_db is not None
            else nullcontext()
        )

        try:
            with tx_boundary:
                if trust_db is not None:
                    if model_generated:
                        self._persist_generated_draft_provenance(
                            draft_meta,
                            generation_record,
                            proposed_text=proposed_text,
                            instruction=instruction,
                            opening=opening,
                        )
                        # The instruction is a record of its own now, and the
                        # proposal names it by id. Left here as well, its text
                        # was stored a second time in the proposal row and
                        # carried by the pending patch and its card.
                        for instruction_text_key in _GENERATED_DRAFT_INSTRUCTION_TEXT_KEYS:
                            draft_meta.pop(instruction_text_key, None)
                    raw_model_run_id = draft_meta.get("model_run_id") or draft_meta.get("source_run_id")
                    cleaned_model_run_id = (
                        raw_model_run_id.strip()
                        if isinstance(raw_model_run_id, str) and raw_model_run_id.strip()
                        else None
                    )
                    raw_inst_id = draft_meta.get("instruction_message_id")
                    cleaned_inst_id = (
                        raw_inst_id.strip()
                        if isinstance(raw_inst_id, str) and raw_inst_id.strip()
                        else None
                    )
                    if model_generated and not cleaned_model_run_id:
                        raise ValueError(
                            "generated draft proposal requires a durable model run link"
                        )
                    self.record_proposal(
                        proposal_id=patch_id,
                        document_id=document_id,
                        instruction_message_id=cleaned_inst_id,
                        model_run_id=cleaned_model_run_id,
                        status="pending",
                        proposal_type=proposal_type,
                        diff_text=proposed_text,
                        proposed_content=proposed_text,
                        affected_start_char=target_range[0],
                        affected_end_char=target_range[1],
                        metadata=draft_meta,
                        **_bound_opening(opening),
                    )

                patch = PatchProposal(
                    patch_id=patch_id,
                    target_document_id=document_id,
                    target_range=target_range,
                    original_text=original_text,
                    proposed_text=proposed_text,
                    metadata=draft_meta,
                )
                self._pending_patches[patch.patch_id] = patch

                card = WorkflowCard(
                    id=patch.patch_id,
                    card_type="patch",
                    title="Draft Proposal" if draft_meta.get("is_draft") else "Revision Proposal",
                    body=proposed_text,
                    metadata={
                        **draft_meta,
                        "document_id": document_id,
                        "patch_id": patch.patch_id,
                        "intended_target": document_id,
                    },
                    actions=_patch_card_actions(patch.patch_id, include_preview=False),
                )
                self._remember_workflow_card(card)

                self.preview_patch(patch.patch_id)

            self._release_checkpoint_outside_executor(checkpoint)
            return patch
        except Exception as err:
            self._rollback_checkpoint(checkpoint, err, "register_draft_proposal")
            raise

    @staticmethod
    def _normalize_draft_generation(
        generation: dict[str, object] | None,
    ) -> dict[str, str] | None:
        """Clean one client-supplied live draft generation record."""
        if generation is None:
            return None
        if type(generation) is not dict:
            raise TypeError("generation must be a plain dictionary")
        record: dict[str, str] = {}
        for key in _DRAFT_GENERATION_TEXT_KEYS:
            value = generation.get(key)
            if value is None:
                continue
            clean = value.strip() if isinstance(value, str) else str(value).strip()
            if clean:
                record[key] = clean
        return record

    @staticmethod
    def _draft_claims_model_origin(metadata: dict[str, object]) -> bool:
        """Report whether draft metadata attributes the drafted text to a model."""
        for key in ("origin_actor_kind", "actor_kind", "content_origin_actor"):
            if str(metadata.get(key) or "").strip().lower() == "model":
                return True
        for key in (
            "model_run_id",
            "source_run_id",
            "action_run_id",
            "model_id",
            "producing_model",
            "producing_model_id",
        ):
            value = metadata.get(key)
            if value is not None and str(value).strip():
                return True
        return False

    def _attribute_generated_draft(
        self,
        draft_meta: dict[str, object],
        generation_record: dict[str, str] | None,
        *,
        opening: ProjectStore | None = None,
    ) -> None:
        """Attribute a generated draft to its producing model, never to the requester.

        A human asked for this text and a human will decide on it, but no human
        wrote it. Both of those human roles stay recorded separately, as
        ``requested_by_principal_id`` here and as the decision actor when the
        proposal is resolved.
        """
        if (self._open_trust_db() if opening is None else opening.db) is None:
            raise ValueError(
                "generated draft proposals require an open encrypted project store"
            )
        draft_meta.pop("author_principal_id", None)
        draft_meta["origin_actor_kind"] = "model"
        draft_meta["actor_kind"] = "model"
        draft_meta["content_origin_actor"] = "model"
        draft_meta["generation_mode"] = "model"
        draft_meta["model_outcome"] = "success"
        if generation_record is None:
            return
        for src_key, dst_key in (
            ("provider", "producing_provider"),
            ("runtime", "producing_runtime"),
            ("model_source", "model_source"),
            ("configured_model_id", "configured_model_id"),
            ("chat_slug", "source_chat_slug"),
            ("response_id", "model_response_id"),
            ("context_digest", "generation_context_digest"),
            ("context_summary", "generation_context_summary"),
        ):
            if src_key in generation_record:
                draft_meta[dst_key] = generation_record[src_key]

    def _persist_generated_draft_provenance(
        self,
        draft_meta: dict[str, object],
        generation_record: dict[str, str] | None,
        *,
        proposed_text: str,
        instruction: str | None,
        opening: ProjectStore | None = None,
    ) -> None:
        """Bind a generated draft to durable instruction and producing-run identities."""
        db = None if opening is None else opening.db
        verify_model_run_link = self.verify_model_run_link if db is None else db.verify_model_run_link
        get_model_run = self.get_model_run if db is None else db.get_model_run
        raw_run_id = draft_meta.get("model_run_id") or draft_meta.get("source_run_id")
        existing_run_id = (
            raw_run_id.strip()
            if isinstance(raw_run_id, str) and raw_run_id.strip()
            else None
        )
        if existing_run_id is not None:
            if not isinstance(proposed_text, str) or not proposed_text.strip():
                raise ValueError(
                    "generated draft proposal requires non-empty generated text"
                )
            if not verify_model_run_link(existing_run_id):
                raise ValueError(
                    f"generated draft proposal references an unverifiable model run: {existing_run_id!r}"
                )
            existing_run = get_model_run(existing_run_id) or {}
            existing_inst_id = existing_run.get("instruction_message_id")
            if not existing_inst_id:
                raise ValueError(
                    f"generated draft proposal model run has no instruction link: {existing_run_id!r}"
                )

            raw_run_out_hash = existing_run.get("output_hash")
            canonical_run_hash = (
                raw_run_out_hash.strip()
                if isinstance(raw_run_out_hash, str) and raw_run_out_hash.strip()
                else None
            )
            if canonical_run_hash is None:
                raw_run_out_text = existing_run.get("output_text")
                if isinstance(raw_run_out_text, str) and raw_run_out_text:
                    canonical_run_hash = hashlib.sha256(
                        raw_run_out_text.encode("utf-8")
                    ).hexdigest()

            if not canonical_run_hash:
                raise ValueError(
                    f"generated draft proposal model run has no canonical output digest: {existing_run_id!r}"
                )

            # A hex digest is already lowercase with no "sha256:" prefix; only
            # the run's stored digest needs normalizing.
            proposed_hash = hashlib.sha256(proposed_text.encode("utf-8")).hexdigest()
            clean_run_hash = (
                canonical_run_hash[7:]
                if canonical_run_hash.lower().startswith("sha256:")
                else canonical_run_hash
            ).lower()

            if proposed_hash != clean_run_hash:
                raise ValueError(
                    f"generated draft proposal proposed replacement digest {proposed_hash!r} "
                    f"does not match producing model run {existing_run_id!r} output digest {canonical_run_hash!r}"
                )
            existing_out_text = existing_run.get("output_text")
            if isinstance(existing_out_text, str) and existing_out_text != proposed_text:
                raise ValueError(
                    f"generated draft proposal proposed text does not match "
                    f"producing model run {existing_run_id!r} output text"
                )

            draft_meta["model_run_id"] = existing_run_id
            draft_meta["source_run_id"] = existing_run_id
            draft_meta["instruction_message_id"] = str(existing_inst_id)
            draft_meta["model_request_instruction_message_id"] = str(existing_inst_id)
            canonical_model_id = str(existing_run.get("model_id") or "").strip()
            if not canonical_model_id:
                raise ValueError(
                    f"generated draft proposal producing model run {existing_run_id!r} is missing model identity"
                )
            draft_meta["model_id"] = canonical_model_id
            draft_meta["producing_model_id"] = canonical_model_id
            existing_meta = existing_run.get("metadata")
            if isinstance(existing_meta, dict):
                run_provider = (
                    existing_meta.get("producing_provider")
                    or existing_meta.get("provider")
                )
                if isinstance(run_provider, str) and run_provider.strip():
                    draft_meta["producing_provider"] = run_provider.strip()
            draft_meta["output_hash"] = canonical_run_hash
            return

        if generation_record is None:
            raise ValueError(
                "generated draft proposal requires a durable model run link"
            )
        instruction_text = (
            generation_record.get("instruction_text")
            or (instruction.strip() if isinstance(instruction, str) else "")
            or str(draft_meta.get("instruction_text") or "").strip()
        )
        if not instruction_text:
            raise ValueError(
                "generated draft proposal requires the instruction text that produced it"
            )
        if not isinstance(proposed_text, str) or not proposed_text.strip():
            raise ValueError(
                "generated draft proposal requires non-empty generated text"
            )

        chat_slug = generation_record.get("chat_slug")
        session_id = generation_record.get("session_id") or (
            f"notebook/{chat_slug}" if chat_slug else None
        )
        generation_action = "draft_into_document" if draft_meta.get("is_draft", True) else "revise_selection"
        instruction_metadata = {
            key: value
            for key, value in (
                ("action", generation_action),
                ("chat_slug", chat_slug),
                ("request_id", generation_record.get("request_id")),
                ("context_digest", generation_record.get("context_digest")),
                ("context_summary", generation_record.get("context_summary")),
            )
            if value
        }
        inst_id = self.record_instruction_message(
            instruction_text,
            instruction_message_id=generation_record.get("instruction_message_id") or f"draft-instruction-{uuid.uuid4().hex[:12]}",
            origin="notebook",
            session_id=session_id,
            conversation_id=session_id,
            metadata=instruction_metadata,
            **_bound_opening(opening),
        )

        # Model identity is whatever the provider response actually reported.
        # The configured selection is kept beside it, never promoted into it.
        raw_producer = generation_record.get("producing_model_id")
        if raw_producer and raw_producer.lower() != "unknown":
            model_id = (
                sanitize_untrusted_identifier(raw_producer, prefix="model")
                or raw_producer
            )
        else:
            model_id = "unknown"
        run_metadata: dict[str, Any] = {"action": generation_action}
        for src_key, dst_key in (
            ("provider", "producing_provider"),
            ("runtime", "producing_runtime"),
            ("model_source", "model_source"),
            ("configured_model_id", "configured_model_id"),
            ("configured_model_id", "requested_model_id"),
            ("response_id", "model_response_id"),
            ("context_digest", "context_digest"),
            ("context_summary", "context_summary"),
        ):
            if src_key in generation_record:
                run_metadata[dst_key] = generation_record[src_key]

        run_id = f"draft-run-{uuid.uuid4().hex[:12]}"
        self.record_model_run(
            model_run_id=run_id,
            model_id=str(model_id),
            instruction_message_id=inst_id,
            session_id=session_id,
            output_text=proposed_text,
            metadata=run_metadata,
            **_bound_opening(opening),
        )
        if not verify_model_run_link(run_id):
            raise ValueError(
                "generated draft proposal produced an unverifiable model run"
            )
        draft_meta["model_run_id"] = run_id
        draft_meta["source_run_id"] = run_id
        draft_meta["model_id"] = str(model_id)
        draft_meta["producing_model_id"] = str(model_id)
        draft_meta["instruction_message_id"] = inst_id
        draft_meta["model_request_instruction_message_id"] = inst_id
        draft_meta["output_hash"] = hashlib.sha256(
            proposed_text.encode("utf-8")
        ).hexdigest()

    def _record_model_proposal_confirmation(
        self,
        payload: dict[str, object],
        *,
        confirm: bool | None,
        source: str | None,
        confirmation_source: str | None,
    ) -> bool | None:
        source = self._enclosing_action_source() if source is None else source
        if confirm is None or source is None or is_trusted_confirmation_source(source):
            return None
        confirmed, channel = self._resolve_wrapper_confirmation(
            confirm, source=source, confirmation_source=confirmation_source, default=None,
        )
        payload.update(confirm=confirmed, confirmed=confirmed, confirmation_source=channel)
        return confirmed

    def _revision_prerequisite_consent(
        self,
        action_id: str,
        document: DocumentState,
        *,
        confirm: bool | None,
        confirmation_source: str | None,
        confirmed_document_id: str | None,
    ) -> _PrerequisiteSaveConsent | None:
        if confirm is not None and type(confirm) is not bool:
            raise TypeError("confirm must be a boolean")
        if confirmed_document_id is not None and not isinstance(confirmed_document_id, str):
            raise TypeError("confirmed_document_id must be a string or None")
        if (
            confirm is True
            and confirmation_source is not None
            and is_trusted_confirmation_source(confirmation_source)
            and confirmed_document_id is not None
            and document.current_document_id is not None
            and self._document_identities_match(confirmed_document_id, document.current_document_id)
        ):
            return _PrerequisiteSaveConsent(
                action_id, document, document.current_document_id, confirmation_source
            )
        return None

    def _save_dirty_document_before_model_proposal(
        self, parent_request: AppActionRequest, *, action: str, opening: ProjectStore | None = None,
    ) -> None:
        """Version the proposal's base with this action's document-bound consent."""
        if opening is not None and opening is not self._project_store:
            raise RuntimeError("The action's project opening is no longer current.")
        document = self.state.document
        consent = parent_request._prerequisite_save_consent
        trace = self._current_action_trace
        if (
            consent is None
            or parent_request.confirmed is not True
            or consent.action_id != action
            or parent_request.action_id != action
            or trace.get("action_id") != action
            or trace.get("request_id") != parent_request.request_id
            or trace.get("source") != parent_request.source
            or consent.document is not document
            or consent.document_id != document.current_document_id
            or not is_trusted_confirmation_source(consent.confirmation_source)
        ):
            raise _PrerequisiteSavePending()

        selection = document.current_selection
        with self.execution_principal_context(document.dirty_author):
            self.save_document(
                confirm=True,
                source=parent_request.source,
                confirmation_source=consent.confirmation_source,
                document_id=consent.document_id,
            )
        document.current_selection = selection

    def revise_selection(
        self,
        *,
        proposed_text: str,
        prompt: str | None = None,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
        generation: dict[str, object] | None = None,
        document_id: str | None = None,
        target_range: tuple[int, int] | None = None,
        initiator: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        confirm: bool | None = None,
        confirmation_source: str | None = None,
        confirmed_document_id: str | None = None,
    ) -> PatchProposal:
        """Revise the active selection or an explicit immutable document and character range."""
        _require_text_argument(proposed_text, "proposed_text", allow_blank=True)
        if prompt is not None and not isinstance(prompt, str):
            raise TypeError("prompt must be a string")
        if instruction is not None and not isinstance(instruction, str):
            raise TypeError("instruction must be a string")
        self._validate_metadata(metadata)
        self._ensure_project_open()
        document = self.state.document
        if document_id is None and target_range is None and (
            document.current_document_id is None or document.current_selection is None
        ):
            raise RuntimeError("Document selection is required before revising")
        payload: dict[str, object] = {"proposed_text": proposed_text, "metadata": metadata}
        if document_id is not None:
            payload["document_id"] = document_id
        if target_range is not None:
            payload["target_range"] = target_range
        if generation is not None:
            payload["generation"] = generation
        if prompt is not None:
            payload["prompt"] = prompt
        if instruction is not None:
            payload["instruction"] = instruction
        if initiator is not None:
            payload["initiator"] = initiator
        elif actor is not None:
            payload["initiator"] = actor
        consent = self._revision_prerequisite_consent(
            "revise_selection",
            document,
            confirm=confirm,
            confirmation_source=source if confirmation_source is None else confirmation_source,
            confirmed_document_id=confirmed_document_id,
        )
        confirmed = self._record_model_proposal_confirmation(
            payload, confirm=confirm, source=source, confirmation_source=confirmation_source,
        )
        return self._execute_action(
            action_id="revise_selection",
            payload=payload,
            result_key="patch",
            source=source,
            principal=initiator or actor,
            confirmed=True if consent is not None else confirmed,
            _prerequisite_save_consent=consent,
        )

    def _revise_selection_internal(
        self,
        *,
        proposed_text: str,
        parent_request: AppActionRequest,
        prompt: str | None = None,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
        generation: dict[str, object] | None = None,
        document_id: str | None = None,
        target_range: tuple[int, int] | list[int] | None = None,
        initiator: str | None = None,
        actor: str | None = None,
        opening: ProjectStore | None = None,
    ) -> PatchProposal:
        document = self.state.document
        selection = document.current_selection
        if (document_id is None) != (target_range is None):
            raise ValueError("document_id and target_range must be supplied together")
        if document_id is None and (document.current_document_id is None or selection is None):
            raise RuntimeError("Document selection is required before revising")
        if generation is not None:
            if document_id is not None:
                raise ValueError("Generated revision registration requires the active selection")
            # The notebook already dispatched this request. Register its output
            # transactionally without redispatching or treating it as typed text.
            return self.register_draft_proposal(
                patch_id=f"rewrite-{uuid.uuid4().hex[:12]}",
                document_id=document.current_document_id,
                target_range=(selection.start, selection.end),
                original_text=selection.selected_text,
                proposed_text=proposed_text,
                instruction=instruction or prompt,
                metadata=metadata,
                generation=generation,
                initiator=initiator,
                actor=actor,
                _parent_revision=parent_request,
            )
        return self._revise_proposal_internal(
            action="revise_selection",
            opening=opening,
            parent_request=parent_request,
            use_basket=False,
            document_id=document_id,
            target_range=target_range,
            proposed_text=proposed_text,
            prompt=prompt,
            instruction=instruction,
            metadata=metadata,
            initiator=initiator,
            actor=actor,
        )

    def revise_from_basket(
        self,
        *,
        proposed_text: str = "",
        prompt: str | None = None,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
        initiator: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        confirm: bool | None = None,
        confirmation_source: str | None = None,
        confirmed_document_id: str | None = None,
    ) -> PatchProposal:
        """Revise with basket context, using document consent for a prerequisite save."""
        _require_text_argument(proposed_text, "proposed_text", allow_blank=True)
        if prompt is not None and not isinstance(prompt, str):
            raise TypeError("prompt must be a string")
        if instruction is not None and not isinstance(instruction, str):
            raise TypeError("instruction must be a string")
        self._validate_metadata(metadata)
        self._ensure_project_open()
        document = self.state.document
        if document.current_document_id is None or document.current_selection is None:
            raise RuntimeError("Document selection is required before revising")
        payload: dict[str, object] = {"proposed_text": proposed_text, "metadata": metadata}
        if prompt is not None:
            payload["prompt"] = prompt
        if instruction is not None:
            payload["instruction"] = instruction
        if initiator is not None:
            payload["initiator"] = initiator
        elif actor is not None:
            payload["initiator"] = actor
        consent = self._revision_prerequisite_consent(
            "revise_from_basket",
            document,
            confirm=confirm,
            confirmation_source=source if confirmation_source is None else confirmation_source,
            confirmed_document_id=confirmed_document_id,
        )
        confirmed = self._record_model_proposal_confirmation(
            payload, confirm=confirm, source=source, confirmation_source=confirmation_source,
        )
        return self._execute_action(
            action_id="revise_from_basket",
            payload=payload,
            result_key="patch",
            source=source,
            principal=initiator or actor,
            confirmed=True if consent is not None else confirmed,
            _prerequisite_save_consent=consent,
        )

    def _revise_from_basket_internal(
        self,
        *,
        proposed_text: str,
        parent_request: AppActionRequest,
        prompt: str | None = None,
        instruction: str | None = None,
        metadata: dict[str, object] | None = None,
        initiator: str | None = None,
        actor: str | None = None,
        opening: ProjectStore | None = None,
    ) -> PatchProposal:
        return self._revise_proposal_internal(
            action="revise_from_basket",
            opening=opening,
            parent_request=parent_request,
            use_basket=True,
            proposed_text=proposed_text,
            prompt=prompt,
            instruction=instruction,
            metadata=metadata,
            initiator=initiator,
            actor=actor,
        )

    def _active_saved_document_id(
        self, document: DocumentState, *, opening: ProjectStore | None = None,
    ) -> str | None:
        """Resolve the active label only while its owner still holds the editor's saved version."""
        return read_active_editor_owner(
            opening if opening is not None else self._project_store,
            document.current_document_id,
            document.last_saved_version_id,
        )

    def _read_saved_document_head(
        self, document_id: str, *, opening: ProjectStore | None = None,
    ) -> tuple[str, str, str]:
        return read_saved_document_head(opening if opening is not None else self._project_store, document_id)

    def _revise_proposal_internal(
        self,
        *,
        action: str,
        parent_request: AppActionRequest,
        use_basket: bool,
        proposed_text: str,
        prompt: str | None,
        instruction: str | None,
        metadata: dict[str, object] | None,
        initiator: str | None,
        actor: str | None,
        document_id: str | None = None,
        target_range: tuple[int, int] | list[int] | None = None,
        opening: ProjectStore | None = None,
    ) -> PatchProposal:
        """Propose a revision of the current selection, as revise_selection or revise_from_basket.

        The two actions differ only in context: ``use_basket`` gathers the
        basket's context items and snippets and records their ids and counts
        in the request, card, audit and provenance; without it the revision
        has no context snippets and records none of those fields. ``action``
        names the source, the audit event and the provenance record.
        """
        session = opening if opening is not None else self._project_store
        return _revise_proposal_in_session(
            self,
            session,
            action=action,
            parent_request=parent_request,
            use_basket=use_basket,
            proposed_text=proposed_text,
            prompt=prompt,
            instruction=instruction,
            metadata=metadata,
            initiator=initiator,
            actor=actor,
            document_id=document_id,
            target_range=target_range,
            opening=opening,
        )

    def get_pending_patches(self) -> list[PatchProposal]:
        """Return all current pending patch proposals in creation order."""
        self._ensure_project_open()
        return list(self._pending_patches.values())

    def preview_patch(self, patch_id: str, *, source: str | None = None) -> PatchPreview:
        _require_text_argument(patch_id, "patch_id")
        self._ensure_project_open()
        return self._execute_action(
            action_id="preview_patch",
            payload={"patch_id": patch_id},
            result_key="preview",
            source=source,
        )

    def _preview_patch_internal(
        self, patch_id: str, *, opening: ProjectStore | None = None,
    ) -> PatchPreview:
        if patch_id in self._resolved_patches:
            raise PermissionError(f"patch has already been resolved: {patch_id!r}")
        if patch_id not in self._pending_patches:
            raise ValueError(f"patch_id not found in pending patches: {patch_id!r}")
        patch = self._pending_patches[patch_id]
        preview_text = self._patch_preview_text(patch)
        document = self.state.document
        target_id = patch.target_document_id
        preview_id = document.current_document_id
        preview_version = document.last_saved_version_id
        pre_content = document.current_document_content or ""
        result_document_content = None
        status = "stale_target"
        can_apply = False
        if self._patch_targets_current_document(patch, opening=opening):
            result_document_content = self._patch_service.preview_content(document.current_document_content, patch)
            can_apply = result_document_content is not None
            if can_apply:
                status = "ready_to_apply"
        elif saved := self._read_saved_target_patch_preview(patch, opening=opening):
            preview_id, preview_version, pre_content = saved.document_id, saved.version_id, saved.content
            target_id = preview_id
            result_document_content = saved.result_content
            status = "saved_target_preview"

        post_content = result_document_content if result_document_content is not None else pre_content
        projection = build_patch_preview(
            patch,
            target_document_id=target_id,
            preview_document_id=preview_id,
            preview_document_version_id=preview_version,
            pre_content=pre_content,
            preview_text=preview_text,
            result_document_content=result_document_content,
            can_apply=can_apply,
            status=status,
            statistics=self._patch_statistics(patch, pre_content, post_content),
        )
        self.state.workflow.last_previewed_patch_id = patch.patch_id
        self.state.workflow.last_patch_preview = projection.review_manifest
        self._record_workflow_action(
            action="preview_patch",
            request={"patch_id": patch.patch_id},
            result=projection.review_manifest,
        )

        self._record_audit_event(
            "workflow.preview_patch",
            self._redact_audit_metadata(projection.audit_manifest),
        )
        provenance = self._patch_proposal_provenance(
            action="preview_patch",
            patch=patch,
            preview_text=preview_text,
            request={"patch_id": patch.patch_id},
            context_snippets={},
        )
        self._record_workflow_provenance("preview_patch", provenance)
        return projection.preview

    def apply_patch(
        self,
        patch_id: str,
        *,
        persist: bool = False,
        reason: str | None = None,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        decision_maker: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
        from_generated_card: bool = False,
    ) -> PatchResolution:
        """Apply a patch, binding the rendered candidate for generated card decisions.

        The active engine principal supplies decision attribution.
        """
        self._ensure_project_open()
        _require_text_argument(patch_id, "patch_id")
        if not isinstance(persist, bool):
            raise TypeError("persist must be a boolean")
        self._validate_metadata(metadata)
        caller_label = decision_maker or actor
        if caller_label is not None and not isinstance(caller_label, str):
            raise TypeError("decision_maker or actor must be a string")
        if persist and source is None:
            source = self._enclosing_action_source()
        effective_confirm, confirmation_channel = self._resolve_patch_wrapper_confirmation(
            confirm, metadata, source=source, confirmation_source=confirmation_source,
            persist=persist, from_generated_card=from_generated_card,
        )
        if persist and source is None:
            source = _DefaultRequestSource.OMITTED.value
            # An explicit ordinary decline can reach the executor without granting
            # authorization or requiring a preview.
            effective_confirm = False if confirm is False and not from_generated_card else None
            confirmation_channel = None
        trusted_preview = self._trusted_preview_enforcement_var.get()
        enforce_preview = (
            effective_confirm is not False
            if trusted_preview is None
            else trusted_preview is not False
        )
        payload: dict[str, object] = {"patch_id": patch_id, "persist": persist, "reason": reason, "metadata": metadata, "confirm": effective_confirm, "confirmed": effective_confirm, "confirmation_source": confirmation_channel}
        return self._execute_action(
            action_id="apply_patch",
            payload=payload,
            result_key="resolution",
            confirmed=effective_confirm,
            source=source,
            enforce_preview=enforce_preview,
            _require_generated_candidate=from_generated_card,
        )

    def _apply_patch_internal(self, patch_id: str, *, persist: bool = False, reason: str | None = None, metadata: dict[str, object] | None = None, action: str = "apply_patch", decision_maker: str | None = None, actor: str | None = None, **kwargs: Any) -> PatchResolution:
        if not isinstance(persist, bool):
            raise TypeError("persist must be a boolean")
        return self._resolve_patch_internal(patch_id, decision="accepted", persist=persist, reason=reason, metadata=metadata, action=action, decision_maker=decision_maker, actor=actor, **kwargs)

    def reject_patch(
        self,
        patch_id: str,
        *,
        persist: bool = False,
        reason: str | None = None,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        decision_maker: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
        from_generated_card: bool = False,
    ) -> PatchResolution:
        """Reject a patch, binding the rendered candidate for generated card decisions.

        The active engine principal supplies decision attribution.
        """
        self._ensure_project_open()
        _require_text_argument(patch_id, "patch_id")
        if not isinstance(persist, bool):
            raise TypeError("persist must be a boolean")
        self._validate_metadata(metadata)
        if any(label is not None and not isinstance(label, str) for label in (decision_maker, actor)):
            raise TypeError("decision_maker or actor must be a string")
        effective_source = self._enclosing_action_source() if source is None else source
        # An enclosing requester can identify explicit consent without granting implicit approval.
        effective_confirm, confirmation_channel = self._resolve_patch_wrapper_confirmation(
            confirm, metadata, source=effective_source if confirm is not None else source,
            confirmation_source=confirmation_source,
            persist=persist, from_generated_card=from_generated_card,
        )
        if effective_source is None:
            effective_source = _DefaultRequestSource.OMITTED.value
            if effective_confirm is not False:
                effective_confirm = None
            confirmation_channel = None
        trusted_preview = self._trusted_preview_enforcement_var.get()
        enforce_preview = (
            effective_confirm is not False
            if trusted_preview is None
            else trusted_preview is not False
        )
        payload: dict[str, object] = {"patch_id": patch_id, "persist": persist, "reason": reason, "metadata": metadata, "confirm": effective_confirm, "confirmed": effective_confirm, "confirmation_source": confirmation_channel}
        return self._execute_action(
            action_id="reject_patch",
            payload=payload,
            result_key="resolution",
            confirmed=effective_confirm,
            source=effective_source,
            enforce_preview=enforce_preview,
            _require_generated_candidate=from_generated_card,
        )

    def _reject_patch_internal(self, patch_id: str, *, persist: bool = False, reason: str | None = None, metadata: dict[str, object] | None = None, action: str = "reject_patch", decision_maker: str | None = None, actor: str | None = None, **kwargs: Any) -> PatchResolution:
        if not isinstance(persist, bool):
            raise TypeError("persist must be a boolean")
        return self._resolve_patch_internal(patch_id, decision="rejected", persist=persist, reason=reason, metadata=metadata, action=action, decision_maker=decision_maker, actor=actor, **kwargs)

    def resolve_patch_and_save_session(
        self,
        patch_id: str,
        *,
        decision: PatchDecision,
        persist: bool = False,
        reason: str | None = None,
        session_id: str = _DEFAULT_SESSION_ID,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        decision_maker: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> PatchResolutionSnapshot:
        """Resolve and snapshot a patch under the engine's active principal."""
        _, snapshot = self._run_patch_resolution_and_save_session(
            patch_id,
            decision=decision,
            persist=persist,
            reason=reason,
            session_id=session_id,
            metadata=metadata,
            confirm=confirm,
            decision_maker=decision_maker,
            actor=actor,
            source=source,
            confirmation_source=confirmation_source,
            preview_first=False,
        )
        return snapshot

    def _run_patch_resolution_and_save_session(
        self,
        patch_id: str,
        *,
        decision: PatchDecision,
        persist: bool,
        reason: str | None,
        session_id: str,
        metadata: dict[str, object] | None,
        confirm: bool | None,
        decision_maker: str | None,
        actor: str | None,
        source: str | None,
        confirmation_source: str | None,
        preview_first: bool,
    ) -> tuple[PatchPreview | None, PatchResolutionSnapshot]:
        self._ensure_project_open()
        _require_text_argument(patch_id, "patch_id")
        if not isinstance(decision, str):
            raise TypeError("patch decision must be a string")
        if decision not in {"accepted", "rejected"}:
            raise ValueError("patch decision must be accepted or rejected")
        if not isinstance(persist, bool):
            raise TypeError("persist must be a boolean")
        if reason is not None and not isinstance(reason, str):
            raise TypeError("reason must be a string or None")
        if not isinstance(session_id, str):
            raise TypeError("session_id must be a string")
        self._validate_metadata(metadata)
        caller_label = decision_maker or actor
        if caller_label is not None and not isinstance(caller_label, str):
            raise TypeError("decision_maker or actor must be a string")

        source, effective_confirm, confirmation_channel, metadata = self._resolve_durable_patch_wrapper_confirmation(
            confirm, metadata, source=source, confirmation_source=confirmation_source, persist=persist,
        )
        trusted_preview = self._trusted_preview_enforcement_var.get()
        enforce_preview = (
            effective_confirm is not False
            if trusted_preview is None
            else trusted_preview is not False
        )

        payload: dict[str, object] = {
            "patch_id": patch_id,
            "decision": decision,
            "persist": persist,
            "session_id": session_id,
            "confirm": effective_confirm,
            "confirmed": effective_confirm,
            "confirmation_source": confirmation_channel,
        }
        if reason is not None:
            payload["reason"] = reason
        if metadata is not None:
            payload["metadata"] = metadata

        preview = None
        if preview_first:
            if effective_confirm is True and source != _DefaultRequestSource.OMITTED.value:
                preview = self.preview_patch(patch_id, source=source)
            else:
                # Let the executor record its ordinary confirmation refusal without preview authority.
                enforce_preview = False

        snapshot = self._execute_action(
            "resolve_patch_and_save_session",
            payload,
            "snapshot",
            confirmed=effective_confirm,
            source=source,
            enforce_preview=enforce_preview,
        )
        return preview, snapshot

    def _resolve_patch_and_save_session_internal(
        self,
        patch_id: str,
        *,
        parent_request: AppActionRequest,
        decision: PatchDecision,
        persist: bool = False,
        reason: str | None = None,
        session_id: str = _DEFAULT_SESSION_ID,
        metadata: dict[str, object] | None = None,
        decision_maker: str | None = None,
        actor: str | None = None,
        confirm: bool | None = None,
        confirmation_source: str | None = None,
        enforce_preview: bool = True,
        opening: ProjectStore | None = None,
    ) -> PatchResolutionSnapshot:
        # Checked before the decision, so a refused id leaves the patch undecided.
        session_id = self._require_session_snapshot_id(session_id)
        effective_actor = self.resolve_execution_principal(decision_maker or actor)
        doc_id = self.state.document.current_document_id
        checkpoint = _MutationCheckpoint(
            self, doc_id=doc_id, patch_id=patch_id, session_id=session_id,
            request_id=parent_request.request_id, opening=opening,
        )
        resolution: PatchResolution | None = None
        try:
            preview_token = self._trusted_preview_enforcement_var.set(enforce_preview)
            try:
                resolution = self.resolve_patch(
                    patch_id,
                    decision=decision,
                    persist=persist,
                    reason=reason,
                    metadata=metadata,
                    confirm=confirm,
                    decision_maker=effective_actor,
                    actor=effective_actor,
                    source=parent_request.source or "system",
                    # The channel the outer decision's confirmation came
                    # through, so a model-requested decision a person
                    # confirmed stays confirmed in its nested resolution.
                    confirmation_source=confirmation_source,
                )
            finally:
                self._trusted_preview_enforcement_var.reset(preview_token)
            request_data = {
                "patch_id": resolution.patch_id,
                "decision": resolution.decision,
                "persist": persist,
                "session_id": session_id,
            }
            if reason is not None:
                request_data["reason"] = reason
            if metadata is not None:
                request_data["metadata"] = metadata
            self._record_workflow_action(
                action="resolve_patch_and_save_session",
                request=request_data,
                result={
                    "patch_resolution": _state_manifests.patch_resolution_manifest(resolution),
                    "session_id": session_id,
                },
            )
            session = self.save_session_snapshot(session_id)
            audit_payload = {
                "patch_id": resolution.patch_id,
                "decision": resolution.decision,
                "persisted": resolution.persisted,
                "session_id": session.id,
                "session_path": session.path,
                "actor": effective_actor,
                "decision_maker": effective_actor,
            }
            for key in _PATCH_STATISTIC_KEYS:
                if key in resolution.metadata:
                    audit_payload[key] = resolution.metadata[key]
            self._record_audit_event(
                "workflow.resolve_patch_and_save_session",
                audit_payload,
            )
            self._release_checkpoint_outside_executor(checkpoint)
            return PatchResolutionSnapshot(resolution=resolution, session=session)
        except Exception as err:
            try:
                checkpoint.rollback()
            except Exception as rollback_err:
                resulting_version_id: str | None = None
                if resolution is not None:
                    try_version = resolution.metadata.get("resulting_version_id")
                    if isinstance(try_version, str) and try_version.strip():
                        resulting_version_id = try_version
                target_doc_id = resolution.target_document_id if (resolution is not None and getattr(resolution, "target_document_id", None)) else doc_id
                verified_version_id = self._verify_version_exists(resulting_version_id, target_document_id=target_doc_id)
                self._record_audit_event(
                    "workflow.resolve_patch_and_save_session.rollback_failed",
                    {
                        "patch_id": patch_id,
                        "error": str(err),
                        "rollback_error": str(rollback_err),
                        "terminal_outcome": "rollback_failed",
                        "outcome": "rollback_failed",
                        "actor": effective_actor,
                        "decision_maker": effective_actor,
                        **(
                            {"resulting_version_id": verified_version_id}
                            if verified_version_id is not None
                            else {}
                        ),
                    },
                )
                raise MutationRollbackError(rollback_err) from rollback_err

            self._record_audit_event(
                "workflow.resolve_patch_and_save_session.failed",
                {
                    "patch_id": patch_id,
                    "error": str(err),
                    "terminal_outcome": "not_applied",
                    "outcome": "not_applied",
                    "actor": effective_actor,
                    "decision_maker": effective_actor,
                },
            )
            raise

    def preview_resolve_patch_and_save_session(
        self,
        patch_id: str,
        *,
        decision: PatchDecision,
        persist: bool = False,
        reason: str | None = None,
        session_id: str = _DEFAULT_SESSION_ID,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        decision_maker: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> PatchPreviewResolutionSnapshot:
        preview, snapshot = self._run_patch_resolution_and_save_session(
            patch_id,
            decision=decision,
            persist=persist,
            reason=reason,
            session_id=session_id,
            metadata=metadata,
            confirm=confirm,
            decision_maker=decision_maker,
            actor=actor,
            source=source,
            confirmation_source=confirmation_source,
            preview_first=True,
        )
        assert preview is not None
        return PatchPreviewResolutionSnapshot(
            preview=preview,
            resolution=snapshot.resolution,
            session=snapshot.session,
        )

    def resolve_patch(
        self,
        patch_id: str,
        *,
        decision: PatchDecision,
        persist: bool = False,
        reason: str | None = None,
        metadata: dict[str, object] | None = None,
        confirm: bool | None = None,
        decision_maker: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        confirmation_source: str | None = None,
    ) -> PatchResolution:
        """Resolve a patch under the active engine principal."""
        _require_text_argument(patch_id, "patch_id")
        if not isinstance(decision, str):
            raise TypeError("patch decision must be a string")
        if decision not in {"accepted", "rejected"}:
            raise ValueError("patch decision must be accepted or rejected")
        if not isinstance(persist, bool):
            raise TypeError("persist must be a boolean")
        if reason is not None and not isinstance(reason, str):
            raise TypeError("reason must be a string or None")
        self._ensure_project_open()
        self._validate_metadata(metadata)
        if any(label is not None and not isinstance(label, str) for label in (decision_maker, actor)):
            raise TypeError("decision_maker or actor must be a string")
        if persist or decision == "rejected":
            source, effective_confirm, confirmation_channel, metadata = self._resolve_durable_patch_wrapper_confirmation(
                confirm, metadata, source=source, confirmation_source=confirmation_source, persist=persist,
            )
        else:
            effective_confirm, confirmation_channel = self._resolve_patch_wrapper_confirmation(
                confirm, metadata, source=source, confirmation_source=confirmation_source, persist=persist,
            )
        # Nested session resolution inherits the preview requirement selected by
        # its public wrapper or explicit internal capability bypass.
        trusted_preview = self._trusted_preview_enforcement_var.get()
        enforce_preview = (
            effective_confirm is not False
            if trusted_preview is None
            else trusted_preview is not False
        )
        payload: dict[str, object] = {
            "patch_id": patch_id,
            "decision": decision,
            "persist": persist,
            "reason": reason,
            "metadata": metadata,
            "confirm": effective_confirm,
            "confirmed": effective_confirm,
            "confirmation_source": confirmation_channel,
        }
        return self._execute_action(
            action_id="resolve_patch",
            payload=payload,
            result_key="resolution",
            confirmed=effective_confirm,
            source=source,
            enforce_preview=enforce_preview,
        )

    def _enforce_matching_patch_preview(
        self,
        patch_id: str,
        *,
        decision: str,
        audit_stale_text_mismatch: bool = False,
        check_freshness: bool = True,
        allow_saved_target: bool = False,
        allow_foreground_saved_target: bool = False,
    ) -> dict[str, Any]:
        if patch_id in self._resolved_patches:
            raise PermissionError(f"patch has already been resolved: {patch_id!r}")
        if patch_id not in self._pending_patches:
            raise ValueError(f"patch_id not found in pending patches: {patch_id!r}")
        preview = self.state.workflow.last_patch_preview
        last_previewed_id = self.state.workflow.last_previewed_patch_id
        if (
            preview is None
            or preview.get("patch_id") != patch_id
            or last_previewed_id != patch_id
        ):
            raise PermissionError(f"Patch decision requires matching preview: patch {patch_id!r}")
        if decision in {"accepted", "applied"}:
            if allow_saved_target and self._has_saved_target_patch_preview(
                patch_id, allow_foreground=allow_foreground_saved_target,
            ):
                return preview
            if not preview.get("can_apply") or preview.get("status") != "ready_to_apply":
                raise PermissionError(f"Accepted patch decision requires an applicable preview: patch {patch_id!r}")
            if not check_freshness:
                return preview
            document = self.state.document
            require_fresh_foreground_patch_preview(
                patch_id,
                preview,
                editor_document_id=document.current_document_id,
                editor_content=document.current_document_content or "",
                editor_version_id=document.last_saved_version_id,
                record_stale_attempt=(
                    lambda content: self._patch_service.apply(
                        content, self._pending_patches[patch_id], audit=True, record_applied=False,
                    )
                ) if audit_stale_text_mismatch else None,
            )
        return preview

    @staticmethod
    def _stamp_local_human_commit(
        mutation_metadata: dict[str, Any],
        project_db: Any,
        kept: dict[str, Any],
    ) -> None:
        """Commit the version under the store's local human identity.

        ``kept`` names the attribution keys the commit identity must not
        replace; the author and committer are the local human principal.
        """
        human_commit = project_db.local_human_mutation_metadata()
        mutation_metadata.update(human_commit)
        mutation_metadata.update(kept)
        mutation_metadata["author_principal_id"] = human_commit["author_principal_id"]
        mutation_metadata["committed_by"] = human_commit["author_principal_id"]

    def _accepted_patch_mutation_metadata(
        self,
        patch: PatchProposal,
        *,
        original_initiator: Any,
        resolution_actor: str,
    ) -> dict[str, Any]:
        """The store attribution of the version an acceptance writes.

        Text from a successful model run keeps its model origin under a
        person's commit. Any other text is attributed to its own origin kind
        and carries no model-run lineage.
        """
        patch_meta = dict(patch.metadata or {})
        generation_mode = str(patch_meta.get("generation_mode") or "").strip().lower()
        model_outcome = str(patch_meta.get("model_outcome") or "").strip().lower()
        raw_initiator = patch_meta.get("initiator") or original_initiator or resolution_actor
        if generation_mode == "model" and model_outcome == "success":
            return self._model_origin_mutation_metadata(
                patch,
                patch_meta,
                raw_initiator=raw_initiator,
                resolution_actor=resolution_actor,
            )
        return self._non_model_origin_mutation_metadata(
            patch_meta,
            generation_mode=generation_mode,
            model_outcome=model_outcome,
            raw_initiator=raw_initiator,
            resolution_actor=resolution_actor,
        )

    def _model_origin_mutation_metadata(
        self,
        patch: PatchProposal,
        patch_meta: dict[str, Any],
        *,
        raw_initiator: Any,
        resolution_actor: str,
    ) -> dict[str, Any]:
        clean_initiator = (
            self.resolve_execution_principal(raw_initiator)
            if raw_initiator
            else resolution_actor
        )
        mutation_metadata: dict[str, Any] = {
            # A human mutation accepts text with model origin.
            "origin_actor_kind": "model",
            "actor_kind": "human",
            "content_origin_actor": "model",
            "initiated_by": clean_initiator,
            "decision_actor": resolution_actor,
        }
        for k in _SEGMENT_LINEAGE_KEYS:
            if k in _ACTOR_KIND_LINEAGE_KEYS or k in {
                "proposal_id",
                "author_principal_id",
                "device_instance_id",
            }:
                continue
            if k in patch_meta and patch_meta[k] is not None:
                mutation_metadata[k] = patch_meta[k]
        for k in _MODEL_ORIGIN_ATTRIBUTION_KEYS:
            raw_attr = patch_meta.get(k)
            if raw_attr is not None and str(raw_attr).strip():
                mutation_metadata[k] = str(raw_attr).strip()
        eff_prop_id = str(patch_meta.get("proposal_id") or patch.patch_id)
        if eff_prop_id:
            mutation_metadata["proposal_id"] = eff_prop_id
        model_request_instruction_id = patch_meta.get("model_request_instruction_message_id")
        if isinstance(model_request_instruction_id, str) and model_request_instruction_id:
            mutation_metadata["instruction_message_id"] = model_request_instruction_id
        elif "instruction_message_id" in mutation_metadata and isinstance(mutation_metadata["instruction_message_id"], str):
            mutation_metadata["instruction_message_id"] = self._canonical_model_instruction_id(
                mutation_metadata["instruction_message_id"]
            )
        for src_k, dst_k in [
            ("source_run_id", "model_run_id"),
            ("instruction_session_id", "session_id"),
            ("instruction_message_hash", "instruction_hash"),
        ]:
            if dst_k not in mutation_metadata and src_k in patch_meta and patch_meta[src_k] is not None:
                mutation_metadata[dst_k] = patch_meta[src_k]
        project_db = self._open_trust_db()
        if project_db is not None:
            self._stamp_local_human_commit(
                mutation_metadata,
                project_db,
                {"origin_actor_kind": "model", "content_origin_actor": "model", "actor_kind": "human"},
            )
        else:
            mutation_metadata["author_principal_id"] = resolution_actor
            mutation_metadata["committed_by"] = resolution_actor
        return mutation_metadata

    def _non_model_origin_mutation_metadata(
        self,
        patch_meta: dict[str, Any],
        *,
        generation_mode: str,
        model_outcome: str,
        raw_initiator: Any,
        resolution_actor: str,
    ) -> dict[str, Any]:
        raw_origin = patch_meta.get("origin_actor_kind") or patch_meta.get("actor_kind")
        origin_kind = str(raw_origin).strip().lower() if raw_origin is not None else ""
        if origin_kind not in {"human", "system", "import"}:
            origin_kind = "human"
        raw_author = patch_meta.get("author_principal_id") or raw_initiator
        clean_initiator = (
            self.resolve_execution_principal(raw_initiator)
            if raw_initiator
            else resolution_actor
        )
        clean_author = (
            self.resolve_execution_principal(raw_author)
            if raw_author
            else clean_initiator
        )
        is_manual_fallback = (
            generation_mode == "manual_fallback"
            and model_outcome in {"error", "empty", "empty_response", "malformed", "malformed_response"}
        )
        fallback_keys = (
            {"generation_mode": generation_mode, "model_outcome": model_outcome}
            if is_manual_fallback
            else {}
        )
        mutation_metadata: dict[str, Any] = {
            "origin_actor_kind": origin_kind,
            "actor_kind": origin_kind,
            "content_origin_actor": origin_kind,
            "initiated_by": clean_initiator,
            "decision_actor": resolution_actor,
            "author_principal_id": clean_author,
            **fallback_keys,
        }
        project_db = self._open_trust_db()
        if origin_kind == "human" and project_db is not None:
            self._stamp_local_human_commit(mutation_metadata, project_db, fallback_keys)
        else:
            mutation_metadata["committed_by"] = mutation_metadata["author_principal_id"]
        for key in _SEGMENT_LINEAGE_KEYS:
            # Keep the device identity from trusted local
            # authorization, never from redacted patch metadata.
            if key in {
                "origin_actor_kind",
                "actor_kind",
                "author_principal_id",
                "device_instance_id",
            } or key in _MODEL_ONLY_SEGMENT_LINEAGE_KEYS:
                continue
            if key in patch_meta and patch_meta[key] is not None:
                mutation_metadata[key] = patch_meta[key]
        for key in ("model_run_id", "producing_model_id", "producing_provider", "producing_runtime"):
            mutation_metadata.pop(key, None)
        return mutation_metadata

    def _remember_pending_acceptance(
        self,
        patch: PatchProposal,
        *,
        previous_content: str,
        mutation_metadata: dict[str, Any],
        resolution_actor: str,
        reason: str | None,
        persist: bool,
    ) -> None:
        """Record what an acceptance leaves for the save that persists it.

        Keep earlier unsaved acceptances of this document so the next save
        writes one version per proposal, in the order accepted.
        """
        eff_prop_id = str(patch.metadata.get("proposal_id") or patch.patch_id)
        current_doc_id = self.state.document.current_document_id
        previous_pending = self._pending_document_mutation_metadata
        earlier_acceptances: tuple[_PendingAcceptance, ...] = ()
        if (
            previous_pending is not None
            and not previous_pending.defer_proposal_finalization
            and self._document_identities_match(previous_pending.document_id, current_doc_id)
            and (not persist or previous_pending.expected_content == previous_content)
        ):
            earlier_acceptances = (
                *previous_pending.earlier_acceptances,
                replace(previous_pending, earlier_acceptances=()),
            )
        self._pending_document_mutation_metadata = _PendingAcceptance(
            document_id=current_doc_id,
            expected_content=self.state.document.current_document_content,
            mutation_metadata=dict(mutation_metadata),
            proposal_id=eff_prop_id,
            patch_id=patch.patch_id,
            resolution_actor=resolution_actor or "human",
            reason=reason,
            defer_proposal_finalization=persist,
            accepted_range=patch.target_range,
            earlier_acceptances=earlier_acceptances,
        )

    @staticmethod
    def _text_counts(text: str) -> tuple[int, int, int]:
        """Characters, words and lines of ``text``."""
        return len(text), len(text.split()), len(text.splitlines())

    @classmethod
    def _patch_statistics(cls, patch: PatchProposal, pre_content: str, post_content: str) -> dict[str, int]:
        """The nine statistics of ``patch`` between two document texts."""
        proposed_counts = cls._text_counts(patch.proposed_text)
        original_counts = cls._text_counts(patch.original_text)
        deltas = tuple(proposed - original for proposed, original in zip(proposed_counts, original_counts))
        return dict(
            zip(
                _PATCH_STATISTIC_KEYS,
                (*cls._text_counts(pre_content), *cls._text_counts(post_content), *deltas),
            )
        )

    def _pending_proposal_target_id(
        self, patch: PatchProposal, *, opening: ProjectStore | None = None,
    ) -> str:
        """Bind a decision to the still-pending proposal's stored owner and range."""
        db = opening.db if opening is not None else self._open_trust_db()
        stored = read_pending_stored_patch(db, patch)
        return stored["document_id"] if stored is not None else patch.target_document_id

    def _read_saved_target_patch_preview(
        self, patch: PatchProposal, *, opening: ProjectStore | None = None,
    ) -> SavedPatchTarget | None:
        return read_saved_patch_target(
            opening if opening is not None else self._project_store,
            patch,
            resolve_document_id=(
                functools.partial(self._canonical_document_id, opening=opening)
                if opening is not None else self._canonical_document_id
            ),
            preview_content=self._patch_service.preview_content,
        )

    def _write_saved_patch_target(
        self, target: SavedPatchTarget, patch: PatchProposal, mutation_metadata: dict[str, Any],
        *, opening: ProjectStore | None = None,
    ) -> str:
        owner, version, receipt = write_saved_patch_version(
            opening.db if opening is not None else self._require_trust_db("saving an accepted proposal's target"),
            target,
            mutation_metadata,
            capture_write=self._capture_document_mutation("document.written"),
        )
        self._register_document_version_with_active_checkpoints(version)
        self._register_published_document_row_with_active_checkpoints(owner)
        self._record_document_save(
            target.label, doc_content=target.result_content,
            pre_document_hash=self._sha256_text(target.content), post_document_hash=self._sha256_text(target.result_content),
            version_id=version, applied_patch_ids=[patch.patch_id], dirty_author=None, dirty_hand_authors=[],
            canonical_mutation=receipt,
        )
        self._index_written_document_text(target.label, target.result_content)
        return version

    def _record_patch_resolution_observations(
        self,
        *,
        action: str,
        patch: PatchProposal,
        resolution: PatchResolution,
        resolution_actor: str,
        doc_id: str | None,
        persist: bool,
        reason: str | None,
        metadata: dict[str, object] | None,
        stats_metadata: dict[str, Any],
    ) -> None:
        resolution_manifest = _state_manifests.patch_resolution_manifest(resolution)
        self.state.workflow.last_patch_resolution = resolution_manifest
        request_data: dict[str, object] = {
            "patch_id": patch.patch_id,
            "decision": resolution.decision,
            "persist": persist,
        }
        if self.state.project.current_project_id_or_path is not None:
            request_data["project_id_or_path"] = str(self.state.project.current_project_id_or_path)
        if reason is not None:
            request_data["reason"] = reason
        if metadata is not None:
            request_data["metadata"] = self._workflow_untrusted_metadata(metadata)
        provenance = self._patch_resolution_provenance(
            action=action,
            patch=patch,
            resolution=resolution,
            request=request_data,
        )
        self._record_workflow_action(
            action="resolve_patch",
            request=request_data,
            result={**resolution_manifest, "provenance": provenance},
        )
        resolve_audit = build_patch_resolution_audit(
            action=action,
            patch=patch,
            resolution=resolution,
            resolution_manifest=resolution_manifest,
            resolution_actor=resolution_actor,
            doc_id=doc_id,
            stats_metadata=stats_metadata,
            request_id=_current_request_id_var.get(),
        )
        self._record_audit_event("workflow.resolve_patch", resolve_audit)
        if action in ("apply_patch", "reject_patch"):
            self._record_audit_event(f"workflow.{action}", resolve_audit)
        self._record_workflow_provenance(action, provenance)

    @_patch_preview_diffs_shared_per_call
    def _resolve_patch_internal(
        self,
        patch_id: str,
        *,
        decision: PatchDecision,
        persist: bool = False,
        reason: str | None = None,
        metadata: dict[str, object] | None = None,
        action: str = "resolve_patch",
        decision_maker: str | None = None,
        actor: str | None = None,
        parent_request: AppActionRequest | None = None,
        opening: ProjectStore | None = None,
        **kwargs: Any,
    ) -> PatchResolution:
        session = opening if opening is not None else self._project_store
        return _resolve_patch_in_session(
            self,
            session,
            patch_id,
            decision=decision,
            persist=persist,
            reason=reason,
            metadata=metadata,
            action=action,
            decision_maker=decision_maker,
            actor=actor,
            parent_request=parent_request,
            opening=opening,
            **kwargs,
        )

    def _roll_back_failed_patch_resolution(
        self,
        err: Exception,
        *,
        checkpoint: "_MutationCheckpoint",
        patch_id: str,
        patch: PatchProposal | None,
        doc_id: str | None,
        resolution_actor: str,
    ) -> None:
        """Roll a failed patch decision back and record how it ended.

        The version the patch names is reported only when the store still
        holds it for the patch's document, read after the rollback ran. A
        failed rollback is recorded as ``workflow.resolve_patch.rollback_failed``
        and raised as MutationRollbackError; otherwise the decision is recorded
        as ``workflow.resolve_patch.failed`` and the caller re-raises ``err``.
        """
        resulting_version_id = patch.metadata.get("resulting_version_id") if patch is not None else None
        if isinstance(resulting_version_id, str) and not resulting_version_id.strip():
            resulting_version_id = None
        target_doc_id = patch.target_document_id if patch is not None else doc_id
        try:
            checkpoint.rollback()
        except Exception as rollback_err:
            verified_rollback_version_id = self._verify_version_exists(resulting_version_id, target_document_id=target_doc_id)
            rollback_payload = {
                "patch_id": patch_id,
                "error": str(err),
                "rollback_error": str(rollback_err),
                "terminal_outcome": "rollback_failed",
                "outcome": "rollback_failed",
                "actor": resolution_actor or "user",
            }
            if verified_rollback_version_id is not None:
                rollback_payload["resulting_version_id"] = verified_rollback_version_id
            self._record_audit_event(
                "workflow.resolve_patch.rollback_failed",
                rollback_payload,
            )
            raise MutationRollbackError(rollback_err) from rollback_err

        verified_version_id: str | None = self._verify_version_exists(resulting_version_id, target_document_id=target_doc_id)

        self._record_audit_event(
            "workflow.resolve_patch.failed",
            {
                "patch_id": patch_id,
                "error": str(err),
                "terminal_outcome": "not_applied",
                "outcome": "not_applied",
                "actor": resolution_actor or "user",
                **(
                    {"resulting_version_id": verified_version_id}
                    if verified_version_id is not None
                    else {}
                ),
            },
        )

    def describe_state(self) -> dict[str, object]:
        """Publish a point-in-time state snapshot in the established JSON shape."""
        with self._mutation_lock:
            return ReadOnlyMetadata(self._describe_state(read_only_patch_records=True))

    def _describe_state(self, *, read_only_patch_records: bool = False) -> dict[str, object]:
        preview = self.state.workflow.last_patch_preview
        resolution = self.state.workflow.last_patch_resolution
        if read_only_patch_records:
            if preview is not None:
                preview = ReadOnlyMetadata(preview)
            if resolution is not None:
                resolution = ReadOnlyMetadata(resolution)
        return {
            "project": {
                "current_project_id_or_path": self.state.project.current_project_id_or_path,
                "open_document_id": self.state.project.open_document_id,
                "project_items": [_state_manifests.project_item_manifest(item) for item in self.state.project.project_items],
                "sessions": [_state_manifests.project_item_manifest(item) for item in self.state.project.sessions],
            },
            "document": {
                "current_document_id": self.state.document.current_document_id,
                "current_document_content": self.state.document.current_document_content,
                "dirty": self.state.document.dirty,
                "current_selection": _state_manifests.document_selection_manifest(self.state.document.current_selection),
            },
            "basket": {
                "selected_basket_item_id": self.state.basket.selected_basket_item_id,
                "items": [_state_manifests.basket_item_manifest(item) for item in self.state.basket.items],
            },
            "workflow": {
                "focused_card_id": self.state.workflow.focused_card_id,
                "last_plan_card_id": self.state.workflow.last_plan_card_id,
                "last_previewed_patch_id": self.state.workflow.last_previewed_patch_id,
                "last_resolved_patch_id": self.state.workflow.last_resolved_patch_id,
                "last_patch_preview": preview,
                "last_patch_resolution": resolution,
                "last_action_status": self.state.workflow.last_action_status,
                "compacted_action_count": self.state.workflow.compacted_action_count,
                "compacted_context_summary": self.state.workflow.compacted_context_summary,
                "command_history": list(self.state.workflow.command_history),
                "action_records": [
                    _state_manifests.workflow_action_record_manifest(record) for record in self._workflow_action_records()
                ],
                "compacted_action_records": [
                    _state_manifests.workflow_action_record_manifest(record)
                    for record in self.state.workflow.compacted_action_records
                ],
                "cards": [self._workflow_card_manifest(card) for card in self.state.workflow.cards],
                "patch_resolutions": [
                    self._workflow_card_manifest(card)
                    for card in self.state.workflow.cards
                    if card.card_type == "patch_resolution"
                ],
            },
            "pending_patch_proposals": [
                self._patch_proposal_manifest(patch)
                for patch in sorted(self._pending_patches.values(), key=lambda item: item.patch_id)
            ],
            "resolved_patch_resolutions": [
                _state_manifests.patch_resolution_manifest(resolution)
                for resolution in sorted(self._resolved_patches.values(), key=lambda item: item.patch_id)
            ],
        }

    def save_session_snapshot(self, session_id: str = _DEFAULT_SESSION_ID, *, source: str | None = None) -> ProjectItem:
        if not isinstance(session_id, str):
            raise TypeError("session_id must be a string")
        self._ensure_project_open()
        return self._execute_action(
            action_id="save_session_snapshot",
            payload={"session_id": session_id},
            result_key="project_item",
            source=source,
        )

    def _session_snapshot_manifest(self) -> dict[str, object]:
        """The application state as a session snapshot records it: no text.

        A snapshot is written to a document under sessions/, which no layer
        treats as a transcript. Writing the open document's text, the basket
        payloads or the patch texts there would copy a transcript out of the
        Transcripts category, where a model that is not on the local host
        could later be given it. The snapshot keeps the state's shape and its
        ids; every text, label, path and digest of a text is withheld.
        """
        from exegesis_engine.storage.redaction import redact_support_bundle_export

        manifest = redact_support_bundle_export(self._describe_state())
        return manifest if isinstance(manifest, dict) else {}

    @staticmethod
    def _require_session_snapshot_id(session_id: object) -> str:
        """Refuse a snapshot id that does not name a document under sessions/.

        The id is the document the snapshot is written to. Any other id would
        let this action replace a draft, a memo or a transcript with a dump of
        the application state, which holds the text of the open document.
        """
        if not isinstance(session_id, str):
            raise TypeError("session_id must be a string")
        parts = session_id.split("/")
        if (
            len(parts) < 2
            or parts[0] != "sessions"
            or any(part in {"", ".", ".."} for part in parts)
            or "\\" in session_id
            or "\x00" in session_id
        ):
            raise ValueError("session_id must name a document under sessions/")
        return session_id

    def _save_session_snapshot_internal(
        self, session_id: str, *, request_id: str, opening: ProjectStore | None = None,
    ) -> ProjectItem:
        self._ensure_project_open()
        session_id = self._require_session_snapshot_id(session_id)
        store = self._project_store if opening is None else opening
        checkpoint = _SessionSnapshotCheckpoint.for_snapshot(
            self, session_id, request_id=request_id, opening=opening,
        )
        try:
            action_records = self._workflow_action_records()
            action_index = len(action_records)
            action_record = self._record_workflow_action(
                action="save_session_snapshot",
                request={"session_id": session_id},
                result={"snapshot_kind": "app_state"},
            )
            # The snapshot exists only in the store: its id is the label it is
            # written under, and its path is that label below the project
            # root. Neither is resolved through the filesystem, where a link
            # named sessions in the project folder would change both.
            item_id = session_id
            if store is not None:
                path = store.project_root.resolve() / session_id
            else:
                path = Path(session_id).resolve()
            item = ProjectItem(
                id=item_id,
                label=path.name,
                item_type="session",
                path=str(path),
                metadata={"snapshot_kind": "app_state"},
            )
            self.list_project_items()
            for index, existing in enumerate(self.state.project.sessions):
                if existing.id == item.id:
                    if isinstance(checkpoint, _SessionSnapshotCheckpoint):
                        checkpoint.capture_session_view(item, existing)
                    self.state.project.sessions[index] = item
                    break
            else:
                if isinstance(checkpoint, _SessionSnapshotCheckpoint):
                    checkpoint.capture_session_view(item, None)
                self.state.project.sessions.append(item)
            action_records[action_index] = replace(
                action_record,
                result={
                    **action_record.result,
                    "item_id": item.id,
                    "path": item.path,
                    "metadata": dict(item.metadata),
                },
            )
            manifest = self._session_snapshot_manifest()
            content = "# Exegesis Session Snapshot\n\n```json\n"
            content += json.dumps(manifest, indent=2, sort_keys=True)
            content += "\n```\n"
            if isinstance(checkpoint, _SessionSnapshotCheckpoint):
                checkpoint.write_snapshot(content, opening=opening)
            else:
                with self._capture_document_mutation("document.written"):
                    store.write_document(session_id, content)
                self._register_written_document_version(session_id)
            self._record_audit_event(
                "session.snapshot_saved",
                {"session_id": session_id, "item_id": item.id},
            )
            self._record_workflow_provenance(
                "save_session_snapshot",
                {
                    "action": "save_session_snapshot",
                    "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                    "session_id": session_id,
                },
            )
            self._release_checkpoint_outside_executor(checkpoint)
            return item
        except Exception as err:
            self._rollback_checkpoint(checkpoint, err, "save_session_snapshot", {"session_id": session_id})
            raise

    def _record_model_dispatch(
        self,
        *,
        action: str,
        producing_model_id: object = None,
        provider: object = None,
        generation_request_id: object = None,
    ) -> None:
        """Record, content-free, that a model was called and replied.

        Written when the reply is in hand, before anything that can still fail
        and roll the action back; a rollback keeps it, so a failed action that
        sent text to a model still says so, and to which model. It names no run
        or instruction: a rollback removes those, with the events naming them.
        """
        metadata: dict[str, Any] = {"action": action}
        for key, value in (
            ("producing_model_id", producing_model_id),
            ("producing_provider", provider),
            ("generation_request_id", generation_request_id),
        ):
            if isinstance(value, str) and value.strip():
                metadata[key] = value.strip()
        self._record_audit_event("model.dispatch_recorded", metadata)

    def _persist_producing_model_run_for_dispatch(
        self,
        *,
        source_run_id: str,
        adapter_metadata: dict[str, Any] | None,
        instruction_message_id: str | None = None,
        action: str | None = None,
        output_text: str | None = None,
        output_hash: str | None = None,
    ) -> dict[str, Any] | None:
        """Persist one immutable producing model run identity bound to instruction provenance at the dispatch/result boundary."""
        if self._open_trust_db() is None:
            return None
        if not source_run_id:
            return None
        meta = adapter_metadata or {}
        self._record_model_dispatch(
            action=action or str(meta.get("action") or "unknown"),
            producing_model_id=meta.get("producing_model_id") or meta.get("producing_model"),
            provider=meta.get("producing_provider") or meta.get("provider"),
        )
        # Model identity must be the actual producing model returned by the adapter response, never configured/default fallback
        raw_producer = meta.get("producing_model_id") or meta.get("producing_model")
        if raw_producer and str(raw_producer).strip() and str(raw_producer).strip().lower() != "unknown":
            model_id = sanitize_untrusted_identifier(str(raw_producer), prefix="model") or str(raw_producer).strip() or "unknown"
        else:
            model_id = "unknown"
        inst_id = instruction_message_id or meta.get("model_request_instruction_message_id") or meta.get("instruction_message_id")
        if inst_id is not None:
            inst_id = self._canonical_model_instruction_id(str(inst_id))

        run_metadata: dict[str, Any] = {}
        for k in ("provider", "producing_provider", "runtime", "producing_runtime"):
            if k in meta and meta[k] is not None:
                run_metadata[k] = meta[k]
        if action is not None:
            run_metadata["action"] = action
        elif "action" in meta and meta["action"] is not None:
            run_metadata["action"] = meta["action"]

        raw_configured_model = (
            meta.get("configured_model_id")
            or meta.get("requested_model_id")
            or meta.get("model_id")
            or (getattr(self._model_adapter, "model_id", None) if self._model_adapter is not None else None)
            or (self._revise_service.model_adapter and getattr(self._revise_service.model_adapter, "model_id", None))
        )
        if raw_configured_model and str(raw_configured_model).strip() and str(raw_configured_model).strip().lower() != "unknown":
            configured_model_id = sanitize_untrusted_identifier(str(raw_configured_model), prefix="model") or str(raw_configured_model).strip()
            run_metadata["configured_model_id"] = configured_model_id
            run_metadata["requested_model_id"] = configured_model_id

        eff_output_text = output_text if output_text is not None else meta.get("output_text")
        eff_output_hash = output_hash if output_hash is not None else meta.get("output_hash")

        return self.record_model_run(
            model_run_id=source_run_id,
            model_id=model_id,
            instruction_message_id=inst_id,
            output_text=eff_output_text,
            output_hash=eff_output_hash,
            metadata=run_metadata if run_metadata else None,
        )

    def _validate_merge_metadata_attribution(
        self, metadata: Any, model_run_id: str | None, *, opening: ProjectStore | None = None,
    ) -> None:
        """Validate caller claims before sanitization; never promote them to trusted metadata."""
        if not isinstance(metadata, dict):
            return
        claims = [
            (key, metadata[key])
            for key in ("producing_provider", "provider", "producing_runtime", "runtime")
            if metadata.get(key) is not None
        ]
        if not claims:
            return
        if not model_run_id:
            raise ValueError("metadata provider/runtime attribution requires a model-assisted merge")
        _run_id, _run, evidence = self._merge_producing_run(model_run_id, opening=opening)
        for key, value in claims:
            field = key.removeprefix("producing_")
            self._check_merge_producer_claim(f"metadata {key}", value, field, evidence[field])

    def _merge_producing_run(
        self, model_run_id: Any, *, opening: ProjectStore | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, str | None]]:
        """The run a model-assisted merge names, with the provider and runtime it records."""
        db = self._require_trust_db("merge") if opening is None else opening.db
        clean_run_id = str(model_run_id).strip()
        run = db.get_model_run(clean_run_id)
        if run is None:
            raise ValueError(f"unknown producing model run {clean_run_id!r}")
        run_meta = run.get("metadata") if isinstance(run.get("metadata"), dict) else {}
        evidence: dict[str, str | None] = {}
        for field in ("provider", "runtime"):
            raw = run_meta.get(f"producing_{field}") or run_meta.get(field)
            evidence[field] = raw.strip() if isinstance(raw, str) and raw.strip() else None
        return clean_run_id, run, evidence

    @staticmethod
    def _check_merge_producer_claim(claim: str, value: Any, field: str, trusted: str | None) -> None:
        """Refuse a claim about who produced merged text that its run does not record.

        This is the one comparison for the provider and runtime a merge names,
        whether as arguments or in the caller's metadata.
        """
        clean = str(value).strip()
        if trusted is None:
            if clean:
                raise ValueError(
                    f"{claim} {value!r} cannot be attributed; producing run has no {field} evidence"
                )
        elif clean != trusted:
            raise ValueError(f"{claim} {value!r} conflicts with producing run {field} {trusted!r}")

    def _canonical_document_id(
        self, doc_id: str | None, *, opening: ProjectStore | None = None,
    ) -> str | None:
        """The store's immutable id for a document name, or the name as given.

        A name the store does not hold is answered unchanged, as is a path
        outside the open project, which names no project document. A fault
        while reading the store propagates: answering the name unchanged would
        make two names of one document compare as different, and the callers
        use that comparison to keep unsaved text, pending acceptances and
        open-document state attached to the right document.
        """
        if not doc_id or not isinstance(doc_id, str):
            return doc_id
        clean = doc_id.strip()
        if not clean:
            return doc_id
        if opening is not None or self._project_store is not None:
            try:
                clean = self._normalize_open_document_id(
                    clean, project_root=opening.project_root if opening is not None else None,
                )
            except ValueError:
                pass
            db = opening.db if opening is not None else self._open_trust_db()
            resolve_fn = None
            if db is not None:
                resolve_fn = getattr(
                    db,
                    "_resolve_document_id_with_exact_precedence",
                    getattr(db, "_resolve_document_id", None),
                )
            if callable(resolve_fn):
                with _read_connection(db) as conn:
                    res = resolve_fn(conn, clean)
                return str(res) if res else clean
        return clean

    def _store_canonical_label(self, document_id: str, *, opening: ProjectStore | None = None) -> str | None:
        """Return the label the project store holds for a document.

        None when no store is open, the store does not read labels, or it
        answers with something that is not a label. ``opening`` is read in
        place of the service's store when a registered action admitted one.
        """
        store = self._project_store if opening is None else opening
        canonical_label = getattr(store, "_get_canonical_label", None)
        if not callable(canonical_label):
            return None
        label = canonical_label(document_id)
        return label if isinstance(label, str) else None

    def _document_identities_match(
        self, doc_a: str | None, doc_b: str | None, *, opening: ProjectStore | None = None,
    ) -> bool:
        if doc_a == doc_b:
            return True
        if not doc_a or not doc_b:
            return False
        can_a = self._canonical_document_id(doc_a, opening=opening)
        can_b = self._canonical_document_id(doc_b, opening=opening)
        return bool(can_a and can_b and can_a == can_b)

    def merge_document(
        self,
        document_id: str,
        content: str,
        *,
        parent_version_ids: list[str],
        causal_parent_event_ids: list[str] | None = None,
        merge_policy: str = "three_way_merge",
        merge_policy_version: str = "1.0",
        decision_maker: str | None = None,
        decisions: dict[str, Any] | list[Any] | None = None,
        model_run_id: str | None = None,
        producing_model_id: str | None = None,
        producing_provider: str | None = None,
        producing_runtime: str | None = None,
        instruction_message_id: str | None = None,
        confirm: bool | None = None,
        confirmed: bool | None = None,
        source: str | None = None,
        metadata: dict[str, Any] | None = None,
        initiator: str | None = None,
    ) -> dict[str, Any]:
        """Merge concurrent document versions into a durable unified head with explicit causal parents, decisions, model origins, and human/device authorship.

        Trusted callers may send a ``decision_maker`` description for the
        request audit. The executor supplies the authenticated decision actor.
        ``initiator`` names who asked for the merge and is recorded as
        ``initiated_by``. With none named, the decision maker is the initiator,
        as for an accepted proposal with no initiator of its own.

        ``confirmed`` is another name for ``confirm``; naming both with
        different values is refused. Approval requires affirmative confirmation
        and a trusted source named by the caller or inherited from its parent
        action.
        """
        if initiator is not None and not isinstance(initiator, str):
            raise TypeError("initiator must be a string or None")
        if confirm is not None and confirmed is not None and confirm != confirmed:
            raise ValueError("contradictory confirmation inputs")
        # An enclosing action can supply the source. Caller metadata never confirms a merge.
        effective_source = self._enclosing_action_source() if source is None else source
        affirmation = confirmed if confirmed is not None else confirm
        if effective_source is None:
            self._resolve_action_confirmation(affirmation, default=False)
            effective_source = _DefaultRequestSource.OMITTED.value
            effective_confirm = None
        else:
            effective_confirm, _channel = self._resolve_wrapper_confirmation(
                affirmation, source=effective_source, default=False,
            )
        return self._execute_action(
            action_id="merge_document",
            payload={
                "document_id": document_id,
                "content": content,
                "parent_version_ids": parent_version_ids,
                "causal_parent_event_ids": causal_parent_event_ids,
                "merge_policy": merge_policy,
                "merge_policy_version": merge_policy_version,
                **(
                    {"decision_maker": decision_maker}
                    if decision_maker is not None or is_trusted_confirmation_source(effective_source)
                    else {}
                ),
                "decisions": decisions,
                "model_run_id": model_run_id,
                "producing_model_id": producing_model_id,
                "producing_provider": producing_provider,
                "producing_runtime": producing_runtime,
                "instruction_message_id": instruction_message_id,
                "confirm": effective_confirm,
                "confirmed": effective_confirm,
                "metadata": metadata,
                **({"initiator": initiator} if initiator is not None else {}),
            },
            result_key="merge_result",
            confirmed=effective_confirm,
            source=effective_source,
        )

    def _merge_document_internal(
        self,
        document_id: str,
        content: str,
        *,
        parent_version_ids: list[str],
        causal_parent_event_ids: list[str] | None = None,
        merge_policy: str = "three_way_merge",
        merge_policy_version: str = "1.0",
        decision_maker: str | None = None,
        decisions: dict[str, Any] | list[Any] | None = None,
        model_run_id: str | None = None,
        producing_model_id: str | None = None,
        producing_provider: str | None = None,
        producing_runtime: str | None = None,
        instruction_message_id: str | None = None,
        confirm: bool = False,
        metadata: dict[str, Any] | None = None,
        initiator: str | None = None,
        opening: ProjectStore | None = None,
    ) -> dict[str, Any]:
        session = self._project_store if opening is None else opening
        return _merge_document_in_session(
            self,
            session,
            document_id,
            content,
            parent_version_ids=parent_version_ids,
            causal_parent_event_ids=causal_parent_event_ids,
            merge_policy=merge_policy,
            merge_policy_version=merge_policy_version,
            decision_maker=decision_maker,
            decisions=decisions,
            model_run_id=model_run_id,
            producing_model_id=producing_model_id,
            producing_provider=producing_provider,
            producing_runtime=producing_runtime,
            instruction_message_id=instruction_message_id,
            confirm=confirm,
            metadata=metadata,
            initiator=initiator,
            opening=opening,
        )

    def _stored_version_id(
        self,
        version_id: str | None,
        target_document_id: str | None = None,
        *,
        exact: bool = False,
        opening: ProjectStore | None = None,
    ) -> str | None:
        """The version id when the store holds it, in the target's history when one is named.

        None when there is no id, no store, no such version, or the version is
        not in the named document's current history. A fault while reading the
        store propagates, so a decision's record never silently loses the
        version it was made on.
        """
        if not isinstance(version_id, str) or not version_id.strip():
            return None
        if target_document_id is not None and (
            not isinstance(target_document_id, str) or not target_document_id.strip()
        ):
            return None
        store = self._project_store if opening is None else opening
        if store is None:
            return None
        clean_ver = version_id.strip()
        if store.db.document_version_exists(clean_ver, document_id=target_document_id, exact=exact):
            return clean_ver
        return None

    def _verify_version_exists(
        self, version_id: str | None, target_document_id: str | None = None, *, exact: bool = False,
    ) -> str | None:
        """Best-effort ``_stored_version_id``: None also when the store faults.

        For the records written while a failure is being handled, where a
        second fault must not replace the failure being recorded, and for the
        action executor's decision audit, which falls back to its own check.
        A decision that succeeds uses ``_stored_version_id``.
        """
        try:
            return self._stored_version_id(version_id, target_document_id, exact=exact)
        except Exception:
            return None

    @staticmethod
    def _compacted_result_value(key: str, value: object) -> str:
        """What the compacted summary says about one value of an action's result.

        The summary is handed to later plan and draft calls, where it becomes
        model context, the text of an instruction and part of a plan card.
        Keep counts, flags and opaque workflow identifiers. A document id can
        be a display label, and a revision preview contains the revised text.
        """
        if value is None or isinstance(value, (bool, int, float)):
            return repr(value)
        if (
            isinstance(value, str)
            and isinstance(key, str)
            and len(value) <= 200
            and "\n" not in value
            and (
                key in {"card_type", "decision", "snapshot_kind", "status"}
                or (
                    key in {"card_id", "patch_id", "version_id", "resulting_version_id"}
                    and is_opaque_structural_identifier(value, key_context=key)
                )
            )
        ):
            return repr(value)
        return "<withheld>"

    def compact_workflow_history(self, *, max_recent: int = 10) -> dict[str, object]:
        """Compact old action records into a summary so long sessions stay navigable.

        Preserves the raw history in the session snapshot; only the live
        action_records list is trimmed. The compacted summary is threaded into
        subsequent plan/draft calls so the model context stays coherent.

        ``max_recent`` is how many of the newest records stay live; 0 compacts
        them all. A negative or non-integer value is refused.
        """
        if isinstance(max_recent, bool) or not isinstance(max_recent, int):
            raise TypeError("max_recent must be an integer")
        if max_recent < 0:
            raise ValueError("max_recent cannot be negative")
        with self._mutation_lock:
            self._ensure_project_open()
            records = self.state.workflow.action_records
            if len(records) <= max_recent:
                return {
                    "compacted_count": 0,
                    "retained_count": len(records),
                    "compacted_context_summary": self.state.workflow.compacted_context_summary,
                }
            split = len(records) - max_recent
            to_compact = records[:split]
            to_retain = records[split:]
            lines = []
            for rec in to_compact:
                result_keys = ", ".join(
                    f"{k}={self._compacted_result_value(k, v)}" for k, v in list(rec.result.items())[:3]
                )
                lines.append(f"[{rec.sequence}] {rec.action}: {result_keys}")
            new_summary = "; ".join(lines)
            prior = self.state.workflow.compacted_context_summary
            if prior:
                new_summary = f"{prior} | {new_summary}"
            self.state.workflow.compacted_action_records.extend(to_compact)
            self.state.workflow.compacted_context_summary = new_summary
            self.state.workflow.compacted_action_count += len(to_compact)
            self.state.workflow.action_records = to_retain
            self._record_audit_event(
                "session.history_compacted",
                {
                    "compacted_count": len(to_compact),
                    "retained_count": len(to_retain),
                    "total_compacted_count": self.state.workflow.compacted_action_count,
                },
            )
            return {
                "compacted_count": len(to_compact),
                "retained_count": len(to_retain),
                "compacted_context_summary": self.state.workflow.compacted_context_summary,
            }

    def set_document_selection(self, *, start: int, end: int) -> DocumentSelection:
        if isinstance(start, bool) or not isinstance(start, int):
            raise TypeError("start must be an integer")
        if isinstance(end, bool) or not isinstance(end, int):
            raise TypeError("end must be an integer")
        with self._mutation_lock:
            self._ensure_project_open()
            document = self.state.document
            if document.current_document_id is None or document.current_document_content is None:
                raise RuntimeError("No document is open")
            content = document.current_document_content
            if start < 0 or end < start or end > len(content):
                raise ValueError("Invalid document selection range")
            selection = DocumentSelection(start=start, end=end, selected_text=content[start:end])
            document.current_selection = selection
            return selection

    def search_document_text(self, text: str, *, start_from: int = 0) -> DocumentSelection:
        """Find text in the current document and set it as the active selection.

        Raises RuntimeError if no document is open, ValueError if text is not found.
        start_from offsets the search so callers can find later occurrences without
        computing byte positions manually.
        """
        _require_text_argument(text, "text")
        if isinstance(start_from, bool) or not isinstance(start_from, int):
            raise TypeError("start_from must be an integer")
        if self.state.document.current_document_id is None:
            raise RuntimeError("No document is open")
        content = self.state.document.current_document_content
        pos = content.find(text, start_from)
        if pos == -1:
            raise ValueError(
                f"Text not found in current document (start_from={start_from}): {text!r}"
            )
        return self.set_document_selection(start=pos, end=pos + len(text))

    def update_document_content(self, content: str, *, author: str | None = None) -> DocumentSnapshot:
        with self._mutation_lock:
            return self._update_document_content(content, author=author).snapshot()

    def _update_document_content(self, content: str, *, author: str | None = None) -> DocumentState:
        """Update the live editor while the caller holds the mutation lock."""
        document = self.state.document
        if document.current_document_id is None:
            raise RuntimeError("No document is open")
        _require_text_argument(content, "content", allow_blank=True)
        if author is not None and not isinstance(author, str):
            raise TypeError(f"author must be a string or None, got {type(author).__name__}")
        if content != document.current_document_content:
            document.current_document_content = content
            document.mark_dirty(self.resolve_execution_principal(author))
        return document

    def _apply_patch_to_document(self, patch: PatchProposal) -> None:
        self.state.document.current_document_content = self._patch_service.apply(
            self.state.document.current_document_content,
            patch,
            audit=True,
            record_applied=False,
        )
        self.state.document.mark_patch_applied(
            lambda: self.resolve_execution_principal(getattr(patch, "initiator", None)),
        )

    def _patch_targets_current_document(
        self, patch: PatchProposal, *, opening: ProjectStore | None = None,
    ) -> bool:
        document = self.state.document
        return patch_targets_editor(
            opening if opening is not None else self._project_store,
            patch_document_id=patch.target_document_id,
            editor_document_id=document.current_document_id,
            editor_version_id=document.last_saved_version_id,
            resolve_document_id=(
                functools.partial(self._canonical_document_id, opening=opening)
                if opening is not None else self._canonical_document_id
            ),
        )

    def _stored_patch_version_id(self, version_id: str, patch: PatchProposal) -> str | None:
        """Verify a patch version against its exact target even when the ID is also a live label."""
        db = self._open_trust_db()
        if db is not None:
            version_id = version_id.strip()
            with _read_connection(db):
                document_id = self._canonical_document_id(patch.target_document_id)
                if document_id and db.document_version_exists(
                    version_id, document_id=document_id, exact=True,
                ):
                    return version_id
        return None

    def _ensure_patch_targets_current_document(
        self, patch: PatchProposal, *, opening: ProjectStore | None = None,
    ) -> None:
        if not self._patch_targets_current_document(patch, opening=opening):
            raise ValueError("patch target document is not the current document")

    def _patch_preview_text(self, patch: PatchProposal) -> str:
        if self._revise_service is not None:
            diff = self._patch_preview_diff(patch)
            if diff:
                return diff
        for card in reversed(self.state.workflow.cards):
            if card.id == patch.patch_id and card.card_type in ("patch", "patch_resolution", "ProposedEditCard") and card.body:
                return card.body
        return patch.proposed_text

    def _patch_preview_diff(self, patch: PatchProposal) -> str:
        # A ``PatchProposal`` is frozen, so the same object always has the same
        # two texts; a changed proposal is a new object and gets its own diff.
        memo = self._patch_preview_diff_memo
        if memo is not None:
            entry = memo.get(id(patch))
            if entry is not None and entry[0] is patch:
                return entry[1]
        diff = drafting_service.propose_diff(patch.original_text, patch.proposed_text)
        if memo is not None:
            memo[id(patch)] = (patch, diff)
        return diff

    def _patch_result_document_content(self, patch: PatchProposal) -> str | None:
        if not self._patch_targets_current_document(patch):
            return None
        return self._patch_service.preview_content(
            self.state.document.current_document_content,
            patch,
        )

    def _last_patch_continuation_metadata(self) -> dict[str, object]:
        resolution = self.state.workflow.last_patch_resolution
        if resolution is None:
            return {}
        patch_id = resolution.get("patch_id")
        decision = resolution.get("decision")
        if not isinstance(patch_id, str) or not isinstance(decision, str):
            return {}
        metadata: dict[str, object] = {
            "continued_from_patch_id": patch_id,
            "continued_from_patch_decision": decision,
        }
        continuation_document_id = resolution.get("continuation_document_id")
        if isinstance(continuation_document_id, str):
            metadata["continuation_document_id"] = continuation_document_id
        continuation_document_content = resolution.get("continuation_document_content")
        if isinstance(continuation_document_content, str):
            metadata["continuation_document_sha256"] = hashlib.sha256(
                continuation_document_content.encode("utf-8")
            ).hexdigest()
            metadata["continuation_document_char_count"] = len(continuation_document_content)
        dirty = resolution.get("dirty")
        if isinstance(dirty, bool):
            metadata["continuation_document_dirty"] = dirty
        return metadata

    def _search(self, *, query_text: str, scope: str, max_results: int, display_only: bool = False):
        _require_text_argument(query_text, "query_text")
        if isinstance(max_results, bool) or not isinstance(max_results, int):
            raise TypeError("max_results must be an integer")
        retrieval = self._retrieval_service
        if retrieval is None:
            raise RuntimeError("Project must be opened before retrieval can run")
        from exegesis_engine.retrieval import RetrievalConstraints, RetrievalQuery
        query = RetrievalQuery(
            query_text=query_text,
            scope=scope,
            intent="lookup",
            constraints=RetrievalConstraints(max_results=max_results),
            confidentiality_profile=self.active_confidentiality_profile,
        )
        result = retrieval._retrieve_auto_run(query) if display_only else retrieval.retrieve_auto(query)
        self.state.workflow.last_action_status = f"retrieval:{len(result.hits)} hits"
        # Provenance:
        provenance = {
            "action": "search_project",
            "redaction_policy": _HASHES_AND_COUNTS_ONLY,
            "query_text_sha256": hashlib.sha256(query_text.encode("utf-8")).hexdigest(),
            "scope": scope,
            "max_results": max_results,
            "hit_count": len(result.hits),
            # Kept for the recorded provenance shape; search_project never filters by type.
            "doc_types": [],
        }
        self._record_workflow_provenance("search_project", provenance)
        return result

    def _remember_workflow_card(
        self, card: WorkflowCard, *, basket_continuation: bool = False,
    ) -> WorkflowCard:
        publication = WorkflowCardPublication.prepare(
            card,
            capture=self.capture_generated_a2ui_surface,
            remove_failed_patch=lambda card_id: self._pending_patches.pop(card_id, None),
        )
        if publication.captured:
            self._last_validated_card = publication.card
        return publication.publish(self.state.workflow, basket_continuation=basket_continuation)

    _CONTENT_BEARING_AUDIT_KEYS = _audit_metadata.CONTENT_BEARING_AUDIT_KEYS

    def _should_redact_text_key(self, key_context: str) -> bool:
        return _audit_metadata.should_redact_text_key(key_context)

    def _redact_value(self, val: Any, key_context: str = "", in_content_context: bool = False) -> Any:
        return _audit_metadata.redact_action_value(val, key_context, in_content_context)

    def _record_workflow_action(
        self,
        *,
        action: str,
        request: dict[str, object] | None = None,
        result: dict[str, object] | None = None,
    ) -> WorkflowActionRecord:
        self.state.workflow.command_history.append(action)
        action_records = self._workflow_action_records()

        record = WorkflowActionRecord(
            sequence=self.state.workflow.compacted_action_count + len(action_records) + 1,
            action=action,
            request=dict(request or {}),
            result=dict(result or {}),
        )
        action_records.append(record)

        # Durable provenance: record this action in the audit log.  The values
        # are only structured here; _record_audit_event applies the audit rule,
        # so the request and result it hands to the audit sinks are what
        # _redact_value returns.
        structured_request = _audit_metadata.structure_action_value(request) if request is not None else {}
        structured_result = _audit_metadata.structure_action_value(result) if result is not None else {}
        self._record_audit_event(
            f"workflow.action.{action}",
            {
                "sequence": record.sequence,
                "request": structured_request,
                "result": structured_result,
            },
        )

        return record

    def _redact_model_base_url(self, url: str) -> dict[str, str]:
        return _audit_metadata.redact_model_base_url(url)

    @staticmethod
    def _action_trace_for_request(request: AppActionRequest) -> dict[str, object]:
        return _audit_metadata.action_trace_for_request(request.for_audit())

    def _text_provenance(self, text: str, *, prefix: str) -> dict[str, object]:
        return _audit_metadata.text_provenance(text, prefix=prefix)

    @staticmethod
    def _stable_mapping_digest(payload: dict[str, object]) -> str:
        return _audit_metadata.stable_mapping_digest(payload)

    def _workflow_action_records(self) -> list[WorkflowActionRecord]:
        return self.state.workflow.action_records

    def create_confirmed_project_folder(
        self, project_root: Path, category: str, folder: Path, *, source: str,
    ) -> bool:
        """Apply the confirmed client's folder operation to its authenticated workspace."""
        if (
            category not in DOCUMENT_CATEGORY_FOLDERS
            or not folder.parts or folder.is_absolute() or ".." in folder.parts
            or not isinstance(source, str) or not source.strip()
        ):
            raise ValueError("Invalid project folder operation.")
        request_event_id = str(uuid.uuid4())
        with self._mutation_lock, self._request_context(request_event_id):
            self._ensure_project_open()
            store = self._project_store
            if store is None or store.project_root.resolve() != project_root.resolve() or self._audit_log is None:
                raise RuntimeError("The reviewed project is no longer available.")
            with store.db.action_audit_publication():
                if store.db.current_transaction_mode() is not None:
                    raise RuntimeError("Folder creation requires its own store transactions.")
                root = store.project_root.resolve()
                relative = Path(DOCUMENT_CATEGORY_FOLDERS[category]) / folder
                facts: dict[str, object] = {
                    "category": category, "folder": folder.as_posix(), "source": source, "confirmed": True,
                    "request_event_id": request_event_id, "guarded_publication": True,
                }
                owned: list[tuple[Path, int, int]] = []
                created_event_id: str | None = None
                target = root / relative
                try:
                    self._record_audit_event(
                        "action.request.create_folder", facts, event_id=request_event_id, signed_folder_action=True,
                    )
                    current = root
                    for part in relative.parts:
                        current /= part
                        try:
                            current.mkdir()
                        except FileExistsError:
                            if not stat.S_ISDIR(current.lstat().st_mode):
                                raise ValueError("Folder creation needs a directory and does not follow symbolic links.") from None
                            continue
                        identity = current.lstat()
                        owned.append((current, identity.st_dev, identity.st_ino))
                    created = bool(owned and owned[-1][0] == target)
                    if created:
                        created_event_id = str(uuid.uuid4())
                        self._record_audit_event(
                            "folder.created", facts, event_id=created_event_id, signed_folder_action=True,
                        )
                    response = {**facts, "status": "completed", "created": created}
                    if created_event_id is not None:
                        response["created_event_id"] = created_event_id
                    self._record_audit_event("action.response.create_folder", response, signed_folder_action=True)
                except Exception:
                    failure: dict[str, object] = {**facts, "status": "failed"}
                    for path, device, inode in reversed(owned):
                        try:
                            identity = path.lstat()
                            if (identity.st_dev, identity.st_ino) == (device, inode) and stat.S_ISDIR(identity.st_mode):
                                path.rmdir()
                                if (
                                    path == target and created_event_id is not None
                                    and store.db.verify_project_folder_action_signature(created_event_id, "folder.created")
                                ):
                                    failure["compensated_event_id"] = created_event_id
                        except OSError:
                            # A directory that is no longer empty or has moved belongs to subsequent work.
                            continue
                    if store.db.verify_project_folder_action_signature(request_event_id, "action.request.create_folder"):
                        self._record_audit_event("action.failed.create_folder", failure, signed_folder_action=True)
                    raise
                return created

    def move_confirmed_document_folder(
        self, opening: object, old_folder: Path, new_folder: Path, *, source: str,
    ) -> dict[str, ProjectItem]:
        """Move a folder opened by the manual Update Item action."""
        if not is_trusted_confirmation_source(source):
            raise PermissionError("A folder move requires confirmation in Update Item.")
        with self._mutation_lock, self._request_context(str(uuid.uuid4())):
            self._ensure_project_open()
            store = self._project_store
            if store is None or opening is None or self.current_project_opening is not opening:
                raise RuntimeError("The reviewed project is no longer available.")
            moved = store.move_document_folder(old_folder, new_folder, metadata={
                "app_action_id": "update_selected_project_item",
                "request_source": source,
                "confirmation_source": source,
            })
            editor = self.state.document
            if editor.current_document_id in moved:
                editor.current_document_id = moved[editor.current_document_id].id
            project = self.state.project
            if project.open_document_id in moved:
                project.open_document_id = moved[project.open_document_id].id
            self.list_project_items()
            items = {label: self._with_project_metadata(item) for label, item in moved.items()}
            if self._retrieval_service is not None:
                for item in items.values():
                    try:
                        self._index_document_item(item, store.read_document(item.id)[1])
                    except (OSError, RuntimeError, sqlite3.Error):
                        # The move already committed and queued durable indexing.
                        logging.getLogger(__name__).warning("A moved document needs an index refresh.")
            return items

    def _project_rename_facts(
        self, new_name: str, source: str, confirmed: bool, confirmation_source: str,
    ) -> dict[str, object]:
        if confirmed is not True or not is_trusted_confirmation_source(confirmation_source):
            raise PermissionError("Project rename requires trusted confirmation.")
        if not isinstance(new_name, str) or not new_name.strip() or not isinstance(source, str) or not source.strip():
            raise ValueError("Project rename requires a name and its originating action source.")
        self._ensure_project_open()
        if self._audit_log is None:
            raise RuntimeError("The reviewed project is no longer available.")
        return {
            "source": source, "confirmed": True, "confirmation_source": confirmation_source,
            "project_id": self._project_store.project_id,
            "name_fingerprint": hashlib.sha256(new_name.encode("utf-8")).hexdigest(),
        }

    def _record_project_rename_request(self, request_id: str, facts: dict[str, object]) -> None:
        with self._request_context(request_id), self._project_store.db._project_store_lock():
            if self._project_store.db.current_transaction_mode() is not None:
                raise RuntimeError("Project rename requires its own store transaction.")
            self._record_audit_event(
                PROJECT_RENAME_REQUEST_EVENT, facts, event_id=request_id, signed_project_rename=True,
            )

    def _record_project_rename_failure(self, request_id: str, facts: dict[str, object]) -> None:
        db = self._project_store.db
        with self._request_context(request_id), db._project_store_lock():
            if db.verify_project_rename_action_signature(request_id, PROJECT_RENAME_REQUEST_EVENT):
                self._record_audit_event(
                    PROJECT_RENAME_FAILURE_EVENT, {**facts, "status": "failed"}, signed_project_rename=True,
                )

    def _publish_confirmed_project_rename(
        self, project_root: Path, new_name: str, request_id: str, facts: dict[str, object],
    ) -> None:
        db, audit = self._project_store.db, self._audit_log
        observation_id, response_id = str(uuid.uuid4()), str(uuid.uuid4())
        if audit is None:
            raise RuntimeError("The reviewed project is no longer available.")
        with self._request_context(request_id), db._project_store_lock():
            if db.current_transaction_mode() is not None:
                raise RuntimeError("Project rename requires its own store transaction.")
            if not db.verify_project_rename_action_signature(request_id, PROJECT_RENAME_REQUEST_EVENT):
                raise RuntimeError("The signed project rename request is unavailable.")
            previous_name = db.get_project_name()
            restore_manifest: Callable[[], None] | None = None

            def undo_unpublished_projection() -> None:
                try:
                    if restore_manifest is not None:
                        restore_manifest()
                    audit.delete_events({observation_id, response_id})
                except Exception as error:
                    raise ProjectRenamePublicationUncertain(
                        "The unpublished project rename projection could not be restored."
                    ) from error

            with contextlib.ExitStack() as rollback:
                rollback.callback(undo_unpublished_projection)
                try:
                    with db.store_transaction(readonly=False) as transaction:
                        db.set_project_metadata("project_name", new_name)
                        self._record_audit_event(
                            PROJECT_RENAME_OBSERVATION_EVENT, facts, project_connection=transaction.conn,
                            event_id=observation_id, signed_project_rename=True,
                        )
                        self._record_audit_event(
                            PROJECT_RENAME_RESPONSE_EVENT,
                            {**facts, "status": "completed", "renamed_event_id": observation_id},
                            project_connection=transaction.conn, event_id=response_id, signed_project_rename=True,
                        )
                        restore_manifest = _publish_renamed_project_manifest(project_root, new_name)
                except Exception:
                    if restore_manifest is None:
                        raise
                    try:
                        with db.store_transaction(readonly=True) as transaction:
                            durable_name = db.get_project_name()
                            count = transaction.conn.execute(
                                "SELECT COUNT(*) FROM audit_provenance WHERE event_id IN (?, ?)",
                                (observation_id, response_id),
                            ).fetchone()[0]
                            published = (
                                count == 2 and durable_name == new_name
                                and db.verify_project_rename_action_signature(observation_id, PROJECT_RENAME_OBSERVATION_EVENT)
                                and db.verify_project_rename_action_signature(response_id, PROJECT_RENAME_RESPONSE_EVENT)
                            )
                    except Exception as error:
                        rollback.pop_all()
                        raise ProjectRenamePublicationUncertain(
                            "The durable project rename outcome could not be verified."
                        ) from error
                    if count == 0 and durable_name == previous_name:
                        raise
                    if not published:
                        rollback.pop_all()
                        raise ProjectRenamePublicationUncertain("The durable project rename outcome could not be verified.")
                rollback.pop_all()

    def rename_confirmed_project_in_place(
        self, project_root: Path, new_name: str, *, source: str, confirmed: bool, confirmation_source: str,
    ) -> None:
        """Commit a confirmed display-name change and its terminal audit together."""
        with self._mutation_lock:
            facts = self._project_rename_facts(new_name, source, confirmed, confirmation_source)
            store = self._project_store
            if project_root.is_symlink() or store.project_root.resolve() != project_root.resolve():
                raise RuntimeError("The reviewed project is no longer available.")
            request_id = str(uuid.uuid4())
            with store.db._project_store_lock():
                try:
                    self._record_project_rename_request(request_id, facts)
                    self._publish_confirmed_project_rename(project_root, new_name, request_id, facts)
                except ProjectRenamePublicationUncertain:
                    raise
                except Exception:
                    self._record_project_rename_failure(request_id, facts)
                    raise

    @contextmanager
    def rename_confirmed_project_folder(
        self, original_root: Path, renamed_root: Path, new_name: str, *,
        source: str, confirmed: bool, confirmation_source: str,
    ) -> Iterator[Callable[[bool, Callable[[], None]], None]]:
        """Bind one signed folder rename to an authenticated activation or restore."""
        with self.rename_project_reopener(
            original_root, renamed_root, confirmed=confirmed, confirmation_source=confirmation_source,
        ) as reopen:
            facts = self._project_rename_facts(new_name, source, confirmed, confirmation_source)
            request_id = str(uuid.uuid4())
            original_intact = True

            def finish(rollback: bool, restore_workspace_view: Callable[[], None]) -> None:
                nonlocal original_intact
                reopen(rollback)
                restore_workspace_view()
                if rollback:
                    original_intact = True
                else:
                    self._publish_confirmed_project_rename(renamed_root, new_name, request_id, facts)

            try:
                # Release the source image lock before moving the directory. The
                # reopener keeps the application mutation lock across both roots.
                self._record_project_rename_request(request_id, facts)
                original_intact = False
                yield finish
            except Exception:
                if original_intact:
                    self._record_project_rename_failure(request_id, facts)
                raise

    def record_client_project_removal(
        self, project_id: str, request_id: str, *, source: str | None, confirmed: bool, failed: bool = False,
    ) -> None:
        """Store signed evidence for the active project's confirmed logical removal."""
        if confirmed is not True or source != "button":
            raise ValueError("Project removal requires the confirmation button source")
        with self._mutation_lock:
            self._ensure_project_open()
            try:
                self._project_store.db.log_signed_project_removal_action(
                    request_id, project_id=project_id, source=source, failed=failed,
                )
            except sqlite3.Error as exc:
                raise RuntimeError("Project removal audit publication failed") from exc

    @contextmanager
    def prepare_client_project_removal_completion(
        self, original: Path, retained: Path, directory_identity: tuple[int, int],
        project_id: str, request_id: str, *, source: str | None,
    ) -> Iterator[Callable[[], None]]:
        """Bind one retained audit write to the open project and its confirmed destination."""
        from exegesis_engine.audit.redaction import PROJECT_REMOVAL_REQUEST_EVENT
        from exegesis_engine.storage.sqlite_store import TrustStoreDB

        if source != "button":
            raise ValueError("Project removal requires the confirmation button source")
        with self._mutation_lock:
            self._ensure_project_open()
            store = self._project_store
            db = store.db
            archive = original.parent / ".removed-projects"
            identity = original.lstat()
            if (
                original.resolve() != store.project_root.resolve() or not stat.S_ISDIR(identity.st_mode)
                or (identity.st_dev, identity.st_ino) != directory_identity or archive.is_symlink()
                or retained.parent != archive or not re.fullmatch(r"[0-9a-f]{32}", retained.name)
                or retained.exists() or retained.is_symlink()
                or store.project_id != project_id or not (db._password or db._recovery_key)
                or not db.verify_project_removal_action_signature(request_id, PROJECT_REMOVAL_REQUEST_EVENT)
            ):
                raise ValueError("Project removal completion requires the exact confirmed open project.")
            approved_path = retained.resolve()
            used = False

            def complete() -> None:
                nonlocal used
                if used or self._project_store is not store or original.exists() or original.is_symlink():
                    raise ValueError("Project removal completion is no longer available.")
                used = True
                if retained.resolve() != approved_path or retained.is_symlink() or archive.is_symlink():
                    raise ValueError("The retained project path changed.")
                detached = TrustStoreDB(approved_path, password=db._password, recovery_key=db._recovery_key,
                    project_id=project_id, device_identity_path=db._device_identity_path,
                    existing_only=True, _required_root_identity=directory_identity)
                try:
                    if detached._authenticated_envelope_payload != db._authenticated_envelope_payload:
                        raise ValueError("The retained project envelope changed.")
                    detached.complete_retained_project_removal(request_id, project_id=project_id, source=source)
                except sqlite3.Error as exc:
                    raise RuntimeError("The retained project audit could not be published.") from exc
                finally:
                    detached.clear_decrypted_cache()

            try:
                yield complete
            finally:
                used = True

    def record_client_project_operation(
        self,
        operation: str,
        *,
        source: str = "user_ui",
        category: str | None = None,
        folder: str | None = None,
    ) -> None:
        """Audit a confirmed project operation that the client performs on disk.

        Project rename, relocation and removal and folder creation move
        folders outside the action executor. The engine owns the event name
        and metadata shape of each; the caller names only the operation and
        its facts, and an unknown operation or malformed fact is refused
        before anything is recorded.
        """
        if not isinstance(source, str) or not source.strip():
            raise ValueError("A client project operation needs its action source.")
        folder_facts = category is not None or folder is not None
        if operation == "folder.created":
            if not isinstance(category, str) or not category or not isinstance(folder, str) or not folder:
                raise ValueError("Folder creation needs its category and folder.")
            metadata: dict[str, object] = {"category": category, "folder": folder, "source": source, "confirmed": True}
        elif folder_facts:
            raise ValueError("Only folder creation records a category and folder.")
        elif operation in {"project.renamed", "project.relocated"}:
            metadata = {"source": source, "confirmed": True}
        elif operation == "project.removal_confirmed":
            metadata = {"logical": True}
        else:
            raise ValueError("Unknown client project operation.")
        self._record_audit_event(operation, metadata)

    _MODEL_REQUEST_FIELDS = frozenset({
        "request_id", "instruction_message_id", "configured_model_id", "provider", "mode", "context_digest",
    })

    @staticmethod
    def _notebook_request_reference(request_id: object) -> str | None:
        if type(request_id) is str and re.fullmatch(r"ui-request-[0-9a-f]{32}", request_id):
            return identifier_fingerprint("request", audit_fingerprint(request_id))
        return None

    def record_model_request_event(self, phase: str, metadata: dict[str, object]) -> None:
        """Record one phase of a model request streamed by the Notebook."""
        request_id = metadata.get("request_id") if type(metadata) is dict else None
        request_ref = self._notebook_request_reference(request_id)
        if request_ref is None:
            raise ValueError("A Notebook model request event requires its generated request ID.")
        # Use the existing audit reference for both receipts and rollback ownership.
        with self._request_context(request_ref):
            self._execute_action(
                "record_model_request_event", {"phase": phase, "metadata": metadata.copy()},
                "record", source="user_ui",
            )

    def _persist_model_request_event(
        self, phase: str, metadata: dict[str, str], *, opening: ProjectStore | None = None,
    ) -> None:
        if type(phase) is not str or phase not in MODEL_REQUEST_OBSERVATION_PHASES:
            raise ValueError("Unknown Notebook model request phase.")
        if (
            type(metadata) is not dict
            or any(type(key) is not str or type(value) is not str for key, value in metadata.items())
            or metadata.keys() != self._MODEL_REQUEST_FIELDS
            or metadata["mode"] not in NOTEBOOK_MODEL_REQUEST_MODES
            or not re.fullmatch(r"[0-9a-f]{64}", metadata["context_digest"])
        ):
            raise ValueError("Invalid Notebook model request metadata.")
        request_id = metadata["request_id"]
        request_ref = self._notebook_request_reference(request_id)
        instruction_id = metadata["instruction_message_id"]
        if (
            self._enclosing_action_source() != "user_ui"
            or request_ref is None
            or self._current_request_id != request_ref
            or instruction_id != f"inst-{request_id}"
        ):
            raise PermissionError("A Notebook model request event requires its Notebook request context.")
        db = self._require_trust_db() if opening is None else opening.db
        instruction = db.get_instruction_message(instruction_id)
        if instruction is None or instruction.get("origin") != "notebook":
            raise ValueError("The model request has no matching Notebook instruction.")
        self._record_audit_event(f"model.request.{phase}", metadata)

    def get_audit_events(self, *, name_filter: str | None = None) -> list[AuditEvent]:
        """Return persisted audit events, optionally filtered by event name."""
        if self._audit_log is None:
            return []
        return self._audit_log.read_events(name_filter=name_filter)

    def _redact_audit_metadata(self, data: dict[str, object]) -> dict[str, object]:
        return _audit_metadata.redact_audit_metadata(data)

    @property
    def _current_request_id(self) -> str | None:
        return _current_request_id_var.get()

    @_current_request_id.setter
    def _current_request_id(self, val: str | None) -> None:
        _current_request_id_var.set(val)

    @contextmanager
    def _request_context(self, request_id: str) -> Iterator[None]:
        """Run under ``request_id`` unless a request is already running.

        A nested action keeps its outer request's id, which is how the
        dispatch and the executor tie the records of one request together.
        It is private because an id set by a caller would become the request
        id of every unrelated action run inside it.
        """
        parent_id = _current_request_id_var.get()
        effective_id = parent_id if parent_id is not None else request_id
        token = _current_request_id_var.set(effective_id)
        try:
            yield
        finally:
            _current_request_id_var.reset(token)

    def _withdraw_captured_audit_event_id(self, event_id: str) -> None:
        """Remove an event id that was not written from every active checkpoint."""
        if not self._active_checkpoints:
            return
        with self._active_checkpoints_lock:
            for cp in list(self._active_checkpoints):
                cp.captured_audit_event_ids.discard(event_id)

    def _capture_audit_event_id(self, name: str, metadata: dict[str, object], event_id: str) -> None:
        """Let the active checkpoints that own this event roll it back."""
        if not self._active_checkpoints:
            return
        with self._active_checkpoints_lock:
            if metadata.get("request_id"):
                for cp in list(self._active_checkpoints):
                    if getattr(cp, "_is_active", False) and cp.belongs_to_target(name, metadata):
                        cp.captured_audit_event_ids.add(event_id)
                return
            # An event without a request id belongs to the innermost
            # checkpoint that claims it. Capturing it in every active
            # checkpoint would let one operation's rollback delete
            # provenance owned by a concurrent operation.
            for cp in reversed(self._operation_active_checkpoints()):
                if cp.belongs_to_target(name, metadata):
                    cp.captured_audit_event_ids.add(event_id)
                    return

    def _buffer_audit_event(self, name: str, redacted_metadata: dict[str, object], when: datetime | None) -> None:
        """Hold a redacted event until a project's audit log is open."""
        redacted_metadata["deferred"] = True
        now = when if when is not None else datetime.now(timezone.utc)
        if len(self._buffered_audit_events) >= self._MAX_BUFFERED_AUDIT_EVENTS:
            if self._buffered_audit_events and self._buffered_audit_events[-1][0] == "system.audit_buffer.overflow":
                last_name, last_meta, last_time = self._buffered_audit_events[-1]
                if last_meta is not None:
                    dropped = int(last_meta.get("dropped_count", 1)) + 1
                    last_meta["dropped_count"] = dropped
            else:
                overflow_meta: dict[str, object] = {
                    "deferred": True,
                    "dropped_count": 1,
                    "max_capacity": self._MAX_BUFFERED_AUDIT_EVENTS,
                }
                self._buffered_audit_events.append(("system.audit_buffer.overflow", overflow_meta, now))
            return
        self._buffered_audit_events.append((name, redacted_metadata, now))

    def _record_audit_event(
        self,
        name: str,
        metadata: dict[str, object] | None = None,
        *,
        when: datetime | None = None,
        project_connection: sqlite3.Connection | None = None,
        event_id: str | None = None,
        signed_folder_action: bool = False,
        signed_project_rename: bool = False,
    ) -> None:
        """Write one redacted event to the project store and the audit log.

        Without an open audit log the event is buffered; either way it carries
        the current request id. A store row written through the caller's
        ``project_connection`` is left to the caller's transaction; a row this
        call wrote itself is deleted when the audit log write fails. Every
        failure withdraws the event id from the active checkpoints.
        """
        metadata = dict(metadata) if metadata is not None else {}
        current_request_id = _current_request_id_var.get()
        if current_request_id:
            metadata["request_id"] = current_request_id
        redacted_metadata = self._redact_audit_metadata(metadata)
        if self._audit_log is None:
            self._buffer_audit_event(name, redacted_metadata, when)
            return

        target_event_id = sanitize_audit_event_id(event_id if event_id is not None else metadata.get("event_id"))
        if isinstance(redacted_metadata, dict) and "event_id" in redacted_metadata:
            redacted_metadata["event_id"] = target_event_id
        self._capture_audit_event_id(name, metadata, target_event_id)
        project_db = self._open_trust_db()
        eff_timestamp = when if when is not None else datetime.now(timezone.utc)
        timestamp_str = eff_timestamp.isoformat() if isinstance(eff_timestamp, datetime) else str(eff_timestamp)
        owns_project_row = False
        try:
            if signed_folder_action:
                if project_db is None or project_connection is not None:
                    raise RuntimeError("Signed folder evidence requires an open project store.")
                # This is authoritative signed evidence. A failure in the diagnostic
                # mirror leaves the row published and the caller records compensation.
                timestamp_str = project_db.log_signed_project_folder_action(target_event_id, name, metadata)
                when = datetime.fromisoformat(timestamp_str)
            elif signed_project_rename:
                if project_db is None:
                    raise RuntimeError("Signed project rename evidence requires an open project store.")
                timestamp_str = project_db.log_signed_project_rename_action(target_event_id, name, metadata)
                when = datetime.fromisoformat(timestamp_str)
            elif project_db is not None:
                if project_connection is not None:
                    project_db.insert_audit_event(
                        project_connection,
                        name,
                        redacted_metadata or {},
                        timestamp_str,
                        event_id=target_event_id,
                    )
                else:
                    project_db.log_audit_event(
                        event_id=target_event_id,
                        event_type=name,
                        payload=redacted_metadata or {},
                        timestamp=eff_timestamp,
                    )
                    owns_project_row = True
            self._audit_log.record(name=name, event_id=target_event_id, when=when, metadata=redacted_metadata)
            # Track file-audit event IDs written inside a project
            # transaction so the caller can compensate on commit failure.
            pending = self._pending_commit_file_audit_ids_var.get()
            if pending is not None and project_connection is not None:
                pending.append(target_event_id)
        except Exception as exc:
            self._withdraw_captured_audit_event_id(target_event_id)
            if owns_project_row:
                # Only the audit log write can fail after this call's own row.
                try:
                    project_db.delete_audit_event(target_event_id)
                except Exception as rollback_exc:
                    raise RuntimeError(
                        f"Audit log recording failed ('{exc}') and project DB audit "
                        f"event rollback failed: {rollback_exc}"
                    ) from exc
            raise

    @contextmanager
    def _capture_document_mutation(
        self, event_type: str, *, project_db: TrustStoreDB | None = None,
    ) -> Iterator[dict[str, Any]]:
        if project_db is None:
            project_db = self._open_trust_db()
        capture = getattr(project_db, "capture_document_mutation", None)
        capture_enqueues = getattr(project_db, "capture_indexing_enqueues", None)
        with (
            capture(event_type) if callable(capture) else nullcontext({})
        ) as receipt, (
            capture_enqueues() if event_type == "document.written" and callable(capture_enqueues) else nullcontext([])
        ) as enqueues:
            try:
                yield receipt
            finally:
                event_id = receipt.get("event_id")
                if event_type == "document.written":
                    document_id = receipt.get("document_id")
                    for checkpoint in self._operation_active_checkpoints():
                        if isinstance(event_id, str) and event_id:
                            checkpoint.capture_canonical_indexing_events(event_id)
                        if isinstance(document_id, str):
                            checkpoint.capture_indexing_enqueues(document_id, enqueues)

    def _record_document_observation_event(
        self,
        name: str,
        metadata: dict[str, object],
        *,
        canonical_event_type: str,
        canonical_mutation: dict[str, object] | None = None,
    ) -> None:
        """Record an app document event carrying the storage layer's attribution.

        The store already writes a signed, attributed canonical mutation event.
        These application observations describe the same mutation, so they take
        attribution only from the receipt returned by that exact storage call.
        Missing receipts fail closed instead of searching for a newer mutation
        by document and accidentally binding another concurrent operation.
        """
        observation = dict(metadata)
        canonical_event_id = (
            canonical_mutation.get("event_id")
            if isinstance(canonical_mutation, dict)
            else None
        )
        canonical_type = (
            canonical_mutation.get("event_type")
            if isinstance(canonical_mutation, dict)
            else None
        )
        attribution = (
            canonical_mutation.get("attribution")
            if isinstance(canonical_mutation, dict)
            else None
        )
        if (
            isinstance(canonical_event_id, str)
            and canonical_event_id.strip()
            and canonical_type == canonical_event_type
            and isinstance(attribution, dict)
        ):
            observation.update(attribution)
            observation["canonical_mutation_event_id"] = canonical_event_id
            observation["canonical_mutation_event_type"] = canonical_type
        else:
            observation["attribution_status"] = "attribution_unavailable"
        self._record_audit_event(name, observation)

    def _patch_proposal_manifest(self, patch: PatchProposal) -> dict[str, object]:
        result_document_content = self._patch_result_document_content(patch)
        return _state_manifests.patch_proposal_manifest(
            patch,
            preview_text=self._patch_preview_text(patch),
            result_document_content=result_document_content,
        )

    @staticmethod
    def _resolve_caller_run_id(user_meta: dict[str, object] | None) -> str | None:
        return _audit_metadata.resolve_caller_run_id(user_meta)

    @staticmethod
    def _resolve_intended_target(user_meta: dict[str, object] | None, default_target: str) -> str:
        return _audit_metadata.resolve_intended_target(user_meta, default_target)

    @staticmethod
    def _extract_canonical_source_run_id(
        *,
        default_prefix: str = "run",
        trace_req_id: str | None = None,
        fallback_id: str | None = None,
    ) -> str:
        return _audit_metadata.extract_canonical_source_run_id(
            default_prefix=default_prefix,
            trace_req_id=trace_req_id,
            fallback_id=fallback_id,
        )

    @staticmethod
    def _patch_resolution_untrusted_metadata(metadata: dict[str, object]) -> dict[str, object]:
        """Keep the part of a caller's metadata a patch decision may record."""
        return _audit_metadata.patch_resolution_untrusted_metadata(metadata)

    @staticmethod
    def _workflow_untrusted_metadata(metadata: dict[str, object]) -> dict[str, object]:
        """Keep the part of a caller's metadata a plan, draft or revision may record."""
        return _audit_metadata.workflow_untrusted_metadata(metadata)

    @staticmethod
    def _untrusted_caller_metadata(
        metadata: dict[str, object],
        *,
        policy: Literal["patch_resolution", "workflow"],
    ) -> dict[str, object]:
        return _audit_metadata.untrusted_caller_metadata(metadata, policy=policy)

    @staticmethod
    def _sha256_text(text: str) -> str:
        return _audit_metadata.sha256_text(text)

    def _doc_type_for_item(self, item: ProjectItem) -> str:
        if item.item_type == "session":
            return "memo"
        return self._doc_type_for_path(item.id)

    @classmethod
    def _doc_type_for_path(cls, path: str) -> str:
        """The keyword index's document type for a document label.

        A label in a category folder gets that category's type throughout
        the document lifecycle. Other Markdown labels are memos, and other
        labels are documents.
        """
        category = cls._category_of_label(path)
        if category is not None:
            return cls._category_document_type(category)
        suffix = Path(path).suffix.lower()
        if suffix in {".md", ".markdown", ".rst"}:
            return "memo"
        return "document"

    def _validate_document_lifecycle_inputs(
        self,
        *,
        category: str,
        title: str,
        content: str,
        document_type: str,
    ) -> None:
        if category not in _DOCUMENT_CATEGORY_DIRS:
            raise ValueError(f"unknown document category: {category!r}")
        for name, value in {"title": title, "content": content, "document_type": document_type}.items():
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
            if "\x00" in value:
                raise ValueError(f"{name} cannot contain null bytes")
        if not title.strip():
            raise ValueError("title is required")
        if not document_type.strip():
            raise ValueError("document_type is required")

    def _deduped_category_document_path(
        self, category: str, title: str, *, opening: ProjectStore | None = None,
    ) -> str:
        if category not in _DOCUMENT_CATEGORY_DIRS:
            raise ValueError(f"unknown document category: {category!r}")
        store = self._project_store if opening is None else opening
        if store is None:
            raise RuntimeError("Project store is required")
        folder = _DOCUMENT_CATEGORY_DIRS[category]
        filename = self._safe_document_filename(title, default_stem=self._category_document_type(category))
        candidate = document_label(folder, filename)
        index = 2
        exists = store.exists
        while exists(candidate):
            stem = Path(filename).stem
            suffix = Path(filename).suffix
            candidate = document_label(folder, f"{stem}-{index}{suffix}")
            index += 1
        return candidate

    @staticmethod
    def _safe_document_filename(title: str, *, default_stem: str = "document", allow_extensionless: bool = False) -> str:
        # The client names documents with the same shared function.
        return safe_document_filename(title, default_stem=default_stem, allow_extensionless=allow_extensionless)

    @staticmethod
    def _category_document_type(category: str) -> str:
        return DOCUMENT_CATEGORY_TYPES[category]

    def _index_written_document_text(self, doc_id: str, content: str) -> None:
        """Put a document's newly written text in the keyword index.

        Used by a save and a merge, so both leave the index holding the text
        the store now holds. The id is the document's retrieval id and the
        type is the one its label's category gives.
        """
        if self._retrieval_service is None:
            return
        project_path = self.state.project.current_project_id_or_path if self.state.project else None
        normalized_id = _retrieval_document_id(doc_id, project_path)
        self._index_document_text(
            self._retrieval_service,
            doc_id=normalized_id,
            doc_type=self._doc_type_for_path(normalized_id),
            title_hint=None,
            read_text=lambda: content,
            record_failure=lambda metadata: self._record_audit_event("indexing.failed", metadata),
        )

    def _index_document_item(self, item: ProjectItem, content: str) -> None:
        if self._retrieval_service is None:
            return
        project_path = self.state.project.current_project_id_or_path if self.state.project else None
        doc_id = _retrieval_document_id(item.id, project_path)
        self._index_document_text(
            self._retrieval_service,
            doc_id=doc_id,
            doc_type=self._doc_type_for_item(item),
            title_hint=item.label,
            read_text=lambda: content,
            record_failure=lambda metadata: self._record_audit_event("indexing.failed", metadata),
        )

    @staticmethod
    def _index_document_text(
        retrieval_service: Any,
        *,
        doc_id: str,
        doc_type: str,
        title_hint: str | None,
        read_text: Callable[[], str],
        record_failure: Callable[[dict[str, object]], Any],
    ) -> None:
        """Put one document's text in the keyword index, or record why not.

        A ValueError from reading the text or from the index is recorded as
        indexing.failed with a content-free fingerprint of the error; the
        document is left out of the index and the caller goes on.
        """
        try:
            retrieval_service.add_or_update_document(
                doc_id=doc_id,
                doc_type=doc_type,
                title_hint=title_hint,
                text=read_text(),
            )
        except ValueError as e:
            record_failure({
                "doc_id": doc_id,
                "error": str(e),
                "error_type": type(e).__name__,
                "error_fingerprint": _short_text_fingerprint(str(e)),
            })

    def _mark_retrieval_document_lifecycle(
        self, document_id: str, lifecycle_status: str
    ) -> None:
        """Synchronize canonical storage lifecycle with an existing index row.

        A document whose indexing previously failed has no retrieval state to
        retire, so an unknown ID is a no-op.  Every other failure propagates
        into the surrounding mutation checkpoint, which restores storage and
        retrieval together.
        """

        if self._retrieval_service is None:
            return
        marker = getattr(
            self._retrieval_service, "mark_document_lifecycle", None
        )
        if not callable(marker):
            return
        project_path = (
            self.state.project.current_project_id_or_path
            if self.state.project
            else None
        )
        normalized_id = _retrieval_document_id(document_id, project_path)
        try:
            marker(normalized_id, lifecycle_status)
        except KeyError:
            return
