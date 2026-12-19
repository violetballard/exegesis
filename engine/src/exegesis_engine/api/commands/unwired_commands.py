"""Typed export handoff for an unwired engine operation."""

from __future__ import annotations

from dataclasses import dataclass

from exegesis_engine.api.commands._field_checks import check_blocker, require_bool, require_text

ENGINE_LOOP_NOT_WIRED = "engine loop not yet wired: feat-engine-runs must close this gap"
EXPORT_HANDOFF_BLOCKER_STEP = "export-handoff"


@dataclass(frozen=True)
class ExportHandoffInput:
    document_id: str

    def __post_init__(self) -> None:
        require_text(self.document_id, "document_id")


@dataclass(frozen=True)
class ExportHandoffResult:
    ready: bool
    document_id: str
    blocker_step: str
    blocker_reason: str = ""

    def __post_init__(self) -> None:
        require_bool(self.ready, "ready")
        require_text(self.document_id, "document_id")
        check_blocker(self.blocker_step, self.blocker_reason)


def run_export_handoff(payload: ExportHandoffInput) -> ExportHandoffResult:
    """Run the terminal export handoff for a document (stub)."""
    return ExportHandoffResult(
        ready=False,
        document_id=payload.document_id,
        blocker_step=EXPORT_HANDOFF_BLOCKER_STEP,
        blocker_reason=ENGINE_LOOP_NOT_WIRED,
    )
