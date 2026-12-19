"""Export value contracts. Rendering remains a later milestone."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, get_args

from exegesis_engine.services.confidentiality_profile import (
    ConfidentialityProfile,
    parse_confidentiality_profile,
)

ExportScopeType = Literal["section", "manuscript"]
ExportOutputFormat = Literal["pdf", "docx", "latex"]
ExportConfidentialityProfile = ConfidentialityProfile
StyleTemplateSource = Literal["bundled", "custom"]

_SCOPE_TYPES = frozenset(get_args(ExportScopeType))
_OUTPUT_FORMATS = frozenset(get_args(ExportOutputFormat))
_STYLE_TEMPLATE_SOURCES = frozenset(get_args(StyleTemplateSource))


def _require_non_empty(value: object, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")


def _require_member(value: object, allowed: frozenset[str], field_name: str) -> None:
    if value not in allowed:
        raise ValueError(f"{field_name} must be one of: {', '.join(sorted(allowed))}")


def _require_int(value: object, field_name: str, *, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    if value < minimum:
        qualifier = "positive" if minimum == 1 else f"at least {minimum}"
        raise ValueError(f"{field_name} must be {qualifier}")


@dataclass(frozen=True)
class ExportScope:
    type: ExportScopeType
    id: str

    def __post_init__(self) -> None:
        _require_member(self.type, _SCOPE_TYPES, "scope.type")
        _require_non_empty(self.id, "scope.id")


@dataclass(frozen=True)
class ExportInclude:
    title_page: bool
    toc: bool
    figures_tables_list: bool
    bibliography: bool


@dataclass(frozen=True)
class ExportMetadata:
    title: str | None = None
    author: str | None = None
    institution: str | None = None
    running_head: str | None = None
    date: str | None = None


@dataclass(frozen=True)
class ExportConfidentiality:
    profile: ExportConfidentialityProfile

    def __post_init__(self) -> None:
        profile = parse_confidentiality_profile(self.profile, field_name="confidentiality.profile")
        object.__setattr__(self, "profile", profile)


@dataclass(frozen=True)
class ExportLimits:
    max_render_seconds: int = 60
    max_output_bytes: int = 50 * 1024 * 1024

    def __post_init__(self) -> None:
        _require_int(self.max_render_seconds, "max_render_seconds", minimum=1)
        _require_int(self.max_output_bytes, "max_output_bytes", minimum=1)


@dataclass(frozen=True)
class ExportOptions:
    style_id: str
    template_id: str
    output_format: ExportOutputFormat
    scope: ExportScope
    include: ExportInclude
    metadata: ExportMetadata
    confidentiality: ExportConfidentiality
    engine_limits: ExportLimits

    def __post_init__(self) -> None:
        _require_non_empty(self.style_id, "style_id")
        _require_non_empty(self.template_id, "template_id")
        _require_member(self.output_format, _OUTPUT_FORMATS, "output_format")


@dataclass(frozen=True)
class PreviewArtifactRef:
    artifact_id: str
    output_format: ExportOutputFormat
    size_bytes: int
    expires_at: str
    options_fingerprint: str
    storage_ref: str

    def __post_init__(self) -> None:
        _require_non_empty(self.artifact_id, "artifact_id")
        _require_member(self.output_format, _OUTPUT_FORMATS, "output_format")
        _require_int(self.size_bytes, "size_bytes", minimum=0)

    def to_artifact_payload(self) -> dict[str, object]:
        """Fields a run's ``export_preview`` artifact payload records."""
        return {
            "artifact_id": self.artifact_id,
            "output_format": self.output_format,
            "size_bytes": self.size_bytes,
            "expires_at": self.expires_at,
            "storage_ref": self.storage_ref,
            "options_fingerprint": self.options_fingerprint,
        }

    def to_event_metadata(self) -> dict[str, object]:
        """Fields the preview-attached event metadata records.

        The backend ``artifact_id`` and ``storage_ref`` stay out: the event
        names the stored run artifact instead, and the storage location is
        kept to the artifact payload.
        """
        return {
            "output_format": self.output_format,
            "size_bytes": self.size_bytes,
            "expires_at": self.expires_at,
            "options_fingerprint": self.options_fingerprint,
        }


@dataclass(frozen=True)
class ExportArtifactRef:
    artifact_id: str
    output_format: ExportOutputFormat
    size_bytes: int
    content_hash: str

    def __post_init__(self) -> None:
        _require_non_empty(self.artifact_id, "artifact_id")
        _require_member(self.output_format, _OUTPUT_FORMATS, "output_format")
        _require_int(self.size_bytes, "size_bytes", minimum=0)

    def to_artifact_payload(self) -> dict[str, object]:
        """Fields a run's ``export_final`` artifact payload records."""
        return {
            "artifact_id": self.artifact_id,
            "output_format": self.output_format,
            "size_bytes": self.size_bytes,
            "content_hash": self.content_hash,
        }

    def to_event_metadata(self) -> dict[str, object]:
        """Fields the final-attached event metadata records.

        The backend ``artifact_id`` stays out: the event names the stored run
        artifact instead.
        """
        return {
            "output_format": self.output_format,
            "size_bytes": self.size_bytes,
            "content_hash": self.content_hash,
        }


@dataclass(frozen=True)
class StyleTemplateItem:
    item_id: str
    name: str
    source: StyleTemplateSource

    def __post_init__(self) -> None:
        _require_non_empty(self.item_id, "item_id")
        _require_member(self.source, _STYLE_TEMPLATE_SOURCES, "source")


class ExportBackend(Protocol):
    def preview(self, options: ExportOptions) -> PreviewArtifactRef: ...
    def final(self, options: ExportOptions, *, destination_path: Path, export_approved: bool = False) -> ExportArtifactRef: ...


class StyleTemplateCatalog(Protocol):
    """Style and template listing an export backend may also provide."""

    def list_styles(self) -> list[StyleTemplateItem]: ...
    def list_templates(self) -> list[StyleTemplateItem]: ...
