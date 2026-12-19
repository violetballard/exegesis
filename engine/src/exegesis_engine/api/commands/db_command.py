"""The db command: SQLite diagnostics and the document lifecycle verbs.

The diagnostics verbs read the project store; create and init make it.
Document mutations dispatch registered application actions on the authenticated
project. Version inspects history.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from exegesis_engine.api.commands._field_checks import (
    check_blocker,
    optional_text,
    require_bool,
)
from exegesis_engine.api.commands.command_vocabulary import (
    DB_ACTION_ALIASES,
    DB_CONTENT_ACTIONS,
    DB_LIFECYCLE_ACTIONS,
    DB_SETUP_ACTIONS,
    db_action_takes,
)
from exegesis_engine.api.commands.db_diagnostics import (
    DbDiagnosticsOutcome,
    _DB_DIAGNOSTIC_FAILURE_MESSAGES,
)
from exegesis_engine.storage.diagnostic_artifacts import (
    ApplicationProjectSelectionError,
    ProjectStoreArtifacts,
    _has_store_artifact,
    resolve_application_project,
)


if TYPE_CHECKING:
    from exegesis_engine.config import AppConfig


DB_BLOCKER_STEP = "db-diagnostics"


_PROJECT_STORE_FILES_UNREADABLE = "the project's store files cannot be read"

# The input never carries an alias: the parsers replace it by the action it
# stands for before building a DbInput.
_DB_LIFECYCLE_ACTIONS: frozenset[str] = frozenset(DB_LIFECYCLE_ACTIONS) - frozenset(DB_ACTION_ALIASES)
_DB_INIT_ACTIONS: frozenset[str] = frozenset(DB_SETUP_ACTIONS)
_DB_ALL_ACTIONS: frozenset[str] = _DB_INIT_ACTIONS | _DB_LIFECYCLE_ACTIONS
# The handler refuses these without --confirm. The guard names them itself
# rather than reading which actions take the option.
_DB_CONFIRM_REQUIRED_ACTIONS: frozenset[str] = frozenset({"permanent-delete"})


@dataclass(frozen=True)
class DbInput:
    project_name: str | None = None
    action: str | None = None
    document_id: str | None = None
    content: str | None = None
    label: str | None = None
    confirm: bool = False
    limit: int | None = None
    with_content: bool = False
    document_label: str | None = None

    def __post_init__(self) -> None:
        optional_text(self.project_name, "project_name")
        optional_text(self.action, "action")
        if self.action is not None and self.action not in _DB_ALL_ACTIONS:
            raise ValueError(
                f"Invalid action: {self.action}. "
                f"Action must be one of: {', '.join(sorted(_DB_ALL_ACTIONS))}"
            )
        optional_text(self.document_id, "document_id")
        optional_text(self.document_label, "document_label")
        optional_text(self.content, "content", allow_blank=True)
        optional_text(self.label, "label", allow_blank=True)
        if any(value is not None and "\x00" in value for value in
               (self.document_id, self.document_label, self.content, self.label)):
            raise ValueError("document arguments cannot contain null bytes")
        require_bool(self.confirm, "confirm")
        if self.limit is not None:
            if not isinstance(self.limit, int) or isinstance(self.limit, bool):
                raise TypeError("limit must be an integer or None")
            if self.limit < 0:
                raise ValueError("limit must be non-negative")
        require_bool(self.with_content, "with_content")
        if self.document_id is not None and self.document_label is not None:
            raise ValueError("select a document by its current label or immutable ID")
        has_document = self.document_id is not None or self.document_label is not None
        if self.action in _DB_LIFECYCLE_ACTIONS and not has_document:
            raise ValueError(f"document_id or document_label is required for action '{self.action}'")
        if has_document and self.action not in _DB_LIFECYCLE_ACTIONS:
            raise ValueError(f"document selection is not allowed for action '{self.action}'")
        # edit action requires content
        if self.action in DB_CONTENT_ACTIONS and self.content is None:
            raise ValueError(f"content is required for action '{self.action}'")
        if self.action not in DB_CONTENT_ACTIONS and self.content is not None:
            raise ValueError(f"content is not allowed for action '{self.action}'")
        if self.label is not None and not db_action_takes(self.action, "--label"):
            raise ValueError(f"label is not allowed for action '{self.action}'")
        if self.confirm and not db_action_takes(self.action, "--confirm"):
            raise ValueError(f"confirm is not allowed for action '{self.action}'")
        if self.limit is not None and not db_action_takes(self.action, "--limit"):
            raise ValueError(f"limit is not allowed for action '{self.action}'")
        if self.with_content and not db_action_takes(self.action, "--with-content"):
            raise ValueError(f"with_content is not allowed for action '{self.action}'")


@dataclass(frozen=True)
class DbResult:
    ready: bool
    blocker_step: str
    blocker_reason: str = ""
    details: dict[str, object] | None = None

    def __post_init__(self) -> None:
        require_bool(self.ready, "ready")
        check_blocker(self.blocker_step, self.blocker_reason)
        if self.details is not None and not isinstance(self.details, dict):
            raise TypeError("details must be a dictionary or None")


def _db_lifecycle_failure(action: str, document_id: str, *, error: str, reason: str) -> DbResult:
    """A lifecycle verb that did not run: the reason, and the error code in the details."""
    return DbResult(
        ready=False,
        blocker_step=DB_BLOCKER_STEP,
        blocker_reason=reason,
        details={
            "action": action,
            "document_id": document_id,
            "error": error,
        },
    )


def _db_lifecycle_done(action: str, document_id: str, status: str) -> DbResult:
    """A lifecycle verb that wrote the store, and the status it reports."""
    return DbResult(
        ready=True,
        blocker_step=DB_BLOCKER_STEP,
        details={
            "action": action,
            "document_id": document_id,
            "status": status,
        },
    )


def _db_lifecycle_store_refusal(
    action: str, document_id: str, project_name: str, artifacts: Any
) -> DbResult | None:
    """Refuse a lifecycle verb unless the project has a complete canonical encrypted store.

    The files are only looked at here, never opened: a project with no store
    at all is not yet wired, one with some of its files is incomplete.
    """
    try:
        store_artifact_exists = any(
            path.exists() or path.is_symlink()
            for path in (
                artifacts.canonical_db,
                artifacts.envelope,
                artifacts.legacy_key,
                artifacts.legacy_db,
            )
        )
    except OSError:
        # A name the file system cannot hold (too long, say) raises here;
        # the command answers with a result, never with the exception.
        return _db_lifecycle_failure(
            action,
            document_id,
            error="store_unreadable",
            reason=(
                f"document lifecycle action '{action}' failed: "
                f"{_PROJECT_STORE_FILES_UNREADABLE}"
            ),
        )
    envelope_path = artifacts.envelope
    canonical_db_path = artifacts.canonical_db
    try:
        credential_artifact_complete = (
            envelope_path.is_file()
            and not envelope_path.is_symlink()
            and envelope_path.stat().st_size >= 10
        )
        canonical_store_complete = (
            canonical_db_path.is_file()
            and not canonical_db_path.is_symlink()
            and canonical_db_path.stat().st_size > 0
            and credential_artifact_complete
        )
    except OSError:
        canonical_store_complete = False
    if canonical_store_complete:
        return None
    error = "incomplete_canonical_store" if store_artifact_exists else "project_not_wired"
    reason = (
        f"project '{project_name}' requires a complete canonical encrypted store "
        "before document lifecycle actions"
        if store_artifact_exists
        else f"project '{project_name}' is not yet wired (no database found)"
    )
    return _db_lifecycle_failure(
        action,
        document_id,
        error=error,
        reason=f"document lifecycle action '{action}' failed: {reason}",
    )


_DB_ACTION_MUTATIONS = {
    "edit": ("save_document", "written"),
    "trash": ("delete_document", "trashed"),
    "restore": ("restore_trash_document", "restored"),
    "reopen": ("restore_trash_document", "restored"),
    "permanent-delete": ("permanently_delete_trash_document", "permanently_deleted"),
}


def _run_db_app_action(payload: DbInput, project_root: Path) -> DbResult:
    from exegesis_engine.api.app_service import ExegesisAppService
    from exegesis_engine.storage._document_lookup import DocumentSelectionError, DocumentSelector

    action = payload.action
    reference = payload.document_id or payload.document_label
    assert action in _DB_ACTION_MUTATIONS and reference is not None
    selector = DocumentSelector(reference, payload.document_id is not None)
    action_id, status = _DB_ACTION_MUTATIONS[action]
    confirmed = action not in _DB_CONFIRM_REQUIRED_ACTIONS or payload.confirm
    app = ExegesisAppService()
    try:
        app.open_project(project_root, existing_only=True)
        arguments: dict[str, object] = {"cli_document_selector": selector, "confirmation_source": "cli"}
        if action == "edit":
            arguments.update(content=payload.content, new_relative_path=payload.label)
        try:
            document_id = app._execute_action(
                action_id, arguments, result_key="document_id", confirmed=confirmed, source="cli",
            )
        except RuntimeError as exc:
            if confirmed or str(exc) != f"Action pending user confirmation: {action_id}":
                raise
            return _db_lifecycle_failure(
                action, reference, error="confirmation_required",
                reason="This action is irreversible and requires --confirm.",
            )
        return _db_lifecycle_done(action, document_id, status)
    except DocumentSelectionError as exc:
        return _db_lifecycle_failure(action, selector.value, error="document_refused", reason=str(exc))
    except Exception:
        return _db_lifecycle_failure(
            action, selector.value, error="document_action_failed",
            reason="The document action could not be completed in this project.",
        )
    finally:
        app.close()


def _db_version(project_root: Path, payload: DbInput) -> DbResult:
    """Read version history by a current label or immutable ID."""
    from exegesis_engine.storage._document_lookup import DocumentSelectionError, DocumentSelector
    from exegesis_engine.storage.sqlite_store import TrustStoreDB

    reference = payload.document_id or payload.document_label
    assert reference is not None
    selector = DocumentSelector(reference, payload.document_id is not None)
    try:
        document_id, history = TrustStoreDB.read_existing_document_history(
            project_root, selector, limit=payload.limit,
        )
    except DocumentSelectionError:
        return _db_lifecycle_failure(
            "version", reference, error="document_not_found",
            reason="No document matches the selector.",
        )
    except Exception:
        return _db_lifecycle_failure(
            "version", reference, error="document_history_failed",
            reason="Document history could not be read in this project.",
        )

    versions: list[dict[str, object]] = []
    for entry in history:
        version_entry = dict(entry)
        if not payload.with_content:
            raw_content = version_entry.pop("content", None)
            text = raw_content if isinstance(raw_content, str) else ""
            version_entry["content_length"] = len(text)
            version_entry["content_sha256"] = sha256(text.encode("utf-8")).hexdigest()
        versions.append(version_entry)
    version_details: dict[str, object] = {
        "action": "version",
        "document_id": document_id,
        "version_count": len(versions),
        "versions": versions,
    }
    if not selector.exact_id:
        version_details["resolved_by"] = "label"
    return DbResult(
        ready=True,
        blocker_step=DB_BLOCKER_STEP,
        details=version_details,
    )


def _run_db_lifecycle(
    payload: DbInput, project_name: str, project_root: Any, artifacts: Any
) -> DbResult:
    """Run one lifecycle verb against the selected canonical project."""
    action = payload.action
    doc_id = payload.document_id or payload.document_label

    refusal = _db_lifecycle_store_refusal(action, doc_id, project_name, artifacts)
    if refusal is not None:
        return refusal
    if action in _DB_ACTION_MUTATIONS:
        return _run_db_app_action(payload, project_root)

    return _db_version(project_root, payload)


def _db_diagnostics_result(payload: DbInput, project_root: Any) -> DbResult:
    """Report on the project store, making it first for create and init."""
    from exegesis_engine.api.runtime_commands import run_db_diagnostics

    outcome = run_db_diagnostics(
        project_root,
        create=payload.action in _DB_INIT_ACTIONS,
    )
    details = outcome.report
    if outcome.error is None and not outcome.wired:
        details["exists"] = False
    # A key or integrity blocker is named before a run's error.
    reason = outcome.blocker if outcome.blocker is not None else outcome.error
    if reason is not None:
        return DbResult(
            ready=False,
            blocker_step=DB_BLOCKER_STEP,
            blocker_reason=reason,
            details=details,
        )
    return DbResult(ready=True, blocker_step=DB_BLOCKER_STEP, details=details)


def run_db(payload: DbInput) -> DbResult:
    """Run SQLite diagnostics or a document lifecycle verb in the selected project."""
    from exegesis_engine.config import default_config, validate_project_name

    config = default_config()
    project_name = validate_project_name(payload.project_name or config.default_project_name)
    project_root = config.app_data_dir / project_name
    if payload.action in _DB_LIFECYCLE_ACTIONS:
        artifacts = ProjectStoreArtifacts.at(project_root)
        return _run_db_lifecycle(payload, project_name, project_root, artifacts)
    return _db_diagnostics_result(payload, project_root)


def _run_db_cli(
    *,
    project_name: str | None = None,
    action: str | None = None,
    document_id: str | None = None,
    document_label: str | None = None,
    content: str | None = None,
    label: str | None = None,
    confirm: bool = False,
    limit: int | None = None,
    with_content: bool = False,
    application_project: Path | None = None,
    load_config: Callable[[], AppConfig],
    run_diagnostics: Callable[[Path, bool], DbDiagnosticsOutcome],
    write_output: Callable[[str], None],
) -> int:
    from exegesis_engine.config import validate_project_name

    if action is not None and action not in DB_SETUP_ACTIONS and action not in DB_LIFECYCLE_ACTIONS:
        write_output(
            f"SQLite diagnostics failed: invalid db action '{action}' "
            "(expected 'create', 'init', or a document lifecycle action; pass project name with --project <name>)"
        )
        return 1

    try:
        payload = DbInput(
            project_name=project_name,
            action=DB_ACTION_ALIASES.get(action, action),
            document_id=document_id,
            document_label=document_label,
            content=content,
            label=label,
            confirm=confirm,
            limit=limit,
            with_content=with_content,
        )
        if application_project is None:
            config = load_config()
            selected_project = validate_project_name(project_name or config.default_project_name)
            project_root = config.app_data_dir / selected_project
        else:
            if action in DB_SETUP_ACTIONS:
                raise ApplicationProjectSelectionError(
                    "Select only one existing application project (invalid_project)"
                )
            project_root = resolve_application_project(application_project, project_name=project_name)
            selected_project = project_root.name
    except (TypeError, ValueError) as exc:
        write_output(f"SQLite diagnostics failed: {exc}")
        return 1

    artifacts = ProjectStoreArtifacts.at(project_root)
    if action in DB_LIFECYCLE_ACTIONS:
        result = _run_db_lifecycle(payload, selected_project, project_root, artifacts)
        write_output(json.dumps(result.details, indent=2) if result.ready else result.blocker_reason)
        return 0 if result.ready else 1

    from exegesis_engine.storage.sqlite_store import TrustStoreOpenError, _verify_not_symlink

    try:
        _verify_not_symlink(project_root)
    except TrustStoreOpenError:
        write_output("SQLite diagnostics failed: project path could not be inspected safely (unsafe_project_path)")
        return 1
    create = action in ("create", "init")

    if not create and not (
        artifacts.has_canonical_store() or _has_store_artifact(artifacts.legacy_db)
    ):
        write_output("SQLite diagnostics failed: project store not found (missing_project)")
        return 1

    outcome = run_diagnostics(project_root, create)
    failure = _DB_DIAGNOSTIC_FAILURE_MESSAGES[outcome.failure or "read_failed"]
    if outcome.blocker is not None:
        report = outcome.report
        if outcome.error is not None and report is not None:
            report = dict(report, failure=failure)
        write_output(json.dumps(report, indent=2))
        return 1
    if outcome.error is not None:
        write_output(failure)
        return 1
    write_output(json.dumps(outcome.report, indent=2))
    return 0
