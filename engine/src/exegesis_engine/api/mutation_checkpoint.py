"""The checkpoint a mutating action takes, and the rollback that undoes it.

A handler takes a ``_MutationCheckpoint`` before it changes a project. The
checkpoint snapshots the rows, files and audit records the action may touch,
works out which later changes belong to the action, and puts back everything
else the action changed when the action fails. ``_BasketCheckpoint`` and
``_DeleteDocumentCheckpoint`` widen the snapshot for the basket and delete
actions. ``CheckpointRelayMixin`` is the service's side: the writes inside an
action report to the action's checkpoints through it, and it keeps the ledger
of what each request durably published.

The service names these classes only where it registers handlers, builds
checkpoints and inherits the relays, and this module names the service only in annotations, so the
checkpoint can be read and imported without the service.
"""
from __future__ import annotations

import copy
import contextvars
import dataclasses
import functools
import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Literal

from exegesis_engine.audit.event_log import (
    _audit_value_fingerprint,
    _patch_id_audit_spellings as _patch_id_audit_spellings,
)
from exegesis_engine.audit.redaction import (
    PRODUCTION_EXECUTABLE_ACTION_IDS as _PRODUCTION_EXECUTABLE_ACTION_IDS,
    sanitize_audit_event_id,
)
from exegesis_engine.storage.a2ui_candidates import (
    _delete_checkpoint_a2ui_candidate,
    _restore_checkpoint_a2ui_candidate_updates,
    _snapshot_checkpoint_a2ui_candidate_ids,
)
from exegesis_engine.storage.project_store import ProjectStore
from exegesis_engine.storage.sqlite_store import (
    CheckpointRelabelPublication,
    CheckpointSavePublication,
    CheckpointStoreSchema,
    CheckpointTable,
    CheckpointTrashBasis,
    CheckpointTrashPublication,
    IndexingEnqueueReceipt,
    TrustStoreDB,
    _BasketRollbackSnapshot,
    _CHECKPOINT_BASKET_LIFECYCLE,
    _CHECKPOINT_DOCUMENT_BLOCKS,
    _CHECKPOINT_DOCUMENTS,
    _CHECKPOINT_INDEXING_QUEUE,
    _CHECKPOINT_LABEL_HISTORY,
    _CHECKPOINT_SEGMENT_ANCHORS,
    _CHECKPOINT_SEGMENT_LINEAGE,
    _CheckpointRowTable,
    _ImportReplacementBinding,
    _checkpoint_basket_needs_restore,
    _checkpoint_has_active_label,
    _checkpoint_instruction_has_surviving_reference,
    _checkpoint_model_run_has_surviving_proposal,
    _checkpoint_proposal_expected_row,
    _checkpoint_restore_savepoint,
    _checkpoint_row_columns,
    _delete_checkpoint_a2ui_reconciliations,
    _delete_checkpoint_audit_provenance_row,
    _delete_checkpoint_basket_lifecycle_events,
    _delete_checkpoint_document_root,
    _delete_checkpoint_document_version,
    _delete_checkpoint_indexing_queue_event,
    _delete_checkpoint_instruction_message,
    _delete_checkpoint_instruction_request_bindings,
    _delete_checkpoint_model_run,
    _delete_checkpoint_orphaned_indexing_job,
    _delete_checkpoint_proposal,
    _delete_checkpoint_provisional_create_audit_rows,
    _delete_checkpoint_provisional_restore_audit_rows,
    _delete_checkpoint_relabel_observation_rows,
    _delete_checkpoint_save_observation_rows,
    _delete_checkpoint_segment_lineage_version,
    _delete_checkpoint_trash_response_rows,
    _indexing_queue_event_id,
    _read_checkpoint_active_save_binding,
    _read_checkpoint_a2ui_reconciliation_keys,
    _read_checkpoint_audit_event_ids_at_rollback,
    _read_checkpoint_audit_provenance_rowid_fence,
    _read_checkpoint_audit_provenance_rows,
    _read_checkpoint_basket_lifecycle_event_rows,
    _read_checkpoint_basket_lifecycle_rows,
    _read_checkpoint_completed_response_ids,
    _read_checkpoint_create_publication,
    _read_checkpoint_document_ids_for_label,
    _read_checkpoint_document_version_ids,
    _read_checkpoint_provisional_create_audit_rows,
    _read_checkpoint_segment_lineage_version_ids,
    _restore_checkpoint_audit_provenance_rows,
    _restore_checkpoint_basket,
    _restore_checkpoint_basket_lifecycle_rows,
    _restore_checkpoint_document_projection,
    _restore_checkpoint_document_root,
    _restore_checkpoint_indexing_queue_rows,
    _restore_checkpoint_model_run_output,
    _restore_checkpoint_proposal_decision,
    _restore_checkpoint_trash_label,
    _snapshot_checkpoint_audit_provenance_rows,
    _snapshot_checkpoint_basket,
    _snapshot_checkpoint_document_projection,
    _snapshot_checkpoint_document_roots,
    _snapshot_checkpoint_indexing_queue_event_rows,
    _snapshot_checkpoint_indexing_queue_rows,
    _snapshot_checkpoint_instruction_message_ids,
    _snapshot_checkpoint_model_run_ids,
    _snapshot_checkpoint_pending_proposal_decisions,
    _snapshot_checkpoint_proposal_ids,
    select_checkpoint_document_row,
    read_checkpoint_store_schema,
    read_checkpoint_trash_basis,
)
from exegesis_engine.workflow.executor.executor import AppActionExecutor, current_executor_depth
from exegesis_engine.workflow.metadata_keys import (
    DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY as _DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY,
)

if TYPE_CHECKING:
    from exegesis_engine.api.app_service import ExegesisAppService
    from exegesis_engine.api.durable_basket import _PromotionBasketBasis
    from exegesis_engine.api.patch_results import PatchResolution
    from exegesis_engine.retrieval.cache_storage import CheckpointRetrievalState
    from exegesis_engine.state.models import DocumentState, ProjectItem
    from exegesis_engine.workflow.executor.executor import AppActionRequest


# Module-wide, unlike the per-service variables set in
# ExegesisAppService.__init__: services and their checkpoints read this one
# variable, and each request id is unique.
_current_request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("_current_request_id_var", default=None)


class MutationRollbackError(RuntimeError):
    """A mutation failed and putting back the state it changed failed too.

    The handlers report this as a rollback failure by its type. A message that
    merely contains the same words is an ordinary failure.
    """

    def __init__(self, rollback_error: BaseException) -> None:
        super().__init__(f"Mutation rollback failed: {rollback_error}")


# The records a decision writes about itself when the decision is to reject.
_REJECTION_DECISION_AUDIT_EVENTS = frozenset(
    {
        "patch.rejected",
        "workflow.reject_patch",
        "workflow.resolve_patch",
        "proposal.rejected",
        "a2ui_promotion_rejected",
        "engine_patch_rejected",
    }
)
# The records of a failure, a refusal or a suppressed write. A rollback keeps
# them: they report what went wrong with the operation it undoes. A name is
# listed here, never inferred from how it is spelled, so a new decision event
# is not kept as a failure and a new failure event must be added here. The
# executor's own failure records are the names it gives each action.
_FAILURE_AUDIT_EVENTS = frozenset(
    {
        "a2ui_surface_action_lifecycle_failed",
        "a2ui_surface_action_reconciliation_failed",
        "a2ui_surface_action_reconciliation_retry_failed",
        "docindex_build_failed",
        "engine_run_failed",
        "engine_run_flow_failure_recording_failed",
        "engine_run_flow_finalize_failed",
        "excerpt_lookup_rejected",
        "indexing.failed",
        "model.request.failed",
        "patch.apply_failed",
        "patch.reject_failed",
        "retrieval.basket_context_failed",
        "retrieval.durable_basket_membership_write_suppressed",
        "retrieval.promotion_captured_version_rejected",
    }
    | {AppActionExecutor._action_failure_event_name(action_id) for action_id in _PRODUCTION_EXECUTABLE_ACTION_IDS}
    | {AppActionExecutor._action_rollback_failure_event_name(action_id) for action_id in _PRODUCTION_EXECUTABLE_ACTION_IDS}
)
# Records a rollback keeps: that a model was called stays true when the action
# that called it fails afterwards and its own rows are removed.
_ROLLBACK_KEPT_AUDIT_EVENTS = frozenset({"model.dispatch_recorded"})


def _is_failure_audit_event(name: str, metadata: dict[str, Any] | None) -> bool:
    if not isinstance(name, str):
        return False
    # In a decision's own record "rejected" is what the reviewer decided, not
    # a refusal. Such a record is rolled back with the decision, as the record
    # of an acceptance is; kept, it says a pending proposal was rejected.
    decision_record = name in _REJECTION_DECISION_AUDIT_EVENTS
    refusals = ("failed", "suppressed") if decision_record else ("failed", "rejected", "suppressed")
    if name in _FAILURE_AUDIT_EVENTS:
        return True
    if metadata and isinstance(metadata, dict):
        if metadata.get("status") in refusals:
            return True
        if metadata.get("terminal_outcome") in ("not_applied", "rollback_failed", *refusals):
            return True
        if metadata.get("outcome") in refusals:
            return True
    return False



def _is_redacted_spelling_of(stored: Any, value: str) -> bool:
    """True when a stored audit value is the redaction envelope of ``value``."""
    if not isinstance(stored, dict) or "value_fingerprint" not in stored:
        return False
    value_fp = _audit_value_fingerprint(value)
    return value_fp is not None and stored.get("value_fingerprint") == value_fp


def _session_value_matches(value: str, session_id: str) -> bool:
    # A stored session path may be absolute; it names this session only when
    # the id is its whole tail, not when another name merely ends the same way.
    return value == session_id or value.endswith("/" + session_id.lstrip("/"))


def _payload_matches_target(
    val: Any,
    doc_id: str | None = None,
    patch_id: str | None = None,
    session_id: str | None = None,
    depth: int = 0,
) -> bool:
    if depth > 4 or not val:
        return False
    if hasattr(val, "__dict__"):
        try:
            val = vars(val)
        except Exception:
            pass
    if isinstance(val, str):
        # Only an encoded object or list can hold a target.
        if not val.lstrip().startswith(("{", "[")):
            return False
        try:
            val = json.loads(val)
        except Exception:
            return False
    if isinstance(val, dict):
        if doc_id:
            for key in ("document_id", "doc_id", "target_document_id", "source_document_id", "old_doc_id", "new_doc_id", "path"):
                v = val.get(key)
                if isinstance(v, str) and v == doc_id:
                    return True
                if _is_redacted_spelling_of(v, doc_id):
                    return True
        if patch_id:
            for key in ("patch_id", "id", "candidate_id"):
                v = val.get(key)
                if isinstance(v, str) and v == patch_id:
                    return True
                if _is_redacted_spelling_of(v, patch_id):
                    return True
        if session_id:
            for key in ("session_id", "session_path"):
                v = val.get(key)
                if isinstance(v, str) and _session_value_matches(v, session_id):
                    return True
                if _is_redacted_spelling_of(v, session_id):
                    return True
        for sub_val in val.values():
            if _payload_matches_target(
                sub_val,
                doc_id=doc_id,
                patch_id=patch_id,
                session_id=session_id,
                depth=depth + 1,
            ):
                return True
    elif isinstance(val, list):
        for item in val:
            if _payload_matches_target(
                item,
                doc_id=doc_id,
                patch_id=patch_id,
                session_id=session_id,
                depth=depth + 1,
            ):
                return True
    return False


def _row_id_is_target(row_id: Any, *target_ids: str | None) -> bool:
    """True when a row's own id is one of the target ids, exactly.

    A row id that merely starts with a target id is another object's row, such
    as the document ``memos/a.md:2`` for the target ``memos/a.md``.  No owned
    row is found by a prefix: the store names a document's standard basket row
    by the document id itself, while a promotion (a ``retrieval:`` id) and an
    indexing job (a ``rag-document-`` id) name their document in their payload.
    """
    return isinstance(row_id, str) and any(target and row_id == target for target in target_ids)


def _indexing_job_belongs_to_target(
    job_id: str,
    payload_val: Any,
    doc_id: str | None,
    session_id: str | None = None,
) -> bool:
    if _row_id_is_target(job_id, doc_id, session_id):
        return True
    return _payload_matches_target(payload_val, doc_id=doc_id, session_id=session_id)


def _basket_item_belongs_to_target(
    basket_item_id: str,
    metadata_val: Any,
    doc_id: str | None,
    patch_id: str | None,
    session_id: str | None = None,
) -> bool:
    if _row_id_is_target(basket_item_id, doc_id, patch_id, session_id):
        return True
    return _payload_matches_target(metadata_val, doc_id=doc_id, patch_id=patch_id, session_id=session_id)


def _spelled_verbatim_in_json(text: str) -> bool:
    """True when a JSON encoder writes ``text`` as itself at any nesting depth.

    The store encodes these payloads with ``json.dumps``, which escapes only a
    quote, a backslash and characters outside printable ASCII. Text made of
    other characters therefore appears unchanged in an encoded payload, and in
    a JSON string encoded inside it.
    """
    return bool(text) and all(" " <= ch <= "~" and ch not in '"\\' for ch in text)


def _ownership_spellings(doc_ids: list[str], patch_id: str | None, session_id: str | None) -> list[str] | None:
    """Text one of which every payload the ownership match accepts contains.

    A payload names a target by the target itself or by the value fingerprint
    of its redaction envelope, and a session path may be absolute, so it holds
    the session id without its leading slashes. None when a target could be
    spelled in a payload some other way: the caller then reads every row.
    """
    spellings: list[str] = []
    named = [(did, did) for did in doc_ids if did]
    if patch_id:
        named.append((patch_id, patch_id))
    if session_id:
        named.append((session_id, session_id.lstrip("/")))
    for value, spelling in named:
        if not _spelled_verbatim_in_json(spelling):
            return None
        spellings.append(spelling)
        value_fp = _audit_value_fingerprint(value)
        if value_fp is not None:
            spellings.append(value_fp)
    return list(dict.fromkeys(spellings))


# The tables whose rows belong to one document, in snapshot order.
_DOCUMENT_ROW_TABLES = (
    _CHECKPOINT_DOCUMENT_BLOCKS,
    _CHECKPOINT_SEGMENT_ANCHORS,
    _CHECKPOINT_SEGMENT_LINEAGE,
    _CHECKPOINT_LABEL_HISTORY,
)
# Every table a checkpoint snapshots whole, in the order the snapshot reads them.
_ROW_TABLES = (
    _CHECKPOINT_DOCUMENTS, *_DOCUMENT_ROW_TABLES, _CHECKPOINT_INDEXING_QUEUE, _CHECKPOINT_BASKET_LIFECYCLE,
)


def _read_connection(db: Any) -> Any:
    """A read-only connection to the trust store where it offers one.

    Every write connection republishes the encrypted store when it closes; a
    read needs none of that. Nested in an active write transaction, the
    read-only connection joins it, so it still sees that transaction's rows.
    """
    connect_readonly = getattr(db, "_connect_readonly", None)
    return connect_readonly() if callable(connect_readonly) else db._connect()


@contextmanager
def _checkpoint_store_connection(
    db: Any, *, mode: Literal["read_only", "read_preferred", "write"],
) -> Iterator[sqlite3.Connection]:
    """Borrow the store image, retaining the standalone connection contract."""
    connect_readonly: Any = getattr(db, "_connect_readonly", None) if mode != "write" else None
    if mode == "read_only" and connect_readonly is None:
        raise AttributeError("Project DB has no connection accessor (_connect_readonly)")
    readonly = mode == "read_only" or (mode == "read_preferred" and callable(connect_readonly))
    if isinstance(db, TrustStoreDB):
        with db.store_transaction(readonly=readonly) as transaction:
            yield transaction.conn
        return
    connect = connect_readonly if readonly else db._connect
    with connect() as conn:
        yield conn

# The session document a snapshot is written to, and the session an
# instruction or model request is filed under, when the caller names none.
_DEFAULT_SESSION_ID = "sessions/current-session.md"


def _retrieval_document_id(document_id: Any, project_root: Any) -> Any:
    """The id under which a document's text is kept in the keyword index.

    A document's id is its label in the store, and a label is not a file: it
    is used as it is. Resolved through the filesystem, a label was read
    against the working directory, where a link named after a category folder
    gave a transcript the id of a memo, and its excerpts passed for a memo's.
    Only an absolute path inside the project root is made relative, and that
    path is never resolved either.
    """
    if not isinstance(document_id, str) or not project_root:
        return document_id
    candidate = Path(document_id)
    if not candidate.is_absolute():
        return document_id
    relative = _path_relative_to_project_root(candidate, project_root)
    if relative is None or ".." in relative.parts:
        return document_id
    return str(relative)


def _path_relative_to_project_root(candidate: Path, project_root: Any) -> Path | None:
    """The part of an absolute path below the project root, or None outside it.

    The comparison is lexical: the candidate is never resolved, so a link is
    not followed to the name it points at. Only the root is also tried
    resolved, to absorb platform aliases such as macOS ``/var`` ->
    ``/private/var``. A ``..`` segment is kept in the answer for the caller
    to judge.
    """
    root = Path(project_root)
    for base in (root, root.resolve()):
        try:
            return candidate.relative_to(base)
        except ValueError:
            continue
    return None


@dataclass
class _RollbackScope:
    """What one checkpoint rollback may remove, and what its steps found.

    Worked out before the rollback touches anything, then shared by its steps:
    the trust-store tables fill in the audit rows they decoded and the objects
    they kept, and the audit-log step reads both.
    """

    all_captured_ids: set[str]
    to_delete: set[str]
    rollback_db_event_ids: set[str] | None
    # Audit events and objects that other live checkpoints still claim.
    other_active_ids: set[str] = dataclasses.field(default_factory=set)
    other_active_prop_ids: set[str] = dataclasses.field(default_factory=set)
    other_active_run_ids: set[str] = dataclasses.field(default_factory=set)
    other_active_inst_ids: set[str] = dataclasses.field(default_factory=set)
    other_active_cand_ids: set[str] = dataclasses.field(default_factory=set)
    other_active_version_ids: set[str] = dataclasses.field(default_factory=set)
    other_active_indexing_event_ids: set[str] = dataclasses.field(default_factory=set)
    # Created objects kept because a surviving row still refers to them.
    preserved_model_run_ids: set[str] = dataclasses.field(default_factory=set)
    preserved_instruction_message_ids: set[str] = dataclasses.field(default_factory=set)
    # Audit rows that predate the operation, and the newer ones decoded.
    predating_audit_ids: set[str] = dataclasses.field(default_factory=set)
    decoded_audit_events: list[tuple[str, str, dict[str, Any]]] = dataclasses.field(default_factory=list)
    audit_events_by_proposal_id: dict[str, list[tuple[str, dict[str, Any]]]] = dataclasses.field(default_factory=dict)
    audit_events_by_model_run_id: dict[str, list[tuple[str, dict[str, Any]]]] = dataclasses.field(default_factory=dict)
    audit_events_by_instruction_id: dict[str, list[tuple[str, dict[str, Any]]]] = dataclasses.field(default_factory=dict)
    # Every failure, the trust-store tables' own, and the trust store's outer one.
    errors: list[Exception] = dataclasses.field(default_factory=list)
    store_errors: list[Exception] = dataclasses.field(default_factory=list)
    store_error: Exception | None = None


# The publication ledger prunes itself once it holds more entries than this,
# and afterwards once it has doubled since the last prune.
_PUBLICATION_PRUNE_MINIMUM = 64


def _hold_publication_floor(service: ExegesisAppService, checkpoint: Any) -> None:
    """Set the ledger sequence ``checkpoint`` compares against, and hold it.

    The read, the hold and every record take the same checkpoints lock, so no
    publication is recorded and pruned between this checkpoint's read and its
    hold. The hold lasts as long as the checkpoint object, not only while it is
    active: a released checkpoint can still be rolled back, and that rollback
    must see every publication recorded after its snapshot.
    """
    with service._active_checkpoints_lock:
        checkpoint.publication_seq_at_snapshot = service._publication_seq
        service._publication_floor_holders.add(checkpoint)


class _MutationCheckpoint:
    def belongs_to_target(self, name: str, metadata: dict[str, Any] | Any) -> bool:
        """Return True if audit event metadata matches this checkpoint's active mutation target."""
        if name in _ROLLBACK_KEPT_AUDIT_EVENTS:
            return False
        if _is_failure_audit_event(name, metadata if isinstance(metadata, dict) else None):
            return False
        if not metadata or not isinstance(metadata, dict):
            return False
        req_matched = False
        if self.request_id:
            stored_req = metadata.get("request_id")
            if stored_req is not None:
                if stored_req not in (self.request_id, "[REDACTED]"):
                    if not _is_redacted_spelling_of(stored_req, self.request_id):
                        return False
                req_matched = True
        inst_id = metadata.get("instruction_message_id")
        if inst_id and inst_id in self.created_instruction_message_ids:
            return True
        m_run_id = metadata.get("model_run_id") or metadata.get("source_run_id")
        if m_run_id and m_run_id in self.created_model_run_ids:
            return True
        prop_id = metadata.get("proposal_id") or metadata.get("patch_id")
        if prop_id and prop_id in self.created_proposal_ids:
            return True
        if self.doc_id or self.patch_id or self.session_id:
            event_doc = metadata.get("doc_id") or metadata.get("document_id") or metadata.get("target_document_id") or metadata.get("source_document_id")
            if isinstance(event_doc, str) and self.doc_id and event_doc != self.doc_id and event_doc not in self.doc_ids:
                return False
            if isinstance(event_doc, dict) and "value_fingerprint" in event_doc and self.doc_id:
                target_fps = {_audit_value_fingerprint(did) for did in (self.doc_id, *self.doc_ids)}
                # A target that cannot be fingerprinted leaves the check to the
                # payload match below, as an unencodable id always has.
                if None not in target_fps and event_doc.get("value_fingerprint") not in target_fps:
                    return False
            return _payload_matches_target(
                metadata,
                doc_id=self.doc_id,
                patch_id=self.patch_id,
                session_id=self.session_id,
            )
        if self.request_id:
            return req_matched
        return False

    def __init__(
        self,
        service: ExegesisAppService,
        doc_id: str | None = None,
        patch_id: str | None = None,
        session_id: str | None = None,
        trash_id: str | None = None,
        new_doc_id: str | None = None,
        extra_doc_ids: list[str] | None = None,
        request_id: str | None = None,
        *,
        opening: ProjectStore | None = None,
    ) -> None:
        self.service = service
        self._bound_checkpoint_opening = opening
        _hold_publication_floor(service, self)
        self.doc_id = doc_id
        self.patch_id = patch_id
        self.session_id = session_id
        self.trash_id = trash_id
        self.new_doc_id = new_doc_id
        self.request_id = request_id or _current_request_id_var.get()

        self.doc_ids: list[str] = []
        self._is_active = False
        self.captured_audit_event_ids: set[str] = set()
        self.modified_audit_event_ids: set[str] = set()
        self.created_a2ui_candidate_ids: set[str] = set()
        self.candidate_usage_updates: dict[
            str, tuple[tuple[str | None, str | None], tuple[str | None, str | None]]
        ] = {}
        self.candidate_promotion_reviews: dict[str, tuple[tuple[str, str], tuple[str, str]]] = {}
        self.created_instruction_message_ids: set[str] = set()
        self.pre_db_instruction_message_ids: set[str] = set()
        self.created_model_run_ids: set[str] = set()
        self.pre_db_model_run_ids: set[str] = set()
        self.mutated_model_run_outputs: dict[
            str, tuple[tuple[str | None, str | None], tuple[str | None, str | None]]
        ] = {}
        self.created_proposal_ids: set[str] = set()
        self.pre_db_proposal_ids: set[str] = set()
        # The decision columns of each proposal pending at the snapshot.
        self.pre_db_proposal_decisions: dict[str, tuple[Any, ...]] = {}
        self.mutated_proposal_ids: set[str] = set()
        self.mutated_proposal_rows: dict[str, tuple[Any, ...]] = {}
        self.created_document_version_ids: set[str] = set()
        self.deferred_resolution_versions: list[tuple[PatchResolution, str]] = []
        self.created_indexing_event_ids: set[str] = set()
        self.created_indexing_jobs: dict[str, IndexingEnqueueReceipt] = {}
        # Filled only by the delete checkpoint's snapshot.
        self._delete_editor: Any = None
        self._delete_trash_label: tuple[str, tuple[Any] | None] | None = None
        self._snapshot_project_connection: sqlite3.Connection | None = None
        # Set by the trust-store restore step of a rollback.
        self._step3_succeeded = True

        self._stack_token = None
        stack_var = service._active_checkpoint_stack_var
        try:
            curr_stack = stack_var.get()
            self._stack_token = stack_var.set(curr_stack + (self,))
        except Exception:
            pass

        try:
            self._take_snapshot(
                service,
                doc_id,
                patch_id,
                session_id,
                trash_id=trash_id,
                new_doc_id=new_doc_id,
                extra_doc_ids=extra_doc_ids,
            )
            self._is_active = True
            with service._active_checkpoints_lock:
                service._active_checkpoints = [cp for cp in service._active_checkpoints if cp._is_active]
                service._active_checkpoints.append(self)
        except Exception:
            self._deactivate()
            raise

    def _holds_foreign_publication(
        self,
        kind: str,
        key: str,
        curr_value: Any = None,
        *,
        require_value_match: bool = True,
    ) -> bool:
        """Return True when this state is another request's committed write.

        The restore steps that ask leave such state untouched: a document's row,
        with its blocks, anchors, segment lineage, lineage versions and label
        history, and its versions. These are the only kinds the service records
        (``document_row`` and ``document_version``). Everything else the
        checkpoint snapshotted, the indexing queue and the basket lifecycle
        among it, is restored to the snapshot; state it did not snapshot, such
        as the store's own event records, is not.
        """
        publications = self.service._durable_publications
        if not publications:
            return False
        published = publications.get((kind, key))
        if published is None:
            return False
        seq, published_request_id, published_value = published
        if seq <= self.publication_seq_at_snapshot:
            return False
        # A write recorded under this checkpoint's request is its own. So is a
        # write recorded outside any request when the checkpoint has none: no
        # request names it as another's, and keeping it would leave the row
        # beside the lineage and history this rollback restores.
        if published_request_id == self.request_id:
            return False
        if not require_value_match:
            return True
        if curr_value is None or published_value is None:
            return False
        if isinstance(published_value, tuple):
            return isinstance(curr_value, (tuple, list)) and tuple(curr_value) == published_value
        return curr_value == published_value

    def _version_is_foreign_publication(self, version_id: str) -> bool:
        return self._holds_foreign_publication(
            "document_version", str(version_id), require_value_match=False
        )

    def _document_row_holds_foreign_publication(self, doc_id: str, curr_row: Any) -> bool:
        return self._holds_foreign_publication(
            "document_row",
            str(doc_id),
            tuple(curr_row) if curr_row is not None else None,
        )

    def _document_holds_foreign_publication(self, conn: sqlite3.Connection, doc_id: str) -> bool:
        """Return True when the document's current row is another request's write.

        The document's blocks, anchors, segment lineage and label history are
        then that request's too, and survive this rollback with the row.
        """
        curr_row = select_checkpoint_document_row(conn, doc_id)
        return self._document_row_holds_foreign_publication(doc_id, curr_row)



    def register_created_document_version(self, version_id: str) -> None:
        if version_id:
            self.created_document_version_ids.add(str(version_id))

    def register_created_candidate(self, candidate_id: str) -> None:
        """Record a candidate ID created during this checkpoint's lifetime.

        Only candidates tracked here will be removed on rollback, preventing
        an unrelated concurrent operation's candidates from being deleted.
        """
        if candidate_id:
            self.created_a2ui_candidate_ids.add(candidate_id)

    def register_candidate_usage_update(
        self, candidate_id: str, prior: tuple[str | None, str | None], updated: tuple[str | None, str | None]
    ) -> None:
        if candidate_id in self.candidate_usage_updates:
            prior, _ = self.candidate_usage_updates[candidate_id]
        self.candidate_usage_updates[candidate_id] = (prior, updated)

    def register_candidate_promotion_review(
        self, candidate_id: str, prior: tuple[str, str], updated: tuple[str, str]
    ) -> None:
        self.candidate_promotion_reviews[candidate_id] = (prior, updated)

    def register_created_instruction(self, instruction_message_id: str) -> None:
        """Record an instruction message ID created during this checkpoint's lifetime.

        Only instructions tracked here will be removed on rollback, preventing
        an unrelated concurrent operation's instructions from being deleted.
        """
        if instruction_message_id:
            self.created_instruction_message_ids.add(instruction_message_id)

    def register_created_model_run(self, model_run_id: str) -> None:
        """Record a model run ID created during this checkpoint's lifetime.

        Only model runs tracked here will be removed on rollback, preventing
        an unrelated concurrent operation's model runs from being deleted.
        """
        if model_run_id:
            self.created_model_run_ids.add(model_run_id)

    def register_created_proposal(self, proposal_id: str) -> None:
        """Record a proposal ID created during this checkpoint's lifetime.

        Only proposals tracked here will be removed on rollback, preventing
        an unrelated concurrent operation's proposals from being deleted.
        """
        if proposal_id:
            self.created_proposal_ids.add(proposal_id)

    def register_model_run_output(self, before: dict[str, Any], after: dict[str, Any]) -> None:
        """Keep the prior and written output of an existing run for scoped rollback."""
        run_id = after["model_run_id"]
        if run_id not in self.pre_db_model_run_ids:
            return
        previous = (before["output_hash"], before["output_text"])
        written = (after["output_hash"], after["output_text"])
        if previous != written:
            prior_mutation = self.mutated_model_run_outputs.get(run_id)
            self.mutated_model_run_outputs[run_id] = (prior_mutation[0] if prior_mutation else previous, written)

    def register_mutated_proposal(
        self,
        proposal_id: str,
        expected_record: dict[str, Any] | None = None,
    ) -> None:
        """Record a proposal ID mutated during this checkpoint's lifetime.

        Rollback restores the pre-mutation row only when the durable row still
        matches ``expected_record``.  A registration without an owned durable
        state is deliberately non-restorable: persistence may have failed and
        another request may subsequently decide the proposal.
        """
        if not proposal_id:
            return
        proposal_id = str(proposal_id)
        self.mutated_proposal_ids.add(proposal_id)
        expected_row = _checkpoint_proposal_expected_row(proposal_id, expected_record)
        if expected_row is not None:
            self.mutated_proposal_rows[proposal_id] = expected_row

    def _take_snapshot(
        self,
        service: ExegesisAppService,
        doc_id: str | None,
        patch_id: str | None,
        session_id: str | None,
        trash_id: str | None = None,
        new_doc_id: str | None = None,
        extra_doc_ids: list[str] | None = None,
    ) -> None:
        """Snapshot everything a rollback may have to put back.

        The ids the snapshot follows are worked out first. Each step after that
        has its counterpart in the rollback: the service's in-memory state
        (``_restore_service_state``), the trust-store tables
        (``_restore_trust_store``), the audit log (``_restore_audit_log``) and
        the retrieval index (``_restore_retrieval_index``).
        """
        self._snapshot_service_state(service)
        self._resolve_snapshot_targets(service, doc_id, patch_id, session_id, trash_id, new_doc_id, extra_doc_ids)
        self._snapshot_trust_store(service, patch_id, session_id)
        self._snapshot_audit_log(service, session_id)
        self._snapshot_retrieval_index(service)

    def _snapshot_service_state(self, service: ExegesisAppService) -> None:
        """Copy the service's in-memory document, workflow and patch state."""
        self.orig_doc_content = service.state.document.current_document_content
        self.orig_dirty = service.state.document.dirty
        self.orig_dirty_author = service.state.document.dirty_author
        self.orig_dirty_hand_authors = list(service.state.document.dirty_hand_authors)
        self.orig_last_saved_version_id = service.state.document.last_saved_version_id
        self.orig_pending_patches = dict(service._pending_patches)
        self.orig_resolved_patches = dict(service._resolved_patches)
        self.orig_last_resolved = service.state.workflow.last_resolved_patch_id
        self.orig_last_resolution = service.state.workflow.last_patch_resolution
        self.orig_selection = service.state.document.current_selection
        self.orig_workflow_cards = list(service.state.workflow.cards)
        self.orig_focused_card_id = service.state.workflow.focused_card_id
        self.orig_last_action_status = service.state.workflow.last_action_status
        self.orig_last_plan_card_id = service.state.workflow.last_plan_card_id
        self.orig_last_previewed_patch_id = service.state.workflow.last_previewed_patch_id
        self.orig_last_patch_preview = (
            dict(service.state.workflow.last_patch_preview)
            if service.state.workflow.last_patch_preview is not None
            else None
        )
        self.orig_compacted_context_summary = service.state.workflow.compacted_context_summary
        self.orig_last_validated_card = service._last_validated_card

        # Workflow execution history and records
        self.orig_command_history = list(service.state.workflow.command_history)
        self.orig_action_records = list(service.state.workflow.action_records)
        self.orig_compacted_action_records = list(service.state.workflow.compacted_action_records)
        self.orig_compacted_action_count = service.state.workflow.compacted_action_count
        self.orig_sessions = list(service.state.project.sessions)
        self.orig_project_items = list(service.state.project.project_items)
        self.orig_last_workflow_provenance = dict(service._last_workflow_provenance)
        self.orig_last_version_link = dict(service._last_version_link)
        self.orig_last_post_commit_integrity = dict(service._last_post_commit_integrity)
        self.orig_unpersisted_applied_patches = list(service._unpersisted_applied_patches)
        self.orig_pending_document_mutation_metadata = copy.deepcopy(service._pending_document_mutation_metadata)

    def _resolve_snapshot_targets(
        self,
        service: ExegesisAppService,
        doc_id: str | None,
        patch_id: str | None,
        session_id: str | None,
        trash_id: str | None,
        new_doc_id: str | None,
        extra_doc_ids: list[str] | None,
    ) -> None:
        """Work out the document ids and patch ids the rest of the snapshot follows.

        The trust-store step adds the row id of each document the caller names
        by a label that is not its row id.
        """
        self.doc_ids: list[str] = []
        if doc_id:
            self.doc_ids.append(doc_id)
        if new_doc_id and new_doc_id not in self.doc_ids:
            self.doc_ids.append(new_doc_id)
        # A session id is the label the snapshot is written under, used as it
        # is: it is never resolved through the filesystem.
        if session_id and session_id not in self.doc_ids:
            self.doc_ids.append(session_id)
        if extra_doc_ids:
            for ed in extra_doc_ids:
                if ed and ed not in self.doc_ids:
                    self.doc_ids.append(ed)

        target_trash_id = trash_id or (doc_id if doc_id and doc_id.startswith(".trash/documents/") else None)
        self.canonical_original_id: str | None = None
        trash_store = service._project_store if self._bound_checkpoint_opening is None else self._bound_checkpoint_opening
        if target_trash_id and trash_store is not None:
            try:
                _, _, metadata = trash_store.read_trash_document(target_trash_id)
                self.canonical_original_id = metadata.get("original_id")
                for identity in (metadata.get("internal_id"), self.canonical_original_id):
                    if identity and identity not in self.doc_ids:
                        self.doc_ids.append(identity)
            except (FileNotFoundError, KeyError, ValueError):
                pass

        self.target_patch_ids = set()
        if patch_id:
            self.target_patch_ids.add(patch_id)
        if service._unpersisted_applied_patches:
            for p_tuple in service._unpersisted_applied_patches:
                p_obj = p_tuple[0] if isinstance(p_tuple, tuple) else p_tuple
                pid = getattr(p_obj, "patch_id", None) or (p_obj.get("patch_id") if isinstance(p_obj, dict) else None)
                if pid:
                    self.target_patch_ids.add(str(pid))

    def _audit_target_values(self, session_id: str | None) -> list[str]:
        """The values an audit row about this operation names: its documents, session and request."""
        return [*self.doc_ids, *(value for value in (session_id, self.request_id) if value)]

    def _snapshot_trust_store(
        self,
        service: ExegesisAppService,
        patch_id: str | None,
        session_id: str | None,
    ) -> None:
        """Snapshot the trust-store tables a rollback restores, through one read-only connection.

        Each table is snapshotted by its own step, listed in
        ``_trust_store_snapshot_steps``; a table the store does not have is
        skipped, and its snapshot keeps the empty default set here.
        """
        self.pre_db_doc_existed: dict[str, bool] = {}
        self.pre_db_doc_rows: dict[str, tuple[Any, ...] | None] = {}
        # Every document row id at the snapshot; None when it could not be read.
        self.pre_db_document_row_ids: set[str] | None = None
        self.pre_db_version_ids: dict[str, set[str]] = {}
        self.pre_db_segment_lineage_version_ids: dict[str, set[str]] = {}
        # The columns each whole-row table had at the snapshot, and each
        # document's rows of the per-document tables, read in those columns.
        self.pre_db_row_columns: dict[str, tuple[str, ...]] = {}
        self.pre_db_document_table_rows: dict[str, dict[str, list[tuple[Any, ...]]]] = {}

        self.pre_db_indexing_queue_rows: list[tuple[Any, ...]] = []
        self.pre_db_indexing_job_ids: set[str] = set()
        self.pre_db_indexing_event_ids: set[str] = set()
        self.pre_db_basket_lifecycle_rows: list[tuple[Any, ...]] = []
        self.pre_db_basket_lifecycle_item_ids: set[tuple[str, str]] = set()
        self.pre_db_basket_lifecycle_event_ids: set[str] = set()
        self.pre_db_audit_provenance_event_ids: set[str] = set()
        self.pre_db_audit_provenance_rows: dict[str, tuple[Any, ...]] = {}
        self.pre_db_audit_provenance_rowid_fence: int | None = None
        self.modified_audit_event_ids: set[str] = set()
        self.pre_db_a2ui_reconciliation_keys: set[tuple[str, str]] = set()
        self.pre_db_a2ui_candidate_ids: set[str] = set()

        store = self._bound_checkpoint_opening
        project_db = getattr(store if store is not None else service._project_store, "db", None)
        if project_db is None:
            return
        with _checkpoint_store_connection(project_db, mode="read_preferred") as conn:
            schema = read_checkpoint_store_schema(conn)
            if CheckpointTable.DOCUMENT_ROOTS in schema:
                self._add_document_row_ids(conn, project_db)
            for row_table in _ROW_TABLES:
                if row_table.table in schema:
                    self.pre_db_row_columns[row_table.name] = _checkpoint_row_columns(conn, row_table)
            for table, snapshot in self._trust_store_snapshot_steps():
                if table in schema:
                    snapshot(conn, patch_id, session_id)

    def _trust_store_snapshot_steps(
        self,
    ) -> tuple[tuple[CheckpointTable, Callable[[sqlite3.Connection, str | None, str | None], None]], ...]:
        """Each trust-store table with the step that snapshots it, in the order they run.

        The indexing and basket event steps read the jobs and items the step
        before them kept, so each runs after its table's own step.
        """
        return (
            (CheckpointTable.DOCUMENT_ROOTS, self._snapshot_documents),
            (CheckpointTable.DOCUMENT_VERSIONS, self._snapshot_document_versions),
            *(
                (row_table.table, functools.partial(self._snapshot_document_table_rows, row_table))
                for row_table in _DOCUMENT_ROW_TABLES
            ),
            (CheckpointTable.SEGMENT_LINEAGE_VERSIONS, self._snapshot_segment_lineage_versions),
            (CheckpointTable.INDEXING_JOBS, self._snapshot_indexing_queue),
            (CheckpointTable.INDEXING_EVENTS, self._snapshot_indexing_queue_events),
            (CheckpointTable.BASKET_MEMBERSHIP, self._snapshot_basket_lifecycle),
            (CheckpointTable.BASKET_EVENTS, self._snapshot_basket_lifecycle_events),
            (CheckpointTable.AUDIT, self._snapshot_audit_provenance),
            (CheckpointTable.A2UI_RECONCILIATIONS, self._snapshot_a2ui_reconciliations),
            (CheckpointTable.A2UI_CANDIDATES, self._snapshot_a2ui_candidates),
            (CheckpointTable.INSTRUCTIONS, self._snapshot_instruction_messages),
            (CheckpointTable.MODEL_RUNS, self._snapshot_model_runs),
            (CheckpointTable.PROPOSALS, self._snapshot_proposals),
        )

    def _add_document_row_ids(self, conn: sqlite3.Connection, project_db: Any) -> None:
        """Follow the row id of each document named by a label that is not its row id.

        A caller names a document by its label, but a renamed or moved document
        keeps the row id it was created with. Its rows live under that id, so it
        joins the ids snapshotted here; without it nothing finds them and the
        rollback leaves the operation's write in the store.
        """
        references = tuple(self.doc_ids)
        row_ids: Iterator[object]
        if isinstance(project_db, TrustStoreDB):
            row_ids = project_db.read_checkpoint_document_row_ids(conn, references)
        else:
            resolve_row_id = getattr(project_db, "_resolve_document_id", None)
            if not callable(resolve_row_id):
                return
            row_ids = (resolve_row_id(conn, reference) for reference in references)
        for row_id in row_ids:
            if isinstance(row_id, str) and row_id and row_id not in self.doc_ids:
                self.doc_ids.append(row_id)

    def _snapshot_documents(self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None) -> None:
        # The store can give a new document a row id other than its label (a
        # name reused after a purge). Knowing every row id present now lets the
        # rollback tell such a row from one that predates the operation.
        self.pre_db_document_row_ids, rows = _snapshot_checkpoint_document_roots(
            conn, self.pre_db_row_columns[_CHECKPOINT_DOCUMENTS.name], self.doc_ids,
        )
        for d_id, drow in rows.items():
            self.pre_db_doc_existed[d_id] = drow is not None
            self.pre_db_doc_rows[d_id] = drow

    def _snapshot_document_versions(self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None) -> None:
        for d_id in self.doc_ids:
            self.pre_db_version_ids[d_id] = set(_read_checkpoint_document_version_ids(conn, d_id))

    def _snapshot_document_table_rows(
        self,
        row_table: _CheckpointRowTable,
        conn: sqlite3.Connection,
        patch_id: str | None,
        session_id: str | None,
    ) -> None:
        """Read each document's whole rows of one per-document table."""
        rows = _snapshot_checkpoint_document_projection(
            conn, row_table, self.pre_db_row_columns[row_table.name], self.doc_ids,
        )
        if rows:
            self.pre_db_document_table_rows[row_table.name] = rows

    def _snapshot_segment_lineage_versions(
        self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None
    ) -> None:
        for d_id in self.doc_ids:
            self.pre_db_segment_lineage_version_ids[d_id] = set(_read_checkpoint_segment_lineage_version_ids(conn, d_id))

    # The indexing and basket rows a rollback puts back are the ones the
    # ownership match accepts. SQLite keeps only the rows that could match, so
    # the snapshot does not read and decode the whole history of either table.

    def _snapshot_indexing_queue(self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None) -> None:
        queue_columns = self.pre_db_row_columns[_CHECKPOINT_INDEXING_QUEUE.name]
        job_at, payload_at = queue_columns.index("job_id"), queue_columns.index("payload")
        candidates = _snapshot_checkpoint_indexing_queue_rows(
            conn,
            queue_columns,
            [*self.doc_ids, session_id],
            _ownership_spellings(self.doc_ids, None, session_id),
        )
        for j in candidates:
            job_id, payload = j[job_at], j[payload_at]
            if any(_indexing_job_belongs_to_target(job_id, payload, did, session_id) for did in self.doc_ids):
                self.pre_db_indexing_queue_rows.append(tuple(j))
                self.pre_db_indexing_job_ids.add(job_id)

    def _snapshot_indexing_queue_events(
        self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None
    ) -> None:
        candidates = _snapshot_checkpoint_indexing_queue_event_rows(
            conn,
            [*self.pre_db_indexing_job_ids, *self.doc_ids, session_id],
            _ownership_spellings(self.doc_ids, None, session_id),
        )
        for event_id, job_id, payload in candidates:
            if job_id in self.pre_db_indexing_job_ids or any(
                _indexing_job_belongs_to_target(job_id, payload, did, session_id) for did in self.doc_ids
            ):
                self.pre_db_indexing_event_ids.add(event_id)

    def _snapshot_basket_lifecycle(self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None) -> None:
        basket_columns = self.pre_db_row_columns[_CHECKPOINT_BASKET_LIFECYCLE.name]
        item_at, scope_at, metadata_at = (
            basket_columns.index(column) for column in ("basket_item_id", "identity_scope", "metadata")
        )
        candidates = _read_checkpoint_basket_lifecycle_rows(
            conn,
            basket_columns,
            [*self.doc_ids, patch_id, session_id],
            _ownership_spellings(self.doc_ids, patch_id, session_id),
        )
        for b in candidates:
            if any(
                _basket_item_belongs_to_target(b[item_at], b[metadata_at], did, patch_id, session_id)
                for did in self.doc_ids
            ):
                self.pre_db_basket_lifecycle_rows.append(tuple(b))
                self.pre_db_basket_lifecycle_item_ids.add((b[item_at], b[scope_at]))

    def _basket_lifecycle_event_candidates(
        self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None,
    ) -> list[tuple[str, str, str, str]]:
        owned_item_ids = [item_id for item_id, _ in self.pre_db_basket_lifecycle_item_ids]
        return _read_checkpoint_basket_lifecycle_event_rows(
            conn,
            [*owned_item_ids, *self.doc_ids, patch_id, session_id],
            _ownership_spellings(self.doc_ids, patch_id, session_id),
        )

    def _snapshot_basket_lifecycle_events(
        self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None
    ) -> None:
        candidates = self._basket_lifecycle_event_candidates(conn, patch_id, session_id)
        for event_id, item_id, identity_scope, metadata in candidates:
            if (item_id, identity_scope) in self.pre_db_basket_lifecycle_item_ids or any(
                _basket_item_belongs_to_target(item_id, metadata, did, patch_id, session_id) for did in self.doc_ids
            ):
                self.pre_db_basket_lifecycle_event_ids.add(event_id)

    def _snapshot_audit_provenance(self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None) -> None:
        # Every audit row present now predates the operation. The rowid fence
        # says so for all of them; the payload match below finds only the rows
        # whose ids it can spell, and misses an id the JSON encoder escapes.
        self.pre_db_audit_provenance_rowid_fence = _read_checkpoint_audit_provenance_rowid_fence(conn)
        self.pre_db_audit_provenance_rows = _snapshot_checkpoint_audit_provenance_rows(
            conn, self.target_patch_ids, self._audit_target_values(session_id),
        )
        self.pre_db_audit_provenance_event_ids = set(self.pre_db_audit_provenance_rows)

    def _snapshot_a2ui_reconciliations(
        self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None
    ) -> None:
        self.pre_db_a2ui_reconciliation_keys = set(_read_checkpoint_a2ui_reconciliation_keys(conn))

    def _snapshot_a2ui_candidates(self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None) -> None:
        self.pre_db_a2ui_candidate_ids = _snapshot_checkpoint_a2ui_candidate_ids(conn)

    def _snapshot_instruction_messages(
        self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None
    ) -> None:
        self.pre_db_instruction_message_ids = _snapshot_checkpoint_instruction_message_ids(conn)

    def _snapshot_model_runs(self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None) -> None:
        # Capture only IDs here. The run writer snapshots output for the
        # individual existing row it is finalizing.
        self.pre_db_model_run_ids = _snapshot_checkpoint_model_run_ids(conn)

    def _snapshot_proposals(self, conn: sqlite3.Connection, patch_id: str | None, session_id: str | None) -> None:
        self.pre_db_proposal_ids = _snapshot_checkpoint_proposal_ids(conn)
        # The store changes an existing proposal only by recording a decision,
        # only while it is pending, and only in these columns; its texts never
        # change. So a rollback can only need to put back the decision columns
        # of a pending row, and the snapshot does not read any proposal's text.
        self.pre_db_proposal_decisions = _snapshot_checkpoint_pending_proposal_decisions(conn)

    def _snapshot_audit_log(self, service: ExegesisAppService, session_id: str | None) -> None:
        """Read the audit-log events that name the operation's targets.

        A read that fails is recorded, not hidden: the rollback then cannot
        restore an event the operation changed and must say so.
        """
        self.pre_audit_log_events = {}
        self.pre_audit_log_snapshot_error: Exception | None = None
        audit_log = service._audit_log
        if audit_log is None or not getattr(audit_log, "has_encrypted_history", False):
            return
        try:
            self.pre_audit_log_events = audit_log.snapshot_existing_events(
                self.target_patch_ids,
                self._audit_target_values(session_id),
            )
        except Exception as exc:
            self.pre_audit_log_events = {}
            self.pre_audit_log_snapshot_error = exc

    def _snapshot_retrieval_index(self, service: ExegesisAppService) -> None:
        """Read each document's retrieval metadata and keyword rows.

        The cache's encrypted copy of a document's text is not snapshotted: the
        project's retrieval service keeps no such copy and reads its texts from
        the store.
        """
        self.pre_retrieval_states: dict[str, CheckpointRetrievalState] = {}
        ret_service = service._retrieval_service
        if ret_service is None:
            return

        from exegesis_engine.retrieval.cache_storage import snapshot_checkpoint_retrieval

        project_path = service.state.project.current_project_id_or_path if service.state.project else None
        shared_connection = (
            self._snapshot_project_connection
            if getattr(ret_service, "project_store", None) is service._project_store
            else None
        )
        documents = ((did, _retrieval_document_id(did, project_path)) for did in self.doc_ids)
        self.pre_retrieval_states = snapshot_checkpoint_retrieval(
            ret_service, documents, shared_connection=shared_connection,
        )

    def _deactivate(self) -> set[str]:
        """Stop capturing: leave the service's live checkpoints and this context's stack.

        Returns the audit event ids captured so far, read under the same lock
        that ends the capture, so no event is recorded between the two.
        """
        with self.service._active_checkpoints_lock:
            self._is_active = False
            if self in self.service._active_checkpoints:
                self.service._active_checkpoints.remove(self)
            captured_ids = set(self.captured_audit_event_ids)
        if self._stack_token is not None:
            try:
                self.service._active_checkpoint_stack_var.reset(self._stack_token)
            except Exception:
                pass
            self._stack_token = None
        return captured_ids

    def release(self) -> None:
        versions = self.deferred_resolution_versions
        self.deferred_resolution_versions = []
        enclosing = None
        if versions and self._is_active:
            active = self.service._operation_active_checkpoints()
            if active and self in active and active[0] is not self:
                enclosing = active[0]
        self._deactivate()
        if enclosing is not None:
            enclosing.deferred_resolution_versions.extend(versions)
        else:
            for resolution, version_id in versions:
                resolution._publish_saved_version(version_id)
                workflow = self.service.state.workflow
                last = workflow.last_patch_resolution
                if last and last.get("patch_id") == resolution.patch_id:
                    workflow.last_patch_resolution = {
                        **last,
                        "metadata": dict(resolution.metadata),
                        "resulting_version_id": version_id,
                    }

    def rollback(self) -> None:
        self.deferred_resolution_versions.clear()
        captured_ids = self._deactivate()
        if self._bound_checkpoint_opening is not None and self.service._project_store is not self._bound_checkpoint_opening:
            raise RuntimeError("The checkpoint's project opening is no longer current.")

        snapshot_exc: Exception | None = None
        rollback_db_event_ids: set[str] | None = None
        project_store = self.service._project_store
        project_db = getattr(project_store, "db", None) if project_store else None
        if project_db is not None:
            try:
                # Capture the time fence before restoration. Without a genuinely
                # read-only connection, retain the events and emit the degraded marker.
                with _checkpoint_store_connection(project_db, mode="read_only") as conn:
                    rollback_db_event_ids = _read_checkpoint_audit_event_ids_at_rollback(conn)
            except Exception as exc:
                snapshot_exc = exc
                rollback_db_event_ids = None

        rollback_log_event_ids: set[str] | None = None
        audit_log = self.service._audit_log
        if audit_log is not None:
            try:
                rollback_log_event_ids = audit_log.snapshot_captured_event_ids(captured_ids) if captured_ids else set()
            except Exception:
                rollback_log_event_ids = None

        try:
            self._do_rollback(
                captured_audit_event_ids=captured_ids,
                rollback_db_event_ids=rollback_db_event_ids,
                rollback_log_event_ids=rollback_log_event_ids,
            )
            if snapshot_exc is None and self._step3_succeeded:
                self.captured_audit_event_ids.clear()
        finally:
            if snapshot_exc is not None:
                self._emit_degraded_audit_marker(snapshot_exc, captured_ids)

    def _emit_degraded_audit_marker(self, error: Exception | str, retained_event_ids: set[str]) -> None:
        """Record the single degraded-audit-retention marker shared by both rollback failure paths."""
        err_name = error if isinstance(error, str) else type(error).__name__
        deg_meta = {
            "error_type": err_name,
            "error": err_name,
            "doc_id": self.doc_id,
            "request_id": self.request_id,
            "patch_id": self.patch_id,
            "session_id": self.session_id,
            "degraded_audit_retention": True,
            "retained_event_ids": sorted(retained_event_ids),
            "status": "failed",
        }
        try:
            self.service._record_audit_event(
                "audit.rollback_audit_snapshot_degraded",
                deg_meta,
            )
            return
        except Exception:
            pass
        audit_log = self.service._audit_log
        if audit_log is not None and hasattr(audit_log, "record"):
            try:
                audit_log.record(
                    name="audit.rollback_audit_snapshot_degraded",
                    metadata=self.service._redact_audit_metadata(deg_meta),
                )
            except Exception:
                pass

    def _do_rollback(
        self,
        captured_audit_event_ids: set[str] | None = None,
        rollback_db_event_ids: set[str] | None = None,
        rollback_log_event_ids: set[str] | None = None,
    ) -> None:
        """Put back what the operation changed, in four steps, and raise what failed.

        Every step runs even when an earlier one failed, and every failure is
        reported. The audit-log step deletes nothing when the trust store could
        not be restored: it records the retained events instead.
        """
        scope = self._rollback_scope(captured_audit_event_ids, rollback_db_event_ids, rollback_log_event_ids)

        # 1. Restore in-memory AppService state
        try:
            self._restore_service_state()
        except Exception as e:
            scope.errors.append(e)

        # 2. Restore SQLite Trust Store Database
        self._restore_trust_store(scope)

        # 3. Restore Retrieval Service
        self._restore_retrieval_index(scope)

        # 4. Delete or restore this operation's audit-log events
        self._restore_audit_log(scope)

        if scope.errors:
            if len(scope.errors) == 1:
                raise scope.errors[0]
            msg = "; ".join(str(e) for e in scope.errors)
            raise RuntimeError(f"Multiple rollback cleanup errors: {msg}")

    def _rollback_scope(
        self,
        captured_audit_event_ids: set[str] | None,
        rollback_db_event_ids: set[str] | None,
        rollback_log_event_ids: set[str] | None,
    ) -> _RollbackScope:
        """Work out which audit events this rollback may delete and what other live operations claim."""
        # Audit events captured during an active mutation checkpoint include both DB-backed events
        # (recorded via _record_audit_event) and audit-log-only events (recorded via direct _audit_log.record).
        # On rollback, all non-failure events captured prior to rollback commencement — including audit-log-only
        # events — are deleted from _audit_log, so the audit log keeps none of the rolled-back mutation's own events.
        # This does not reach the store's signed document and lineage events.
        # Operational queue receipts are handled by the table restore steps.
        # Events recorded after rollback commencement (post-snapshot) are retained in both stores.
        initial_captured_ids = captured_audit_event_ids if captured_audit_event_ids is not None else set(self.captured_audit_event_ids)
        canonical_initial_ids = {
            sanitize_audit_event_id(eid)
            for eid in initial_captured_ids
            if isinstance(eid, str) and eid.strip()
        }
        all_captured_ids = set(initial_captured_ids) | canonical_initial_ids
        scope = _RollbackScope(
            all_captured_ids=all_captured_ids,
            to_delete=set(all_captured_ids),
            rollback_db_event_ids=rollback_db_event_ids,
        )
        to_delete = scope.to_delete

        my_stack: tuple[_MutationCheckpoint, ...] = ()
        try:
            my_stack = self.service._active_checkpoint_stack_var.get()
        except Exception:
            my_stack = ()

        if self.service._active_checkpoints:
            with self.service._active_checkpoints_lock:
                for cp in self.service._active_checkpoints:
                    if cp is not self and cp._is_active:
                        # Audit provenance captured by any other active checkpoint
                        # survives this rollback, including a nested or same-request
                        # one: that checkpoint has not decided its own outcome yet.
                        # Object ownership below stays scoped to this operation so a
                        # nested rollback still removes what it created.
                        for cp_eid in cp.captured_audit_event_ids:
                            if isinstance(cp_eid, str) and cp_eid.strip():
                                scope.other_active_ids.add(cp_eid)
                                scope.other_active_ids.add(sanitize_audit_event_id(cp_eid))
                        if cp in my_stack:
                            continue
                        if self.request_id and cp.request_id == self.request_id:
                            continue
                        scope.other_active_prop_ids.update(cp.created_proposal_ids)
                        scope.other_active_run_ids.update(cp.created_model_run_ids)
                        scope.other_active_inst_ids.update(cp.created_instruction_message_ids)
                        scope.other_active_cand_ids.update(cp.created_a2ui_candidate_ids)
                        scope.other_active_version_ids.update(cp.created_document_version_ids)
                        scope.other_active_indexing_event_ids.update(cp.created_indexing_event_ids)
                to_delete.difference_update(scope.other_active_ids)

        project_store = self.service._project_store
        project_db = getattr(project_store, "db", None) if project_store else None
        if project_db is not None and rollback_db_event_ids is None:
            to_delete.clear()
        elif rollback_db_event_ids is not None:
            for eid in list(to_delete):
                if eid not in rollback_db_event_ids:
                    if rollback_log_event_ids is None or eid not in rollback_log_event_ids:
                        to_delete.discard(eid)
        elif rollback_log_event_ids is not None:
            for eid in list(to_delete):
                if eid not in rollback_log_event_ids:
                    to_delete.discard(eid)
        return scope

    def _restore_service_state(self) -> None:
        """Put the service's in-memory document, workflow and patch state back as snapshotted."""
        service = self.service
        curr_ver = service.state.document.last_saved_version_id
        doc_was_concurrently_saved = (
            curr_ver is not None
            and curr_ver != self.orig_last_saved_version_id
            and curr_ver not in self.created_document_version_ids
        )
        if not doc_was_concurrently_saved:
            delete_editor = self._delete_editor
            if delete_editor is not None and service.state.document.current_document_id in (None, self.doc_id):
                service.state.document = copy.deepcopy(delete_editor)
                service.state.project.open_document_id = self._delete_open_document_id
            service.state.document.current_document_content = self.orig_doc_content
            service.state.document.dirty = self.orig_dirty
            # Who typed the unsaved text is part of the same state as the
            # dirty flag: the next save records its hand edits from it.
            service.state.document.dirty_author = self.orig_dirty_author
            service.state.document.dirty_hand_authors = list(self.orig_dirty_hand_authors)
            service.state.document.last_saved_version_id = self.orig_last_saved_version_id
        service._pending_patches = dict(self.orig_pending_patches)
        service._resolved_patches = dict(self.orig_resolved_patches)
        service.state.workflow.last_resolved_patch_id = self.orig_last_resolved
        service.state.workflow.last_patch_resolution = self.orig_last_resolution
        service.state.document.current_selection = self.orig_selection
        service.state.workflow.cards = list(self.orig_workflow_cards)
        service.state.workflow.focused_card_id = self.orig_focused_card_id
        service.state.workflow.last_action_status = self.orig_last_action_status
        service.state.workflow.last_plan_card_id = self.orig_last_plan_card_id
        service.state.workflow.last_previewed_patch_id = self.orig_last_previewed_patch_id
        service.state.workflow.last_patch_preview = (
            dict(self.orig_last_patch_preview) if self.orig_last_patch_preview is not None else None
        )
        service.state.workflow.compacted_context_summary = self.orig_compacted_context_summary
        service._last_validated_card = self.orig_last_validated_card
        service.state.workflow.command_history = list(self.orig_command_history)
        service.state.workflow.action_records = list(self.orig_action_records)
        service.state.workflow.compacted_action_records = list(self.orig_compacted_action_records)
        service.state.workflow.compacted_action_count = self.orig_compacted_action_count
        service.state.project.sessions = list(self.orig_sessions)
        service.state.project.project_items = list(self.orig_project_items)
        service._last_workflow_provenance = dict(self.orig_last_workflow_provenance)
        service._last_version_link = dict(self.orig_last_version_link)
        service._last_post_commit_integrity = dict(self.orig_last_post_commit_integrity)
        service._unpersisted_applied_patches = list(self.orig_unpersisted_applied_patches)
        service._pending_document_mutation_metadata = copy.deepcopy(self.orig_pending_document_mutation_metadata)

    def _restore_trust_store(self, scope: _RollbackScope) -> None:
        """Restore every trust-store table in one savepoint; any table's failure undoes them all."""
        service = self.service
        self._step3_succeeded = True
        project_db = getattr(service._project_store, "db", None) if service._project_store is not None else None
        if service._project_store is None or project_db is None:
            return
        self._step3_succeeded = False
        # Each table in the order it is restored. Rows of the audit trail are
        # decoded between the basket and the audit tables: the audit step and
        # the three created-object steps after it read them.
        before_audit = (
            (CheckpointTable.DOCUMENT_ROOTS, self._restore_documents),
            (CheckpointTable.DOCUMENT_VERSIONS, self._restore_document_versions),
            (CheckpointTable.DOCUMENT_BLOCKS, self._restore_document_blocks),
            (CheckpointTable.SEGMENT_ANCHORS, self._restore_segment_anchors),
            (CheckpointTable.SEGMENT_LINEAGE, self._restore_segment_lineage),
            (CheckpointTable.SEGMENT_LINEAGE_VERSIONS, self._restore_segment_lineage_versions),
            (CheckpointTable.LABEL_HISTORY, self._restore_label_history),
            (CheckpointTable.INDEXING_JOBS, self._restore_indexing_queue),
            (CheckpointTable.INDEXING_EVENTS, self._restore_indexing_queue_events),
            (CheckpointTable.BASKET_MEMBERSHIP, self._restore_basket_lifecycle),
            (CheckpointTable.BASKET_EVENTS, self._restore_basket_lifecycle_events),
        )
        after_audit = (
            (CheckpointTable.A2UI_RECONCILIATIONS, self._restore_a2ui_reconciliations),
            (CheckpointTable.A2UI_CANDIDATES, self._restore_a2ui_candidates),
            (CheckpointTable.PROPOSALS, self._restore_proposals),
            (CheckpointTable.MODEL_RUNS, self._restore_model_runs),
            (CheckpointTable.INSTRUCTIONS, self._restore_instruction_messages),
        )
        step3_inner_errors = scope.store_errors
        try:
            with _checkpoint_store_connection(project_db, mode="write") as conn, _checkpoint_restore_savepoint(conn):
                schema = read_checkpoint_store_schema(conn)
                if CheckpointTable.DOCUMENT_ROOTS in schema:
                    self._adopt_documents_created_under_new_row_ids(conn)
                for table, restore in before_audit:
                    if table in schema:
                        self._run_table_restore(restore, conn, schema, scope)
                self._decode_audit_rows(conn, schema, scope)
                if CheckpointTable.AUDIT in schema and scope.rollback_db_event_ids is not None:
                    self._run_table_restore(self._restore_audit_provenance, conn, schema, scope)
                for table, restore in after_audit:
                    if table in schema:
                        self._run_table_restore(restore, conn, schema, scope)

                if step3_inner_errors:
                    raise step3_inner_errors[0]

            if not step3_inner_errors:
                self._step3_succeeded = True
        except Exception as e:
            scope.store_error = e
            if e not in scope.errors:
                scope.errors.append(e)
            if not step3_inner_errors:
                step3_inner_errors.append(e)

    @staticmethod
    def _run_table_restore(
        restore: Callable[[sqlite3.Connection, CheckpointStoreSchema, _RollbackScope], None],
        conn: sqlite3.Connection,
        schema: CheckpointStoreSchema,
        scope: _RollbackScope,
    ) -> None:
        """Run one table's restore; a failure is recorded and the next table still runs."""
        try:
            restore(conn, schema, scope)
        except Exception as e:
            scope.store_errors.append(e)
            scope.errors.append(e)

    def _forget_in_enclosing_checkpoints(self, attribute: str, object_id: str) -> None:
        """Drop a removed object from the other checkpoints on this context's stack."""
        for cp in self.service._active_checkpoint_stack_var.get():
            if cp is not self:
                getattr(cp, attribute).discard(object_id)

    def _delete_own_audit_rows(
        self,
        conn: sqlite3.Connection,
        events: list[tuple[str, dict[str, Any]]],
        scope: _RollbackScope,
    ) -> None:
        """Delete the audit rows about an object this rollback removes, except older or foreign ones."""
        for event_id, event_payload in events:
            if event_id in scope.predating_audit_ids or event_id in scope.other_active_ids:
                continue
            stored_req = event_payload.get("request_id")
            if not (self.request_id and stored_req and stored_req not in (self.request_id, "[REDACTED]")):
                _delete_checkpoint_audit_provenance_row(conn, event_id)

    def _adopt_documents_created_under_new_row_ids(self, conn: sqlite3.Connection) -> None:
        """Add to the rollback a document row the operation created under a row id that is not its label.

        The snapshot resolved labels to row ids before the operation ran, so a
        row the store created afterwards under a fresh id (a name reused after
        a purge) is not among them. Such a row carries one of the labels the
        checkpoint names and its id was absent at the snapshot; it is restored
        like any document that did not exist then, so its rows are removed
        unless another request published it.
        """
        pre_row_ids = self.pre_db_document_row_ids
        if pre_row_ids is None:
            return
        for known_id in list(self.doc_ids):
            for row_id in _read_checkpoint_document_ids_for_label(conn, known_id):
                if not isinstance(row_id, str) or row_id in pre_row_ids or row_id in self.doc_ids:
                    continue
                self.doc_ids.append(row_id)
                self.pre_db_doc_existed[row_id] = False
                self.pre_db_doc_rows[row_id] = None

    def _restore_documents(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        for d_id in self.doc_ids:
            curr_row = select_checkpoint_document_row(conn, d_id)
            # A row this operation left behind is restored even when
            # it was mutated outside the registered write paths; only
            # another request's committed write survives untouched.
            if self._document_row_holds_foreign_publication(d_id, curr_row):
                continue

            d_row = self.pre_db_doc_rows.get(d_id)
            if d_row is not None:
                # The whole row, so it does not keep the rolled-back write's
                # causal head or previous label beside the restored content.
                _restore_checkpoint_document_root(conn, self.pre_db_row_columns[_CHECKPOINT_DOCUMENTS.name], d_row)
            elif not self.pre_db_doc_existed.get(d_id, False):
                _delete_checkpoint_document_root(conn, d_id)
            # The row's causal head is put back with its other columns above.
            # A delete also records the document's trash label, outside the row.
            delete_trash_label = self._delete_trash_label
            if delete_trash_label is not None and d_id == delete_trash_label[0]:
                _restore_checkpoint_trash_label(conn, d_id, delete_trash_label[1])

    def _restore_document_versions(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        created_versions = set(self.created_document_version_ids)
        for d_id in self.doc_ids:
            created_versions.difference_update(self.pre_db_version_ids.get(d_id, set()))
        # Versions that appeared since the snapshot without a
        # registered write belong to this operation unless another
        # request published them, and must not survive its rollback.
        for d_id in self.doc_ids:
            pre_versions = self.pre_db_version_ids.get(d_id, set())
            for v_id in _read_checkpoint_document_version_ids(conn, d_id):
                if v_id in pre_versions or v_id in created_versions:
                    continue
                if self._version_is_foreign_publication(v_id):
                    continue
                created_versions.add(v_id)
        created_versions.difference_update(scope.other_active_version_ids)
        for v_id in created_versions:
            if _delete_checkpoint_document_version(
                conn, v_id, check_proposal_reference=CheckpointTable.PROPOSALS in schema,
            ):
                self._forget_in_enclosing_checkpoints("created_document_version_ids", v_id)

    def _restore_document_rows(self, conn: sqlite3.Connection, row_table: _CheckpointRowTable) -> None:
        """Put each document's rows of ``row_table`` back as the snapshot holds them.

        A document whose row another request published keeps these rows too.
        """
        columns = self.pre_db_row_columns.get(row_table.name, ())
        rows_by_document = self.pre_db_document_table_rows.get(row_table.name, {})
        for d_id in self.doc_ids:
            if self._document_holds_foreign_publication(conn, d_id):
                continue
            _restore_checkpoint_document_projection(conn, row_table, columns, d_id, rows_by_document.get(d_id))

    def _restore_document_blocks(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        self._restore_document_rows(conn, _CHECKPOINT_DOCUMENT_BLOCKS)

    def _restore_segment_anchors(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        self._restore_document_rows(conn, _CHECKPOINT_SEGMENT_ANCHORS)

    def _restore_segment_lineage(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        self._restore_document_rows(conn, _CHECKPOINT_SEGMENT_LINEAGE)

    def _restore_segment_lineage_versions(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        for d_id in self.doc_ids:
            if self._document_holds_foreign_publication(conn, d_id):
                continue
            pre_slv = self.pre_db_segment_lineage_version_ids.get(d_id, set())
            for version_id in _read_checkpoint_segment_lineage_version_ids(conn, d_id):
                # A lineage version shares its document version's id.
                if version_id not in pre_slv and not self._version_is_foreign_publication(version_id):
                    _delete_checkpoint_segment_lineage_version(conn, version_id)

    def _restore_label_history(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        self._restore_document_rows(conn, _CHECKPOINT_LABEL_HISTORY)

    def _restore_indexing_queue(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        # Every column, so a job written back keeps its consumer and can still be claimed.
        if self.pre_db_indexing_queue_rows:
            _restore_checkpoint_indexing_queue_rows(
                conn, self.pre_db_row_columns[_CHECKPOINT_INDEXING_QUEUE.name], self.pre_db_indexing_queue_rows
            )

        for receipt in self.created_indexing_jobs.values():
            if receipt.job_id in self.pre_db_indexing_job_ids:
                continue
            _delete_checkpoint_orphaned_indexing_job(conn, receipt)

    def _restore_indexing_queue_events(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        created_ievents = set(self.created_indexing_event_ids)
        created_ievents.difference_update(self.pre_db_indexing_event_ids)
        created_ievents.difference_update(scope.other_active_indexing_event_ids)
        for ie_id in created_ievents:
            _delete_checkpoint_indexing_queue_event(conn, ie_id)
            self._forget_in_enclosing_checkpoints("created_indexing_event_ids", ie_id)

    def capture_canonical_indexing_events(self, event_id: str) -> None:
        """Bind queue invalidations to the exact canonical mutation that wrote them."""
        self.created_indexing_event_ids.update(
            _indexing_queue_event_id(job_id, event_id) for job_id in self.pre_db_indexing_job_ids
        )

    def capture_indexing_enqueues(self, document_id: str, receipts: list[IndexingEnqueueReceipt]) -> None:
        for receipt in receipts:
            if receipt.document_id != document_id:
                continue
            self.created_indexing_event_ids.add(receipt.event_id)
            if receipt.created_job or receipt.job_id in self.created_indexing_jobs:
                self.created_indexing_jobs[receipt.job_id] = receipt

    def _restore_basket_lifecycle(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        if self.pre_db_basket_lifecycle_rows:
            _restore_checkpoint_basket_lifecycle_rows(
                conn, self.pre_db_row_columns[_CHECKPOINT_BASKET_LIFECYCLE.name], self.pre_db_basket_lifecycle_rows,
            )

    def _restore_basket_lifecycle_events(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        created_bevents: set[str] = set()
        candidates = self._basket_lifecycle_event_candidates(conn, self.patch_id, self.session_id)
        for ev_id, b_id, b_scope, m_val in candidates:
            if ev_id in self.pre_db_basket_lifecycle_event_ids or ev_id in created_bevents:
                continue
            belongs = (b_id, b_scope) in self.pre_db_basket_lifecycle_item_ids or any(
                _basket_item_belongs_to_target(b_id, m_val, did, self.patch_id, self.session_id)
                for did in self.doc_ids
            )
            if not belongs:
                continue
            created_bevents.add(ev_id)
        _delete_checkpoint_basket_lifecycle_events(conn, created_bevents)

    def _decode_audit_rows(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        """Read which audit rows predate the operation and decode the newer ones by the object they name."""
        # Rows present at the snapshot predate this mutation: those
        # its payload match found, and every row under the rowid fence.
        scope.predating_audit_ids = set(self.pre_db_audit_provenance_event_ids)
        if CheckpointTable.AUDIT not in schema:
            return
        for event_id, event_type, event_payload in _read_checkpoint_audit_provenance_rows(
            conn,
            rowid_fence=self.pre_db_audit_provenance_rowid_fence,
            predating_event_ids=scope.predating_audit_ids,
        ):
            scope.decoded_audit_events.append((event_id, event_type, event_payload))
            proposal_id = event_payload.get("proposal_id")
            if isinstance(proposal_id, str):
                scope.audit_events_by_proposal_id.setdefault(
                    proposal_id, []
                ).append((event_id, event_payload))
            for run_key in ("model_run_id", "source_run_id"):
                model_run_id = event_payload.get(run_key)
                if isinstance(model_run_id, str):
                    scope.audit_events_by_model_run_id.setdefault(
                        model_run_id, []
                    ).append((event_id, event_payload))
            instruction_id = event_payload.get(
                "instruction_message_id"
            )
            if isinstance(instruction_id, str):
                scope.audit_events_by_instruction_id.setdefault(
                    instruction_id, []
                ).append((event_id, event_payload))

    def _restore_audit_provenance(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        to_delete = scope.to_delete
        # Called only when the time-fence read succeeded.
        rollback_db_event_ids = scope.rollback_db_event_ids or set()
        predating_audit_ids = scope.predating_audit_ids
        for eid, e_type, p_dict in scope.decoded_audit_events:
            if _is_failure_audit_event(e_type, p_dict):
                to_delete.discard(eid)
                continue
            if eid not in predating_audit_ids:
                if eid not in rollback_db_event_ids:
                    # Post-dates rollback commencement; retain in both stores
                    to_delete.discard(eid)
                    continue
                stored_request_id = p_dict.get("request_id")
                # log_audit_event stores payloads through redact_support_bundle_data,
                # which rewrites request_id to "[REDACTED]". That value carries no
                # ownership information, so it is not a mismatch. Only an explicit,
                # different request_id proves the row belongs to another mutation --
                # and such a row must be retained even if this window captured its id.
                if (
                    self.request_id
                    and stored_request_id
                    and stored_request_id not in (self.request_id, "[REDACTED]")
                ):
                    to_delete.discard(eid)
                    continue
                belongs_to_mutation = (eid in scope.all_captured_ids)
                if not belongs_to_mutation:
                    b_item_id = p_dict.get("basket_item_id") if isinstance(p_dict, dict) else None
                    if isinstance(b_item_id, str) and any(key[0] == b_item_id for key in self.pre_db_basket_lifecycle_item_ids):
                        belongs_to_mutation = True
                    elif not self.request_id:
                        belongs_to_mutation = any(_payload_matches_target(p_dict, doc_id=did, patch_id=self.patch_id, session_id=self.session_id) for did in self.doc_ids)
                if belongs_to_mutation and (eid not in scope.other_active_ids):
                    to_delete.add(eid)
                else:
                    to_delete.discard(eid)

        # Rows already present at _take_snapshot predate this mutation. They must
        # survive rollback in both stores even when an event recorded inside the
        # checkpoint window reuses their event_id, so drop them from the delete
        # set itself rather than only from this statement.
        pre_db_canonical = {
            sanitize_audit_event_id(peid)
            for peid in predating_audit_ids
            if isinstance(peid, str) and peid.strip()
        }
        to_delete -= predating_audit_ids
        to_delete -= pre_db_canonical
        to_delete -= scope.other_active_ids
        for eid in list(to_delete):
            _delete_checkpoint_audit_provenance_row(conn, eid)

        # Restore exact pre-mutation payloads ONLY for preexisting rows that were actually modified by this mutation
        modified_prov_ids = self.modified_audit_event_ids & set(self.pre_db_audit_provenance_rows.keys())
        if modified_prov_ids:
            _restore_checkpoint_audit_provenance_rows(
                conn, self.pre_db_audit_provenance_rows, modified_prov_ids
            )

    def _restore_a2ui_reconciliations(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        # A queued repair is the operation's own only when it is for a
        # candidate the operation created, whose row this rollback removes.
        own_candidates = set(self.created_a2ui_candidate_ids)
        own_candidates.difference_update(self.pre_db_a2ui_candidate_ids)
        own_candidates.difference_update(scope.other_active_cand_ids)
        _delete_checkpoint_a2ui_reconciliations(conn, own_candidates, self.pre_db_a2ui_reconciliation_keys)

    def _restore_a2ui_candidates(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        created_cands = set(self.created_a2ui_candidate_ids)
        created_cands.difference_update(self.pre_db_a2ui_candidate_ids)
        created_cands.difference_update(scope.other_active_cand_ids)
        for cand_id in created_cands:
            _delete_checkpoint_a2ui_candidate(conn, cand_id)
            self._forget_in_enclosing_checkpoints("created_a2ui_candidate_ids", cand_id)
        _restore_checkpoint_a2ui_candidate_updates(
            conn, self.candidate_usage_updates, self.candidate_promotion_reviews
        )

    def _restore_proposals(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        expected_rows = self.mutated_proposal_rows
        for pid in set(self.mutated_proposal_ids):
            expected_row = expected_rows.get(pid)
            if pid in self.pre_db_proposal_decisions and expected_row is not None:
                _restore_checkpoint_proposal_decision(
                    conn, pid, self.pre_db_proposal_decisions[pid], expected_row,
                )

        created_props = set(self.created_proposal_ids)
        created_props.difference_update(self.pre_db_proposal_ids)
        created_props.difference_update(scope.other_active_prop_ids)

        for prop_id in created_props:
            self._delete_own_audit_rows(conn, scope.audit_events_by_proposal_id.get(prop_id, []), scope)
            _delete_checkpoint_proposal(conn, prop_id)
            self._forget_in_enclosing_checkpoints("created_proposal_ids", prop_id)

    def _restore_model_runs(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        for run_id, (previous, written) in self.mutated_model_run_outputs.items():
            _restore_checkpoint_model_run_output(conn, run_id, previous, written)

        created_runs = set(self.created_model_run_ids)
        created_runs.difference_update(self.pre_db_model_run_ids)
        created_runs.difference_update(scope.other_active_run_ids)

        for run_id in created_runs:
            if CheckpointTable.PROPOSALS in schema and _checkpoint_model_run_has_surviving_proposal(conn, run_id):
                scope.preserved_model_run_ids.add(run_id)
                continue

            self._delete_own_audit_rows(conn, scope.audit_events_by_model_run_id.get(run_id, []), scope)
            _delete_checkpoint_model_run(conn, run_id)
            self._forget_in_enclosing_checkpoints("created_model_run_ids", run_id)

    def _restore_instruction_messages(self, conn: sqlite3.Connection, schema: CheckpointStoreSchema, scope: _RollbackScope) -> None:
        created_insts = set(self.created_instruction_message_ids)
        created_insts.difference_update(self.pre_db_instruction_message_ids)
        created_insts.difference_update(scope.other_active_inst_ids)
        for inst_id in created_insts:
            if _checkpoint_instruction_has_surviving_reference(conn, inst_id, schema):
                scope.preserved_instruction_message_ids.add(inst_id)
                continue

            if CheckpointTable.INSTRUCTION_REQUEST_BINDINGS in schema:
                _delete_checkpoint_instruction_request_bindings(conn, inst_id)
            self._delete_own_audit_rows(conn, scope.audit_events_by_instruction_id.get(inst_id, []), scope)
            _delete_checkpoint_instruction_message(conn, inst_id)
            self._forget_in_enclosing_checkpoints("created_instruction_message_ids", inst_id)

    def _restore_retrieval_index(self, scope: _RollbackScope) -> None:
        """Put back each document's retrieval metadata and keyword rows as snapshotted."""
        service = self.service
        ret_service = service._retrieval_service
        if ret_service is None:
            return

        from exegesis_engine.retrieval.cache_storage import (
            restore_checkpoint_retrieval_keyword_rows,
            restore_checkpoint_retrieval_metadata,
        )

        project_path = service.state.project.current_project_id_or_path if service.state.project else None
        for did, state in self.pre_retrieval_states.items():
            try:
                normalized_id = _retrieval_document_id(did, project_path)
                restore_checkpoint_retrieval_metadata(ret_service, normalized_id, state)
            except Exception as e:
                scope.errors.append(e)
            # Keyword recovery still runs when encrypted metadata repair fails.
            try:
                restore_checkpoint_retrieval_keyword_rows(ret_service, normalized_id, state)
            except Exception as e:
                scope.errors.append(e)

    def _restore_audit_log(self, scope: _RollbackScope) -> None:
        """Delete this operation's audit-log events and restore the ones it changed.

        Nothing is deleted when the trust store was not restored; the retained
        events are recorded in a degraded-retention marker instead.
        """
        to_delete = scope.to_delete
        rollback_errors = scope.errors
        if scope.other_active_ids:
            to_delete.difference_update(scope.other_active_ids)
        if scope.preserved_model_run_ids or scope.preserved_instruction_message_ids:
            if self.service._audit_log is not None:
                try:
                    for ev in self.service._audit_log.read_events():
                        eid = getattr(ev, "event_id", None)
                        if eid in to_delete:
                            emeta = getattr(ev, "metadata", {}) or {}
                            m_run = emeta.get("model_run_id") or emeta.get("source_run_id")
                            inst = emeta.get("instruction_message_id")
                            if (m_run and m_run in scope.preserved_model_run_ids) or (inst and inst in scope.preserved_instruction_message_ids):
                                to_delete.discard(eid)
                except Exception as exc:
                    # Without the events the rollback cannot tell which ones
                    # describe a run or message that survives. It keeps them
                    # all, as recorded in the degraded-retention marker,
                    # rather than delete the record of something that stays.
                    if to_delete:
                        self._emit_degraded_audit_marker(exc, set(to_delete))
                        to_delete.clear()
        if self.service._audit_log is not None:
            audit_log = self.service._audit_log
            snapshot_error = self.pre_audit_log_snapshot_error
            if snapshot_error is not None and self.modified_audit_event_ids:
                rollback_errors.append(
                    RuntimeError(
                        f"Audit log snapshot failed ({type(snapshot_error).__name__}); "
                        "the audit events this operation changed could not be restored"
                    )
                )
            if self._step3_succeeded:
                try:
                    if to_delete:
                        audit_log.delete_events(to_delete)
                    modified_log_ids = self.modified_audit_event_ids & self.pre_audit_log_events.keys()
                    if modified_log_ids:
                        audit_log.restore_existing_events(
                            {event_id: self.pre_audit_log_events[event_id] for event_id in modified_log_ids},
                            deleted_event_ids=to_delete,
                        )
                except Exception as e:
                    rollback_errors.append(e)
            elif to_delete:
                step3_error = scope.store_error
                step3_inner_errors = scope.store_errors
                effective_error = step3_error if step3_error is not None else (step3_inner_errors[0] if step3_inner_errors else "TrustStoreError")
                self._emit_degraded_audit_marker(effective_error, to_delete)


class _BasketCheckpoint(_MutationCheckpoint):
    """A checkpoint for an action that changes the basket itself.

    The base snapshot follows documents. The basket is held in memory, in two
    project metadata rows and in its lifecycle rows, and nothing registers any
    of the three with a checkpoint. They are snapshotted whole here and put
    back on rollback; without that a rolled-back basket action keeps its
    change and loses only the record of it.
    """

    _BASKET_METADATA_KEYS = ("manual_basket_snapshot_v1", _DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY)

    def _take_snapshot(self, service: ExegesisAppService, *args: Any, **kwargs: Any) -> None:
        basket = service.state.basket
        self._basket_in_memory = replace(basket, items=list(basket.items))
        self.pending_manual_basket_basis: dict[str, bytes] | None = None
        self.pending_promotion_basket_basis: _PromotionBasketBasis | None = None
        self._basket_stored: _BasketRollbackSnapshot | None = None
        store = self._basket_checkpoint_store()
        db = getattr(store, "db", None) if store is not None else None
        self._basket_db = db
        self._basket_store_discarded = False
        if db is not None:
            with _checkpoint_store_connection(db, mode="read_only") as conn:
                self._basket_stored = _snapshot_checkpoint_basket(conn, self._BASKET_METADATA_KEYS)
        super()._take_snapshot(service, *args, **kwargs)

    def _basket_checkpoint_store(self) -> ProjectStore | None:
        opening = self._bound_checkpoint_opening
        return self.service._project_store if opening is None else opening

    def _mark_basket_store_discarded(self, db: object) -> None:
        self._basket_store_discarded = db is self._basket_db

    def _restore_trust_store(self, scope: _RollbackScope) -> None:
        durable_ids = scope.rollback_db_event_ids
        store = self._basket_checkpoint_store()
        if (
            self._basket_store_discarded
            and getattr(store, "db", None) is self._basket_db
            and durable_ids is not None
            and not self.modified_audit_event_ids
        ):
            # The executor discarded this exact store's unpublished Basket
            # image. Preserve durable events when cleaning up the audit mirror.
            protected_ids = durable_ids | self.pre_db_audit_provenance_event_ids
            scope.to_delete.difference_update(protected_ids)
            scope.to_delete.difference_update(
                sanitize_audit_event_id(event_id)
                for event_id in protected_ids if isinstance(event_id, str) and event_id.strip()
            )
            self._step3_succeeded = True
            return
        super()._restore_trust_store(scope)

    def release(self) -> None:
        manual_basis = self.pending_manual_basket_basis if self._is_active else None
        promotion_basis = self.pending_promotion_basket_basis if self._is_active else None
        self.pending_manual_basket_basis = None
        self.pending_promotion_basket_basis = None
        super().release()
        service = self.service
        store = self._basket_checkpoint_store()
        if store is None or (manual_basis is None and promotion_basis is None):
            return
        if store is not service._project_store:
            # The basis describes the admitted opening's Basket, never another project's.
            return
        transaction_mode = getattr(store.db, "current_transaction_mode", None)
        published = callable(transaction_mode) and transaction_mode() is None
        if manual_basis is not None:
            if service._manual_basket_batch is not None:
                service._manual_basket_batch[:] = [manual_basis]
            elif published:
                service._manual_basket_basis = manual_basis
        if promotion_basis is not None:
            if service._promotion_basket_batch is not None:
                service._promotion_basket_batch[:] = [promotion_basis]
            elif published:
                service._promotion_basket_basis = promotion_basis

    def _do_rollback(self, *args: Any, **kwargs: Any) -> None:
        failures: list[Exception] = []
        try:
            super()._do_rollback(*args, **kwargs)
        except Exception as exc:
            failures.append(exc)
        try:
            self._restore_basket()
        except Exception as exc:
            failures.append(exc)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise RuntimeError("Multiple rollback cleanup errors: " + "; ".join(str(e) for e in failures))

    def _restore_basket(self) -> None:
        service = self.service
        stored = self._basket_stored
        store = self._basket_checkpoint_store()
        db = getattr(store, "db", None) if store is not None else None
        if stored is not None and db is not None:
            # A write connection publishes the store again, so one is opened
            # only when the stored basket is not what the snapshot holds.
            with _checkpoint_store_connection(db, mode="read_only") as conn:
                needed = _checkpoint_basket_needs_restore(conn, stored)
            if needed:
                with _checkpoint_store_connection(db, mode="write") as conn:
                    _restore_checkpoint_basket(conn, stored)
        # In memory last: if the store could not be put back, the basket shown
        # stays the one the store holds.
        service.state.basket = replace(self._basket_in_memory, items=list(self._basket_in_memory.items))


class _SaveDocumentCheckpoint(_MutationCheckpoint):
    """Undo an existing-document save and its optional CLI relabel."""

    _ACTION = "save_document"
    _RESPONSE = "action.response.save_document"
    _OBSERVATIONS = ("document.saved", "document.hand_edited", "workflow.provenance_captured", _RESPONSE)
    _RESERVED_WRITE_ID = False
    _RESTORE_EDITOR = True

    @classmethod
    def for_save(
        cls, service: ExegesisAppService, doc_id: str | None, *, request_id: str | None,
    ) -> _MutationCheckpoint:
        db = service._open_trust_db()
        if (
            doc_id is not None and isinstance(db, TrustStoreDB) and db.current_transaction_mode() is None
            and not service._operation_active_checkpoints()
            and service._pending_document_mutation_metadata is None and not service._unpersisted_applied_patches
            and db.resolve_active_document_id(doc_id) is not None
        ):
            return cls(service, doc_id=doc_id, request_id=request_id)
        return _MutationCheckpoint(service, doc_id=doc_id, request_id=request_id)

    @classmethod
    def for_cli_edit(
        cls, service: ExegesisAppService, label: str, new_label: str, request_id: str,
    ) -> _SaveDocumentCheckpoint:
        db = service._require_trust_db()
        if (
            db.current_transaction_mode() is not None or service._operation_active_checkpoints()
            or service._pending_document_mutation_metadata is not None or service._unpersisted_applied_patches
        ):
            raise ValueError("Cannot relabel and edit during another document operation.")
        return cls(service, doc_id=label, new_doc_id=new_label, request_id=request_id)

    def _take_snapshot(self, service: ExegesisAppService, doc_id: str | None, *args: Any, **kwargs: Any) -> None:
        opening = self._bound_checkpoint_opening
        self._save_db = service._open_trust_db() if opening is None else opening.db
        self._save_event_id: str | None = None
        self._rename_event_id: str | None = None
        self._response_source = "cli" if self.new_doc_id else None
        self._editor = service.state.document
        self._before_save = copy.deepcopy(self._editor)
        self._before_open_document = service.state.project.open_document_id
        self._before_provenance = service._last_workflow_provenance
        self._before_version_link = service._last_version_link
        with _checkpoint_store_connection(self._save_db, mode="read_only") as conn:
            self._project_id = self._save_db.get_project_id(conn=conn)
            self._document_id = self._save_db.resolve_active_document_id(doc_id)
            self._basis = self._active_save_binding(conn)
            if self._basis is None or not self._basis[1]:
                raise ValueError("cannot bind the save to an existing document version")
            if self.new_doc_id:
                self.doc_ids.append(self.new_doc_id)
                self._snapshot_project_connection = conn
                try:
                    self._snapshot_retrieval_index(service)
                finally:
                    self._snapshot_project_connection = None

    def _active_save_binding(self, conn: sqlite3.Connection) -> Any:
        return _read_checkpoint_active_save_binding(conn, self._document_id)

    def assert_target(self) -> None:
        db = self._save_db
        with _checkpoint_store_connection(db, mode="read_only") as conn:
            if (
                db.get_project_id(conn=conn) != self._project_id or self._active_save_binding(conn) != self._basis
                or db.resolve_active_document_id(self.doc_id) != self._document_id
            ):
                raise ValueError("the document head changed before save")

    def capture_write(self, receipt: dict[str, object]) -> None:
        event_id = receipt.get("event_id")
        if not isinstance(event_id, str) or receipt.get("document_id") != self._document_id:
            raise RuntimeError("could not bind the signed write to the save target")
        # Copy the id before the enclosing encrypted publication can clear the receipt.
        self._save_event_id = event_id

    def capture_rename(self, receipt: dict[str, object]) -> None:
        event_id = receipt.get("event_id")
        if not isinstance(event_id, str) or receipt.get("document_id") != self._document_id:
            raise RuntimeError("could not bind the signed relabel to the save target")
        self._rename_event_id = event_id

    def capture_canonical_indexing_events(self, event_id: str) -> None:
        """Keep indexing transitions from a published write in its signed history."""

    def belongs_to_target(self, name: str, metadata: Any) -> bool:
        if name == "document.renamed":
            return bool(
                self._rename_event_id and self.request_id and isinstance(metadata, dict)
                and metadata.get("request_id") == self.request_id
                and metadata.get("canonical_mutation_event_id") == self._rename_event_id
            )
        return bool(
            name in self._OBSERVATIONS and isinstance(metadata, dict) and self.request_id
            and metadata.get("request_id") == self.request_id
            and (name != self._RESPONSE or metadata.get("status") == "completed")
        )

    def _do_rollback(
        self, captured_audit_event_ids: set[str] | None = None,
        rollback_db_event_ids: set[str] | None = None, rollback_log_event_ids: set[str] | None = None,
    ) -> None:
        service = self.service
        db = self._save_db
        opening = self._bound_checkpoint_opening
        if (service._open_trust_db() if opening is None else opening.db) is not db:
            raise RuntimeError("cannot verify failed save in its original project")
        label, prior_head, prior_content = self._basis
        version_id = None
        with db.action_audit_publication():
            with db.store_transaction(readonly=True) as transaction:
                conn = transaction.conn
                if db.get_project_id(conn=conn) != self._project_id:
                    raise RuntimeError("failed save project identity changed")
                publication = db.read_checkpoint_save_publication(
                    conn,
                    self._save_event_id,
                    relabel_requested=bool(self.new_doc_id),
                    relabel_event_id=self._rename_event_id,
                )
                if publication is CheckpointSavePublication.RELABEL_MISMATCH:
                    raise RuntimeError("cannot verify both mutations of the failed edit and relabel")
                published = publication is CheckpointSavePublication.WRITE_PRESENT
                if not published and not self._RESERVED_WRITE_ID and not db.checkpoint_save_matches_current_head(
                    conn, self._document_id, self._basis, read_binding=self._active_save_binding,
                ):
                    raise RuntimeError("cannot prove the failed save was unpublished")
            scope = self._rollback_scope(captured_audit_event_ids, rollback_db_event_ids, rollback_log_event_ids)
            if self._response_source and rollback_db_event_ids:
                # The executor writes this response directly. A publication
                # error can still leave its completed outcome on disk.
                with db.store_transaction(readonly=True) as transaction:
                    conn = transaction.conn
                    responses = _read_checkpoint_completed_response_ids(
                        conn, self._RESPONSE, self.request_id, self._response_source,
                    )
                scope.to_delete.update(
                    event_id for event_id in responses
                    if event_id in rollback_db_event_ids and event_id not in scope.other_active_ids
                )
            if published:
                failed_event_id = self._save_event_id
                assert failed_event_id is not None
                try:
                    with db.store_transaction(readonly=False) as transaction:
                        conn = transaction.conn
                        version_id = db.apply_checkpoint_save_compensation(
                            conn, self._document_id, failed_event_id, prior_head,
                            failed_rename_event_id=self._rename_event_id,
                        )
                except Exception:
                    with db.store_transaction(readonly=True) as transaction:
                        conn = transaction.conn
                        reloaded = db.read_checkpoint_save_compensation(
                            conn, self._document_id, db.checkpoint_save_compensation_event_id(failed_event_id),
                            failed_event_id, self._rename_event_id,
                            self._basis, read_binding=self._active_save_binding,
                        )
                        if not reloaded:
                            raise
                        version_id = reloaded[0]
                self._record_compensated_write(version_id, label, prior_content)

            if self._rename_event_id:
                with db.store_transaction(readonly=True) as transaction:
                    conn = transaction.conn
                    alternate_occupied = _checkpoint_has_active_label(conn, self.new_doc_id)
                if not alternate_occupied:
                    self._restore_retrieval_index(scope)
            self._remove_save_observations(scope)
            if self._RESTORE_EDITOR and service.state.document is self._editor:
                if version_id is not None:
                    self._before_save.last_saved_version_id = version_id
                service.state.document = self._before_save
                if self.new_doc_id and service.state.project.open_document_id == self.new_doc_id:
                    service.state.project.open_document_id = self._before_open_document
            if self.new_doc_id:
                service.list_project_items()
            self._restore_save_provenance()
            if scope.errors:
                raise scope.errors[0]

    def _remove_save_observations(self, scope: _RollbackScope) -> None:
        if not scope.to_delete:
            return
        with self._save_db.store_transaction(readonly=False) as transaction:
            conn = transaction.conn
            _delete_checkpoint_save_observation_rows(
                conn, scope.to_delete, observations=self._OBSERVATIONS, rename_event_id=self._rename_event_id,
            )
        if self.service._audit_log is not None:
            self.service._audit_log.delete_events(scope.to_delete)

    def _restore_save_provenance(self) -> None:
        provenance = self.service._last_workflow_provenance
        trace = provenance.get("app_action")
        if provenance.get("action") == self._ACTION and isinstance(trace, dict) and trace.get("request_id") == self.request_id:
            self.service._last_workflow_provenance = self._before_provenance
            self.service._last_version_link = self._before_version_link

    def _record_compensated_write(self, version_id: str, label: str, content: str) -> None:
        service = self.service
        service._record_durable_version_publication(version_id)
        service._register_published_document_row_with_active_checkpoints(
            self._document_id, opening=self._bound_checkpoint_opening,
        )
        service._index_written_document_text(label, content)


class _RevisionPrerequisiteSaveCheckpoint(_SaveDocumentCheckpoint):
    """Own the independently published Save inside one confirmed Revise."""

    @classmethod
    def for_revision(
        cls, service: ExegesisAppService, label: str, parent: AppActionRequest, opening: ProjectStore,
    ) -> _MutationCheckpoint:
        checkpoint = super().for_save(service, label, request_id=parent.request_id)
        if isinstance(checkpoint, cls):
            checkpoint._revision_action = parent.action_id
            checkpoint._response_source = parent.source
            checkpoint._opening = opening
            checkpoint._editor_document_id = checkpoint._editor.current_document_id
            checkpoint._borrowed = False
            checkpoint._rollback_attempted = False
        return checkpoint

    def take_save(
        self, request: AppActionRequest, enclosing: dict[str, Any], opening: ProjectStore | None,
    ) -> bool:
        if (
            enclosing.get("action_id") != self._revision_action
            or enclosing.get("request_id") != self.request_id or enclosing.get("source") != self._response_source
        ):
            return False
        if (
            self._borrowed or opening is not self._opening or self.service.state.document is not self._editor
            or request.action_id != self._ACTION or request.confirmed is not True
            or request.request_id != self.request_id or request.source != self._response_source
            or request.payload.get("document_id") != self._editor_document_id
            or self._editor.current_document_id != self._editor_document_id or request.payload.get("content") is not None
        ):
            raise ValueError("The revision prerequisite no longer owns this Save.")
        self._borrowed = True
        return True

    def belongs_to_target(self, name: str, metadata: Any) -> bool:
        return super().belongs_to_target(name, metadata) and (
            name != "workflow.provenance_captured" or metadata.get("action") == self._ACTION
        )

    def rollback(self) -> None:
        # The nested dispatcher can already have handled a failed Save.
        if not self._rollback_attempted:
            self._rollback_attempted = True
            super().rollback()


class _RevisionAfterSaveCheckpoint(_MutationCheckpoint):
    """Roll back the proposal before compensating its durable editor prerequisite."""

    def __init__(self, prerequisite: _RevisionPrerequisiteSaveCheckpoint) -> None:
        self._prerequisite = prerequisite
        # Seal the Save's captures before snapshotting the proposal, so its
        # immutable version and event are part of the proposal's starting state.
        prerequisite.release()
        super().__init__(prerequisite.service, doc_id=prerequisite.doc_id, request_id=prerequisite.request_id)

    def rollback(self) -> None:
        try:
            super().rollback()
        finally:
            self._prerequisite.rollback()


class _SessionSnapshotCheckpoint(_SaveDocumentCheckpoint):
    """Recover one signed session snapshot write while preserving the editor and index."""

    _ACTION = "save_session_snapshot"
    _RESPONSE = "action.response.save_session_snapshot"
    _OBSERVATIONS = ("workflow.action.save_session_snapshot", "session.snapshot_saved", "workflow.provenance_captured", _RESPONSE)
    _RESTORE_EDITOR = False

    def __init__(
        self, service: ExegesisAppService, db: TrustStoreDB, label: str,
        document: tuple[str, str, str, str] | None,
        *, request_id: str,
    ) -> None:
        self._save_db = db
        self._create_event_id = str(uuid.uuid4()) if document is None else None
        self._document_id: str | None = None
        self._basis: tuple[str, str, str] | None = None
        if document is not None:
            self._document_id, document_label, head, content = document
            self._basis = (document_label, head, content)
        super().__init__(service, session_id=label, request_id=request_id)

    @classmethod
    def for_snapshot(
        cls, service: ExegesisAppService, label: str, *, request_id: str, opening: ProjectStore | None = None,
    ) -> _MutationCheckpoint:
        db = service._open_trust_db() if opening is None else opening.db
        if (
            isinstance(db, TrustStoreDB) and db.current_transaction_mode() is None
            and not service._operation_active_checkpoints()
            and current_executor_depth() == 1 and _current_request_id_var.get() == request_id
        ):
            with _checkpoint_store_connection(db, mode="read_only") as conn:
                binding = db.read_checkpoint_session_binding(conn, label)
                return cls(service, db, label, binding, request_id=request_id)
        return _MutationCheckpoint(service, session_id=label, request_id=request_id)

    def _take_snapshot(self, service: ExegesisAppService, doc_id: str | None, *args: Any, **kwargs: Any) -> None:
        db = self._save_db
        self._save_event_id: str | None = None
        self._rename_event_id = None
        self._response_source = None
        self._before_provenance = service._last_workflow_provenance
        self._before_version_link = service._last_version_link
        workflow = service.state.workflow
        self._workflow = workflow
        self._command_count = len(workflow.command_history)
        self._action_count = len(workflow.action_records)
        self._compacted = self._compaction_state()
        self._published_session_item: ProjectItem | None = None
        self._previous_session_item: ProjectItem | None = None
        with _checkpoint_store_connection(db, mode="read_only") as conn:
            self._project_id = db.get_project_id(conn=conn)
            if self._basis is None:
                return
            label, head, _ = self._basis
            self._prior_version = db.read_checkpoint_session_predecessor_version(
                conn, self._document_id, label, head,
            )

    def write_snapshot(self, content: str, *, opening: ProjectStore | None = None) -> None:
        current = self.service._project_store
        if opening is not None and opening is not current:
            raise RuntimeError("The action's project opening is no longer current.")
        store = current if opening is None else opening
        if self._create_event_id is not None:
            self._write_snapshot_root(content, self._create_event_id, store)
        else:
            self._write_snapshot_replacement(content, store)

    def _write_snapshot_root(self, content: str, event_id: str, store: ProjectStore) -> None:
        db = self._save_db
        service = self.service
        with (
            _checkpoint_store_connection(db, mode="write") as conn,
            service._capture_document_mutation("document.written", project_db=db) as receipt,
        ):
            if db.get_project_id(conn=conn) != self._project_id:
                raise ValueError("session project changed before snapshot creation")
            if isinstance(store, ProjectStore) and store.db is db:
                publication = store.publish_checkpoint_session_snapshot_root(
                    conn, self.session_id, content, event_id=event_id, receipt=receipt,
                )
                document_id = publication.document_id
                version_id = publication.version_id
            else:
                store._write_session_snapshot_root(self.session_id, content, event_id=event_id)
                document_id = receipt.get("document_id")
                if receipt.get("event_id") != event_id or not isinstance(document_id, str):
                    raise RuntimeError("cannot bind the signed receipt to the created session")
                version_id, _ = db._failed_create_root(conn, document_id, event_id)
        service._register_document_version_with_active_checkpoints(version_id)
        service._register_published_document_row_with_active_checkpoints(document_id)

    def _write_snapshot_replacement(self, content: str, store: ProjectStore) -> None:
        db = self._save_db
        service = self.service
        assert self._basis is not None
        label, head, _ = self._basis
        with (
            _checkpoint_store_connection(db, mode="write") as conn,
            service._capture_document_mutation("document.written", project_db=db) as receipt,
        ):
            if (
                db.get_project_id(conn=conn) != self._project_id
                or not db.matches_checkpoint_session_binding(conn, self._document_id, self.session_id, self._basis)
            ):
                raise ValueError("session head changed before snapshot replacement")
            store.write_document(label, content)
            event_id = receipt.get("event_id")
            if not isinstance(event_id, str) or receipt.get("document_id") != self._document_id:
                raise RuntimeError("cannot bind snapshot replacement receipt to its active session")
            version_id = db.read_checkpoint_session_replacement_version(
                conn, self._document_id, label, event_id,
                predecessor_event_id=head, predecessor_version_id=self._prior_version, content=content,
            )
            self.capture_write(receipt)
        service._register_document_version_with_active_checkpoints(version_id)
        service._register_published_document_row_with_active_checkpoints(self._document_id)

    def _compaction_state(self) -> tuple[Any, ...]:
        workflow = self._workflow
        return (
            tuple(workflow.compacted_action_records), workflow.compacted_action_count,
            workflow.compacted_context_summary,
        )

    def capture_session_view(self, replacement: ProjectItem, previous: ProjectItem | None) -> None:
        self._published_session_item = replacement
        self._previous_session_item = previous

    def capture_terminal_response(self, event_id: str) -> None:
        """Track the executor's exact response even if its sink raises after writing."""
        self.captured_audit_event_ids.add(event_id)

    def belongs_to_target(self, name: str, metadata: Any) -> bool:
        if not super().belongs_to_target(name, metadata):
            return False
        if name == "workflow.provenance_captured":
            return metadata.get("action") == self._ACTION
        return True

    def _record_compensated_write(self, version_id: str, label: str, content: str) -> None:
        self.service._record_durable_version_publication(version_id)
        self.service._register_published_document_row_with_active_checkpoints(self._document_id)

    def _do_rollback(
        self, captured_audit_event_ids: set[str] | None = None,
        rollback_db_event_ids: set[str] | None = None, rollback_log_event_ids: set[str] | None = None,
    ) -> None:
        if self._create_event_id is None:
            super()._do_rollback(captured_audit_event_ids, rollback_db_event_ids, rollback_log_event_ids)
        else:
            self._rollback_snapshot_root(
                self._create_event_id, captured_audit_event_ids, rollback_db_event_ids, rollback_log_event_ids,
            )
        workflow = self._workflow
        if self.service.state.workflow is not workflow or self._compaction_state() != self._compacted:
            raise RuntimeError("session workflow history changed during snapshot replacement")
        # Existing compaction owns the compact prefix. The failed request owns
        # only the command and action appended after this checkpoint began.
        records = workflow.action_records
        commands = workflow.command_history
        if len(records) > self._action_count:
            record = records[self._action_count]
            if record.action != self._ACTION or record.request.get("session_id") != self.session_id:
                raise RuntimeError("session snapshot lost ownership of its workflow record")
            del records[self._action_count]
        if len(commands) > self._command_count and commands[self._command_count] == self._ACTION:
            del commands[self._command_count]
        sessions = self.service.state.project.sessions
        for index, item in enumerate(sessions):
            if item is self._published_session_item:
                if self._previous_session_item is None:
                    del sessions[index]
                else:
                    sessions[index] = self._previous_session_item
                break

    def _rollback_snapshot_root(
        self, event_id: str, captured_audit_event_ids: set[str] | None,
        rollback_db_event_ids: set[str] | None, rollback_log_event_ids: set[str] | None,
    ) -> None:
        db = self._save_db
        if self.service._open_trust_db() is not db:
            raise RuntimeError("cannot verify failed session creation in its original project")
        with db.action_audit_publication():
            with db.store_transaction(readonly=True) as transaction:
                conn = transaction.conn
                if db.get_project_id(conn=conn) != self._project_id:
                    raise RuntimeError("failed session creation project identity changed")
                document_id = db.read_checkpoint_session_root_document_id(conn, self.session_id, event_id)
            if document_id is not None:
                db.compensate_failed_create(document_id, event_id)
                self.service._register_published_document_row_with_active_checkpoints(document_id)
            scope = self._rollback_scope(captured_audit_event_ids, rollback_db_event_ids, rollback_log_event_ids)
            self._remove_save_observations(scope)
            self._restore_save_provenance()
            if scope.errors:
                raise scope.errors[0]


class _ReplaceImportCheckpoint(_SaveDocumentCheckpoint):
    """Restore the authenticated predecessor of one confirmed import replacement."""

    _ACTION = "import_markdown_document"
    _RESPONSE = "action.response.import_markdown_document"
    _OBSERVATIONS = ("document.imported", "workflow.provenance_captured", _RESPONSE)
    _RESERVED_WRITE_ID = True
    _RESTORE_EDITOR = False

    @classmethod
    def for_import(
        cls, service: ExegesisAppService, label: str, request: AppActionRequest,
        *, opening: ProjectStore | None = None,
    ) -> _ReplaceImportCheckpoint:
        db = service._require_trust_db() if opening is None else opening.db
        if db.current_transaction_mode() is not None or service._operation_active_checkpoints():
            raise ValueError("Cannot replace a document during another document operation.")
        with _checkpoint_store_connection(db, mode="read_only"):
            if db.resolve_active_document_id(label) is None:
                raise FileNotFoundError("Import replacement requires an active target.")
            checkpoint = cls(service, doc_id=label, request_id=request.request_id, opening=opening)
            checkpoint._response_source = request.source
            return checkpoint

    def _take_snapshot(self, service: ExegesisAppService, doc_id: str | None, *args: Any, **kwargs: Any) -> None:
        super()._take_snapshot(service, doc_id, *args, **kwargs)
        self._save_event_id = str(uuid.uuid4())
        self.replacement = _ImportReplacementBinding(self._document_id, self._basis[1], self._save_event_id)

    def belongs_to_target(self, name: str, metadata: Any) -> bool:
        if not super().belongs_to_target(name, metadata):
            return False
        if name == "document.imported":
            return metadata.get("canonical_mutation_event_id") == self.replacement.event_id
        if name == "workflow.provenance_captured":
            return metadata.get("action") == self._ACTION
        return True


class _CreateDocumentCheckpoint(_MutationCheckpoint):
    _ACTION = "create_document"
    _RESPONSE = "action.response.create_document"
    _DOCUMENT_OBSERVATIONS = ("document.created",)
    _WORKFLOW_OBSERVATIONS: tuple[str, ...] = ()
    _NESTED_PROVENANCE_ACTIONS: tuple[str, ...] = ()

    def _take_snapshot(self, service: ExegesisAppService, doc_id: str | None, *args: Any, **kwargs: Any) -> None:
        self.create_event_id = str(uuid.uuid4())
        opening = self._bound_checkpoint_opening
        self._create_db = service._require_trust_db() if opening is None else opening.db
        with _checkpoint_store_connection(self._create_db, mode="read_only") as conn:
            self._create_project_id = self._create_db.get_project_id(conn=conn)
            self._snapshot_project_connection = conn
            try:
                super()._take_snapshot(service, doc_id, *args, **kwargs)
            finally:
                self._snapshot_project_connection = None

    def belongs_to_target(self, name: str, metadata: Any) -> bool:
        if not self.request_id or not isinstance(metadata, dict) or metadata.get("request_id") != self.request_id:
            return False
        if name in self._DOCUMENT_OBSERVATIONS:
            return metadata.get("canonical_mutation_event_id") == self.create_event_id
        if name in self._WORKFLOW_OBSERVATIONS:
            return True
        if name == "workflow.provenance_captured":
            return self._owns_provenance_action(metadata.get("action"))
        if name == self._RESPONSE:
            return metadata.get("status") == "completed"
        return (
            name == "instruction.app_action.recorded"
            and metadata.get("instruction_message_id") in self.created_instruction_message_ids
        )

    def _owns_provenance_action(self, action: object) -> bool:
        return action == self._ACTION or action in self._NESTED_PROVENANCE_ACTIONS

    def _restore_create_provenance(self) -> None:
        self.service._last_workflow_provenance = self.orig_last_workflow_provenance

    def _do_rollback(
        self, captured_audit_event_ids: set[str] | None = None,
        rollback_db_event_ids: set[str] | None = None, rollback_log_event_ids: set[str] | None = None,
    ) -> None:
        service = self.service
        db = self._create_db
        opening = self._bound_checkpoint_opening
        if (service._open_trust_db() if opening is None else opening.db) is not db:
            raise RuntimeError("cannot verify failed creation in its original project")
        scope = self._rollback_scope(captured_audit_event_ids, rollback_db_event_ids, rollback_log_event_ids)
        with db.action_audit_publication():
            with db.store_transaction(readonly=True) as transaction:
                conn = transaction.conn
                if db.get_project_id(conn=conn) != self._create_project_id:
                    raise RuntimeError("failed creation project identity changed")
                published = _read_checkpoint_create_publication(conn, self.create_event_id)
            if published:
                name, raw = published
                root = json.loads(raw)
                document_id = root.get("document_id")
                if name != "document.written" or root.get("label") != self.doc_id or not isinstance(document_id, str):
                    raise RuntimeError("failed creation does not match its signed target")
                self._retire_created_document(document_id)
                service._register_published_document_row_with_active_checkpoints(document_id)
            self._restore_create_projection(scope, published=published is not None)
            self._remove_provisional_create_evidence(scope, unpublished=published is None)
            provenance = service._last_workflow_provenance
            trace = provenance.get("app_action")
            if self._owns_provenance_action(provenance.get("action")) and isinstance(trace, dict) and trace.get("request_id") == self.request_id:
                self._restore_create_provenance()
            if scope.errors:
                raise scope.errors[0]

    def _restore_create_projection(self, scope: _RollbackScope, *, published: bool) -> None:
        if published:
            self._restore_retrieval_index(scope)
            self.service.list_project_items()

    def _retire_created_document(self, document_id: str) -> None:
        self._create_db.compensate_failed_create(document_id, self.create_event_id)

    def _remove_provisional_create_evidence(self, scope: _RollbackScope, *, unpublished: bool) -> None:
        captured_relay_ids: set[str] = set()
        with self._create_db.store_transaction(readonly=False) as transaction:
            conn = transaction.conn
            if unpublished and (self.created_model_run_ids or self.created_instruction_message_ids):
                schema = frozenset((
                    CheckpointTable.AUDIT,
                    CheckpointTable.MODEL_RUNS,
                    CheckpointTable.PROPOSALS,
                    CheckpointTable.INSTRUCTIONS,
                    CheckpointTable.INSTRUCTION_REQUEST_BINDINGS,
                ))
                self._decode_audit_rows(conn, schema, scope)
                self._restore_model_runs(conn, schema, scope)
                self._restore_instruction_messages(conn, schema, scope)
                removed_instructions = (
                    self.created_instruction_message_ids - self.pre_db_instruction_message_ids
                    - scope.preserved_instruction_message_ids - scope.other_active_inst_ids
                )
                captured_relay_ids = {
                    event_id for instruction_id in removed_instructions
                    for event_id, _ in scope.audit_events_by_instruction_id.get(instruction_id, ())
                    if event_id in scope.to_delete
                }
            # A completed response can reach the encrypted store before the
            # executor catches the write error, outside the service's relay.
            event_names = (
                *self._DOCUMENT_OBSERVATIONS,
                *self._WORKFLOW_OBSERVATIONS,
                "workflow.provenance_captured",
                self._RESPONSE,
            )
            rows = _read_checkpoint_provisional_create_audit_rows(conn, event_names, self.request_id)
            db_ids = set()
            for event_id, name, raw in rows:
                if (
                    event_id in (scope.rollback_db_event_ids or ())
                    and event_id not in self.pre_db_audit_provenance_event_ids
                    and event_id not in scope.other_active_ids
                    and self.belongs_to_target(name, json.loads(raw))
                ):
                    db_ids.add(event_id)
            scope.to_delete.difference_update(scope.rollback_db_event_ids or ())
            scope.to_delete.update(db_ids | captured_relay_ids)
            scope.to_delete.difference_update(self.pre_db_audit_provenance_event_ids)
            _delete_checkpoint_provisional_create_audit_rows(conn, db_ids)
        self._restore_audit_log(scope)


class _SaveToProjectCheckpoint(_CreateDocumentCheckpoint):
    _ACTION = "save_to_project"
    _RESPONSE = "action.response.save_to_project"
    _WORKFLOW_OBSERVATIONS = ("workflow.action.save_to_project", "workflow.save_to_project")
    _NESTED_PROVENANCE_ACTIONS = ("create_document",)

    def _restore_create_projection(self, scope: _RollbackScope, *, published: bool) -> None:
        super()._restore_create_projection(scope, published=published)
        workflow = self.service.state.workflow
        if workflow.command_history == [*self.orig_command_history, self._ACTION]:
            workflow.command_history.pop()
        records = workflow.action_records
        if records and records[-1].action == self._ACTION and records[:-1] == self.orig_action_records:
            records.pop()

    def _restore_create_provenance(self) -> None:
        super()._restore_create_provenance()
        self.service._last_version_link = self.orig_last_version_link


class _ImportDocumentCheckpoint(_CreateDocumentCheckpoint):
    _ACTION = "import_markdown_document"
    _RESPONSE = "action.response.import_markdown_document"
    _DOCUMENT_OBSERVATIONS = ("document.imported",)


class _CreateOnSaveCheckpoint(_CreateDocumentCheckpoint):
    """Track the new document and the working state of a CLI Save to a free label."""

    _ACTION = "save_document"
    _RESPONSE = "action.response.save_document"
    _DOCUMENT_OBSERVATIONS = ("document.saved", "document.hand_edited")

    @classmethod
    def for_cli_edit(cls, service: ExegesisAppService, label: str, request_id: str) -> _CreateOnSaveCheckpoint:
        db = service._require_trust_db()
        if (
            db.current_transaction_mode() is not None or service._operation_active_checkpoints()
            or service._pending_document_mutation_metadata is not None or service._unpersisted_applied_patches
        ):
            raise ValueError("Cannot create a document during another document operation.")
        return cls(service, doc_id=label, request_id=request_id)

    def _take_snapshot(self, service: ExegesisAppService, doc_id: str | None, *args: Any, **kwargs: Any) -> None:
        self._prior_editor = service.state.document
        self._prior_open_document = service.state.project.open_document_id
        self._provisional_editor: DocumentState | None = None
        self.indexing_started = False
        super()._take_snapshot(service, doc_id, *args, **kwargs)

    def open_provisional_editor(self, editor: DocumentState) -> None:
        self._provisional_editor = editor
        self.service.state.project.open_document_id = self.doc_id
        self.service.state.document = editor

    def _restore_create_projection(self, scope: _RollbackScope, *, published: bool) -> None:
        if not published and self.indexing_started:
            with self._create_db.store_transaction(readonly=True) as transaction:
                conn = transaction.conn
                active_label = _checkpoint_has_active_label(conn, self.doc_id)
            if not active_label:
                self._restore_retrieval_index(scope)
        super()._restore_create_projection(scope, published=published)
        if self.service.state.document is self._provisional_editor:
            self.service.state.document = self._prior_editor
            if self.service.state.project.open_document_id == self.doc_id:
                self.service.state.project.open_document_id = self._prior_open_document


class _RelabelDocumentCheckpoint(_MutationCheckpoint):
    """Recover a standalone AppAction relabel by compensating its exact signed event."""

    def __init__(
        self, service: ExegesisAppService, document_id: str, destination: str, action: str, observation: str, *,
        request_id: str | None, opening: ProjectStore | None = None,
    ) -> None:
        self.observation = observation
        self.response_name = f"action.response.{action}"
        self.indexing_started = False
        super().__init__(service, doc_id=document_id, new_doc_id=destination, request_id=request_id, opening=opening)

    def _take_snapshot(self, service: ExegesisAppService, doc_id: str | None, *args: Any, **kwargs: Any) -> None:
        opening = self._bound_checkpoint_opening
        self.db = service._require_trust_db() if opening is None else opening.db
        self.rename_event_id: str | None = None
        self.editor = service.state.document
        self.editor_id = self.editor.current_document_id
        self.open_document_id = service.state.project.open_document_id
        with _checkpoint_store_connection(self.db, mode="read_only") as conn:
            self.project_id = self.db.get_project_id(conn=conn)
            self.document_id = self.db.resolve_active_document_id(doc_id)
            basis = self.db.read_checkpoint_relabel_binding(conn, self.document_id)
            if not basis or not basis[1]:
                raise FileNotFoundError("Relabel requires an active document with a signed head.")
            self.original_label, self.previous_head = basis
            if self.new_doc_id is not None and self.new_doc_id != self.original_label:
                self.doc_ids.append(self.new_doc_id)
            self._snapshot_project_connection = conn
            try:
                self._snapshot_retrieval_index(service)
            finally:
                self._snapshot_project_connection = None

    def assert_target(self) -> None:
        with _checkpoint_store_connection(self.db, mode="read_only") as conn:
            if (
                self.db.get_project_id(conn=conn) != self.project_id
                or self.db.resolve_active_document_id(self.doc_id) != self.document_id
                or not self.db.matches_checkpoint_relabel_target(
                    conn, self.document_id, self.original_label, self.previous_head,
                )
            ):
                raise ValueError("The reviewed document changed before relabel.")

    def capture_rename(self, receipt: dict[str, object]) -> None:
        event_id = receipt.get("event_id")
        if not isinstance(event_id, str) or receipt.get("document_id") != self.document_id:
            raise RuntimeError("Could not bind the signed relabel to the reviewed document.")
        self.rename_event_id = event_id

    def belongs_to_target(self, name: str, metadata: Any) -> bool:
        return bool(
            self.request_id and isinstance(metadata, dict) and metadata.get("request_id") == self.request_id
            and (
                (name == self.response_name and metadata.get("status") == "completed")
                or (name == self.observation and self.rename_event_id
                    and metadata.get("canonical_mutation_event_id") == self.rename_event_id)
            )
        )

    def _do_rollback(
        self, captured_audit_event_ids: set[str] | None = None,
        rollback_db_event_ids: set[str] | None = None, rollback_log_event_ids: set[str] | None = None,
    ) -> None:
        event_id = self.rename_event_id
        if event_id is None:
            return
        service, db = self.service, self.db
        opening = self._bound_checkpoint_opening
        if (service._open_trust_db() if opening is None else opening.db) is not db:
            raise RuntimeError("Cannot verify failed relabel in its original project.")
        with db.action_audit_publication():
            with db.store_transaction(readonly=True) as transaction:
                conn = transaction.conn
                if db.get_project_id(conn=conn) != self.project_id:
                    raise RuntimeError("Failed relabel project identity changed.")
                publication = db.read_checkpoint_relabel_publication(conn, self.document_id, event_id)
                if publication is CheckpointRelabelPublication.ABSENT:
                    return
                if publication is not CheckpointRelabelPublication.EXACT_HEAD:
                    raise RuntimeError("Cannot compensate a relabel without its exact signed head.")
            try:
                compensated = db.compensate_failed_rename(self.document_id, self.new_doc_id, failed_rename_event_id=event_id)
            except Exception:
                with db.store_transaction(readonly=True) as transaction:
                    conn = transaction.conn
                    if not db.verify_checkpoint_relabel_compensation(
                        conn, self.document_id, self.original_label, event_id,
                    ):
                        raise
            else:
                if not compensated:
                    raise RuntimeError("Cannot compensate the exact signed relabel in its current state.")
            service._register_published_document_row_with_active_checkpoints(self.document_id)
            scope = self._rollback_scope(captured_audit_event_ids, rollback_db_event_ids, rollback_log_event_ids)
            if self.indexing_started:
                self._restore_retrieval_index(scope)
            store = service._project_store if opening is None else opening
            service._index_written_document_text(self.original_label, store.read_document(self.original_label)[1])
            if scope.to_delete:
                with db.store_transaction(readonly=False) as transaction:
                    conn = transaction.conn
                    _delete_checkpoint_relabel_observation_rows(
                        conn, scope.to_delete, request_id=self.request_id, response_name=self.response_name,
                        observation=self.observation, relabel_event_id=event_id,
                    )
                if service._audit_log is not None:
                    service._audit_log.delete_events(scope.to_delete)
        if service.state.document is self.editor and self.editor.current_document_id == self.new_doc_id:
            self.editor.current_document_id = self.editor_id
        if service.state.project.open_document_id == self.new_doc_id:
            service.state.project.open_document_id = self.open_document_id
        service.list_project_items()
        if scope.errors:
            raise scope.errors[0]


class _RestoreDocumentCheckpoint(_MutationCheckpoint):
    """Compensate an ordinary Restore without replacing published signed state."""

    provenance_action = "restore_trash_document"
    response_name = "action.response.restore_trash_document"

    def _take_snapshot(self, service: ExegesisAppService, doc_id: str | None, *args: Any, **kwargs: Any) -> None:
        self.db = service._require_trust_db()
        self.restore_id: str | None = None
        self.indexing_started = False
        self.provenance_before = service._last_workflow_provenance, service._last_version_link
        with _checkpoint_store_connection(self.db, mode="read_only") as conn:
            self.project_id = self.db.get_project_id(conn=conn)
            project_store = service._project_store
            canonical_store = isinstance(project_store, ProjectStore) and isinstance(self.db, TrustStoreDB)
            if canonical_store:
                binding = project_store.read_checkpoint_restore_binding(self.trash_id, conn=conn)
                self.document_id, self.original_label = binding.document_id, binding.original_label
            else:
                row = project_store._trash_row(self.trash_id)
                self.document_id, self.original_label = row["internal_id"], row["original_id"]
            self.doc_ids.append(self.original_label)
            if self.new_doc_id and self.new_doc_id != self.original_label:
                self.doc_ids.append(self.new_doc_id)
            if not canonical_store:
                heads = self.db._get_document_causal_heads(conn, self.document_id)
                if len(heads) != 1 or not self.db.verify_causal_envelope(heads[0], conn=conn):
                    raise ValueError("Restore requires an authenticated Trash head.")
            self._snapshot_project_connection = conn
            try:
                self._snapshot_retrieval_index(service)
            finally:
                self._snapshot_project_connection = None

    def capture_restore(self, receipt: dict[str, object]) -> None:
        event_id = receipt.get("event_id")
        if not isinstance(event_id, str) or receipt.get("document_id") != self.document_id:
            raise RuntimeError("Could not bind the signed Restore to the reviewed document.")
        self.restore_id = event_id

    def belongs_to_target(self, name: str, metadata: Any) -> bool:
        return bool(
            self.request_id and isinstance(metadata, dict) and metadata.get("request_id") == self.request_id
            and ((name == self.response_name and metadata.get("status") == "completed")
                 or (name == "workflow.provenance_captured" and metadata.get("action") == self.provenance_action)
                 or (name == "document.restored" and self.restore_id is not None
                     and metadata.get("canonical_mutation_event_id") == self.restore_id))
        )

    def _compensate_published_restore(self, restore_id: str) -> bool:
        return self.db.compensate_failed_restore(self.document_id, restore_id)

    def _do_rollback(
        self, captured_audit_event_ids: set[str] | None = None,
        rollback_db_event_ids: set[str] | None = None, rollback_log_event_ids: set[str] | None = None,
    ) -> None:
        restore_id = self.restore_id
        if restore_id is None:
            return
        service, db = self.service, self.db
        if service._open_trust_db() is not db:
            raise RuntimeError("Cannot verify failed Restore in its original project.")
        with db.action_audit_publication():
            with db.store_transaction(readonly=True) as transaction:
                conn = transaction.conn
                if db.get_project_id(conn=conn) != self.project_id:
                    raise RuntimeError("Failed Restore project identity changed.")
            if not self._compensate_published_restore(restore_id):
                return
            scope = self._rollback_scope(captured_audit_event_ids, rollback_db_event_ids, rollback_log_event_ids)
            if self.indexing_started:
                self._restore_retrieval_index(scope)
            if scope.to_delete:
                with db.store_transaction(readonly=False) as transaction:
                    conn = transaction.conn
                    _delete_checkpoint_provisional_restore_audit_rows(
                        conn,
                        scope.to_delete,
                        request_id=self.request_id,
                        response_name=self.response_name,
                        provenance_action=self.provenance_action,
                        restore_event_id=restore_id,
                    )
                if service._audit_log is not None:
                    service._audit_log.delete_events(scope.to_delete)
        trace = service._last_workflow_provenance.get("app_action")
        if isinstance(trace, dict) and trace.get("request_id") == self.request_id:
            service._last_workflow_provenance, service._last_version_link = self.provenance_before
        service.list_project_items()
        if scope.errors:
            raise scope.errors[0]


class _RestoreAsDocumentCheckpoint(_RestoreDocumentCheckpoint):
    """Track the reviewed source and its exact signed destination and retirement."""

    response_name = "action.response.restore_trash_document_as"

    def _take_snapshot(self, service: ExegesisAppService, doc_id: str | None, *args: Any, **kwargs: Any) -> None:
        self.source_indexing_started = False
        super()._take_snapshot(service, doc_id, *args, **kwargs)

    def capture_restore_as(self, root: dict[str, Any], retirement: dict[str, Any]) -> None:
        root_id, destination = root.get("event_id"), root.get("document_id")
        retirement_id = retirement.get("event_id")
        if (
            not isinstance(root_id, str) or not isinstance(destination, str) or not isinstance(retirement_id, str)
            or retirement.get("document_id") != self.document_id or self.document_id == destination
            or self.db.resolve_active_document_id(self.new_doc_id) != destination
        ):
            raise RuntimeError("Could not bind both signed Restore As events to the reviewed documents.")
        self.restore_id = root_id
        self.retirement_id = retirement_id
        self.destination_id = destination

    def _compensate_published_restore(self, restore_id: str) -> bool:
        return self.db.compensate_failed_restore_as(
            self.document_id, self.destination_id, restore_id, self.retirement_id,
        )

    def _restore_retrieval_index(self, scope: _RollbackScope) -> None:
        if not self.source_indexing_started or self.db.resolve_active_document_id(self.original_label) is not None:
            self.pre_retrieval_states.pop(self.original_label, None)
        super()._restore_retrieval_index(scope)


class _DeleteDocumentCheckpoint(_MutationCheckpoint):
    def belongs_to_target(self, name: str, metadata: Any) -> bool:
        return (
            name == "action.response.delete_document"
            and isinstance(metadata, dict)
            and metadata.get("request_id") == self.request_id
            and metadata.get("status") == "completed"
        )

    def _take_snapshot(self, service: ExegesisAppService, doc_id: str | None, *args: Any, **kwargs: Any) -> None:
        opening = self._bound_checkpoint_opening
        db = getattr(service._project_store if opening is None else opening, "db", None)
        self.trash_event_id = str(uuid.uuid4())
        self.trash_display_label: str | None = None
        self.cleared_editor: Any = None
        self.cleared_open_document = False
        self._delete_db = db
        self._delete_basis: tuple[str, CheckpointTrashBasis] | None = None
        if db is None:
            super()._take_snapshot(service, doc_id, *args, **kwargs)
            return
        # Reuse only authenticated snapshot reads; never publish a snapshot or
        # keep its connection alive across mutation or the executor audit.
        with _checkpoint_store_connection(db, mode="read_only") as conn:
            self._delete_project_id = db.get_project_id(conn=conn)
            self._delete_editor = copy.deepcopy(service.state.document)
            self._delete_open_document_id = service.state.project.open_document_id
            internal_id = db.resolve_active_document_id(doc_id)
            # The base snapshot follows the internal id too, and so restores the
            # row's causal head and the anchors' spans. Only the trash label is
            # kept outside the document's rows.
            self._delete_trash_label = None
            if internal_id is not None:
                kwargs["extra_doc_ids"] = [*(kwargs.get("extra_doc_ids") or []), internal_id]
                basis = read_checkpoint_trash_basis(conn, internal_id)
                self._delete_trash_label = (internal_id, basis.display_label_row)
                self._delete_basis = (internal_id, basis)
            self._snapshot_project_connection = conn
            try:
                super()._take_snapshot(service, doc_id, *args, **kwargs)
            finally:
                self._snapshot_project_connection = None

    def _do_rollback(
        self, captured_audit_event_ids: set[str] | None = None,
        rollback_db_event_ids: set[str] | None = None, rollback_log_event_ids: set[str] | None = None,
    ) -> None:
        service = self.service
        db = self._delete_db
        opening = self._bound_checkpoint_opening
        if db is None or (service._open_trust_db() if opening is None else opening.db) is not db:
            raise RuntimeError("cannot verify failed trash in its original project")
        if self._delete_basis is None:
            return
        document_id, before = self._delete_basis
        compensation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"exegesis:trash-compensation:{self.trash_event_id}"))
        with db.action_audit_publication():
            with db.store_transaction(readonly=True) as transaction:
                conn = transaction.conn
                if db.get_project_id(conn=conn) != self._delete_project_id:
                    raise RuntimeError("failed trash project identity changed")
                publication = db.read_checkpoint_trash_publication(conn, document_id, self.trash_event_id, before.document)
                if publication is CheckpointTrashPublication.UNCHANGED_PRIOR_HEAD:
                    return
                if publication is not CheckpointTrashPublication.AUDIT_ROW_PRESENT:
                    raise RuntimeError("cannot prove the failed trash was unpublished")
            try:
                with db.store_transaction(readonly=False) as transaction:
                    conn = transaction.conn
                    if not db.verify_checkpoint_trash_compensation(conn, document_id, self.trash_event_id, compensation_id):
                        db.apply_checkpoint_trash_compensation(
                            conn, document_id, self.trash_event_id, compensation_id,
                            display_label=self.trash_display_label, prior_display_label_row=before.display_label_row,
                        )
            except Exception:
                # A publication fault can follow image replacement. Authenticate
                # the exact compensation before claiming the rollback succeeded.
                with db.store_transaction(readonly=True) as transaction:
                    conn = transaction.conn
                    if not db.verify_checkpoint_trash_compensation(conn, document_id, self.trash_event_id, compensation_id):
                        raise
            scope = self._rollback_scope(captured_audit_event_ids, rollback_db_event_ids, rollback_log_event_ids)
            scope.to_delete.difference_update(self.pre_db_audit_provenance_event_ids)
            if scope.to_delete:
                with db.store_transaction(readonly=False) as transaction:
                    conn = transaction.conn
                    _delete_checkpoint_trash_response_rows(conn, scope.to_delete)
                self._restore_audit_log(scope)
            if service.state.document is self.cleared_editor and service.state.document.current_document_id is None:
                service.state.document = self._delete_editor
            if self.cleared_open_document and service.state.project.open_document_id is None:
                service.state.project.open_document_id = self._delete_open_document_id
            service.list_project_items()
            provenance = service._last_workflow_provenance
            trace = provenance.get("app_action")
            if provenance.get("action") == "delete_document" and isinstance(trace, dict) and trace.get("request_id") == self.request_id:
                service._last_workflow_provenance = self.orig_last_workflow_provenance
                service._last_version_link = self.orig_last_version_link
            if self.doc_id is not None and service._retrieval_service is not None:
                previous = self.pre_retrieval_states.get(self.doc_id)
                project_path = service.state.project.current_project_id_or_path
                retrieval_id = _retrieval_document_id(self.doc_id, project_path)
                if previous and previous[0] and previous[1]:
                    from exegesis_engine.retrieval.cache_storage import checkpoint_retrieval_is_trashed

                    if checkpoint_retrieval_is_trashed(service._retrieval_service, retrieval_id):
                        service._mark_retrieval_document_lifecycle(self.doc_id, previous[1].get("lifecycle_status", "current"))
            if scope.errors:
                raise scope.errors[0]


class CheckpointRelayMixin:
    """The service's side of the checkpoint: relays and the publication ledger.

    A write inside an action tells the action's active checkpoints what it
    created or changed, so a failed action rolls back exactly its own rows, and
    records what it durably published, so a rollback leaves another request's
    committed write alone. ``ExegesisAppService`` takes these methods from this
    class under their existing names, so its writers, callers and tests reach
    them on the service as before.

    The host class supplies what these methods read: the checkpoint registry
    (``_active_checkpoint_stack_var``, ``_active_checkpoints`` and
    ``_active_checkpoints_lock``), the publication ledger
    (``_durable_publications``, ``_publication_seq``,
    ``_publication_floor_holders`` and ``_publication_prune_at``),
    ``_project_store`` and ``_open_trust_db``.
    """

    def _active_checkpoints_for_request(self, request_id: str) -> list[_MutationCheckpoint]:
        """Snapshot the active registry entries for this exact request in registration order."""
        with self._active_checkpoints_lock:
            return [
                cp for cp in self._active_checkpoints
                if cp._is_active and cp.request_id == request_id
            ]

    def _operation_active_checkpoints(self) -> list[_MutationCheckpoint]:
        """Return active checkpoints belonging to the current operation/context."""
        req_id = _current_request_id_var.get()
        try:
            stack = self._active_checkpoint_stack_var.get()
            if stack:
                active = [
                    cp for cp in stack
                    if cp._is_active and (not req_id or cp.request_id in (None, req_id))
                ]
                if active:
                    return list(active)
        except Exception:
            pass
        if req_id and self._active_checkpoints:
            return self._active_checkpoints_for_request(req_id)
        return []

    def _stage_manual_basket_basis(self, basis: dict[str, bytes]) -> None:
        for checkpoint in reversed(self._operation_active_checkpoints()):
            if isinstance(checkpoint, _BasketCheckpoint):
                checkpoint.pending_manual_basket_basis = basis
                break

    def _manual_basket_write_basis(self) -> dict[str, bytes] | None:
        batch = self._manual_basket_batch
        return batch[-1] if batch else self._manual_basket_basis

    def _stage_promotion_basket_basis(self, basis: _PromotionBasketBasis) -> None:
        for checkpoint in reversed(self._operation_active_checkpoints()):
            if isinstance(checkpoint, _BasketCheckpoint):
                checkpoint.pending_promotion_basket_basis = basis
                break

    def _promotion_basket_write_basis(self) -> _PromotionBasketBasis | None:
        batch = self._promotion_basket_batch
        return batch[-1] if batch else self._promotion_basket_basis

    def _register_candidate_with_active_checkpoints(self, candidate_id: str) -> None:
        """Notify active checkpoints that a candidate was created during their lifetime."""
        if not candidate_id:
            return
        for cp in self._operation_active_checkpoints():
            cp.register_created_candidate(candidate_id)

    def _register_instruction_with_active_checkpoints(self, instruction_message_id: str) -> None:
        """Notify active checkpoints that an instruction message was created during their lifetime."""
        if not instruction_message_id:
            return
        for cp in self._operation_active_checkpoints():
            if instruction_message_id not in cp.pre_db_instruction_message_ids:
                cp.register_created_instruction(instruction_message_id)

    def _register_model_run_with_active_checkpoints(self, model_run_id: str) -> None:
        """Notify active checkpoints that a model run was created during their lifetime."""
        if not model_run_id:
            return
        for cp in self._operation_active_checkpoints():
            if model_run_id not in cp.pre_db_model_run_ids:
                cp.register_created_model_run(model_run_id)

    def _register_proposal_with_active_checkpoints(self, proposal_id: str) -> None:
        """Notify active checkpoints that a proposal was created during their lifetime."""
        if not proposal_id:
            return
        for cp in self._operation_active_checkpoints():
            if proposal_id not in cp.pre_db_proposal_ids:
                cp.register_created_proposal(proposal_id)

    def _register_proposal_mutation_with_active_checkpoints(
        self,
        proposal_id: str,
        expected_record: dict[str, Any] | None = None,
    ) -> None:
        """Notify active checkpoints that a proposal was mutated during their lifetime."""
        if not proposal_id:
            return
        for cp in self._operation_active_checkpoints():
            cp.register_mutated_proposal(proposal_id, expected_record)

    def _record_durable_version_publication(self, version_id: str) -> None:
        if not version_id:
            return
        self._record_durable_publication("document_version", str(version_id))

    def _register_written_document_version(self, doc_id: str) -> None:
        """Register the version a write just made with the active checkpoints.

        A rollback deletes the versions its operation registered; one it did
        not register survives only as long as no other request is seen to
        have published it.
        """
        db = self._open_trust_db()
        if db is None:
            return
        history = db.get_document_history(doc_id, limit=1)
        if history:
            self._register_document_version_with_active_checkpoints(str(history[0]["version_id"]))

    def _register_document_version_with_active_checkpoints(self, version_id: str) -> None:
        if not version_id:
            return
        self._record_durable_version_publication(version_id)
        for cp in self._operation_active_checkpoints():
            cp.register_created_document_version(version_id)

    def _register_published_document_row_with_active_checkpoints(
        self, document_id: str, *, opening: ProjectStore | None = None,
    ) -> None:
        """Record a just-published row by the mutation receipt's immutable ID."""
        if not document_id:
            return
        db = self._open_trust_db() if opening is None else opening.db
        if db is None:
            return
        # Rollback uses this projection to recognize another request's write.
        row = db.read_checkpoint_document_row(document_id)
        if row is not None:
            self._record_durable_publication("document_row", document_id, row)

    def _record_durable_publication(self, kind: str, key: str, value: Any = None) -> None:
        """Record state the current request durably published.

        Rollback restores everything its operation touched, so it needs a way to
        tell an unregistered local mutation from another request's committed
        write: only the latter may survive a failing operation untouched.
        """
        if not key:
            return
        with self._active_checkpoints_lock:
            seq = self._publication_seq + 1
            self._publication_seq = seq
            publications = self._durable_publications
            publications[(kind, key)] = (seq, _current_request_id_var.get(), value)
            if len(publications) > self._publication_prune_at:
                self._prune_durable_publications()

    def _prune_durable_publications(self) -> None:
        """Drop the publications no checkpoint can take for another request's write.

        A checkpoint ignores a publication recorded at or before the sequence it
        snapshotted at, and a checkpoint made later snapshots at least the
        current sequence. So an entry at or below the lowest sequence a live
        checkpoint holds, or at or below the current sequence when none is held,
        can never decide a rollback again. The next prune waits until the map
        has doubled, so recording stays amortised constant time while a
        long-lived checkpoint keeps entries alive. The caller holds the
        checkpoints lock.
        """
        floor = min(
            (cp.publication_seq_at_snapshot for cp in self._publication_floor_holders),
            default=self._publication_seq,
        )
        publications = self._durable_publications
        for publication_key in [k for k, (seq, _req, _val) in publications.items() if seq <= floor]:
            del publications[publication_key]
        self._publication_prune_at = max(_PUBLICATION_PRUNE_MINIMUM, 2 * len(publications))
