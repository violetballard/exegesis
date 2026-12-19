"""Database diagnostic reporting for the CLI and typed commands."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from exegesis_engine.api.commands.database_report_sections import (
    database_status_sections,
    format_database_size,
)
from exegesis_engine.storage._diagnostic_image import inspect_database_artifacts
from exegesis_engine.storage.diagnostic_artifacts import (
    ProjectAuditArtifacts,
    ProjectStoreArtifacts,
    _TRUST_DB_FILENAME,
    _has_store_artifact,
)
from exegesis_engine.storage.diagnostic_metrics import (
    read_auxiliary_audit_event_counts,
    read_database_diagnostic_counts,
)


if TYPE_CHECKING:
    from exegesis_engine.storage.sqlite_store import TrustStoreDB


def generate_db_diagnostics_report(
    db_or_path: Path | TrustStoreDB,
    *,
    probe_extensions: Callable[[], dict[str, object]],
) -> dict[str, object]:
    """Build the database report through storage-owned diagnostic reads."""
    artifacts = inspect_database_artifacts(db_or_path)
    trust_db_path = artifacts.path
    db_exists = artifacts.exists
    db_size = artifacts.size_bytes

    data: Mapping[str, object] | None = None
    diagnostics_unavailable_reason = None
    if db_exists:
        try:
            data = read_database_diagnostic_counts(db_or_path)
        except Exception:
            if not (
                trust_db_path.name == _TRUST_DB_FILENAME
                and artifacts.key_exists
                and not artifacts.key_valid
            ):
                raise
            diagnostics_unavailable_reason = "key_file_invalid"

    if data is None:
        from exegesis_engine.storage.sqlite_store import (
            _DOCUMENT_DELETION_STATES,
            _support_safe_status_counts,
        )

        data = {
            "integrity": None,
            "user_version": 0,
            "tables": [],
            "diagnostics_count": 0,
            "document_count": 0,
            "documents_by_deletion_state": _support_safe_status_counts(
                {}, _DOCUMENT_DELETION_STATES
            ),
            "document_version_count": 0,
            "index_jobs": {},
            "vector_jobs": {},
            "fts_count": 0,
            "basket_items_by_status": {},
            "audit_event_count": 0,
        }

    # Check audit/provenance event count if the DB exists
    provenance_event_count = int(data.get("audit_event_count", 0))
    audit_db_path, audit_key_path = ProjectAuditArtifacts.at(trust_db_path.parent).selected_db_and_key()
    if not provenance_event_count:
        auxiliary_counts = read_auxiliary_audit_event_counts(audit_db_path, audit_key_path)
        provenance_event_count = sum(auxiliary_counts.values()) if auxiliary_counts is not None else 0

    # Output the report
    report = {
        "database_path": str(trust_db_path),
        "database_exists": db_exists,
        "database_size_bytes": db_size,
        "database_size_formatted": format_database_size(db_size),
        "key_file_exists": artifacts.key_exists,
        "key_file_valid": artifacts.key_valid,
        "key_file_size_bytes": artifacts.key_size_bytes,
        "key_file_hardened": artifacts.key_hardened,
        "key_file_permissions": artifacts.key_permissions,
        "key_file_authenticated": artifacts.key_authenticated,
        "key_file_validation_error": artifacts.key_validation_error,
        "integrity": data["integrity"],
        "user_version": data["user_version"],
        "tables": data["tables"],
        "diagnostics_count": data["diagnostics_count"],
        **database_status_sections(data),
        "provenance_status": {
            "event_count": provenance_event_count,
        },
        "extensions": probe_extensions(),
    }
    if diagnostics_unavailable_reason is not None:
        report["diagnostics_unavailable_reason"] = diagnostics_unavailable_reason
    if not db_exists:
        report["database_status_note"] = "database file does not exist"
    elif db_size == 0:
        report["database_status_note"] = "database file is empty"
    return report


def _initialize_db_store(project_root: Path) -> None:
    """Initialize and publish the SQLite trust store schema for a project directory using canonical ProjectStore service."""
    from exegesis_engine.storage.project_store import ProjectStore

    ProjectStore(project_root)


def _evaluate_db_report_blocker(report: dict[str, object] | None) -> str | None:
    """Return a blocker reason string if the DB diagnostics report indicates key or integrity errors, else None."""
    if not isinstance(report, dict):
        return None
    if report.get("key_file_validation_error") == "malformed_envelope":
        return "SQLite key envelope is malformed"
    if report.get("key_file_validation_error") == "envelope_authentication_failed":
        return "SQLite key envelope authentication failed"
    if report.get("key_file_exists") and not report.get("key_file_valid"):
        return "SQLite key file is invalid or truncated"
    if report.get("integrity") is not None and report["integrity"] != "ok":
        return f"SQLite integrity check failed: {report['integrity']}"
    return None


_DbDiagnosticsFailure = Literal["initialization_failed", "read_failed"]
_DB_DIAGNOSTIC_FAILURE_MESSAGES: dict[_DbDiagnosticsFailure, str] = {
    "initialization_failed": "SQLite diagnostics failed: could not initialize the project store (initialization_failed)",
    "read_failed": "SQLite diagnostics failed: could not read project diagnostics (read_failed)",
}


@dataclass(frozen=True)
class DbDiagnosticsOutcome:
    """Result of one db diagnostics run, before the callers render it.

    ``report`` is the diagnostics report, or ``None`` when it could not be
    rebuilt after an error.  ``blocker`` is the key/integrity blocker reason.
    ``error`` preserves the typed runner's diagnostic detail. The process CLI
    renders ``failure`` to avoid disclosing the underlying exception text.
    ``wired`` says whether the project had a store when the report was built.
    """

    report: dict[str, object] | None
    blocker: str | None
    error: str | None
    wired: bool
    failure: _DbDiagnosticsFailure | None = None


def run_db_diagnostics(
    project_root: Path,
    *,
    create: bool,
    initialize_store: Callable[[Path], None],
    build_report: Callable[[Path], dict[str, object]],
    find_blocker: Callable[[dict[str, object] | None], str | None],
) -> DbDiagnosticsOutcome:
    """Run db diagnostics for a project directory, initializing it first if asked.

    Both ``run_db_command`` and ``db_command.run_db`` render this outcome,
    so store selection, initialization and the error-path report are
    decided once.

    The report is built at most once.  When initialization fails it is still
    built, so a key or integrity blocker can be shown with the failure; when
    building the report itself fails, the run reports that error without
    repeating the failed read.
    """
    artifacts = ProjectStoreArtifacts.at(project_root)
    error: str | None = None
    failure: _DbDiagnosticsFailure | None = None
    if create:
        try:
            initialize_store(project_root)
        except Exception:
            failure = "initialization_failed"
            error = _DB_DIAGNOSTIC_FAILURE_MESSAGES[failure]
    wired = False
    report: dict[str, object] | None
    try:
        # The store-file probes run inside the guarded block with the
        # report, so a probe that fails is answered as an error rather than
        # leaving the command.
        wired = artifacts.has_canonical_store() or _has_store_artifact(artifacts.legacy_db)
        target_path, _is_legacy = artifacts.selected_db()
        report = build_report(target_path)
    except Exception:
        report = None
        if error is None:
            failure = "read_failed"
            error = _DB_DIAGNOSTIC_FAILURE_MESSAGES[failure]
    blocker = find_blocker(report)
    if blocker is not None and error is not None:
        report["failure"] = error
    return DbDiagnosticsOutcome(
        report=report,
        blocker=blocker,
        error=error,
        wired=wired,
        failure=failure,
    )
