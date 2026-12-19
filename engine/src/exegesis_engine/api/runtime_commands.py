from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

from exegesis_engine.api.commands.command_output import (
    write_command_output as _write_command_output,
)
from exegesis_engine.api.commands.db_command import _run_db_cli
from exegesis_engine.api.commands.db_diagnostics import (
    DbDiagnosticsOutcome,
    _evaluate_db_report_blocker,
    _initialize_db_store,
    generate_db_diagnostics_report,
    run_db_diagnostics as _run_db_diagnostics,
)
# Retired and demo-scaffold Milestone 3/4 runners live in legacy_shims; they
# are re-exported here for the CLI and existing callers.
from exegesis_engine.api.commands.legacy_shims import (
    run_diff_preview_command,
    run_patch_apply_command,
    run_patch_reject_command,
    run_terminal_command,
)
# The registry command inspects the client's AppAction registry; it is
# re-exported here so the process entry takes every handler from this module.
from exegesis_engine.api.commands.registry_command import run_registry_command
import exegesis_engine.config as _config_module
from exegesis_engine.config import AppConfig
from exegesis_engine.api.commands.a2ui_command import (
    _validate_a2ui_candidate_store_path,
)
# The closeout surface lives in closeout_surface; its entry points are
# re-exported here for the CLI and existing callers.  Its static maps are not:
# replace them on closeout_surface, where they are read.
from exegesis_engine.api.commands.closeout_surface import (
    _M5A_SUPPORT_BUNDLE_REDACTION_EXCLUSIONS,
    _m5a_promotion_closeout_diagnostics,
    _m5a_provenance_closeout_diagnostics,
    m5a_closeout_command_surface,
    run_m5a_closeout_command,
)
# The module entry point's a2ui renderer lives in a2ui_cli.
from exegesis_engine.api.commands.a2ui_cli import run_a2ui_command
# The support bundle's diagnostics, redaction and private writer live in
# support_bundle.  They are re-exported here for the CLI, diagnostics_commands
# and existing callers; the parent-directory opener is not, so replace it on
# support_bundle, where the writer reads it.
from exegesis_engine.api.commands.support_bundle import (
    _SupportBundleTargetError,
    generate_diagnostics_dict,
    run_support_bundle_command,
    sanitize_support_bundle_diagnostics,
    write_redacted_support_bundle,
)
from exegesis_engine.storage.diagnostic_artifacts import (
    ApplicationProjectSelectionError,
    ProjectAuditArtifacts,
    ProjectStoreArtifacts,
    _is_regular_diagnostic_artifact,
)


if TYPE_CHECKING:
    from exegesis_engine.storage.sqlite_store import TrustStoreDB

def default_config() -> AppConfig:
    """Return the application configuration used by these commands.

    Every command here resolves configuration through this module attribute
    at call time.  It defers to ``exegesis_engine.config.default_config`` when
    called, so replacing either this attribute or the config module's
    function takes effect consistently.
    """
    return _config_module.default_config()


def _sqlite_vec_module_status() -> tuple[bool, str]:
    """Report whether the sqlite-vec Python package imports, and its version.

    sqlite-vec releases expose ``__version__``; some builds also expose a
    ``version()`` function. Read whichever is present without patching the
    module, so the answer does not depend on what was imported first.
    """
    try:
        import sqlite_vec
    except Exception:
        return False, "not_installed"
    try:
        version_fn = getattr(sqlite_vec, "version", None)
        if callable(version_fn):
            return True, str(version_fn())
        return True, str(getattr(sqlite_vec, "__version__", "0.0.0"))
    except Exception:
        return False, "not_installed"


def _probe_extensions_and_embedding_cache() -> dict[str, object]:
    """Report the SQLite vector extensions and the local embedding model cache.

    Shared by the db diagnostics report and the support-bundle diagnostics so
    both describe the same probes, overrides and fallbacks.
    """
    from exegesis_engine.rag.downloader import verified_cached_model_path
    from exegesis_engine.rag.embeddings import find_sqlite_lembed_extension_path

    sqlite_vec_available, sqlite_vec_version = _sqlite_vec_module_status()

    try:
        lembed_path = find_sqlite_lembed_extension_path()
        lembed_available = lembed_path is not None and lembed_path.exists()
    except Exception:
        lembed_path = None
        lembed_available = False

    try:
        nomic_model = verified_cached_model_path()
    except Exception:
        nomic_model = None

    return {
        "sqlite_vec_available": sqlite_vec_available,
        "sqlite_vec_version": sqlite_vec_version,
        "sqlite_vec_env_override": os.environ.get("SQLITE_VEC_PATH"),
        "sqlite_lembed_available": lembed_available,
        "sqlite_lembed_path": str(lembed_path) if lembed_path else None,
        "sqlite_lembed_env_override": os.environ.get("SQLITE_LEMBED_PATH"),
        "sqlite_lembed_gpu_layers_env_override": os.environ.get("SQLITE_LEMBED_GPU_LAYERS"),
        "embedding_model_cached": nomic_model is not None,
        "embedding_model_path": str(nomic_model) if nomic_model is not None else "not_found",
        "embedding_model_env_override": os.environ.get("EXEGESIS_NOMIC_Q8_GGUF"),
        "app_support_dir_env_override": os.environ.get("EXEGESIS_APP_SUPPORT_DIR"),
        "rag_offline_env_override": os.environ.get("EXEGESIS_RAG_OFFLINE"),
    }


def _generate_db_diagnostics_report(db_or_path: Path | TrustStoreDB) -> dict[str, object]:
    return generate_db_diagnostics_report(
        db_or_path, probe_extensions=_probe_extensions_and_embedding_cache,
    )


def run_db_diagnostics(project_root: Path, *, create: bool) -> DbDiagnosticsOutcome:
    return _run_db_diagnostics(
        project_root,
        create=create,
        initialize_store=_initialize_db_store,
        build_report=_generate_db_diagnostics_report,
        find_blocker=_evaluate_db_report_blocker,
    )


def run_db_command(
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
) -> int:
    """Run SQLite database diagnostics or document lifecycle actions.

    Diagnostics (no action, ``create`` or ``init``) build their output here.
    The typed DB runner handles document lifecycle actions.

    Exit codes:
        0: Diagnostics emit the JSON diagnostics report. A lifecycle action
           emits a JSON object describing its result (for example action,
           document_id and status, or the version history), not that report.
        1: Diagnostics whose key or integrity check fails emit the JSON
           diagnostics report, which also carries a 'failure' key when the
           report was rebuilt after an error. An invalid action or
           argument, an internal diagnostics error, a missing project store,
           or a refused or failed lifecycle action emits a plain-text error line.
    """
    return _run_db_cli(
        project_name=project_name,
        action=action,
        document_id=document_id,
        document_label=document_label,
        content=content,
        label=label,
        confirm=confirm,
        limit=limit,
        with_content=with_content,
        application_project=application_project,
        load_config=default_config,
        run_diagnostics=lambda project, create: run_db_diagnostics(project, create=create),
        write_output=_write_command_output,
    )


def run_indexing_status_command(
    *, project_name: str | None = None, application_project: Path | None = None,
) -> int:
    from exegesis_engine.api.commands.engine_stubs import (
        IndexingStatusInput,
        run_indexing_status,
    )

    try:
        result = run_indexing_status(IndexingStatusInput(
            project_name=project_name, application_project=application_project,
        ))
    except ApplicationProjectSelectionError as exc:
        _write_command_output(f"Indexing status diagnostics failed: {exc}")
        return 1
    except (TypeError, ValueError):
        _write_command_output("Indexing status diagnostics failed: invalid project name (invalid_project)")
        return 1
    if not result.ready:
        if result.issue == "not_ready":
            _write_command_output("Indexing status is not ready (not_ready)")
            return 2
        if result.issue == "missing_project":
            _write_command_output("Indexing status diagnostics failed: project not found (missing_project)")
        else:
            _write_command_output("Indexing status diagnostics failed: could not read the index (read_failed)")
        return 1

    _write_command_output(json.dumps(result.status or {}, indent=2))
    return 0


def run_provenance_command(
    *,
    event_id: str | None = None,
    project_name: str | None = None,
    application_project: Path | None = None,
) -> int:
    from exegesis_engine.api.commands.diagnostics_commands import ProvenanceInput, run_provenance

    if project_name is not None and (not isinstance(project_name, str) or not project_name.strip()):
        _write_command_output("Provenance diagnostics failed: invalid project name (invalid_project)")
        return 2
    if event_id is not None and (not isinstance(event_id, str) or not event_id.strip()):
        _write_command_output("Provenance diagnostics failed: invalid event ID (invalid_event)")
        return 2
    result = run_provenance(ProvenanceInput(
        event_id=event_id, project_name=project_name, application_project=application_project,
    ))
    if result.ready:
        _write_command_output(json.dumps(result.events, indent=2))
        return 0

    message = result.blocker_reason
    if result.issue is not None:
        message += f" ({result.issue})"
    if result.issue == "scan_skipped" and isinstance(result.events, dict):
        message += f" (database_size_bytes={result.events['database_size_bytes']})"
    _write_command_output(message)
    return 2 if result.issue in {"scan_skipped", "invalid_project"} else 1
