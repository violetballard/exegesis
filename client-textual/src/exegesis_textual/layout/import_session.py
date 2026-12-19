"""State carried by one Markdown import run.

``ImportCandidate`` is the preflight verdict for one picked source.
``ImportBatchSession`` is the running state of an import, which a duplicate
prompt suspends and the user's decision resumes. Neither touches the project
or the screen; the project controller owns those steps.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from exegesis_textual.layout.modals import ImportProgressModal


MISSING_IMPORT_SOURCE_REASON = "This file could not be found. Check that it still exists and try again."


@dataclass(frozen=True)
class ImportCandidate:
    """The preflight verdict for one Markdown import source.

    ``status`` is one of ``unsafe`` (refused by the source boundary),
    ``hidden``, ``missing``, ``not_markdown``, ``already_imported`` or
    ``ready``. ``source`` is the resolved path, or the expanded unresolved path
    when the boundary refused it. ``reason`` is the failure text for the two
    statuses reported as failures, ``unsafe`` and ``missing``.
    """

    source: Path
    status: str
    folder: str = ""
    target_id: str | None = None
    reason: str | None = None

    @property
    def is_failure(self) -> bool:
        return self.status in {"unsafe", "missing"}

    def display_name(self, picked: Path) -> str:
        """The file name to report: as picked when refused at the boundary, else as resolved."""
        return picked.name if self.status == "unsafe" else self.source.name


@dataclass
class ImportBatchSession:
    """The running state of one import: its sources, destination, counts and bulk duplicate choices.

    A duplicate prompt suspends the run and hands its state back through the
    positional continuation ``decision_args`` builds; resuming re-enters the
    import with the keywords ``resume_kwargs`` builds. Both shapes are the
    contract the UI qualification checks observe, so they stay fixed here.
    """

    paths: list[Path]
    category: str
    destination_folder: str = ""
    mode: str = "selected"
    source_root: Path | None = None
    progress_modal: ImportProgressModal | None = None
    imported: int = 0
    skipped: int = 0
    replace_all: bool = False
    skip_all: bool = False

    @property
    def total(self) -> int:
        return len(self.paths)

    @property
    def is_multi_file(self) -> bool:
        return self.total > 1

    @property
    def cancel_requested(self) -> bool:
        return self.progress_modal is not None and self.progress_modal.cancel_requested

    def snapshot(self) -> ImportBatchSession:
        """A copy that later changes to this session cannot reach (the source list is shared, as before)."""
        return replace(self)

    def report(self, current: str, processed: int, status: str | None = None) -> None:
        """Show progress with the session's running counts; a run without a progress window shows nothing."""
        if self.progress_modal is None:
            return
        fields: dict[str, object] = {"current": current, "processed": processed, "imported": self.imported, "skipped": self.skipped}
        if status is not None:
            fields["status"] = status
        self.progress_modal.update_progress(**fields)

    def decision_args(self, index: int, result: tuple[str, str | None] | None) -> tuple[object, ...]:
        """The positional continuation a batch duplicate prompt hands to its decision handler."""
        return (
            self.paths,
            self.category,
            index,
            result,
            self.progress_modal,
            self.imported,
            self.skipped,
            self.destination_folder,
            self.mode,
            self.source_root,
            self.replace_all,
            self.skip_all,
        )

    def resume_kwargs(self, index: int, result: tuple[str, str | None]) -> dict[str, object]:
        """The keywords that re-enter a batch at ``index`` with the user's duplicate decision."""
        action = result[0]
        return {
            "category": self.category,
            "destination_folder": self.destination_folder,
            "mode": self.mode,
            "source_root": self.source_root,
            "start_index": index,
            "duplicate_result": result,
            "progress_modal": self.progress_modal,
            "imported_count": self.imported,
            "skipped_count": self.skipped,
            "replace_all_duplicates": self.replace_all or action == "replace_all",
            "skip_all_duplicates": self.skip_all or action == "skip_all",
        }


def import_failure_reason(exc: BaseException) -> str:
    """The user-facing reason for a source read or import that raised ``exc``."""
    if isinstance(exc, UnicodeError):
        return "This file is not valid UTF-8 Markdown. Save it as UTF-8 and try again."
    if isinstance(exc, PermissionError):
        return "Exegesis does not have permission to read this file. Check its access permissions and try again."
    if isinstance(exc, FileNotFoundError):
        return MISSING_IMPORT_SOURCE_REASON
    return "This file could not be imported. Check the file and project storage, then try again."
