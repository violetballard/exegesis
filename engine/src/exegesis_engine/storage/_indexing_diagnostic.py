"""Typed projections of durable indexing-queue state for diagnostics.

Four readers in :mod:`exegesis_engine.storage.sqlite_store` describe queue
jobs without exposing what a job was asked to index:

``get_resumable_indexing_job_diagnostics`` (the worker view)
    What startup could resume, with orphaned or corrupt jobs reported as
    unresumable instead of disappearing.  :class:`ResumableJobDiagnostic`.
``get_indexing_job_diagnostics_by_job_id`` (the diagnostic view)
    Any durable job, including those whose source was trashed or logically
    deleted.  :class:`IndexingJobDiagnostic`.
``store_indexing_queue_support_bundle_sources`` (the support view)
    One ``indexing_queue`` support source per job, built from the diagnostic
    view by :meth:`IndexingJobDiagnostic.support_source`.
``get_stale_or_interrupted_indexing_jobs`` (the stale listing)
    Stale or interrupted jobs whose source is still active, newest first,
    with corrupt payloads listed by decode category only.
    :class:`StaleOrInterruptedJobDiagnostic`.

Every queue event a view mentions is a :class:`QueueEventProjection`: the
store has already replaced an unknown status label with ``"invalid"`` plus a
content-free anomaly category, and has support-redacted the payload (``{}``
with a decode category when it could not be decoded).  This module never sees
a raw label or payload, so it cannot re-expose one.

``resumable`` in either view is a diagnostic classification, never authority
to dispatch: only the queue's conditional claim hands work to a worker.

Bounded-history policy
    The diagnostic and support views may bound ``history`` to the *earliest*
    ``limit`` events in chronological order.  ``event_count`` and the latest
    transition are independent of that window, and
    ``history_truncated`` says when the window dropped events.  Basket
    lifecycle support sources bound their history to the most recent
    transitions instead; the two windows differ on purpose.  The worker view
    is never bounded.

Each ``as_dict``/``*_record`` method reproduces the exact keys and key order
its reader has always returned; the readers' callers and stored support data
depend on them.

It is pure: no database, filesystem, environment or lock access.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

ResumableVerdict = Literal["corrupt", "unresumable", "resumable"]
"""How the worker view reports one candidate job."""

CORRUPT: ResumableVerdict = "corrupt"
UNRESUMABLE: ResumableVerdict = "unresumable"
RESUMABLE: ResumableVerdict = "resumable"


@dataclass(frozen=True)
class QueueEventProjection:
    """One persisted queue event, already made support-safe by the store."""

    status: object
    """The persisted label when it is a known event status, else ``"invalid"``."""
    status_anomaly: str | None
    payload: Any
    """Support-redacted payload; ``{}`` when it could not be decoded."""
    payload_anomaly: str | None
    created_at: object
    event_id: object = None

    def support_history_record(self) -> dict[str, Any]:
        """The record shape of the diagnostic and support views' history."""
        record: dict[str, Any] = {
            "event_id": self.event_id,
            "status": self.status,
            "created_at": self.created_at,
            "payload": self.payload,
        }
        self._add_anomalies(record)
        return record

    def worker_history_record(self) -> dict[str, Any]:
        """The record shape of the worker view's history."""
        record: dict[str, Any] = {
            "event_id": self.event_id,
            "status": self.status,
            "payload": self.payload,
            "created_at": self.created_at,
        }
        self._add_anomalies(record)
        return record

    def _add_anomalies(self, record: dict[str, Any]) -> None:
        if self.payload_anomaly is not None:
            record["payload_anomaly"] = self.payload_anomaly
        if self.status_anomaly is not None:
            record["status_anomaly"] = self.status_anomaly


@dataclass(frozen=True)
class ResumableJobDiagnostic:
    """One job reported by the worker view."""

    job_id: str
    status: object
    updated_at: object
    verdict: ResumableVerdict
    payload: Any
    """Support-redacted job payload.  Never exported for a corrupt job."""
    anomaly: str | None
    """Payload decode category (corrupt) or source verdict (unresumable)."""
    history: tuple[QueueEventProjection, ...]
    """The job's complete event history; ``event_count`` is its length."""
    latest: QueueEventProjection | None
    """The last history event with its own copy of the redacted payload."""

    def as_dict(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "job_id": self.job_id,
            "status": self.status,
            "updated_at": self.updated_at,
            "payload": {} if self.verdict == CORRUPT else self.payload,
            "resumable": self.verdict == RESUMABLE,
        }
        # The anomaly key's position differs between the two unresumable
        # shapes; both orders are kept as the reader always returned them.
        if self.verdict == CORRUPT:
            snapshot["anomaly"] = self.anomaly
            snapshot["terminal"] = False
        else:
            snapshot["terminal"] = False
            if self.verdict == UNRESUMABLE:
                snapshot["anomaly"] = self.anomaly
        latest = self.latest
        snapshot.update({
            "event_count": len(self.history),
            "latest_event_status": latest.status if latest else None,
            "latest_event_at": latest.created_at if latest else None,
            "latest_event_payload": latest.payload if latest else None,
            "latest_event_anomaly": latest.payload_anomaly if latest else None,
            "latest_event_status_anomaly": latest.status_anomaly if latest else None,
            "history": [event.worker_history_record() for event in self.history],
        })
        return snapshot


@dataclass(frozen=True)
class StaleOrInterruptedJobDiagnostic:
    """One job reported by the stale/interrupted listing.

    The listing carries no history and no resumable flag.  ``anomaly`` is
    set only for a job the listing could not judge clean (in practice a
    payload decode category); such a job never exports its payload.
    """

    job_id: str
    status: object
    payload: Any
    """Support-redacted job payload; ignored when ``anomaly`` is set."""
    updated_at: object
    anomaly: str | None = None

    def as_dict(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "job_id": self.job_id,
            "status": self.status,
            "payload": {} if self.anomaly is not None else self.payload,
            "updated_at": self.updated_at,
        }
        if self.anomaly is not None:
            record["anomaly"] = self.anomaly
        return record


@dataclass(frozen=True)
class IndexingJobDiagnostic:
    """One durable job reported by the diagnostic view."""

    job_id: str
    status: object
    """The persisted label when it is a known queue status, else ``"invalid"``."""
    status_anomaly: str | None
    updated_at: object
    payload: Any
    """Support-redacted job payload; ``{}`` when it could not be decoded."""
    payload_anomaly: str | None
    source_state: object
    """``not_applicable``, ``missing``, a document deletion state or ``invalid``."""
    source_state_anomaly: str | None
    resumable: bool
    terminal: bool
    event_count: int
    """Durable event total, independent of the history window."""
    history_bounded: bool
    history: tuple[QueueEventProjection, ...]
    latest: QueueEventProjection | None
    """Latest transition in the full history, with a separate payload copy."""

    @property
    def history_truncated(self) -> bool:
        return self.history_bounded and self.event_count > len(self.history)

    def as_dict(self) -> dict[str, Any]:
        diagnostic: dict[str, Any] = {
            "job_id": self.job_id,
            "status": self.status,
            "updated_at": self.updated_at,
            "payload": self.payload,
            "source_state": self.source_state,
            "resumable": self.resumable,
            "terminal": self.terminal,
            "event_count": self.event_count,
            "history_truncated": self.history_truncated,
            "history": [event.support_history_record() for event in self.history],
        }
        latest = self.latest
        if latest is not None:
            diagnostic["latest_event_status"] = latest.status
            diagnostic["latest_event_at"] = latest.created_at
            diagnostic["latest_event_payload"] = latest.payload
            if latest.payload_anomaly is not None:
                diagnostic["latest_event_payload_anomaly"] = latest.payload_anomaly
            if latest.status_anomaly is not None:
                diagnostic["latest_event_status_anomaly"] = latest.status_anomaly
        if self.payload_anomaly is not None:
            diagnostic["payload_anomaly"] = self.payload_anomaly
        if self.status_anomaly is not None:
            diagnostic["status_anomaly"] = self.status_anomaly
        if self.source_state_anomaly is not None:
            diagnostic["source_state_anomaly"] = self.source_state_anomaly
        return diagnostic

    def support_source(self) -> dict[str, Any]:
        """The ``indexing_queue`` support source for this job.

        ``store_support_bundle_sources`` still applies its full write-time
        normalization, and readers re-redact on every read; those passes stay.
        """
        latest = self.latest
        return {
            "source_kind": "indexing_queue",
            "source_status": self.status,
            "data": {
                "job_id": self.job_id,
                "queue_status": self.status,
                "updated_at": self.updated_at,
                "source_state": self.source_state,
                "resumable": self.resumable,
                "terminal": self.terminal,
                "payload_anomaly": self.payload_anomaly,
                "status_anomaly": self.status_anomaly,
                "source_state_anomaly": self.source_state_anomaly,
                "event_count": self.event_count,
                "history_truncated": self.history_truncated,
                "latest_event_status": latest.status if latest else None,
                "latest_event_status_anomaly": latest.status_anomaly if latest else None,
                "latest_event_at": latest.created_at if latest else None,
                # The latest durable transition stays inspectable even when it
                # falls outside the bounded history window; its payload is
                # already redacted.
                "latest_event_payload": latest.payload if latest else None,
                "latest_event_payload_anomaly": (
                    latest.payload_anomaly if latest else None
                ),
                "payload": self.payload,
                "history": [event.support_history_record() for event in self.history],
            },
        }
