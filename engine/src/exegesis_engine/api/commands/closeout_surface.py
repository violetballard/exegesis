"""The M5A command closeout surface behind ``closeout``.

The static half maps every advertised command to the closeout gates that
exercise it, the definition-of-done outcomes to their commands and gates, and
each integrated phase to the tokenized gate invocation a poller runs.  The
live half inspects the selected project for provenance evidence (the trust
database and its audit log) and promotion evidence (A2UI candidates whose
provenance resolves to durable targets), within the command scan limit.
``m5a_closeout_command_surface`` combines both into one deterministic report.

Storage owns artifact selection, file checks and the authenticated provenance
and promotion summaries. Configuration is looked up in
``exegesis_engine.api.runtime_commands`` at call time.
``runtime_commands`` re-exports the entry points
(``m5a_closeout_command_surface``, ``run_m5a_closeout_command`` and the two
evidence diagnostics) but not the static maps, so a replacement of a map is
made on this module, where it is read.
"""

from __future__ import annotations

import json
from pathlib import Path

from exegesis_engine.api.commands.a2ui_command import _validate_a2ui_candidate_store_path
from exegesis_engine.api.commands.command_output import (
    write_command_output as _write_command_output,
)
from exegesis_engine.storage.diagnostic_artifacts import (
    ApplicationProjectSelectionError,
    ProjectStoreArtifacts,
    _has_store_artifact,
    _is_regular_diagnostic_artifact,
    resolve_application_project,
)
from exegesis_engine.storage.diagnostic_metrics import read_provenance_database_summary
from exegesis_engine.storage.promotion_diagnostics import (
    PROVENANCE_AUDIT_SCAN_MAX_BYTES,
    read_promotion_provenance,
)

_M5A_CLOSEOUT_COMMAND_SURFACE: tuple[dict[str, object], ...] = (
    {
        "command": "db",
        "trust_substrate_step": "create/open SQLite project",
        "diagnostic": "SQLite trust store basics",
    },
    {
        "command": "indexing-status",
        "trust_substrate_step": "resume pending/stale indexing after restart",
        "diagnostic": "indexing queue visibility",
    },
    {
        "command": "provenance",
        "trust_substrate_step": "durable SQLite provenance/audit/version traces",
        "diagnostic": "provenance inspection",
    },
    {
        "command": "support-bundle",
        "trust_substrate_step": (
            "generate a redacted support bundle without content, secrets, "
            "exception-derived diagnostics, or symlink-directed writes."
        ),
        "diagnostic": "redacted support artifact",
    },
    {
        "command": "a2ui",
        "trust_substrate_step": (
            "validate A2UI v1.0 cards/actions and store promotion candidates locally"
        ),
        "diagnostic": "A2UI validation and promotion candidate review/export",
    },
    {
        "command": "registry",
        "trust_substrate_step": "draft/rewrite/apply/reject with typed action records",
        "diagnostic": "canonical app-action registry inspection",
    },
    {
        "command": "closeout",
        "trust_substrate_step": "command-level closeout diagnostics",
        "diagnostic": "M5A closeout gate summary",
    },
)


_M5A_CLOSEOUT_GATE_MAP: tuple[dict[str, object], ...] = (
    {
        "gate": "make m5a-storage-smoke",
        "commands": ("db",),
        "diagnostic": "SQLite trust store basics",
    },
    {
        "gate": "make m5a-indexing-smoke",
        "commands": ("indexing-status",),
        "diagnostic": "indexing queue visibility",
    },
    {
        "gate": "make m5a-model-download-smoke",
        "commands": ("db", "support-bundle"),
        "diagnostic": "local Nomic Q8 model and extension cache visibility",
    },
    {
        "gate": "make m5a-hybrid-search-smoke",
        "commands": ("indexing-status", "db"),
        "diagnostic": "FTS/vector readiness visibility",
    },
    {
        "gate": "make m5a-provenance-smoke",
        "commands": ("provenance", "support-bundle"),
        "diagnostic": "durable audit/provenance inspection",
    },
    {
        "gate": "make m5a-a2ui-v1-smoke",
        "commands": ("a2ui",),
        "diagnostic": "A2UI v1.0 validation and local promotion review/export",
    },
    {
        "gate": "make m5a-support-redaction-smoke",
        "commands": ("support-bundle",),
        "diagnostic": "redacted diagnostic artifact generation",
    },
    {
        "gate": "make m5a-commands-smoke",
        "commands": ("closeout", "registry"),
        "diagnostic": "command control-surface smoke",
    },
    {
        "gate": "make m5a-closeout-gate",
        "commands": ("closeout", "registry"),
        "diagnostic": "command-level closeout summary",
    },
)


# These are deliberately explicit rather than inferred from the human-facing
# gate labels.  Pollers need stable, tokenized commands so they can run one
# integrated M5A phase at a time without parsing a shell fragment.
_M5A_CLOSEOUT_PHASE_TARGETS: tuple[dict[str, object], ...] = (
    {"phase": "storage", "gate": "make m5a-storage-smoke", "commands": ("db",)},
    {"phase": "indexing", "gate": "make m5a-indexing-smoke", "commands": ("indexing-status",)},
    {
        "phase": "model-download",
        "gate": "make m5a-model-download-smoke",
        "commands": ("db", "support-bundle"),
    },
    {
        "phase": "hybrid-search",
        "gate": "make m5a-hybrid-search-smoke",
        "commands": ("indexing-status", "db"),
    },
    {
        "phase": "provenance",
        "gate": "make m5a-provenance-smoke",
        "commands": ("provenance", "support-bundle"),
    },
    {"phase": "a2ui-v1", "gate": "make m5a-a2ui-v1-smoke", "commands": ("a2ui",)},
    {
        "phase": "support-redaction",
        "gate": "make m5a-support-redaction-smoke",
        "commands": ("support-bundle",),
    },
    {
        "phase": "commands",
        "gate": "make m5a-commands-smoke",
        "commands": ("closeout", "registry"),
    },
)


# Keep polling metadata constrained to the phases accepted by the closeout
# gate parser.  A syntactically plausible phase label is not sufficient: it
# would otherwise be reported as covered even though the subprocess rejects
# it before running an implementation smoke.
_M5A_CLOSEOUT_SUPPORTED_PHASES: tuple[str, ...] = (
    "storage",
    "indexing",
    "model-download",
    "hybrid-search",
    "provenance",
    "a2ui-v1",
    "support-redaction",
    "commands",
)


def _m5a_phase_gate_command(*, phase: str, implementation_only: bool) -> list[str]:
    """Build the exact closeout-gate invocation for one advertised phase."""

    command = [
        "python3",
        "scripts/m5a-closeout-gate.py",
        "--phase",
        phase,
    ]
    if implementation_only:
        command.append("--implementation-only")
    return command


_M5A_DEFINITION_OF_DONE_OUTCOMES: tuple[dict[str, object], ...] = (
    {
        "outcome": "sqlite_project_basics_and_indexing_status",
        "description": "CLI can exercise SQLite project basics and indexing status.",
        "commands": ("db", "indexing-status"),
        "gates": ("make m5a-storage-smoke", "make m5a-indexing-smoke"),
    },
    {
        "outcome": "provenance_and_support_bundle",
        "description": "CLI can inspect provenance and generate redacted support bundles.",
        "commands": ("provenance", "support-bundle"),
        "gates": ("make m5a-provenance-smoke", "make m5a-support-redaction-smoke"),
    },
    {
        "outcome": "a2ui_v1_payload_validation",
        "description": "CLI can validate A2UI v1.0 payloads.",
        "commands": ("a2ui",),
        "gates": ("make m5a-a2ui-v1-smoke",),
    },
    {
        "outcome": "a2ui_promotion_review_export",
        "description": "CLI can list, show, review, and export local A2UI promotion candidates through review-safe redacted representations.",
        "commands": ("a2ui",),
        "gates": ("make m5a-a2ui-v1-smoke",),
    },
    {
        "outcome": "closeout_diagnostics",
        "description": "CLI can report command-to-gate closeout diagnostics.",
        "commands": ("closeout", "registry"),
        "gates": ("make m5a-closeout-gate",),
    },
)


_M5A_SUPPORT_BUNDLE_REDACTION_EXCLUSIONS: tuple[str, ...] = (
    "document_content",
    "transcript_text",
    "basket_content",
    "credentials",
    "raw_prompts",
    "raw_provider_json",
    "local_file_paths",
    "original_source_content",
)


# The review/export representation has a narrower purpose than a support
# bundle: it may retain only generic component topology.  Keep this explicit
# in the closeout surface so automation can distinguish the two redaction
# contracts without inspecting a candidate record.
_M5A_A2UI_REVIEW_EXPORT_EXCLUSIONS: tuple[str, ...] = (
    "action_payload_values",
    "candidate_specific_display_values",
    "feedback_text",
    "raw_prompts",
    "document_content",
    "basket_content",
    "transcript_text",
    "credentials",
    "provider_endpoints",
    "local_file_paths",
)


def _m5a_command_gate_coverage() -> tuple[dict[str, object], ...]:
    coverage: list[dict[str, object]] = []
    for command_entry in _M5A_CLOSEOUT_COMMAND_SURFACE:
        command = str(command_entry["command"])
        gates = [
            str(gate_entry["gate"])
            for gate_entry in _M5A_CLOSEOUT_GATE_MAP
            if command in gate_entry["commands"]
        ]
        coverage.append(
            {
                "command": command,
                "gate_count": len(gates),
                "gates": gates,
            }
        )
    return tuple(coverage)


def _m5a_command_gate_ready(coverage: tuple[dict[str, object], ...]) -> bool:
    """Return whether every advertised command has at least one closeout gate."""

    return all(int(entry["gate_count"]) > 0 for entry in coverage)


def _m5a_definition_of_done_coverage() -> tuple[dict[str, object], ...]:
    known_commands = {str(entry["command"]) for entry in _M5A_CLOSEOUT_COMMAND_SURFACE}
    known_gates = {str(entry["gate"]) for entry in _M5A_CLOSEOUT_GATE_MAP}
    coverage: list[dict[str, object]] = []
    for outcome_entry in _M5A_DEFINITION_OF_DONE_OUTCOMES:
        commands = [str(command) for command in outcome_entry["commands"]]
        gates = [str(gate) for gate in outcome_entry["gates"]]
        missing_commands = [command for command in commands if command not in known_commands]
        missing_gates = [gate for gate in gates if gate not in known_gates]
        coverage.append(
            {
                "outcome": str(outcome_entry["outcome"]),
                "covered": not missing_commands and not missing_gates,
                "missing_commands": missing_commands,
                "missing_gates": missing_gates,
            }
        )
    return tuple(coverage)


def _m5a_closeout_gate_coverage() -> tuple[dict[str, object], ...]:
    known_commands = {str(entry["command"]) for entry in _M5A_CLOSEOUT_COMMAND_SURFACE}
    coverage: list[dict[str, object]] = []
    for gate_entry in _M5A_CLOSEOUT_GATE_MAP:
        commands = [str(command) for command in gate_entry["commands"]]
        missing_commands = [command for command in commands if command not in known_commands]
        coverage.append(
            {
                "gate": str(gate_entry["gate"]),
                "covered": bool(commands) and not missing_commands,
                "command_count": len(commands),
                "commands": commands,
                "missing_commands": missing_commands,
            }
        )
    return tuple(coverage)


def _m5a_closeout_phase_targets() -> tuple[dict[str, object], ...]:
    """Return stable per-phase commands for chunked integrated-gate polling."""

    known_commands = {str(entry["command"]) for entry in _M5A_CLOSEOUT_COMMAND_SURFACE}
    declared_gates = [str(entry["gate"]) for entry in _M5A_CLOSEOUT_GATE_MAP]
    duplicate_gates = sorted(
        gate for gate in set(declared_gates) if declared_gates.count(gate) > 1
    )
    gate_commands = {
        str(entry["gate"]): tuple(str(command) for command in entry["commands"])
        for entry in _M5A_CLOSEOUT_GATE_MAP
    }
    known_gates = set(gate_commands)
    targets: list[dict[str, object]] = []
    for entry in _M5A_CLOSEOUT_PHASE_TARGETS:
        phase = str(entry["phase"])
        gate = str(entry["gate"])
        commands = [str(command) for command in entry["commands"]]
        missing_commands = [command for command in commands if command not in known_commands]
        expected_commands = list(gate_commands.get(gate, ()))
        commands_match_gate = commands == expected_commands
        expected_gate = f"make m5a-{phase}-smoke"
        gate_matches_phase = gate == expected_gate
        phase_is_supported = phase in _M5A_CLOSEOUT_SUPPORTED_PHASES
        implementation_command = _m5a_phase_gate_command(
            phase=phase,
            implementation_only=True,
        )
        product_evidence_command = _m5a_phase_gate_command(
            phase=phase,
            implementation_only=False,
        )
        command_is_pollable = (
            implementation_command[:3]
            == ["python3", "scripts/m5a-closeout-gate.py", "--phase"]
            and implementation_command[3] == phase
            and implementation_command[-1] == "--implementation-only"
        )
        product_evidence_command_is_pollable = (
            product_evidence_command[:3]
            == ["python3", "scripts/m5a-closeout-gate.py", "--phase"]
            and len(product_evidence_command) == 4
            and product_evidence_command[3] == phase
        )
        blockers: list[str] = []
        if not commands:
            blockers.append("No command mapping declared for phase")
        if missing_commands:
            blockers.append("Unknown command mapping: " + ", ".join(missing_commands))
        if not gate_matches_phase:
            blockers.append(f"Gate does not match phase: expected {expected_gate}")
        if not phase_is_supported:
            blockers.append("Phase is not accepted by the closeout gate parser")
        if gate not in known_gates:
            blockers.append("Gate is not covered by the command closeout map")
        if gate in duplicate_gates:
            blockers.append("Gate is declared more than once in the command closeout map")
        elif not commands_match_gate:
            blockers.append("Command mapping does not match the canonical closeout gate")
        if not command_is_pollable:
            blockers.append("Implementation-only command is not pollable")
        if not product_evidence_command_is_pollable:
            blockers.append("Product-evidence command is not pollable")
        covered = not blockers
        targets.append(
            {
                "phase": phase,
                "gate": gate,
                "commands": commands,
                "implementation_command": implementation_command,
                "product_evidence_command": product_evidence_command,
                "command_is_pollable": command_is_pollable,
                "product_evidence_command_is_pollable": product_evidence_command_is_pollable,
                "gate_covered": gate in known_gates,
                "duplicate_gates": duplicate_gates,
                "expected_commands": expected_commands,
                "commands_match_gate": commands_match_gate,
                "expected_gate": expected_gate,
                "gate_matches_phase": gate_matches_phase,
                "phase_is_supported": phase_is_supported,
                "missing_commands": missing_commands,
                "blockers": blockers,
                "status": "ready" if covered else "blocked",
                "checkpoint_id": "commands.closeout.results",
                "covered": covered,
            }
        )
    return tuple(targets)


def _m5a_phase_target_coverage(
    phase_targets: tuple[dict[str, object], ...],
) -> dict[str, object]:
    """Validate that every supported closeout phase is declared exactly once."""

    supported_phases = _M5A_CLOSEOUT_SUPPORTED_PHASES
    declared_phases = [str(target["phase"]) for target in phase_targets]
    missing_phases = [
        phase for phase in supported_phases if phase not in declared_phases
    ]
    duplicate_phases = [
        phase
        for phase in supported_phases
        if declared_phases.count(phase) > 1
    ]
    unexpected_phases = sorted(
        set(declared_phases).difference(supported_phases)
    )
    blockers: list[str] = []
    if missing_phases:
        blockers.append("Missing closeout phase targets: " + ", ".join(missing_phases))
    if duplicate_phases:
        blockers.append("Duplicate closeout phase targets: " + ", ".join(duplicate_phases))
    if unexpected_phases:
        blockers.append("Unsupported closeout phase targets: " + ", ".join(unexpected_phases))
    return {
        "expected_phases": list(supported_phases),
        "declared_phases": declared_phases,
        "missing_phases": missing_phases,
        "duplicate_phases": duplicate_phases,
        "unexpected_phases": unexpected_phases,
        "blockers": blockers,
        "ready": not blockers,
    }


def _diagnostic_detail(message: str, detail: object, *, include_error_details: bool) -> str:
    return f"{message}: {detail}" if include_error_details else message


def _m5a_provenance_closeout_diagnostics(
    *, project_name: str | None = None, include_error_details: bool = True
) -> dict[str, object]:
    from exegesis_engine.api import runtime_commands
    from exegesis_engine.config import validate_project_name

    config = runtime_commands.default_config()
    selected_project = validate_project_name(project_name or config.default_project_name)
    project_root = config.app_data_dir / selected_project
    trust_db_path, _is_legacy = ProjectStoreArtifacts.at(project_root).selected_db()
    return _provenance_closeout_for_store(trust_db_path, include_error_details=include_error_details)


def _provenance_closeout_for_store(trust_db_path: Path, *, include_error_details: bool) -> dict[str, object]:
    unmet: list[str] = []
    db_present = _has_store_artifact(trust_db_path)
    db_regular = _is_regular_diagnostic_artifact(trust_db_path)
    db_exists = db_regular
    integrity_ok = False
    audit_event_count = 0

    if not db_present:
        unmet.append("SQLite trust database missing")
    elif not db_regular:
        unmet.append("SQLite trust database inspection error: trust database path is not a safe regular file")
    elif trust_db_path.stat().st_size > PROVENANCE_AUDIT_SCAN_MAX_BYTES:
        unmet.append(
            f"SQLite trust database exceeds command scan limit ({trust_db_path.stat().st_size} bytes)"
        )
    else:
        try:
            summary = read_provenance_database_summary(trust_db_path)
            integrity_ok = summary.integrity == "ok"
            if not integrity_ok:
                unmet.append(_diagnostic_detail(
                    "SQLite trust database integrity check failed", summary.integrity,
                    include_error_details=include_error_details,
                ))
            audit_event_count = summary.audit_event_count
            if audit_event_count == 0:
                unmet.append("SQLite audit provenance log has no recorded events")
        except Exception as exc:
            unmet.append(_diagnostic_detail(
                "SQLite trust database inspection error", exc, include_error_details=include_error_details,
            ))

    redaction_exclusions_defined = bool(_M5A_SUPPORT_BUNDLE_REDACTION_EXCLUSIONS)
    if not redaction_exclusions_defined:
        unmet.append("Support bundle redaction exclusions not configured")

    ready = len(unmet) == 0
    return {
        "ready": ready,
        "db_exists": db_exists,
        "db_path": str(trust_db_path),
        "db_integrity_ok": integrity_ok,
        "audit_event_count": audit_event_count,
        "redaction_exclusions_defined": redaction_exclusions_defined,
        "unmet_requirements": unmet,
    }


def _inspect_promotion_candidate_store_path(
    candidate_store_path: Path | None, *, include_error_details: bool
) -> tuple[bool, str | None]:
    """Return ``(exists, unsafe_error)`` for the closeout A2UI candidate store.

    A symlinked path or ancestor, or an existing non-regular file, gives an
    inspection error and is reported as absent.
    """
    if candidate_store_path:
        try:
            _validate_a2ui_candidate_store_path(candidate_store_path)
            if (
                candidate_store_path != Path(":memory:")
                and _has_store_artifact(candidate_store_path)
                and not _is_regular_diagnostic_artifact(candidate_store_path)
            ):
                raise ValueError("A2UI candidate store path is not safe")
        except Exception as exc:
            return False, _diagnostic_detail(
                "A2UI candidate store inspection error", exc, include_error_details=include_error_details,
            )
    if candidate_store_path and candidate_store_path != Path(":memory:"):
        return candidate_store_path.exists(), None
    return candidate_store_path == Path(":memory:"), None


def _m5a_promotion_closeout_diagnostics(
    *, project_name: str | None = None, include_error_details: bool = True
) -> dict[str, object]:
    from exegesis_engine.api import runtime_commands
    from exegesis_engine.config import validate_project_name

    config = runtime_commands.default_config()
    selected_project = validate_project_name(project_name or config.default_project_name)
    project_root = config.app_data_dir / selected_project

    artifacts = ProjectStoreArtifacts.at(project_root)
    candidate_store_path, _is_legacy = artifacts.selected_db()
    return _promotion_closeout_for_store(
        artifacts, candidate_store_path, include_error_details=include_error_details,
    )


def _promotion_closeout_for_store(
    artifacts: ProjectStoreArtifacts,
    candidate_store_path: Path,
    *,
    include_error_details: bool,
    include_parent_audit: bool = True,
) -> dict[str, object]:
    """Inspect promotion evidence for the selected store and its project artifacts."""
    unmet: list[str] = []
    candidate_count = 0
    provenance_linked_candidate_count = 0
    candidate_store_exists, candidate_store_path_unsafe_error = (
        _inspect_promotion_candidate_store_path(
            candidate_store_path, include_error_details=include_error_details,
        )
    )

    if candidate_store_path_unsafe_error is not None:
        unmet.append(candidate_store_path_unsafe_error)
    elif not candidate_store_exists:
        unmet.append("A2UI candidate store database missing")
    elif (
        candidate_store_path != Path(":memory:")
        and candidate_store_path.stat().st_size > PROVENANCE_AUDIT_SCAN_MAX_BYTES
    ):
        unmet.append(
            f"A2UI candidate store database exceeds command scan limit ({candidate_store_path.stat().st_size} bytes)"
        )
    else:
        evidence = read_promotion_provenance(
            artifacts,
            candidate_store_path,
            include_parent_audit=include_parent_audit,
            include_error_details=include_error_details,
        )
        candidate_count = evidence.candidate_count
        provenance_linked_candidate_count = evidence.provenance_linked_candidate_count
        unmet.extend(evidence.unmet_requirements)

    review_export_exclusions_defined = bool(_M5A_A2UI_REVIEW_EXPORT_EXCLUSIONS)
    if not review_export_exclusions_defined:
        unmet.append("A2UI review/export redaction exclusions not configured")

    ready = len(unmet) == 0
    return {
        "ready": ready,
        "candidate_store_exists": candidate_store_exists,
        "candidate_store_path": str(candidate_store_path),
        "candidate_count": candidate_count,
        "provenance_linked_candidate_count": provenance_linked_candidate_count,
        "review_export_exclusions_defined": review_export_exclusions_defined,
        "unmet_requirements": unmet,
    }


def m5a_closeout_command_surface(
    *,
    project_name: str | None = None,
    include_error_details: bool = True,
    application_project: Path | None = None,
) -> dict[str, object]:
    """Return the deterministic command diagnostics surface owned by feat-commands.

    Inspects closeout gate coverage, provenance requirements, and promotion requirements
    for the specified or default project, enforcing the database scan limit guard.
    Public command output excludes raw inspection and integrity failure details.
    """

    command_gate_coverage = _m5a_command_gate_coverage()
    definition_of_done_coverage = _m5a_definition_of_done_coverage()
    closeout_gate_coverage = _m5a_closeout_gate_coverage()
    phase_targets = _m5a_closeout_phase_targets()
    phase_target_coverage = _m5a_phase_target_coverage(phase_targets)
    command_gate_ready = _m5a_command_gate_ready(command_gate_coverage)
    definition_of_done_ready = all(
        bool(entry["covered"]) for entry in definition_of_done_coverage
    )
    closeout_gate_ready = all(bool(entry["covered"]) for entry in closeout_gate_coverage)
    phase_targets_ready = (
        all(bool(entry["covered"]) for entry in phase_targets)
        and bool(phase_target_coverage["ready"])
    )

    if application_project is None:
        provenance_diagnostics = _m5a_provenance_closeout_diagnostics(
            project_name=project_name, include_error_details=include_error_details,
        )
        promotion_diagnostics = _m5a_promotion_closeout_diagnostics(
            project_name=project_name, include_error_details=include_error_details,
        )
    else:
        project_root = resolve_application_project(application_project, project_name=project_name)
        artifacts = ProjectStoreArtifacts.at(project_root)
        provenance_diagnostics = _provenance_closeout_for_store(
            artifacts.canonical_db, include_error_details=include_error_details,
        )
        promotion_diagnostics = _promotion_closeout_for_store(
            artifacts, artifacts.canonical_db, include_error_details=include_error_details, include_parent_audit=False,
        )

    all_unmet: list[str] = []
    if not command_gate_ready:
        all_unmet.append("Uncovered commands in closeout surface")
    if not definition_of_done_ready:
        all_unmet.append("Uncovered definition-of-done outcomes")
    if not closeout_gate_ready:
        all_unmet.append("Uncovered closeout gates")
    if not phase_targets_ready:
        all_unmet.append("Uncovered chunked closeout phase targets")
        all_unmet.extend(list(phase_target_coverage["blockers"]))  # type: ignore[arg-type]
    all_unmet.extend(list(provenance_diagnostics["unmet_requirements"]))  # type: ignore[arg-type]
    all_unmet.extend(list(promotion_diagnostics["unmet_requirements"]))  # type: ignore[arg-type]

    static_ready = command_gate_ready and definition_of_done_ready and closeout_gate_ready and phase_targets_ready
    command_surface_ready = (
        static_ready
        and bool(provenance_diagnostics["ready"])
        and bool(promotion_diagnostics["ready"])
    )

    # This in-process surface cannot run the full gate suite, so it never
    # reports that suite verified or closeout_ready, always lists the gate as
    # a closeout blocker, and its most advanced status is "surface_ready".
    full_gate_suite_verified = False
    closeout_blocker_gate = "make m5a-closeout-gate"
    closeout_blocker_reason = (
        "Full M5A closeout gate suite (make m5a-closeout-gate) unverified by in-process command diagnostics surface"
    )
    closeout_blockers = list(all_unmet)
    if closeout_blocker_reason not in closeout_blockers:
        closeout_blockers.append(closeout_blocker_reason)

    # Stable machine-readable status scalar for Codex polling.
    # Pollers check this single field instead of inspecting every boolean.
    if command_surface_ready:
        status = "surface_ready"
    elif static_ready:
        # The static command-to-gate map is complete, but the selected project
        # still lacks provenance or promotion evidence.  Do not present that
        # state as a ready command surface: polling callers need an actionable
        # failure state rather than a false-positive readiness result.
        status = "evidence_required"
    else:
        status = "partial"

    # Per-phase status summaries for chunked polling.
    phase_status_summary: list[dict[str, object]] = []
    for pt in phase_targets:
        phase_status_summary.append(
            {
                "phase": pt["phase"],
                "covered": pt["covered"],
                "pollable": pt["command_is_pollable"],
                "product_evidence_pollable": pt["product_evidence_command_is_pollable"],
                "status": pt["status"],
                "blockers": pt["blockers"],
                "gate": pt["gate"],
                "checkpoint_id": pt["checkpoint_id"],
                "implementation_command": pt["implementation_command"],
                "product_evidence_command": pt["product_evidence_command"],
            }
        )

    return {
        "ready": static_ready,
        "status": status,
        "command_surface_ready": command_surface_ready,
        "command_surface_closeout_ready": command_surface_ready,
        "closeout_ready": False,
        "full_gate_suite_verified": full_gate_suite_verified,
        "closeout_blocker_gate": closeout_blocker_gate,
        "closeout_blocker_reason": closeout_blocker_reason,
        "closeout_verification": {
            "verified": full_gate_suite_verified,
            "blocker_gate": closeout_blocker_gate,
            "reason": closeout_blocker_reason,
        },
        "closeout_blockers": closeout_blockers,
        "m5a_trust_substrate_step": "command-level closeout diagnostics",
        "checkpoint_id": "commands.closeout.all-pass",
        "unmet_requirements": all_unmet,
        "command_count": len(_M5A_CLOSEOUT_COMMAND_SURFACE),
        "commands": list(_M5A_CLOSEOUT_COMMAND_SURFACE),
        "command_gate_coverage": list(command_gate_coverage),
        "command_gate_ready": command_gate_ready,
        "closeout_gate_count": len(_M5A_CLOSEOUT_GATE_MAP),
        "closeout_gates": [
            {**entry, "commands": list(entry["commands"])}
            for entry in _M5A_CLOSEOUT_GATE_MAP
        ],
        "definition_of_done_outcomes": [
            {
                **entry,
                "commands": list(entry["commands"]),
                "gates": list(entry["gates"]),
            }
            for entry in _M5A_DEFINITION_OF_DONE_OUTCOMES
        ],
        "definition_of_done_coverage": list(definition_of_done_coverage),
        "definition_of_done_ready": definition_of_done_ready,
        "closeout_gate_coverage": list(closeout_gate_coverage),
        "closeout_gate_ready": closeout_gate_ready,
        "phase_target_count": len(phase_targets),
        "phase_targets": list(phase_targets),
        "phase_targets_ready": phase_targets_ready,
        "phase_target_coverage": phase_target_coverage,
        "phase_status_summary": phase_status_summary,
        "provenance_requirements": provenance_diagnostics,
        "promotion_requirements": promotion_diagnostics,
        "support_bundle_redaction_exclusions": list(_M5A_SUPPORT_BUNDLE_REDACTION_EXCLUSIONS),
        "a2ui_review_export_exclusions": list(_M5A_A2UI_REVIEW_EXPORT_EXCLUSIONS),
    }


def run_m5a_closeout_command(
    *, project_name: str | None = None, application_project: Path | None = None,
) -> int:
    """Print the deterministic M5A command closeout diagnostics surface."""

    try:
        surface = m5a_closeout_command_surface(
            project_name=project_name, include_error_details=False, application_project=application_project,
        )
    except ApplicationProjectSelectionError as exc:
        _write_command_output(f"Closeout diagnostics failed: {exc}")
        return 1
    except (TypeError, ValueError):
        _write_command_output("Closeout diagnostics failed: could not read the closeout evidence (read_failed)")
        return 1
    _write_command_output(json.dumps(surface, indent=2, sort_keys=True))
    return 0

