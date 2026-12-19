"""Value types for RAG index jobs, worker results and queue status.

These types carry no store, provider or thread: the queue adapter, the
worker and the status commands build and read them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Iterable


def _validate_identifier(field_name: str, value: object) -> None:
    """Check one queue identifier: a non-blank string without null bytes."""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string, got {type(value).__name__}")
    if not value.strip():
        raise ValueError(f"{field_name} cannot be empty or whitespace only")
    if "\x00" in value:
        raise ValueError(f"{field_name} cannot contain null bytes")


class IndexJobStatus(str, Enum):
    PENDING = "pending"
    STALE = "stale"
    INDEXING = "indexing"
    INDEX_CURRENT = "index_current"
    FTS_ONLY = "fts_only"
    FAILED = "failed"


@dataclass(frozen=True)
class IndexJob:
    job_id: str
    source_id: str
    text: str
    status: IndexJobStatus = IndexJobStatus.PENDING
    error: str | None = None
    updated_at: datetime | None = None
    # The legacy plaintext test store does not require these fields. The
    # canonical ProjectStore adapter persists them for document-backed work.
    document_id: str | None = None
    document_version_id: str | None = None
    block_ids: tuple[str, ...] | None = None
    # ProjectStore assigns this durable marker whenever a job id is refreshed.
    # Workers use it to avoid applying an old attempt's terminal state to a
    # newer queue payload.
    enqueue_generation: str | None = None
    # Canonical queue claims carry a one-use revision token.  It is intentionally
    # absent for the legacy test store, whose transitions have no lease fence.
    claim_revision: int | None = None

    def __post_init__(self) -> None:
        _validate_identifier("job_id", self.job_id)
        _validate_identifier("source_id", self.source_id)
        if not isinstance(self.text, str):
            raise TypeError(f"text must be a string, got {type(self.text).__name__}")
        if "\x00" in self.text:
            raise ValueError("text cannot contain null bytes")
        if not isinstance(self.status, IndexJobStatus):
            raise TypeError(f"status must be an IndexJobStatus, got {type(self.status).__name__}")
        if self.error is not None and not isinstance(self.error, str):
            raise TypeError(f"error must be a string or None, got {type(self.error).__name__}")
        if self.updated_at is not None and not isinstance(self.updated_at, datetime):
            raise TypeError(f"updated_at must be a datetime or None, got {type(self.updated_at).__name__}")
        for field_name, value in (("document_id", self.document_id), ("document_version_id", self.document_version_id)):
            if value is not None and (not isinstance(value, str) or not value.strip() or "\x00" in value):
                raise ValueError(f"{field_name} must be a non-empty string without null bytes or None")
        if self.block_ids is not None and (
            not isinstance(self.block_ids, tuple)
            or any(not isinstance(block_id, str) or not block_id.strip() or "\x00" in block_id for block_id in self.block_ids)
        ):
            raise ValueError("block_ids must be a tuple of non-empty strings without null bytes or None")
        if self.enqueue_generation is not None and (
            not isinstance(self.enqueue_generation, str)
            or not self.enqueue_generation.strip()
            or "\x00" in self.enqueue_generation
        ):
            raise ValueError("enqueue_generation must be a non-empty string without null bytes or None")
        if self.claim_revision is not None and (
            isinstance(self.claim_revision, bool)
            or not isinstance(self.claim_revision, int)
            or self.claim_revision < 1
        ):
            raise ValueError("claim_revision must be a positive integer or None")


@dataclass(frozen=True)
class IndexWorkerResult:
    job_id: str
    status: IndexJobStatus
    warning: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.job_id, str):
            raise TypeError("job_id must be a string")
        if "\x00" in self.job_id:
            raise ValueError("job_id cannot contain null bytes")
        if not isinstance(self.status, IndexJobStatus):
            raise TypeError("status must be an IndexJobStatus")
        if self.warning is not None and not isinstance(self.warning, str):
            raise TypeError("warning must be a string or None")

    @property
    def is_current(self) -> bool:
        return self.status == IndexJobStatus.INDEX_CURRENT


# The queue counters both status types carry, in the order the report lists them.
_STATUS_COUNT_FIELDS = (
    "total_jobs",
    "pending_jobs",
    "stale_jobs",
    "indexing_jobs",
    "current_jobs",
    "fts_only_jobs",
    "failed_jobs",
    "pending_sources",
    "stale_sources",
    "indexing_sources",
    "current_sources",
    "fts_only_sources",
    "failed_sources",
)


def _validate_status_counts(status: object, field_names: Iterable[str]) -> None:
    for field_name in field_names:
        val = getattr(status, field_name)
        if not isinstance(val, int) or isinstance(val, bool):
            raise TypeError(f"{field_name} must be an integer, got {type(val).__name__}")
        if val < 0:
            raise ValueError(f"{field_name} must be non-negative, got {val}")


def _status_counts(status: object) -> dict[str, int]:
    return {field_name: getattr(status, field_name) for field_name in _STATUS_COUNT_FIELDS}


class _RestartableCounts:
    """Restart counts derived the same way for the summary and the report."""

    @property
    def restartable_jobs(self) -> int:
        return self.pending_jobs + self.stale_jobs + self.indexing_jobs  # type: ignore[attr-defined]

    @property
    def restartable_sources(self) -> int:
        return self.indexing_work_sources  # type: ignore[attr-defined]


@dataclass(frozen=True)
class IndexStatusSummary(_RestartableCounts):
    total_jobs: int
    pending_jobs: int
    stale_jobs: int
    indexing_jobs: int
    current_jobs: int
    fts_only_jobs: int
    fts_only_sources: int
    failed_jobs: int
    pending_sources: int = 0
    stale_sources: int = 0
    indexing_sources: int = 0
    current_sources: int = 0
    failed_sources: int = 0
    unique_indexing_work_sources: int | None = None

    def __post_init__(self) -> None:
        _validate_status_counts(self, _STATUS_COUNT_FIELDS)
        if self.unique_indexing_work_sources is not None:
            if not isinstance(self.unique_indexing_work_sources, int) or isinstance(self.unique_indexing_work_sources, bool):
                raise TypeError(
                    "unique_indexing_work_sources must be an integer or None, "
                    f"got {type(self.unique_indexing_work_sources).__name__}"
                )
            if self.unique_indexing_work_sources < 0:
                raise ValueError(f"unique_indexing_work_sources must be non-negative, got {self.unique_indexing_work_sources}")

    @property
    def has_indexing_work(self) -> bool:
        return self.pending_jobs > 0 or self.stale_jobs > 0 or self.indexing_jobs > 0

    @property
    def indexing_work_sources(self) -> int:
        if self.unique_indexing_work_sources is not None:
            return self.unique_indexing_work_sources
        return self.pending_sources + self.stale_sources + self.indexing_sources

    @property
    def is_degraded_to_fts_only(self) -> bool:
        return self.fts_only_jobs > 0

    @property
    def is_index_current(self) -> bool:
        return not self.has_indexing_work and self.failed_jobs == 0 and self.fts_only_jobs == 0

    @property
    def warning(self) -> str | None:
        warnings: list[str] = []
        if self.failed_jobs > 0:
            # Stores report distinct source counts, but callers that construct
            # a status summary from a partial diagnostic snapshot can omit
            # those optional source fields.  Do not turn a real failure into a
            # misleading "0 sources" warning in the user-visible status.
            failed_sources = self.failed_sources or self.failed_jobs
            if failed_sources == 1:
                warnings.append("RAG indexing failed for 1 source; retry after resolving the error.")
            else:
                warnings.append(f"RAG indexing failed for {failed_sources} sources; retry after resolving the errors.")
        if not self.is_degraded_to_fts_only:
            return " ".join(warnings) or None
        affected_sources = self.fts_only_sources or self.fts_only_jobs
        if affected_sources == 1:
            warnings.append("Embeddings unavailable; using FTS-only retrieval for 1 source.")
        else:
            warnings.append(f"Embeddings unavailable; using FTS-only retrieval for {affected_sources} sources.")
        return " ".join(warnings)

    @property
    def label(self) -> str:
        if self.is_index_current:
            return "Index Current"
        return "Indexing"

    def to_report(self) -> IndexStatusReport:
        return IndexStatusReport(
            label=self.label,
            is_index_current=self.is_index_current,
            is_degraded_to_fts_only=self.is_degraded_to_fts_only,
            has_indexing_work=self.has_indexing_work,
            indexing_work_sources=self.indexing_work_sources,
            warning=self.warning,
            **_status_counts(self),
        )


@dataclass(frozen=True)
class IndexStatusReport(_RestartableCounts):
    label: str
    is_index_current: bool
    has_indexing_work: bool
    indexing_work_sources: int
    warning: str | None
    total_jobs: int
    pending_jobs: int
    stale_jobs: int
    indexing_jobs: int
    current_jobs: int
    fts_only_jobs: int
    failed_jobs: int
    pending_sources: int
    stale_sources: int
    indexing_sources: int
    current_sources: int
    fts_only_sources: int
    failed_sources: int
    is_degraded_to_fts_only: bool = False

    def __post_init__(self) -> None:
        if self.label not in {"Indexing", "Index Current"}:
            raise ValueError("label must be 'Indexing' or 'Index Current'")
        if not isinstance(self.is_index_current, bool):
            raise TypeError(f"is_index_current must be a boolean, got {type(self.is_index_current).__name__}")
        if not isinstance(self.is_degraded_to_fts_only, bool):
            raise TypeError(f"is_degraded_to_fts_only must be a boolean, got {type(self.is_degraded_to_fts_only).__name__}")
        if not isinstance(self.has_indexing_work, bool):
            raise TypeError(f"has_indexing_work must be a boolean, got {type(self.has_indexing_work).__name__}")
        if self.warning is not None and not isinstance(self.warning, str):
            raise TypeError(f"warning must be a string or None, got {type(self.warning).__name__}")
        expected_label = "Index Current" if self.is_index_current else "Indexing"
        if self.label != expected_label:
            raise ValueError(
                f"label must be {expected_label!r} when is_index_current is {self.is_index_current}"
            )
        _validate_status_counts(self, ("indexing_work_sources", *_STATUS_COUNT_FIELDS))

        # This report is the public status contract for the M5A indexing
        # substrate. Its derived flags must not disagree with the durable
        # queue counts, otherwise a caller can display a green "Index Current"
        # state while work, a failed index, or FTS-only degradation remains.
        # The summary owns the derivation; the report only checks against it.
        derived = IndexStatusSummary(**_status_counts(self))
        if self.has_indexing_work != derived.has_indexing_work:
            raise ValueError(
                "has_indexing_work must match pending_jobs, stale_jobs, and indexing_jobs"
            )
        if self.is_degraded_to_fts_only != derived.is_degraded_to_fts_only:
            raise ValueError("is_degraded_to_fts_only must match fts_only_jobs")
        if self.is_index_current != derived.is_index_current:
            raise ValueError(
                "is_index_current must match indexing work, failed jobs, and FTS-only degradation"
            )

    def to_dict(self) -> dict[str, Any]:
        """Return dictionary representation of the index status report for diagnostic logging."""
        return {
            "label": self.label,
            "is_index_current": self.is_index_current,
            "is_degraded_to_fts_only": self.is_degraded_to_fts_only,
            "has_indexing_work": self.has_indexing_work,
            "indexing_work_sources": self.indexing_work_sources,
            "warning": self.warning,
            **_status_counts(self),
            "restartable_jobs": self.restartable_jobs,
        }


def summarize_index_status(jobs: list[IndexJob]) -> IndexStatusSummary:
    if not isinstance(jobs, (list, tuple)):
        raise TypeError(f"jobs must be a list or tuple of IndexJob instances, got {type(jobs).__name__}")
    counts = {status: 0 for status in IndexJobStatus}
    source_ids = {status: set() for status in IndexJobStatus}
    indexing_work_source_ids: set[str] = set()
    fts_only_source_ids: set[str] = set()
    failed_source_ids: set[str] = set()
    for job in jobs:
        # Status reporting drives the user-visible ``Indexing`` / ``Index
        # Current`` state.  Do not let a malformed adapter result turn into an
        # incidental AttributeError or KeyError that obscures the queue data
        # problem and leaves callers with ambiguous indexing truth.
        if not isinstance(job, IndexJob):
            raise TypeError(
                "jobs must contain only IndexJob instances, "
                f"got {type(job).__name__}"
            )
        counts[job.status] += 1
        source_ids[job.status].add(job.source_id)
        if job.status in {IndexJobStatus.PENDING, IndexJobStatus.STALE, IndexJobStatus.INDEXING}:
            indexing_work_source_ids.add(job.source_id)
        if job.status == IndexJobStatus.FTS_ONLY:
            fts_only_source_ids.add(job.source_id)
        if job.status == IndexJobStatus.FAILED:
            failed_source_ids.add(job.source_id)
    blocked_current_source_ids = indexing_work_source_ids | fts_only_source_ids | failed_source_ids
    current_source_ids = source_ids[IndexJobStatus.INDEX_CURRENT] - blocked_current_source_ids
    return IndexStatusSummary(
        total_jobs=len(jobs),
        pending_jobs=counts[IndexJobStatus.PENDING],
        pending_sources=len(source_ids[IndexJobStatus.PENDING]),
        stale_jobs=counts[IndexJobStatus.STALE],
        stale_sources=len(source_ids[IndexJobStatus.STALE]),
        indexing_jobs=counts[IndexJobStatus.INDEXING],
        indexing_sources=len(source_ids[IndexJobStatus.INDEXING]),
        current_jobs=counts[IndexJobStatus.INDEX_CURRENT],
        current_sources=len(current_source_ids),
        unique_indexing_work_sources=len(indexing_work_source_ids),
        fts_only_jobs=counts[IndexJobStatus.FTS_ONLY],
        fts_only_sources=len(fts_only_source_ids),
        failed_jobs=counts[IndexJobStatus.FAILED],
        failed_sources=len(failed_source_ids),
    )
