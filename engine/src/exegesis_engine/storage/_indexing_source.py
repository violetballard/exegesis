"""Source adjudication and transition plans for durable indexing jobs.

Every indexing-queue path that touches a stored job has to answer the same
question before it moves the row: can this job's payload still be trusted to
name one current, eligible source?  The answer used to be re-derived inline by
each path, and the copies drifted (one compared the current payload with the
job's history, another only looked for conflicts inside the history).  This
module holds that answer in one place.

Two steps, both pure:

1. :func:`adjudicate_indexing_source` turns :class:`IndexingSourceFacts` into
   one verdict.  The precedence is fixed:

   ========================  ===============================================
   verdict                   when
   ========================  ===============================================
   ``conflicting``           the job's event history names more than one
                             source document, or names a different one from
                             the current payload (only when history was
                             consulted)
   ``corrupt``               the stored payload is not a JSON object
   ``missing``               the payload names a document row that no longer
                             exists
   ``inactive``              the payload names a document that exists but is
                             trashed or logically deleted
   ``eligible``              none of the above; a source-less payload is
                             always eligible
   ========================  ===============================================

   Claim renewal alone checks ``corrupt`` before ``conflicting`` (see
   :func:`plan_claim_renewal_transition`); that is the historical order and the
   caller-visible error text depends on it.

2. One ``plan_*`` function per operation maps the verdict to an explicit
   :class:`IndexingTransitionPlan`:

   ===================  ===========  ===========  ============  ============
   operation            conflicting  corrupt      missing       inactive
   ===================  ===========  ===========  ============  ============
   enqueue              (n/a)        (n/a)        pending       stale
   restart claim        quarantine   quarantine   quarantine    stale, or
                                                                leave if
                                                                already stale
   restart interrupt    quarantine   quarantine   quarantine    stale
   worker result        quarantine   quarantine   quarantine    stale
                        (fenced)     (fenced)     (fenced) if   (published)
                                                  terminal or   if terminal
                                                  running, else or running,
                                                  proceed       else proceed
   claim renewal        quarantine   quarantine   quarantine    stale
                        (fenced)     (fenced,     (fenced)      (fenced)
                                     checked
                                     first)
   diagnostics          (history     report,      report,       omit
                        not read)    unresumable  unresumable
   stale listing        (history     report with  omit          omit
                        not read)    anomaly
   ===================  ===========  ===========  ============  ============

   ``eligible`` always maps to ``proceed`` (enqueue: ``pending``;
   diagnostics: report as resumable; stale listing: report).

Enqueue and the two read-only views build their facts without consulting job
history.  Enqueue admits a submission in three explicit steps, each refusing before any
write: :func:`plan_enqueue_reuse` checks an existing job ID's row and history
(source provenance and consumer ownership), then
:func:`plan_enqueue_quarantine_admission` refuses new RAG work for a document
with quarantined work, and only then :func:`plan_enqueue_initial_status`
plans the new row's status.  Diagnostics and the stale listing are read-only
observations: "resumable" or "listed" in a view is never authority to
dispatch.  Only the restart claim's conditional UPDATE hands a payload to a
worker.  Both views also pre-filter rows in SQL (``LIMIT`` applies to the
pre-filtered rows), and the plan then judges each admitted row in the same
snapshot.  The SQL predicate is not the same test as the Python lookups: it
also requires an ordinary document item and compares the raw JSON value, so
a blank or non-string document id can be judged differently.  A row is
listed only when both admit it, and that pairing is kept as it is.

What stays in :mod:`exegesis_engine.storage.sqlite_store`: reading the facts
(the history walk and the two document lookups, through the store methods
tests patch), the revision/PID/lease fences, the post-lock clocks, the
quarantine write with its history scrub, and every UPDATE, queue event and
audit record.  Quarantine reasons double as the stored ``error`` text, so they
must not change.

RAG payload canonicalization (on enqueue, and the reconciler that rewrites
stored rows) shares :func:`bind_payload_to_document_snapshot`,
:func:`source_id_follows_document` and
:func:`snapshot_binding_changes_worker_input`; the store still resolves
document ids, reads the current snapshot and decides when a path applies.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from exegesis_engine.storage._store_vocabulary import INDEXING_QUEUE_TERMINAL_STATUSES


# Verdicts.  The three quarantine verdicts are also the stored quarantine
# ``error`` text, so their values are part of the durable record.
CONFLICTING_SOURCE_PROVENANCE = "conflicting source provenance"
CORRUPT_PAYLOAD = "corrupt payload"
MISSING_DOCUMENT_SOURCE = "missing document source"
INACTIVE_SOURCE = "inactive source"
ELIGIBLE_SOURCE = "eligible source"

QUARANTINE_VERDICTS = frozenset(
    {CONFLICTING_SOURCE_PROVENANCE, CORRUPT_PAYLOAD, MISSING_DOCUMENT_SOURCE}
)

# Plan actions.
QUARANTINE = "quarantine"
MARK_SOURCE_INACTIVE = "mark_source_inactive"
LEAVE = "leave"
PROCEED = "proceed"
REPORT_UNRESUMABLE = "report_unresumable"
OMIT = "omit"
REPORT_RESUMABLE = "report_resumable"
REPORT = "report"
REPORT_ANOMALY = "report_anomaly"


def payload_conflicts_with_history(
    history_document_id: Any, payload_document_id: Any
) -> bool:
    """Whether a payload names a different source than its job's history.

    Both sides must name a non-blank document; a source-less payload or a
    history with no verified source never conflicts on its own.
    """
    return (
        isinstance(history_document_id, str)
        and bool(history_document_id.strip())
        and isinstance(payload_document_id, str)
        and bool(payload_document_id.strip())
        and payload_document_id != history_document_id
    )


@dataclass(frozen=True)
class IndexingSourceFacts:
    """Everything the adjudication reads, gathered by the store first.

    ``payload`` is the parsed payload (an empty dictionary when
    ``payload_anomaly`` is set).  ``history_consulted`` is false for paths
    that deliberately do not read job history (enqueue's new payload,
    diagnostics); the history fields are then ``None``/``False``.
    """

    payload: dict[str, Any]
    payload_anomaly: str | None
    history_consulted: bool
    history_document_id: str | None
    history_source_conflict: bool
    references_missing_document: bool
    source_is_resumable: bool

    @property
    def provenance_conflicts(self) -> bool:
        if not self.history_consulted:
            return False
        return self.history_source_conflict or payload_conflicts_with_history(
            self.history_document_id, self.payload.get("document_id")
        )


def adjudicate_indexing_source(
    facts: IndexingSourceFacts, *, corrupt_payload_first: bool = False
) -> str:
    """Return the one verdict for a job's source, in the fixed precedence."""
    if corrupt_payload_first and facts.payload_anomaly is not None:
        return CORRUPT_PAYLOAD
    if facts.provenance_conflicts:
        return CONFLICTING_SOURCE_PROVENANCE
    if facts.payload_anomaly is not None:
        return CORRUPT_PAYLOAD
    if facts.references_missing_document:
        return MISSING_DOCUMENT_SOURCE
    if not facts.source_is_resumable:
        return INACTIVE_SOURCE
    return ELIGIBLE_SOURCE


@dataclass(frozen=True)
class IndexingTransitionPlan:
    """One operation's decision for one job.

    For ``QUARANTINE``, ``quarantine_reason`` is the stored error text and
    ``quarantine_keeps_redacted_payload`` says whether a support-safe copy of
    the parsed payload is kept on the quarantined row: only when the stored
    payload parsed, so never for a corrupt payload, which has nothing safe to
    keep.
    """

    verdict: str
    action: str
    quarantine_keeps_redacted_payload: bool = False

    @property
    def quarantine_reason(self) -> str | None:
        return self.verdict if self.action == QUARANTINE else None


def _plan(facts: IndexingSourceFacts, verdict: str, action: str) -> IndexingTransitionPlan:
    return IndexingTransitionPlan(
        verdict,
        action,
        quarantine_keeps_redacted_payload=(
            action == QUARANTINE and facts.payload_anomaly is None
        ),
    )


def _quarantine_or(
    facts: IndexingSourceFacts, verdict: str, otherwise: str
) -> IndexingTransitionPlan:
    if verdict in QUARANTINE_VERDICTS:
        return _plan(facts, verdict, QUARANTINE)
    return _plan(facts, verdict, otherwise)


UNVERIFIED_REUSE_REFUSAL = "cannot reuse indexing job with unverified source provenance"
CONSUMER_REASSIGNMENT_REFUSAL = "cannot reassign indexing job to another consumer"
SOURCE_REMOVAL_REFUSAL = "cannot remove indexing job source provenance"
DOCUMENT_REASSIGNMENT_REFUSAL = "cannot reassign indexing job to another document"
RAG_INDEX_CONSUMER = "rag-index"


def _names_document(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class IndexingEnqueueReuseFacts:
    """What enqueue knows about the existing row a submission would replace.

    ``existing_payload`` is the parsed stored payload (an empty dictionary
    when ``existing_payload_anomaly`` is set).  The history fields come from
    the existing job's event history; ``submitted_document_id`` and
    ``requested_consumer`` describe the new submission after the store has
    bound it to the current document snapshot.
    """

    existing_payload: dict[str, Any]
    existing_payload_anomaly: str | None
    existing_consumer: Any
    history_document_id: str | None
    history_source_conflict: bool
    requested_consumer: str | None
    submitted_document_id: Any

    @property
    def existing_document_id(self) -> Any:
        if self.existing_payload_anomaly is not None:
            return None
        return self.existing_payload.get("document_id")

    @property
    def established_document_id(self) -> Any:
        """The source the durable job ID already belongs to, if any.

        History wins over the current row; the raw value is kept (it may be
        a non-string from an old payload), and only a non-blank string pins
        the job to one document.
        """
        return self.history_document_id or self.existing_document_id

    @property
    def existing_has_rag_provenance(self) -> bool:
        return self.existing_payload_anomaly is None and _names_document(
            self.existing_payload.get("rag_enqueue_generation")
        )


def plan_enqueue_reuse(facts: IndexingEnqueueReuseFacts) -> str | None:
    """Refusal text for reusing an existing job ID, or ``None`` to allow it.

    The checks run in a fixed order and the first failure decides the text:

    1. the existing job's history names more than one source;
    2. the existing payload names a different source than that history;
    3. the existing payload is corrupt and no history establishes a source
       (the row cannot prove which source owns the job ID);
    4. the submission asks for a different consumer.  The one permitted
       change is adopting a consumer-less legacy row for ``rag-index`` when
       that row carries a durable RAG enqueue generation, so payload shape
       alone never grants queue ownership;
    5. a job pinned to one source may not drop its source or move to another
       document; queue history is provenance for exactly one document.

    Each refusal leaves the existing row and its audit trail untouched.
    """
    if facts.history_source_conflict:
        return UNVERIFIED_REUSE_REFUSAL
    if payload_conflicts_with_history(
        facts.history_document_id, facts.existing_document_id
    ):
        return UNVERIFIED_REUSE_REFUSAL
    established = facts.established_document_id
    if facts.existing_payload_anomaly is not None and established is None:
        return UNVERIFIED_REUSE_REFUSAL
    if facts.existing_consumer != facts.requested_consumer and not (
        facts.existing_consumer is None
        and facts.requested_consumer == RAG_INDEX_CONSUMER
        and facts.existing_has_rag_provenance
    ):
        return CONSUMER_REASSIGNMENT_REFUSAL
    if _names_document(established):
        if not _names_document(facts.submitted_document_id):
            return SOURCE_REMOVAL_REFUSAL
        if established != facts.submitted_document_id:
            return DOCUMENT_REASSIGNMENT_REFUSAL
    return None


def enqueue_checks_quarantined_document(
    submitted_document_id: Any, requested_consumer: str | None
) -> bool:
    """Whether enqueue must look for quarantined work on the same document.

    Only RAG work naming a document is checked; the quarantine boundary is
    per document for that consumer.
    """
    return (
        _names_document(submitted_document_id)
        and requested_consumer == RAG_INDEX_CONSUMER
    )


def plan_enqueue_quarantine_admission(
    submitted_document_id: str,
    *,
    quarantined_job_found: bool,
    existing_status: str | None,
) -> str | None:
    """Refusal text when quarantined work blocks new RAG work, else ``None``.

    A document whose RAG work was quarantined (on the current row or in any
    job's event history) takes no new RAG work, except a resubmission of a
    job that is itself the quarantined row.  ``existing_status`` is ``None``
    when the job ID is new.
    """
    if quarantined_job_found and existing_status != "quarantined":
        return (
            "cannot enqueue indexing job for quarantined document: "
            f"{submitted_document_id}"
        )
    return None


def source_id_follows_document(
    *,
    source_id: Any,
    submitted_document_id: Any,
    canonical_document_id: str,
    source_id_has_no_separate_identity: bool,
    source_id_resolves_to_document: Callable[[], bool],
) -> bool:
    """Whether binding a RAG payload to a document also rebinds ``source_id``.

    ``source_id`` follows the document when it carries no identity of its
    own (the caller says when: it was the reference the document was
    resolved from, or it is absent), when it already names the submitted or
    the resolved document, or when it resolves to that document itself.  An
    unrelated standalone source keeps its own ``source_id``.  The checks run
    in that order and stop at the first match, so the resolution read (the
    callback) only happens when nothing cheaper decided.
    """
    return (
        source_id_has_no_separate_identity
        or source_id == submitted_document_id
        or source_id == canonical_document_id
        or source_id_resolves_to_document()
    )


def bind_payload_to_document_snapshot(
    payload: dict[str, Any],
    *,
    document_id: str,
    text: str,
    version_id: str,
    block_ids: list[str],
    source_id_follows: bool,
) -> dict[str, Any]:
    """A copy of ``payload`` bound to one current document snapshot.

    Every canonicalization path (enqueue and the stored-row reconciler)
    binds the same five fields in the same order, so the stored JSON key
    order is the same whichever path wrote it.
    """
    bound = dict(payload)
    bound["document_id"] = document_id
    if source_id_follows:
        bound["source_id"] = document_id
    bound["text"] = text
    bound["document_version_id"] = version_id
    bound["block_ids"] = block_ids
    return bound


def snapshot_binding_changes_worker_input(
    stored: dict[str, Any], bound: dict[str, Any]
) -> bool:
    """Whether a re-bound stored payload hands a worker different input.

    A changed text or document version needs a fresh RAG enqueue generation,
    so results computed for the old input cannot be published for the new.
    """
    return bound.get("text") != stored.get("text") or bound.get(
        "document_version_id"
    ) != stored.get("document_version_id")


def plan_enqueue_initial_status(facts: IndexingSourceFacts) -> str:
    """Initial status for newly submitted worker input.

    New work for a source that exists but is hidden (trash, logical delete)
    is kept ``stale`` so a restore can make the exact job resumable again.
    A submitted payload naming a missing document stays ``pending``; the next
    restart claim quarantines it.
    """
    verdict = adjudicate_indexing_source(facts)
    return "stale" if verdict == INACTIVE_SOURCE else "pending"


def plan_restart_claim_transition(
    facts: IndexingSourceFacts, *, current_status: str
) -> IndexingTransitionPlan:
    """Startup claim of a pending/stale/interrupted job."""
    verdict = adjudicate_indexing_source(facts)
    if verdict == INACTIVE_SOURCE:
        # A row already marked stale needs no duplicate event on later
        # restarts.
        action = LEAVE if current_status == "stale" else MARK_SOURCE_INACTIVE
        return _plan(facts, verdict, action)
    if verdict == ELIGIBLE_SOURCE:
        return _plan(facts, verdict, PROCEED)
    return _plan(facts, verdict, QUARANTINE)


def plan_restart_interrupt_transition(
    facts: IndexingSourceFacts,
) -> IndexingTransitionPlan:
    """Restart recovery of a running job whose claim is not live."""
    verdict = adjudicate_indexing_source(facts)
    if verdict == INACTIVE_SOURCE:
        return _plan(facts, verdict, MARK_SOURCE_INACTIVE)
    return _quarantine_or(facts, verdict, PROCEED)


def plan_worker_result_transition(
    facts: IndexingSourceFacts, *, requested_status: str
) -> IndexingTransitionPlan:
    """A worker (or lifecycle caller) reporting a new status for a job.

    A missing or inactive source only overrides a terminal or ``running``
    report; any other requested status proceeds as asked.
    """
    verdict = adjudicate_indexing_source(facts)
    source_checked = (
        requested_status in INDEXING_QUEUE_TERMINAL_STATUSES
        or requested_status == "running"
    )
    if verdict in (CONFLICTING_SOURCE_PROVENANCE, CORRUPT_PAYLOAD):
        return _plan(facts, verdict, QUARANTINE)
    if verdict == MISSING_DOCUMENT_SOURCE:
        return _plan(facts, verdict, QUARANTINE if source_checked else PROCEED)
    if verdict == INACTIVE_SOURCE:
        return _plan(
            facts, verdict, MARK_SOURCE_INACTIVE if source_checked else PROCEED
        )
    return _plan(facts, verdict, PROCEED)


def plan_claim_renewal_transition(
    facts: IndexingSourceFacts,
) -> IndexingTransitionPlan:
    """A worker extending its own live claim.

    Renewal checks a corrupt payload before history conflicts, so a corrupt
    row whose history also conflicts is reported (and quarantined) as
    corrupt rather than as conflicting.
    """
    verdict = adjudicate_indexing_source(facts, corrupt_payload_first=True)
    if verdict == INACTIVE_SOURCE:
        return _plan(facts, verdict, MARK_SOURCE_INACTIVE)
    return _quarantine_or(facts, verdict, PROCEED)


def plan_stale_listing_view(facts: IndexingSourceFacts) -> IndexingTransitionPlan:
    """The stale/interrupted job listing; read-only, never authority to dispatch.

    A corrupt payload is listed with its decode category and no payload; a
    missing or inactive source is left out; an eligible source is listed.
    The listing builds its facts without history, so a conflicting verdict
    cannot arise; if it ever does it is listed with that verdict as its
    anomaly rather than hidden or shown as clean.
    """
    verdict = adjudicate_indexing_source(facts)
    if verdict in (MISSING_DOCUMENT_SOURCE, INACTIVE_SOURCE):
        return _plan(facts, verdict, OMIT)
    if verdict == ELIGIBLE_SOURCE:
        return _plan(facts, verdict, REPORT)
    return _plan(facts, verdict, REPORT_ANOMALY)


def plan_diagnostic_view(facts: IndexingSourceFacts) -> IndexingTransitionPlan:
    """Read-only resumable-work diagnostics; never authority to dispatch."""
    verdict = adjudicate_indexing_source(facts)
    if verdict in QUARANTINE_VERDICTS:
        # Diagnostics build their facts without history, so a conflicting
        # verdict cannot arise today; if it ever does, report it as
        # unresumable rather than resumable.
        return _plan(facts, verdict, REPORT_UNRESUMABLE)
    if verdict == INACTIVE_SOURCE:
        return _plan(facts, verdict, OMIT)
    return _plan(facts, verdict, REPORT_RESUMABLE)
