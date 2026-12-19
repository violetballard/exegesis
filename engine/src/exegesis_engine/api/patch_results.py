"""The results the application service returns for a patch decision or preview.

These are plain data: the service builds them, and callers (the client, the
commands and the tests) read them. They need nothing from the service, so they
import without it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from exegesis_engine.state.models import ProjectItem, ReadOnlyMetadata


PatchDecision = Literal["accepted", "rejected"]


class StalePatchPreviewError(PermissionError):
    """The saved or current document no longer matches the approved preview."""


@dataclass(frozen=True)
class PatchResolution:
    patch_id: str
    decision: PatchDecision
    target_document_id: str
    document_content: str
    dirty: bool
    persisted: bool
    metadata: dict[str, object]
    continuation_document_id: str | None = None
    continuation_document_content: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", ReadOnlyMetadata(self.metadata))

    def _publish_saved_version(self, version_id: str) -> None:
        object.__setattr__(self, "metadata", ReadOnlyMetadata({**self.metadata, "resulting_version_id": version_id}))

    @property
    def current_document_content(self) -> str:
        if self.continuation_document_id is not None:
            return self.continuation_document_content
        return self.document_content


@dataclass(frozen=True)
class PatchResolutionSnapshot:
    resolution: PatchResolution
    session: ProjectItem


@dataclass(frozen=True)
class PatchPreviewResolutionSnapshot:
    preview: PatchPreview
    resolution: PatchResolution
    session: ProjectItem


@dataclass(frozen=True)
class PatchPreview:
    patch_id: str
    target_document_id: str
    target_range: tuple[int, int]
    original_text: str
    proposed_text: str
    preview_text: str
    metadata: dict[str, object]
    result_document_content: str | None = None
    can_apply: bool = False
    status: str = "stale"

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", ReadOnlyMetadata(self.metadata))
