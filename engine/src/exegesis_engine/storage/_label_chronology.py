"""Legacy label chronology rules shared by the trust store's basket resolvers.

Older basket records name their source document by a visible label instead of
the immutable document ID.  Labels are reused after renames and permanent
deletions, so turning such a reference back into an immutable ID needs the
capture time of the reference and the tenure intervals during which each
document held the label.  This module owns the pure parts of that decision:

* the lenient legacy timestamp parser (naive values are read as UTC),
* the capture-timestamp classification that keeps an *absent* timestamp
  distinct from a *supplied but invalid* one,
* the metadata key precedence that picks a legacy capture timestamp,
* the quarantine predicate for basket lifecycle events,
* the exact-identity, tenure-interval and sole-candidate rules of the legacy
  owner resolver, returning an explicit resolved/ambiguous/missing verdict,
* the ownership-relationship rules (did a document hold a label at a capture
  time), returning a typed related/unrelated verdict naming its rule,
* the earliest-capture rules over one basket item's lifecycle events,
* the per-item source precedence used by the basket source migration, and
  its ``needs_review`` status recovery and unresolved-item quarantine plans.

It is pure: no database, filesystem, environment or lock access.  The trust
store gathers the facts (exact identity row, current-label owners, historical
owners and their tenure intervals, previous labels, live replacements, prior
lifecycle events) through its own connection-scoped queries and passes them
in.

The readers deliberately keep different timestamp rules, and each rule below
says which it applies.  The legacy owner resolver treats a supplied but
invalid capture as ambiguous.  The relationship check and the earliest-capture
source filter are only reached for references the migration already accepted,
and read an invalid capture as untimed; the earliest-capture reader still
returns the first invalid value so the resolver refuses it afterwards.

Strict authorization chronology is deliberately not here: device
authorization timestamps are parsed by the store's timezone-aware parser,
which rejects naive values.  Legacy basket chronology must keep accepting the
naive timestamps older records were written with, so the two parsers stay
separate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Literal, Mapping


def parse_iso_timestamp(val: object) -> datetime | None:
    """Parse and normalize ISO timestamp strings to UTC-aware datetime objects."""
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


@dataclass(frozen=True)
class CaptureTimestamp:
    """A legacy capture timestamp, classified once.

    ``supplied`` is false only for ``None`` or a blank string.  Any other
    value is supplied; when it does not parse, the timestamp is ``invalid``,
    which the legacy resolver treats as unprovable chronology (ambiguous)
    rather than as an absent timestamp.
    """

    raw: object
    supplied: bool
    parsed: datetime | None

    @property
    def absent(self) -> bool:
        return not self.supplied

    @property
    def invalid(self) -> bool:
        return self.supplied and self.parsed is None


def classify_capture_timestamp(raw: object) -> CaptureTimestamp:
    """Classify ``raw`` as absent, invalid or parsed without losing which."""
    supplied = raw is not None and not (isinstance(raw, str) and not raw.strip())
    return CaptureTimestamp(
        raw=raw,
        supplied=supplied,
        parsed=parse_iso_timestamp(raw) if supplied else None,
    )


def legacy_capture_timestamp(metadata: Mapping[str, Any], *fallbacks: object) -> Any:
    """Return the capture timestamp a legacy basket record carries.

    Precedence is ``created_at``, then ``added_at``, then ``timestamp``, then
    each fallback in order; the first truthy value wins.  When none is truthy
    the last value examined is returned unchanged, exactly as the chained
    ``or`` expression it replaces.
    """
    value = (
        metadata.get("created_at")
        or metadata.get("added_at")
        or metadata.get("timestamp")
    )
    for fallback in fallbacks:
        value = value or fallback
    return value


def lifecycle_event_is_quarantined(status: object, metadata: Mapping[str, Any]) -> bool:
    """Report whether a basket lifecycle event is quarantined for review.

    A quarantined event is never evidence for source ownership: its status is
    ``needs_review`` or its metadata carries ``needs_review: True``.
    """
    return status == "needs_review" or metadata.get("needs_review") is True


LegacyLabelOutcome = Literal["resolved", "ambiguous", "missing"]


@dataclass(frozen=True)
class LegacyLabelResolution:
    """The verdict of resolving a legacy label reference.

    ``resolved`` names exactly one immutable document; ``ambiguous`` means
    ownership could not be proven (the caller must quarantine or refuse the
    match); ``missing`` means no document has ever held the label, so a
    caller may fall back to its own alias rules.  ``evidence`` names the rule
    that produced the verdict.
    """

    outcome: LegacyLabelOutcome
    document_id: str | None
    evidence: str

    def as_legacy_tuple(self) -> tuple[str | None, bool]:
        """Return the historical ``(resolved_doc_id, is_ambiguous)`` pair."""
        return self.document_id, self.outcome == "ambiguous"


def resolved(document_id: str, evidence: str) -> LegacyLabelResolution:
    return LegacyLabelResolution("resolved", document_id, evidence)


def ambiguous(evidence: str) -> LegacyLabelResolution:
    return LegacyLabelResolution("ambiguous", None, evidence)


def missing(evidence: str) -> LegacyLabelResolution:
    return LegacyLabelResolution("missing", None, evidence)


@dataclass(frozen=True)
class ExactDocumentIdentity:
    """The documents row whose immutable ID equals the referenced label."""

    document_id: str
    created_at: Any
    deletion_state: Any


def exact_identity_started(capture: CaptureTimestamp, exact: ExactDocumentIdentity) -> bool:
    """Report whether the capture is not provably earlier than the exact document."""
    parsed_exact_start = (
        parse_iso_timestamp(exact.created_at) if exact.created_at else None
    )
    return (
        capture.parsed is None
        or parsed_exact_start is None
        or capture.parsed >= parsed_exact_start
    )


def exact_identity_needs_tenure(capture: CaptureTimestamp, exact: ExactDocumentIdentity) -> bool:
    """Report whether the exact-identity rule needs the label tenure intervals."""
    return (
        exact.deletion_state == "permanently_deleted"
        and exact_identity_started(capture, exact)
    )


def exact_identity_resolution(
    capture: CaptureTimestamp,
    exact: ExactDocumentIdentity,
    tenure: Iterable[tuple[Any, Any]] = (),
) -> LegacyLabelResolution | None:
    """Apply the exact immutable-ID rule; ``None`` means fall through to chronology.

    A live (active or trashed) exact document owns the reference unless the
    capture is provably earlier than its creation.  A permanently deleted
    exact document owns it only for a timed capture that falls on or before
    the end of one of its tenure intervals (an open interval counts).
    """
    started = exact_identity_started(capture, exact)
    if started and exact.deletion_state in ("active", "trashed"):
        return resolved(exact.document_id, "exact_identity")
    if started and exact.deletion_state == "permanently_deleted":
        for _, end_ts in tenure:
            parsed_end = parse_iso_timestamp(end_ts) if end_ts else None
            if capture.parsed is not None and (
                parsed_end is None or capture.parsed <= parsed_end
            ):
                return resolved(exact.document_id, "exact_identity_deleted_tenure")
    return None


@dataclass(frozen=True)
class LabelOwnershipCandidate:
    """One document that currently holds, held, or is named by the label.

    ``row_present`` is false for a history-only orphan with no documents row.
    ``tenure`` is the interval list from the store's tenure reader, before the
    no-interval synthesis rule is applied.
    """

    document_id: str
    row_present: bool
    created_at: Any
    deletion_state: Any
    updated_at: Any
    tenure: tuple[tuple[Any, Any], ...]

    def effective_tenure(self) -> tuple[tuple[Any, Any], ...]:
        """Return the tenure intervals, synthesizing one when none is recorded.

        A candidate with no recorded interval but a documents row is taken to
        have held the label from its creation, until its deletion when it was
        permanently deleted and open otherwise.
        """
        if self.tenure:
            return self.tenure
        if not self.row_present:
            return ()
        end_ts = self.updated_at if self.deletion_state == "permanently_deleted" else None
        return ((self.created_at, end_ts),)


def label_interval_contains(parsed_dt: datetime, start_ts: object, end_ts: object) -> bool:
    """Return whether a timestamp falls in a half-open label interval ``[start, end)``.

    A missing (or unparsable) start or end bound is open on that side.  The
    legacy owner resolver and the store's ownership-relationship check both
    use this one test.
    """
    parsed_start = parse_iso_timestamp(start_ts) if start_ts else None
    parsed_end = parse_iso_timestamp(end_ts) if end_ts else None
    if parsed_start is not None and parsed_dt < parsed_start:
        return False
    if parsed_end is not None and parsed_dt >= parsed_end:
        return False
    return True


def _candidate_held_label_at(
    capture: CaptureTimestamp, candidate: LabelOwnershipCandidate
) -> bool:
    for start_ts, end_ts in candidate.effective_tenure():
        if capture.parsed is None:
            if end_ts is None and candidate.deletion_state in ("active", "trashed"):
                return True
        elif label_interval_contains(capture.parsed, start_ts, end_ts):
            return True
    return False


def chronology_resolution(
    capture: CaptureTimestamp,
    candidates: Iterable[LabelOwnershipCandidate],
) -> LegacyLabelResolution:
    """Resolve a label among its ownership candidates by tenure chronology.

    A timed capture is owned by the single candidate whose half-open tenure
    ``[start, end)`` contains it.  An untimed capture is owned by the single
    live candidate holding an open tenure.  When no unique owner exists, an
    untimed capture with exactly one live candidate still resolves to it;
    anything else is ambiguous.  Candidate order never affects the verdict.
    """
    candidate_list = list(candidates)
    if not candidate_list:
        return missing("no_label_owner")
    matching = {
        candidate.document_id
        for candidate in candidate_list
        if _candidate_held_label_at(capture, candidate)
    }
    if len(matching) == 1:
        return resolved(next(iter(matching)), "unique_tenure_owner")
    if capture.parsed is None and capture.absent and len(candidate_list) == 1:
        sole = candidate_list[0]
        if sole.row_present and sole.deletion_state in ("active", "trashed"):
            return resolved(sole.document_id, "sole_live_candidate")
    return ambiguous("no_unique_tenure_owner")


def basket_item_source_precedence(
    canonical_source_id: str | None,
    related_event_owner_ids: set[str],
    unrelated_event_owner_ids: set[str],
) -> LegacyLabelResolution | None:
    """Apply the basket source migration's fixed precedence before chronology.

    1. a canonical exact source (already validated by the caller) wins;
    2. any event naming an unrelated or unresolvable owner makes the item
       ambiguous, so a reused label cannot rebind it;
    3. exactly one related event owner wins.
    ``None`` means none applied and the caller resolves the item's own label
    by chronology.
    """
    if canonical_source_id is not None:
        return resolved(canonical_source_id, "canonical_exact_source")
    if unrelated_event_owner_ids:
        return ambiguous("unrelated_event_owner")
    if len(related_event_owner_ids) == 1:
        return resolved(next(iter(related_event_owner_ids)), "single_event_owner")
    return None


# ---------------------------------------------------------------------------
# Historical acquisition
# ---------------------------------------------------------------------------


def label_acquired_at_or_before(
    acquired_at_values: Iterable[object], target_dt: datetime | None
) -> bool:
    """Report whether any historical owner acquired the label by ``target_dt``.

    ``acquired_at_values`` are the ``acquired_at`` values of every label
    history row for the label.  No row means no earlier owner.  An untimed
    target, or a row whose acquisition time is missing, blank or unparsable,
    counts as an earlier owner: unprovable chronology never clears a reused
    label for an exact identity.
    """
    values = list(acquired_at_values)
    if not values:
        return False
    if target_dt is None:
        return True
    for acquired_raw in values:
        if acquired_raw is None or (
            isinstance(acquired_raw, str) and not acquired_raw.strip()
        ):
            return True
        parsed_acquired = parse_iso_timestamp(acquired_raw)
        if parsed_acquired is None or parsed_acquired <= target_dt:
            return True
    return False


# ---------------------------------------------------------------------------
# Ownership relationship: did a document hold a label at a capture time
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LabelRelationshipVerdict:
    """Whether a resolved document held a label at a capture time, and why."""

    related: bool
    rule: str


def _related(rule: str) -> LabelRelationshipVerdict:
    return LabelRelationshipVerdict(True, rule)


def _unrelated(rule: str) -> LabelRelationshipVerdict:
    return LabelRelationshipVerdict(False, rule)


def relationship_capture_time(timestamp: object) -> datetime | None:
    """Return the capture time the relationship check compares against.

    Unlike the legacy owner resolver, this check reads a supplied but invalid
    timestamp as untimed: it only runs for event references the resolver
    already accepted at that timestamp.
    """
    return classify_capture_timestamp(timestamp).parsed


@dataclass(frozen=True)
class PreviousLabelFacts:
    """A document's recorded previous labels and its creation time."""

    labels: tuple[str, ...]
    created_at: Any


def _exact_relationship_refused_before_tenure(
    capture_dt: datetime,
    exact: ExactDocumentIdentity,
    earlier_historical_owner: bool,
) -> str | None:
    parsed_created = parse_iso_timestamp(exact.created_at) if exact.created_at else None
    if parsed_created is not None and capture_dt < parsed_created:
        return "capture_before_creation"
    # A capture before a known creation was refused above, so an earlier
    # historical owner only decides when the creation time is unknown.
    if earlier_historical_owner and parsed_created is None:
        return "earlier_historical_owner"
    return None


def exact_relationship_needs_tenure(
    capture_dt: datetime | None,
    exact: ExactDocumentIdentity,
    earlier_historical_owner: bool,
) -> bool:
    """Report whether the exact-identity relationship rule reads the tenure."""
    return (
        capture_dt is not None
        and exact.deletion_state == "permanently_deleted"
        and _exact_relationship_refused_before_tenure(
            capture_dt, exact, earlier_historical_owner
        )
        is None
    )


def exact_label_relationship(
    capture_dt: datetime | None,
    exact: ExactDocumentIdentity | None,
    *,
    earlier_historical_owner: bool = False,
    tenure: Iterable[tuple[Any, Any]] = (),
    live_replacement: bool = False,
) -> LabelRelationshipVerdict:
    """Apply the relationship rule when the document ID equals the label.

    With no documents row the identity is related.  A timed capture is
    unrelated when it is earlier than the document's creation, when the
    creation time is unknown and another document acquired the label by then,
    or when the document is permanently deleted and the capture is later than
    the end of its first tenure interval.  An untimed capture is unrelated
    only when the document is permanently deleted and another live document
    now holds the label.  ``earlier_historical_owner``, ``tenure`` and
    ``live_replacement`` are read only where these rules need them.
    """
    if exact is None:
        return _related("exact_identity_without_row")
    if capture_dt is not None:
        refusal = _exact_relationship_refused_before_tenure(
            capture_dt, exact, earlier_historical_owner
        )
        if refusal is not None:
            return _unrelated(refusal)
        if exact.deletion_state == "permanently_deleted":
            intervals = list(tenure)
            if intervals:
                _, end_ts = intervals[0]
                parsed_end = parse_iso_timestamp(end_ts) if end_ts else None
                if parsed_end is not None and capture_dt > parsed_end:
                    return _unrelated("capture_after_deleted_tenure")
        return _related("exact_identity_timed")
    if exact.deletion_state == "permanently_deleted" and live_replacement:
        return _unrelated("live_replacement_holds_label")
    return _related("exact_identity_untimed")


def tenure_relationship(
    capture_dt: datetime | None, tenure: Iterable[tuple[Any, Any]]
) -> LabelRelationshipVerdict:
    """Apply the tenure rule to a non-empty interval list for the document.

    An untimed capture is related; a timed one is related when a half-open
    interval contains it.
    """
    if capture_dt is None:
        return _related("tenure_untimed")
    if any(
        label_interval_contains(capture_dt, start_ts, end_ts)
        for start_ts, end_ts in tenure
    ):
        return _related("tenure_contains_capture")
    return _unrelated("capture_outside_tenure")


def previous_label_relationship(
    capture_dt: datetime | None,
    label: str,
    previous: PreviousLabelFacts | None,
) -> LabelRelationshipVerdict:
    """Apply the previous-label rule for a document with no tenure for the label.

    The document is related when it lists the label as a previous label and
    the capture is untimed, or not earlier than its creation (an unknown
    creation time does not refuse).
    """
    if previous is None or label not in previous.labels:
        return _unrelated("label_never_held")
    if capture_dt is None:
        return _related("previous_label_untimed")
    parsed_created = (
        parse_iso_timestamp(previous.created_at) if previous.created_at else None
    )
    if parsed_created is None or capture_dt >= parsed_created:
        return _related("previous_label_since_creation")
    return _unrelated("previous_label_capture_before_creation")


# ---------------------------------------------------------------------------
# Earliest capture over one basket item's lifecycle events
# ---------------------------------------------------------------------------


EventSourceScope = Literal["unscoped", "same_reference", "owner_check", "skip"]


def event_source_scope(
    event_source_reference: object, source_document_id: str | None
) -> EventSourceScope:
    """Classify an event against the earliest-capture source filter.

    Without a source filter every event counts (``unscoped``).  With one, an
    event without a non-blank source reference is skipped, an event naming
    the same reference counts, and an event naming another reference counts
    only when that reference is an existing document that held the filtered
    label at the event's capture time (``owner_check``).
    """
    if source_document_id is None:
        return "unscoped"
    if not isinstance(event_source_reference, str) or not event_source_reference.strip():
        return "skip"
    if event_source_reference == source_document_id:
        return "same_reference"
    return "owner_check"


def closed_start_tenure_contains(
    capture_dt: datetime | None, tenure: Iterable[tuple[Any, Any]]
) -> bool:
    """The earliest-capture owner filter's tenure test.

    No interval means no tenure.  An untimed capture is inside any recorded
    tenure.  A timed capture is inside an interval only when the interval has
    a parsable start at or before it; a missing or unparsable end is open.
    This is stricter on the start bound than ``label_interval_contains`` and
    stays separate from it on purpose.
    """
    intervals = list(tenure)
    if not intervals:
        return False
    if capture_dt is None:
        return True
    for start_ts, end_ts in intervals:
        parsed_start = parse_iso_timestamp(start_ts) if start_ts else None
        parsed_end = parse_iso_timestamp(end_ts) if end_ts else None
        if parsed_start is None:
            continue
        if parsed_end is not None:
            if parsed_start <= capture_dt < parsed_end:
                return True
        elif capture_dt >= parsed_start:
            return True
    return False


def earliest_capture_timestamp(capture_values: Iterable[object]) -> Any:
    """Return the earliest capture among the admitted events' capture values.

    Absent (``None`` or blank) values are ignored.  The first supplied but
    unparsable value wins over every valid one and is returned as a string,
    so the caller's resolver refuses invalid chronology instead of reading it
    as absent.  Otherwise the raw value of the earliest parsed capture is
    returned; on equal instants the first one examined is kept.  ``None``
    when nothing was supplied.
    """
    earliest_raw: Any = None
    earliest_dt: datetime | None = None
    invalid_raw: str | None = None
    for raw in capture_values:
        capture = classify_capture_timestamp(raw)
        if not capture.supplied:
            continue
        if capture.parsed is None:
            if invalid_raw is None:
                invalid_raw = str(raw)
            continue
        if earliest_dt is None or capture.parsed < earliest_dt:
            earliest_dt = capture.parsed
            earliest_raw = raw
    if invalid_raw is not None:
        return invalid_raw
    return earliest_raw


# ---------------------------------------------------------------------------
# Basket source migration: needs_review recovery and quarantine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PriorLifecycleEvent:
    """One lifecycle event of an item whose status is not ``needs_review``.

    ``flagged`` is true when the event's metadata carries ``needs_review:
    True``; a flagged event is never a recovery source.
    """

    status: object
    created_at: object
    flagged: bool


ReviewMarkerAction = Literal["set", "clear", "keep"]


@dataclass(frozen=True)
class ReviewRecoveryPlan:
    """What a resolved item's status and ``needs_review`` marker become.

    ``marker`` is ``set`` (write ``needs_review: True``), ``clear`` (drop
    the key, whatever its value) or ``keep`` (leave the metadata as is).
    """

    target_status: object
    marker: ReviewMarkerAction
    rule: str


def review_recovery_needs_prior_events(status: object, metadata_flagged: bool) -> bool:
    """Report whether the recovery plan for this item reads its prior events."""
    return metadata_flagged or status == "needs_review"


def resolved_item_review_recovery(
    status: object,
    metadata_flagged: bool,
    prior_events: Iterable[PriorLifecycleEvent],
    recoverable_statuses: frozenset[str] | set[str],
) -> ReviewRecoveryPlan:
    """Plan the ``needs_review`` recovery of an item whose source resolved.

    1. An item flagged ``needs_review: True`` takes the status of its latest
       unflagged prior event whose status is in ``recoverable_statuses`` and
       whose time parses (equal instants keep the first event), and drops the
       flag.  With no such event it becomes ``needs_review`` and keeps the
       flag.
    2. An unflagged item already in ``needs_review`` gains the flag when it
       has no unflagged prior event at all (the status vocabulary is not
       consulted here); otherwise it is left as it is.
    3. Any other item drops the ``needs_review`` key.
    """
    events = list(prior_events)
    if metadata_flagged:
        latest_status: object = None
        latest_dt: datetime | None = None
        for event in events:
            if event.flagged:
                continue
            if event.status in recoverable_statuses:
                event_dt = parse_iso_timestamp(event.created_at)
                if event_dt is not None and (latest_dt is None or event_dt > latest_dt):
                    latest_dt = event_dt
                    latest_status = event.status
        if latest_status is not None:
            return ReviewRecoveryPlan(latest_status, "clear", "latest_unflagged_prior_status")
        return ReviewRecoveryPlan("needs_review", "set", "no_recoverable_prior_status")
    if status == "needs_review":
        if any(not event.flagged for event in events):
            return ReviewRecoveryPlan(status, "keep", "unflagged_prior_event_exists")
        return ReviewRecoveryPlan(status, "set", "no_unflagged_prior_event")
    return ReviewRecoveryPlan(status, "clear", "not_under_review")


_LEGACY_CAPTURE_KEYS = ("created_at", "timestamp", "added_at")


@dataclass(frozen=True)
class UnresolvedItemQuarantine:
    """How an item whose source did not resolve is quarantined.

    The item is recorded as ``needs_review`` with ``needs_review: True``;
    ``capture_stamp``, when not ``None``, is written as ``created_at`` so the
    capture time the resolver used survives the quarantine.
    """

    capture_stamp: Any


def unresolved_item_quarantine(
    status: object, metadata: Mapping[str, Any], item_ts: object
) -> UnresolvedItemQuarantine | None:
    """Plan the quarantine of an unresolved item; ``None`` leaves it untouched.

    An item already in ``needs_review`` with the flag set is left alone (no
    new lifecycle event).  Otherwise the capture time is stamped only when it
    is truthy and the metadata has none of the legacy capture keys, so an
    existing key is never overwritten.
    """
    if status == "needs_review" and metadata.get("needs_review") is True:
        return None
    stamp = None
    if item_ts and not any(key in metadata for key in _LEGACY_CAPTURE_KEYS):
        stamp = item_ts
    return UnresolvedItemQuarantine(capture_stamp=stamp)
