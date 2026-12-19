"""Producing-run identity, output finalization and proposal admission/decision.

The trust store keeps three record lifecycles here that look alike (each
decodes a stored row, resolves an instruction and compares fields) but differ
in what may change after the first write:

=====================  ==========================  ===========================
Record                 Immutable once written      The only allowed change
=====================  ==========================  ===========================
model run identity     model id, instruction id,   none (a retry must match
                       session id, instruction     exactly, metadata included)
                       hash, metadata
model run output       output hash once set        finalize once (hash and
                                                   text, audited), or backfill
                                                   the text of a stored hash
proposal admission     every admitted field        none (a retry must match
                                                   the normalized admission)
proposal decision      status once decided         pending -> accepted,
                                                   rejected or superseded;
                                                   decision metadata merges
=====================  ==========================  ===========================

Every consumer of a stored producing run reads it through one store reader
(``SQLiteProjectStore._stored_model_run_conn``, which returns a
:class:`StoredModelRun` with its metadata undecoded, or ``None``).  The
message policy is deliberate: the reader refuses nothing, and each consumer
keeps the refusal it has always reported, because those messages are part of
the observable contract and the consumers are different rules:

=========================  ==============================  ==================================
Consumer                   Missing run                     Run without an instruction
=========================  ==============================  ==================================
model run retry            first insert (not a refusal)    compared as identity (no refusal)
mutation reconciliation    ``unknown producing model run``  ``model-authored mutation requires
                                                           producing model run ... with
                                                           instruction link``
proposal admission         ``model run not found``         ``model run ... has no linked
                                                           instruction message``
accepted-version linkage   no run instruction fallback     no run instruction fallback
proposal link verifier     no run instruction fallback     no run instruction fallback
=========================  ==============================  ==================================

Only the retry and mutation reconciliation decode the run's metadata, each
after its identity checks; admission never decodes it.

The writers report typed results: :class:`ModelRunWrite` (a
:class:`ModelRunRecord` and which transition applied: the first insert or the
retry's output plan) and :class:`ProposalWrite` (a :class:`ProposalRecord`
and whether the proposal was created, matched as an immutable retry, or
decided).  The public store methods return exactly the dicts they always
returned, through ``as_dict``/``as_result``, with the same keys in the same
order.

Human authorship of a proposal is read two ways.  Both share one claim parse
(:func:`human_author_principal_claim`): positive human actor, a non-empty
principal and no model-only attribution.  A *new* proposal then needs an
authorization that is active now; a *retry* of a stored proposal needs one
that was valid when the proposal was created, so later revocation does not
rewrite history.  Neither is the signed document-mutation proof, and an
accepted proposal's version linkage (:func:`require_accepted_version_linkage`)
is a stored-metadata check, not full causal verification.  A supplied model
id never attests provider authenticity.

Everything here is pure: no database, filesystem, environment or lock
access.  :mod:`exegesis_engine.storage.sqlite_store` keeps every read, the
instruction resolution, the conditional UPDATEs, the audit events and the
caller's connection, and runs each check below in its original order so
validation still refuses before any write.  Error messages are part of the
observable contract and are unchanged.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from exegesis_engine.storage._store_vocabulary import coerce_str as _coerce_str


# -----------------------------------------------------------------------------
# Producing-run immutable identity
# -----------------------------------------------------------------------------


@dataclass(frozen=True)
class StoredModelRun:
    """One ``model_runs`` row as read for an immutable retry.

    ``metadata_raw`` is kept undecoded: the store decodes it (failing closed
    on malformed JSON) only after the identity fields have matched, so a
    conflicting identity is still reported before a malformed metadata row.
    """

    model_run_id: Any
    model_id: Any
    instruction_message_id: Any
    session_id: Any
    instruction_hash: Any
    output_hash: Any
    output_text: Any
    created_at: Any
    metadata_raw: Any

    @classmethod
    def from_row(cls, row: Sequence[Any]) -> "StoredModelRun":
        """Build from ``SELECT model_run_id, model_id, instruction_message_id,
        session_id, instruction_hash, output_hash, output_text, created_at,
        metadata``."""
        ex_id, ex_model, ex_inst, ex_sess, ex_hash, ex_out_hash, ex_out_text, ex_created, ex_meta = row
        return cls(
            model_run_id=ex_id,
            model_id=ex_model,
            instruction_message_id=ex_inst,
            session_id=ex_sess,
            instruction_hash=ex_hash,
            output_hash=ex_out_hash,
            output_text=ex_out_text,
            created_at=ex_created,
            metadata_raw=ex_meta,
        )


def require_model_run_identity_matches(
    stored: StoredModelRun,
    *,
    model_run_id: str,
    model_id: str,
    instruction_message_id: str | None,
    session_id: str | None,
    instruction_hash: str | None,
) -> None:
    """Refuse a retry whose model, instruction, session or instruction hash
    differs from the stored run (checked in that order)."""
    if stored.model_id != model_id:
        raise ValueError(f"conflicting model_id for existing model run {model_run_id!r}: {model_id!r} vs {stored.model_id!r}")
    if stored.instruction_message_id != instruction_message_id:
        raise ValueError(f"conflicting instruction_message_id for existing model run {model_run_id!r}: {instruction_message_id!r} vs {stored.instruction_message_id!r}")
    if stored.session_id != session_id:
        raise ValueError(f"conflicting session_id for existing model run {model_run_id!r}: {session_id!r} vs {stored.session_id!r}")
    if stored.instruction_hash != instruction_hash:
        raise ValueError(f"conflicting instruction_hash for existing model run {model_run_id!r}: {instruction_hash!r} vs {stored.instruction_hash!r}")


def require_model_run_metadata_matches(
    model_run_id: str,
    stored_metadata: Mapping[str, Any],
    persisted_metadata: Mapping[str, Any],
) -> None:
    """Refuse a retry whose metadata differs from the stored run's."""
    if stored_metadata != persisted_metadata:
        raise ValueError(f"conflicting metadata for existing model run {model_run_id!r}: {persisted_metadata!r} vs {stored_metadata!r}")


def model_run_audit_payload(
    *,
    model_run_id: str,
    model_id: str,
    instruction_message_id: str | None,
    session_id: str | None,
    instruction_hash: str | None,
    output_hash: str | None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """The payload of both ``model_run.recorded`` and ``model_run.finalized``.

    It carries the output hash, never the output text."""
    return {
        "model_run_id": model_run_id,
        "model_id": model_id,
        "instruction_message_id": instruction_message_id,
        "session_id": session_id,
        "instruction_hash": instruction_hash,
        "output_hash": output_hash,
        **({"request_id": request_id} if request_id is not None else {}),
    }


@dataclass(frozen=True)
class ModelRunRecord:
    """The typed model-run record behind ``record_model_run`` and
    ``get_model_run``; :meth:`as_dict` is the public dict, keys in order."""

    model_run_id: Any
    model_id: Any
    instruction_message_id: Any
    session_id: Any
    instruction_hash: Any
    output_hash: Any
    output_text: Any
    created_at: Any
    metadata: Any

    @classmethod
    def from_stored(
        cls,
        stored: StoredModelRun,
        metadata: Any,
        *,
        output: "OutputFinalizationPlan | None" = None,
    ) -> "ModelRunRecord":
        """The record of a stored run with its decoded metadata.  A retry
        passes its output plan, whose output the record reports instead of
        the stored columns read before the transition."""
        return cls(
            model_run_id=stored.model_run_id,
            model_id=stored.model_id,
            instruction_message_id=stored.instruction_message_id,
            session_id=stored.session_id,
            instruction_hash=stored.instruction_hash,
            output_hash=stored.output_hash if output is None else output.output_hash,
            output_text=stored.output_text if output is None else output.output_text,
            created_at=stored.created_at,
            metadata=metadata,
        )

    def as_dict(self) -> dict[str, Any]:
        """The public model-run record."""
        return {
            "model_run_id": self.model_run_id,
            "model_id": self.model_id,
            "instruction_message_id": self.instruction_message_id,
            "session_id": self.session_id,
            "instruction_hash": self.instruction_hash,
            "output_hash": self.output_hash,
            "output_text": self.output_text,
            "created_at": self.created_at,
            "metadata": self.metadata,
        }


# ``record_model_run`` inserted a new run (audited ``model_run.recorded``).
# A retry instead reports its output plan's kind (``OUTPUT_KEEP``,
# ``OUTPUT_BACKFILL_TEXT``, ``OUTPUT_FINALIZE`` or ``OUTPUT_UNFINALIZED``).
MODEL_RUN_RECORDED = "recorded"


@dataclass(frozen=True)
class ModelRunWrite:
    """What one ``record_model_run`` call did: the record it reports and
    which transition applied (:data:`MODEL_RUN_RECORDED` or a retry's output
    plan kind)."""

    record: ModelRunRecord
    transition: str
    audit_event_id: str | None = None


# -----------------------------------------------------------------------------
# Output-finalization transition
# -----------------------------------------------------------------------------

# A stored hash is kept unchanged.
OUTPUT_KEEP = "keep"
# A stored hash without text gains the supplied text (conditional UPDATE on
# ``output_text IS NULL``, no audit event).
OUTPUT_BACKFILL_TEXT = "backfill_text"
# A run without a stored hash is finalized once (atomic UPDATE on
# ``output_hash IS NULL AND output_text IS NULL`` that must touch exactly one
# row, then a ``model_run.finalized`` audit event).
OUTPUT_FINALIZE = "finalize"
# A run without a stored hash, retried without output, reports no output.
# This holds even for a stored text with no hash, which no writer creates.
OUTPUT_UNFINALIZED = "unfinalized"


@dataclass(frozen=True)
class OutputFinalizationPlan:
    """The one output transition a model-run retry may perform, and the
    output the returned record reports afterwards."""

    kind: str
    output_hash: Any
    output_text: Any


def plan_model_run_output_finalization(
    stored: StoredModelRun,
    *,
    model_run_id: str,
    output_hash: str | None,
    output_text: str | None,
) -> OutputFinalizationPlan:
    """Choose the output transition for a retry whose identity has matched.

    ``output_hash`` is already the digest of ``output_text`` when text was
    supplied.  A stored hash refuses a different hash or a different stored
    text; otherwise it is kept, and its missing text is backfilled only when
    the supplied text hashes to it.  Without a stored hash, any supplied
    output finalizes the run.
    """
    ex_out_hash = stored.output_hash
    ex_out_text = stored.output_text
    if ex_out_hash is not None:
        if output_hash is not None and ex_out_hash != output_hash:
            raise ValueError(f"conflicting output_hash for existing model run {model_run_id!r}: {output_hash!r} vs {ex_out_hash!r}")
        if output_text is not None and ex_out_text is not None and ex_out_text != output_text:
            raise ValueError(f"conflicting output_text for existing model run {model_run_id!r}")
        if ex_out_text is None and output_text is not None and output_hash == ex_out_hash:
            return OutputFinalizationPlan(OUTPUT_BACKFILL_TEXT, ex_out_hash, output_text)
        return OutputFinalizationPlan(OUTPUT_KEEP, ex_out_hash, ex_out_text)
    if output_hash is not None or output_text is not None:
        return OutputFinalizationPlan(OUTPUT_FINALIZE, output_hash, output_text)
    return OutputFinalizationPlan(OUTPUT_UNFINALIZED, None, None)


# -----------------------------------------------------------------------------
# Human authorship claim (shared by current and historical authorship)
# -----------------------------------------------------------------------------


def human_author_principal_claim(
    metadata: Mapping[str, Any],
    model_only_attribution_keys: frozenset[str],
) -> str | None:
    """The stripped author principal of an explicit human-authorship claim,
    or ``None`` when the metadata does not make one.

    The caller has already refused non-dict and model-generated metadata.
    A claim needs a ``human`` actor (first non-empty of ``origin_actor_kind``,
    ``actor_kind``, ``content_origin_actor``), a non-empty string
    ``author_principal_id`` and no non-blank model-only attribution key.
    """
    actor = (
        metadata.get("origin_actor_kind")
        or metadata.get("actor_kind")
        or metadata.get("content_origin_actor")
    )
    if actor != "human":
        return None

    author_principal_id = metadata.get("author_principal_id")
    if not isinstance(author_principal_id, str):
        return None
    author_principal_id = author_principal_id.strip()
    if not author_principal_id:
        return None

    for k in model_only_attribution_keys:
        val = metadata.get(k)
        if val is not None and str(val).strip():
            return None
    return author_principal_id


def proposal_is_model_generated(metadata: Any) -> bool:
    """Whether proposal metadata attributes the proposal to a model: a
    ``model`` actor field, or any non-blank model/run attribution key."""
    if not isinstance(metadata, dict):
        return False
    for key in ("origin_actor_kind", "actor_kind", "content_origin_actor"):
        if str(metadata.get(key) or "").strip().lower() == "model":
            return True
    for k in (
        "model_run_id",
        "source_run_id",
        "action_run_id",
        "model_id",
        "producing_model",
        "producing_model_id",
    ):
        val = metadata.get(k)
        if val is not None and str(val).strip():
            return True
    return False


# -----------------------------------------------------------------------------
# Proposal admission
# -----------------------------------------------------------------------------


def proposal_run_bypass(
    proposal_type: str,
    *,
    is_model_generated: bool,
    is_human_authored: bool,
) -> bool:
    """Whether a proposal may be admitted without a producing model run: an
    unlinked (non-model) draft, or a proposal with valid human authorship."""
    is_unlinked_draft = (proposal_type == "draft" and not is_model_generated)
    return is_unlinked_draft or is_human_authored


def admit_proposal_model_run_id(
    model_run_id: Any,
    *,
    has_valid_bypass: bool,
) -> str | None:
    """Normalize the proposal's ``model_run_id``.

    A missing or blank id is admitted as ``None`` only with a valid bypass
    (:func:`proposal_run_bypass`); a non-string id is refused.
    """
    if not model_run_id:
        if not has_valid_bypass:
            raise ValueError("proposal requires model_run_id")
        return None
    if not isinstance(model_run_id, str):
        raise TypeError("model_run_id must be a string")
    model_run_id = _coerce_str(model_run_id).strip()
    if not model_run_id:
        if not has_valid_bypass:
            raise ValueError("model_run_id cannot be empty")
        return None
    return model_run_id


@dataclass(frozen=True)
class StoredProposal:
    """One full ``proposals`` row (17 columns, ``metadata_raw`` undecoded)."""

    proposal_id: Any
    document_id: Any
    instruction_message_id: Any
    model_run_id: Any
    base_version_id: Any
    status: Any
    proposal_type: Any
    diff_text: Any
    proposed_content: Any
    affected_start_char: Any
    affected_end_char: Any
    decision_actor: Any
    decision_reason: Any
    resulting_version_id: Any
    created_at: Any
    decided_at: Any
    metadata_raw: Any

    @classmethod
    def from_row(cls, row: Sequence[Any]) -> "StoredProposal":
        """Build from ``SELECT proposal_id, document_id, instruction_message_id,
        model_run_id, base_version_id, status, proposal_type, diff_text,
        proposed_content, affected_start_char, affected_end_char,
        decision_actor, decision_reason, resulting_version_id, created_at,
        decided_at, metadata``."""
        (
            proposal_id,
            document_id,
            instruction_message_id,
            model_run_id,
            base_version_id,
            status,
            proposal_type,
            diff_text,
            proposed_content,
            affected_start_char,
            affected_end_char,
            decision_actor,
            decision_reason,
            resulting_version_id,
            created_at,
            decided_at,
            metadata_raw,
        ) = row
        return cls(
            proposal_id=proposal_id,
            document_id=document_id,
            instruction_message_id=instruction_message_id,
            model_run_id=model_run_id,
            base_version_id=base_version_id,
            status=status,
            proposal_type=proposal_type,
            diff_text=diff_text,
            proposed_content=proposed_content,
            affected_start_char=affected_start_char,
            affected_end_char=affected_end_char,
            decision_actor=decision_actor,
            decision_reason=decision_reason,
            resulting_version_id=resulting_version_id,
            created_at=created_at,
            decided_at=decided_at,
            metadata_raw=metadata_raw,
        )


@dataclass(frozen=True)
class ProposalRecord:
    """The typed proposal record behind ``record_proposal``,
    ``record_proposal_decision``, ``get_proposal`` and
    ``get_proposals_for_document``; :meth:`as_dict` is the public dict, keys
    in order."""

    proposal_id: Any
    document_id: Any
    instruction_message_id: Any
    model_run_id: Any
    base_version_id: Any
    status: Any
    proposal_type: Any
    diff_text: Any
    proposed_content: Any
    affected_start_char: Any
    affected_end_char: Any
    decision_actor: Any
    decision_reason: Any
    resulting_version_id: Any
    created_at: Any
    decided_at: Any
    metadata: Any

    @classmethod
    def from_stored(cls, stored: StoredProposal, metadata: Any) -> "ProposalRecord":
        """The record of a stored proposal with its decoded metadata, as an
        immutable retry reports it (no metadata ``base_version_id``
        fallback)."""
        return cls(
            proposal_id=stored.proposal_id,
            document_id=stored.document_id,
            instruction_message_id=stored.instruction_message_id,
            model_run_id=stored.model_run_id,
            base_version_id=stored.base_version_id,
            status=stored.status,
            proposal_type=stored.proposal_type,
            diff_text=stored.diff_text,
            proposed_content=stored.proposed_content,
            affected_start_char=stored.affected_start_char,
            affected_end_char=stored.affected_end_char,
            decision_actor=stored.decision_actor,
            decision_reason=stored.decision_reason,
            resulting_version_id=stored.resulting_version_id,
            created_at=stored.created_at,
            decided_at=stored.decided_at,
            metadata=metadata,
        )

    def as_dict(self) -> dict[str, Any]:
        """The public proposal record."""
        return {
            "proposal_id": self.proposal_id,
            "document_id": self.document_id,
            "instruction_message_id": self.instruction_message_id,
            "model_run_id": self.model_run_id,
            "base_version_id": self.base_version_id,
            "status": self.status,
            "proposal_type": self.proposal_type,
            "diff_text": self.diff_text,
            "proposed_content": self.proposed_content,
            "affected_start_char": self.affected_start_char,
            "affected_end_char": self.affected_end_char,
            "decision_actor": self.decision_actor,
            "decision_reason": self.decision_reason,
            "resulting_version_id": self.resulting_version_id,
            "created_at": self.created_at,
            "decided_at": self.decided_at,
            "metadata": self.metadata,
        }


# ``record_proposal`` admitted a new proposal (audited ``proposal.created``)
# or matched an identical stored one.  A decision reports the decision
# itself (one of :data:`PROPOSAL_DECISIONS`).
PROPOSAL_CREATED = "created"
PROPOSAL_RETRIED = "retried"


@dataclass(frozen=True)
class ProposalWrite:
    """What one ``record_proposal`` or ``record_proposal_decision`` call
    did: the record it reports and the outcome.

    The audit event identifies the write that changed the proposal.
    """

    record: ProposalRecord | None
    outcome: str
    audit_event_id: str | None = None

    def as_result(self) -> dict[str, Any] | None:
        """The public result: the record's dict, or ``None``."""
        return None if self.record is None else self.record.as_dict()


@dataclass(frozen=True)
class ProposalAdmission:
    """The fully normalized fields a new proposal is admitted with.

    Built only after every admission check (document, base version, range,
    producing run and instruction) has passed.  The same values feed the
    immutable-retry comparison, the INSERT and the ``proposal.created`` audit
    payload.
    """

    proposal_id: str
    document_id: str
    instruction_message_id: str | None
    model_run_id: str | None
    base_version_id: str | None
    status: str
    proposal_type: str
    diff_text: str | None
    proposed_content: str | None
    affected_start_char: int | None
    affected_end_char: int | None
    metadata: Mapping[str, Any]

    def matches_stored(self, stored: StoredProposal, stored_metadata: Any) -> bool:
        """Whether a stored proposal with the same id carries exactly this
        admission (decision fields and timestamps are not compared)."""
        return not (
            stored.document_id != self.document_id
            or stored.instruction_message_id != self.instruction_message_id
            or stored.model_run_id != self.model_run_id
            or stored.base_version_id != self.base_version_id
            or stored.status != self.status
            or stored.proposal_type != self.proposal_type
            or stored.diff_text != self.diff_text
            or stored.proposed_content != self.proposed_content
            or stored.affected_start_char != self.affected_start_char
            or stored.affected_end_char != self.affected_end_char
            or stored_metadata != self.metadata
        )

    def insert_params(self, created_at: str) -> tuple[Any, ...]:
        """Parameters for the proposals INSERT, in column order."""
        return (
            self.proposal_id,
            self.document_id,
            self.instruction_message_id,
            self.model_run_id,
            self.base_version_id,
            self.status,
            self.proposal_type,
            self.diff_text,
            self.proposed_content,
            self.affected_start_char,
            self.affected_end_char,
            created_at,
            json.dumps(self.metadata) if self.metadata else None,
        )

    def audit_payload(self) -> dict[str, Any]:
        """The ``proposal.created`` audit payload (identifiers only)."""
        return {
            "proposal_id": self.proposal_id,
            "document_id": self.document_id,
            "instruction_message_id": self.instruction_message_id,
            "model_run_id": self.model_run_id,
            "base_version_id": self.base_version_id,
            "proposal_type": self.proposal_type,
            "status": self.status,
        }


# -----------------------------------------------------------------------------
# Proposal decision
# -----------------------------------------------------------------------------

PROPOSAL_DECISIONS = ("accepted", "rejected", "superseded")


def validate_proposal_decision_arguments(decision: Any, resulting_version_id: Any) -> None:
    """A decision is one of :data:`PROPOSAL_DECISIONS`; only ``accepted``
    carries (and requires) a resulting version."""
    if decision not in PROPOSAL_DECISIONS:
        raise ValueError(f"invalid proposal decision: {decision!r}")
    if decision == "accepted":
        if not resulting_version_id:
            raise ValueError("accepted proposal requires a resulting_version_id")
    else:
        if resulting_version_id is not None:
            raise ValueError(f"decision {decision!r} cannot have a resulting_version_id")


def require_pending_for_decision(stored: StoredProposal) -> None:
    """A proposal's status changes exactly once, from ``pending``."""
    if stored.status != "pending":
        raise ValueError(
            f"cannot record decision on proposal {stored.proposal_id!r} with status {stored.status!r}; decisions are permitted only on pending proposals"
        )


def require_resulting_version_document(
    stored: StoredProposal,
    *,
    resulting_version_id: Any,
    version_document_id: Any,
) -> None:
    """An accepted proposal's resulting version belongs to its document.

    Checked before the version's metadata is decoded, so a foreign version
    is refused as foreign even when its metadata is malformed."""
    ex_doc_id = stored.document_id
    if version_document_id != ex_doc_id:
        raise ValueError(
            f"resulting_version_id {resulting_version_id!r} belongs to document {version_document_id!r}, not proposal document {ex_doc_id!r}"
        )


def require_accepted_version_linkage(
    stored: StoredProposal,
    *,
    resulting_version_id: Any,
    version_metadata: Mapping[str, Any],
    lookup_run_instruction_id: Callable[[Any], Any],
    canonical_instruction_id: Callable[[str], str],
) -> None:
    """Refuse an acceptance whose resulting version is not bound to the
    proposal.

    The version must name the proposal (``proposal_id``/
    ``applied_proposal_id``, a causal parent, or ``proposal_ids``).  A
    proposal with a producing run needs the same ``model_run_id`` on the
    version; one with an instruction needs a matching instruction (canonical
    alias folded), falling back to the version's run's instruction, looked up
    only when the version names no instruction but names a run.
    """
    proposal_id = stored.proposal_id
    ex_run_id = stored.model_run_id
    ex_inst_id = stored.instruction_message_id
    v_meta = version_metadata
    linked_prop_id = v_meta.get("proposal_id") or v_meta.get("applied_proposal_id")
    causal_parents = v_meta.get("causal_parent_event_ids") or []
    proposal_ids = v_meta.get("proposal_ids") or []
    if (
        linked_prop_id != proposal_id
        and proposal_id not in causal_parents
        and proposal_id not in proposal_ids
    ):
        raise ValueError(
            f"resulting_version_id {resulting_version_id!r} is not causally linked to proposal {proposal_id!r}"
        )
    if ex_run_id:
        if not v_meta.get("model_run_id") or v_meta["model_run_id"] != ex_run_id:
            raise ValueError(
                f"resulting_version_id {resulting_version_id!r} lacks or has conflicting model_run_id {v_meta.get('model_run_id')!r} for proposal {proposal_id!r} (expected {ex_run_id!r})"
            )
    if ex_inst_id:
        v_inst = v_meta.get("instruction_message_id")
        if not v_inst and v_meta.get("model_run_id"):
            run_inst = lookup_run_instruction_id(v_meta["model_run_id"])
            if run_inst:
                v_inst = run_inst
        if not v_inst:
            raise ValueError(
                f"resulting_version_id {resulting_version_id!r} lacks instruction_message_id for proposal {proposal_id!r} (expected {ex_inst_id!r})"
            )
        canonical_v_inst = canonical_instruction_id(str(v_inst))
        canonical_ex_inst = canonical_instruction_id(str(ex_inst_id))
        if canonical_v_inst != canonical_ex_inst:
            raise ValueError(
                f"resulting_version_id {resulting_version_id!r} instruction_message_id {v_meta.get('instruction_message_id')!r} conflicts with proposal instruction_message_id {ex_inst_id!r}"
            )


def merge_decision_metadata(
    stored_metadata: dict[str, Any],
    decision_metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge decision metadata over the stored metadata (in place, returned).

    The stored ``block_insert`` flag is part of the proposal's output binding
    and cannot change during a decision.
    """
    if decision_metadata:
        if "block_insert" in decision_metadata and (
            type(decision_metadata["block_insert"]) is not bool
            or decision_metadata["block_insert"] != stored_metadata.get("block_insert", False)
        ):
            raise ValueError("cannot change proposal block_insert during decision")
        stored_metadata.update(decision_metadata)
    return stored_metadata


def proposal_decision_audit_payload(
    stored: StoredProposal,
    *,
    decision: str,
    decision_actor: Any,
    decision_reason: Any,
    resulting_version_id: str | None,
    decision_metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The ``proposal.<decision>`` audit payload.  Decision metadata is
    recorded twice (``decision_metadata`` and ``metadata``) as before."""
    audit_payload = {
        "proposal_id": stored.proposal_id,
        "document_id": stored.document_id,
        "instruction_message_id": stored.instruction_message_id,
        "model_run_id": stored.model_run_id,
        "base_version_id": stored.base_version_id,
        "decision": decision,
        "decision_actor": decision_actor,
        "decision_reason": decision_reason,
        "resulting_version_id": resulting_version_id,
    }
    if decision_metadata:
        audit_payload["decision_metadata"] = dict(decision_metadata)
        audit_payload["metadata"] = dict(decision_metadata)
    return audit_payload


def proposal_decision_record(
    stored: StoredProposal,
    *,
    decision: str,
    decision_actor: Any,
    decision_reason: Any,
    resulting_version_id: str | None,
    decided_at: str,
    metadata: Any,
) -> ProposalRecord:
    """The decided proposal record ``record_proposal_decision`` returns."""
    return ProposalRecord(
        proposal_id=stored.proposal_id,
        document_id=stored.document_id,
        instruction_message_id=stored.instruction_message_id,
        model_run_id=stored.model_run_id,
        base_version_id=stored.base_version_id,
        status=decision,
        proposal_type=stored.proposal_type,
        diff_text=stored.diff_text,
        proposed_content=stored.proposed_content,
        affected_start_char=stored.affected_start_char,
        affected_end_char=stored.affected_end_char,
        decision_actor=decision_actor,
        decision_reason=decision_reason,
        resulting_version_id=resulting_version_id,
        created_at=stored.created_at,
        decided_at=decided_at,
        metadata=metadata,
    )
