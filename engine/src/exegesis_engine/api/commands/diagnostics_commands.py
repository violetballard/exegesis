"""The project diagnostics commands: indexing-status, provenance and support-bundle.

indexing-status reads the project store's indexing queue through a read-only
view, provenance reads the project's audit log, and support-bundle writes a
redacted diagnostics archive or counts the store's sources. The closeout
command's input is here too. Their inputs, results and blocker texts are part
of the command contract and are re-exported from engine_stubs.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from exegesis_engine.api.commands._field_checks import (
    check_artifact_digest,
    check_blocker,
    optional_text,
    require_bool,
)
from exegesis_engine.api.commands.closeout_surface import (
    _M5A_SUPPORT_BUNDLE_REDACTION_EXCLUSIONS,
)
from exegesis_engine.api.commands.provenance import (
    PROVENANCE_AUDIT_SCAN_MAX_BYTES as _PROVENANCE_AUDIT_SCAN_MAX_BYTES,
)
from exegesis_engine.storage.diagnostic_artifacts import (
    ApplicationProjectSelectionError,
    ProjectStoreArtifacts,
    _has_store_artifact,
    _is_regular_diagnostic_artifact,
    resolve_application_project,
)
from exegesis_engine.storage.redaction import redact_named_fields


INDEXING_STATUS_BLOCKER_STEP = "indexing-status"

INDEXING_STATUS_NOT_WIRED = "indexing status not yet wired: feat-rag-index must close this gap"
IndexingStatusIssue = Literal["missing_project", "not_ready", "read_failed"]


ProvenanceIssue = Literal[
    "invalid_project",
    "invalid_event",
    "missing_project",
    "incomplete_store",
    "unsafe_artifact",
    "scan_skipped",
    "read_failed",
    "event_not_found",
]
PROVENANCE_SCAN_LIMIT_SKIPPED = (
    "Provenance diagnostics skipped: trust store exceeds command scan limit"
)
_PROVENANCE_MESSAGES: dict[ProvenanceIssue, str] = {
    "invalid_project": "Provenance diagnostics failed: invalid project name",
    "invalid_event": "Provenance diagnostics failed: invalid event ID",
    "missing_project": "Provenance diagnostics failed: no encrypted project audit store found",
    "incomplete_store": "Provenance diagnostics failed: incomplete encrypted trust store",
    "unsafe_artifact": "Provenance diagnostics failed: encrypted store artifact is not a regular file",
    "scan_skipped": PROVENANCE_SCAN_LIMIT_SKIPPED,
    "read_failed": "Provenance diagnostics failed: could not read encrypted audit",
    "event_not_found": "Provenance event not found",
}
# A support bundle with no target is written to this file in the working
# directory (or into a target that names a directory).
DEFAULT_SUPPORT_BUNDLE_FILENAME = "support_bundle.zip"


PROVENANCE_BLOCKER_STEP = "provenance-diagnostics"
SUPPORT_BUNDLE_BLOCKER_STEP = "support-bundle-diagnostics"


@dataclass(frozen=True)
class IndexingStatusInput:
    project_name: str | None = None
    application_project: Path | None = None

    def __post_init__(self) -> None:
        optional_text(self.project_name, "project_name")


@dataclass(frozen=True)
class CloseoutInput:
    project_name: str | None = None

    def __post_init__(self) -> None:
        optional_text(self.project_name, "project_name")


@dataclass(frozen=True)
class IndexingStatusResult:
    ready: bool
    blocker_step: str
    blocker_reason: str = ""
    status: dict[str, object] | None = None
    issue: IndexingStatusIssue | None = None

    def __post_init__(self) -> None:
        require_bool(self.ready, "ready")
        check_blocker(self.blocker_step, self.blocker_reason)
        if self.status is not None and not isinstance(self.status, dict):
            raise TypeError("status must be a dictionary or None")


def run_indexing_status(payload: IndexingStatusInput) -> IndexingStatusResult:
    """Report persisted RAG indexing status for the current SQLite project."""
    from exegesis_engine.config import default_config, validate_project_name

    if payload.application_project is None:
        config = default_config()
        project_name = validate_project_name(payload.project_name or config.default_project_name)
        project_root = Path(config.app_data_dir) / project_name
    else:
        project_root = resolve_application_project(payload.application_project, project_name=payload.project_name)
        project_name = project_root.name
    artifacts = ProjectStoreArtifacts.at(project_root)
    canonical_db_path = artifacts.canonical_db
    legacy_db_path = artifacts.legacy_db
    envelope_path = artifacts.envelope
    key_path = artifacts.legacy_key

    try:
        if payload.application_project is not None or (
            canonical_db_path.exists() or envelope_path.exists() or key_path.exists()
        ):
            trust_db_path = canonical_db_path
            is_wired = True
        elif legacy_db_path.exists():
            trust_db_path = legacy_db_path
            is_wired = True
        else:
            trust_db_path = canonical_db_path
            is_wired = False
            unavailable_issue: IndexingStatusIssue = (
                "not_ready" if project_root.is_dir() else "missing_project"
            )
    except OSError:
        # A name the file system cannot hold (too long, say) raises here.
        return IndexingStatusResult(
            ready=False,
            blocker_step=INDEXING_STATUS_BLOCKER_STEP,
            blocker_reason="indexing status failed",
            issue="read_failed",
        )

    if not is_wired:
        return IndexingStatusResult(
            ready=False,
            blocker_step=INDEXING_STATUS_BLOCKER_STEP,
            blocker_reason=INDEXING_STATUS_NOT_WIRED,
            issue=unavailable_issue,
        )

    try:
        from exegesis_engine.rag.index_worker import read_indexing_status_snapshot
    except Exception:
        return IndexingStatusResult(
            ready=False,
            blocker_step=INDEXING_STATUS_BLOCKER_STEP,
            blocker_reason=INDEXING_STATUS_NOT_WIRED,
            issue="not_ready",
        )

    try:
        report, last_index_update = read_indexing_status_snapshot(
            canonical_db_path,
            legacy_db_path=legacy_db_path if payload.application_project is None else None,
        )
    except Exception:
        return IndexingStatusResult(
            ready=False,
            blocker_step=INDEXING_STATUS_BLOCKER_STEP,
            blocker_reason="indexing status failed",
            issue="read_failed",
        )

    status = {
        "project_name": project_name,
        "db_path": str(trust_db_path),
        "status_label": report.label,
        "is_index_current": report.is_index_current,
        "has_indexing_work": report.has_indexing_work,
        "total_documents": report.total_jobs,
        "pending_documents": report.pending_jobs,
        "stale_documents": report.stale_jobs,
        "indexing_documents": report.indexing_jobs,
        "indexed_documents": report.current_jobs,
        "fts_only_documents": report.fts_only_jobs,
        "failed_documents": report.failed_jobs,
        "indexing_work_sources": report.indexing_work_sources,
        "warning": report.warning,
        "last_index_update": last_index_update.isoformat() if last_index_update else None,
    }
    return IndexingStatusResult(
        ready=True,
        blocker_step=INDEXING_STATUS_BLOCKER_STEP,
        status=status,
    )


@dataclass(frozen=True)
class ProvenanceInput:
    event_id: str | None = None
    project_name: str | None = None
    application_project: Path | None = None

    def __post_init__(self) -> None:
        optional_text(self.event_id, "event_id")
        optional_text(self.project_name, "project_name")


@dataclass(frozen=True)
class ProvenanceResult:
    ready: bool
    event_id: str | None
    blocker_step: str
    blocker_reason: str = ""
    events: list[object] | dict[str, object] | None = None
    issue: ProvenanceIssue | None = None

    def __post_init__(self) -> None:
        require_bool(self.ready, "ready")
        optional_text(self.event_id, "event_id", allow_blank=True)
        check_blocker(self.blocker_step, self.blocker_reason)


@dataclass(frozen=True)
class SupportBundleInput:
    output_path: str | None = None
    sources: bool = False
    project_name: str | None = None
    application_project: Path | None = None

    def __post_init__(self) -> None:
        require_bool(self.sources, "sources")
        optional_text(self.output_path, "output_path")
        optional_text(self.project_name, "project_name")


@dataclass(frozen=True)
class SupportBundleResult:
    ready: bool
    output_path: str | None
    blocker_step: str
    blocker_reason: str = ""
    artifact_size_bytes: int | None = None
    artifact_sha256: str | None = None
    sources_summary: dict[str, object] | None = None

    def __post_init__(self) -> None:
        require_bool(self.ready, "ready")
        optional_text(self.output_path, "output_path", allow_blank=True)
        check_artifact_digest(self.artifact_size_bytes, self.artifact_sha256)
        check_blocker(self.blocker_step, self.blocker_reason)
        if self.sources_summary is not None and not isinstance(self.sources_summary, dict):
            raise TypeError("sources_summary must be a dictionary or None")


# Provenance command output marks withheld audit fields with this sentinel;
# support-bundle diagnostics use DIAGNOSTIC_REDACTED.
_PROVENANCE_DIAGNOSTIC_REDACTED = "[REDACTED]"
_PROVENANCE_DIAGNOSTIC_SENSITIVE_FIELDS = frozenset(
    {
        *_M5A_SUPPORT_BUNDLE_REDACTION_EXCLUSIONS,
        "value",
        "content",
        "raw_content",
        "transcript_content",
        "raw_prompt",
        "prompt",
        "text",
    }
)


def _redact_provenance_diagnostic_payload(payload: object) -> object:
    """Redact the selected row's privately decoded payload for CLI output."""
    return redact_named_fields(
        payload,
        _PROVENANCE_DIAGNOSTIC_SENSITIVE_FIELDS,
        replacement=_PROVENANCE_DIAGNOSTIC_REDACTED,
        in_place=True,
    )


def run_provenance(payload: ProvenanceInput) -> ProvenanceResult:
    """Inspect canonical encrypted audit without opening the project for writes."""
    from exegesis_engine.api import runtime_commands as runtime
    from exegesis_engine.config import validate_project_name
    from exegesis_engine.storage.diagnostic_metrics import read_audit_provenance

    def failure(issue: ProvenanceIssue) -> ProvenanceResult:
        return ProvenanceResult(
            ready=False,
            event_id=None,
            blocker_step=PROVENANCE_BLOCKER_STEP,
            blocker_reason=_PROVENANCE_MESSAGES[issue],
            issue=issue,
        )

    try:
        if payload.application_project is None:
            config = runtime.default_config()
            project_name = validate_project_name(
                config.default_project_name if payload.project_name is None else payload.project_name
            )
            project_root = config.app_data_dir / project_name
        else:
            project_root = resolve_application_project(payload.application_project, project_name=payload.project_name)
    except ApplicationProjectSelectionError as exc:
        return ProvenanceResult(False, None, PROVENANCE_BLOCKER_STEP, blocker_reason=str(exc))
    except (TypeError, ValueError):
        return failure("invalid_project")

    artifacts = ProjectStoreArtifacts.at(project_root)
    db = artifacts.canonical_db
    key = artifacts.envelope
    if payload.application_project is None and not _has_store_artifact(key):
        key = artifacts.legacy_key
    db_present = _has_store_artifact(db)
    key_present = _has_store_artifact(key)
    if not db_present and not key_present:
        return failure("missing_project")
    if not db_present or not key_present:
        return failure("incomplete_store")
    if not all(_is_regular_diagnostic_artifact(path) for path in (db, key)):
        return failure("unsafe_artifact")

    try:
        size = db.stat().st_size
        if size > _PROVENANCE_AUDIT_SCAN_MAX_BYTES:
            return ProvenanceResult(
                ready=payload.event_id is None,
                event_id=None,
                blocker_step=PROVENANCE_BLOCKER_STEP,
                blocker_reason=PROVENANCE_SCAN_LIMIT_SKIPPED,
                events={
                    "event_scan_skipped": "trust store exceeds command scan limit",
                    "database_size_bytes": size,
                },
                issue="scan_skipped",
            )
        events = read_audit_provenance(db, event_id=payload.event_id)
    except Exception:
        return failure("read_failed")

    if payload.event_id is None:
        summaries: list[object] = [
            {
                "event_id": event.event_id,
                "event_type": event.event_type,
                "timestamp": event.timestamp,
            }
            for event in events
        ]
        return ProvenanceResult(True, None, PROVENANCE_BLOCKER_STEP, events=summaries)

    if not events:
        return failure("event_not_found")
    event = events[0]
    return ProvenanceResult(
        True,
        payload.event_id,
        PROVENANCE_BLOCKER_STEP,
        events={
            "event_id": event.event_id,
            "event_type": event.event_type,
            "timestamp": event.timestamp,
            "payload": _redact_provenance_diagnostic_payload(event.payload),
        },
    )


# The CLI and typed runner report support-bundle failures with fixed messages
# to keep local paths and stored values out of the output.
SUPPORT_BUNDLE_SOURCES_FAILED = "support bundle source inspection failed"
SUPPORT_BUNDLE_GENERATION_FAILED = "support bundle generation failed"


def support_bundle_project_refusal(
    project_name: str | None, application_project: Path | None,
) -> str | None:
    """Return an allowlisted refusal for an unavailable named Developer project."""
    if project_name is None or application_project is not None:
        return None

    from exegesis_engine.api import runtime_commands
    from exegesis_engine.config import validate_project_name
    from exegesis_engine.storage.sqlite_store import TrustStoreOpenError, _verify_not_symlink

    selected = validate_project_name(project_name)
    root = runtime_commands.default_config().app_data_dir / selected
    try:
        _verify_not_symlink(root)
    except TrustStoreOpenError:
        return "project path could not be inspected safely (unsafe_project_path)"
    if not root.is_dir():
        return "project not found (missing_project)"
    return None


def support_bundle_sources_summary(
    project_name: str | None, *, application_project: Path | None = None,
) -> dict[str, object]:
    """Count the project's support-bundle sources by kind and by status.

    The CLI's ``support-bundle --sources`` and the typed runner share this
    inspection. A project with no trust-store artifacts gets empty counts.
    A partial store (an envelope or key without the database, or a database
    without either) or a symlinked database is refused before any credential
    is resolved.  Otherwise operator credentials are required and both counts
    are read from one read-only in-memory image, without opening (and so
    possibly upgrading) the store.

    Every failure raises; callers answer it with
    ``SUPPORT_BUNDLE_SOURCES_FAILED`` alone.
    """
    from exegesis_engine.api import runtime_commands
    from exegesis_engine.config import validate_project_name
    from exegesis_engine.storage.diagnostic_metrics import read_project_support_source_counts

    if application_project is None:
        config = runtime_commands.default_config()
        selected_project = validate_project_name(project_name or config.default_project_name)
        project_root = config.app_data_dir / selected_project
    else:
        project_root = resolve_application_project(application_project, project_name=project_name)
        selected_project = project_root.name
    source_count_by_kind, source_count_by_status = read_project_support_source_counts(
        project_root, require_envelope=application_project is not None,
    )
    return {
        "schema": "exegesis.support_bundle_sources.v1",
        "project": selected_project,
        "source_count_by_kind": source_count_by_kind,
        "source_count_by_status": source_count_by_status,
    }


def support_bundle_target(output_path: str | None) -> Path:
    """Resolve the supplied path or the default filename in the working directory."""

    target = Path(output_path or DEFAULT_SUPPORT_BUNDLE_FILENAME)
    if target.is_dir():
        return target / DEFAULT_SUPPORT_BUNDLE_FILENAME
    return target


def write_support_bundle(
    target: Path, project_name: str | None, *, application_project: Path | None = None,
) -> tuple[int, str]:
    """Write the project's redacted diagnostics bundle to ``target``.

    The CLI and typed runner share this bundle writer. It returns the
    published archive's size in bytes and SHA-256; every failure raises, and
    callers answer it with ``SUPPORT_BUNDLE_GENERATION_FAILED`` alone.
    """
    from exegesis_engine.api import runtime_commands

    diagnostics = runtime_commands.sanitize_support_bundle_diagnostics(
        runtime_commands.generate_diagnostics_dict(project_name=project_name, application_project=application_project)
    )
    return runtime_commands.write_redacted_support_bundle(target, diagnostics)


def run_support_bundle(payload: SupportBundleInput) -> SupportBundleResult:
    """Generate a redacted support bundle, or count its sources, as a typed result."""
    failure = SUPPORT_BUNDLE_SOURCES_FAILED if payload.sources else SUPPORT_BUNDLE_GENERATION_FAILED
    try:
        refusal = support_bundle_project_refusal(payload.project_name, payload.application_project)
    except Exception:
        return SupportBundleResult(False, None, SUPPORT_BUNDLE_BLOCKER_STEP, failure)
    if refusal is not None:
        return SupportBundleResult(False, None, SUPPORT_BUNDLE_BLOCKER_STEP, f"{failure}: {refusal}")

    if payload.sources:
        try:
            summary = support_bundle_sources_summary(
                payload.project_name, application_project=payload.application_project,
            )
        except Exception:
            return SupportBundleResult(
                ready=False,
                output_path=None,
                blocker_step=SUPPORT_BUNDLE_BLOCKER_STEP,
                blocker_reason=SUPPORT_BUNDLE_SOURCES_FAILED,
            )
        return SupportBundleResult(
            ready=True,
            output_path=None,
            blocker_step=SUPPORT_BUNDLE_BLOCKER_STEP,
            sources_summary=summary,
        )

    output_path = None
    try:
        target = support_bundle_target(payload.output_path)
        output_path = str(target)
        artifact_size_bytes, artifact_sha256 = write_support_bundle(
            target, payload.project_name, application_project=payload.application_project,
        )
    except Exception:
        return SupportBundleResult(
            ready=False,
            output_path=output_path,
            blocker_step=SUPPORT_BUNDLE_BLOCKER_STEP,
            blocker_reason=SUPPORT_BUNDLE_GENERATION_FAILED,
        )
    return SupportBundleResult(
        ready=True,
        output_path=output_path,
        blocker_step=SUPPORT_BUNDLE_BLOCKER_STEP,
        artifact_size_bytes=artifact_size_bytes,
        artifact_sha256=artifact_sha256,
    )
