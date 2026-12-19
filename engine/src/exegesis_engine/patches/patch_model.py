from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TypeGuard

from exegesis_engine.state.models import ReadOnlyMetadata


class PatchMetadataKey:
    """Names of the proposal metadata keys that carry provenance or change behaviour."""

    SOURCE_RUN_ID = "source_run_id"
    ACTION_RUN_ID = "action_run_id"
    CALLER_RUN_ID = "caller_run_id"
    INSTRUCTION_MESSAGE_ID = "instruction_message_id"
    INITIATOR = "initiator"
    PRODUCING_MODEL_ID = "producing_model_id"
    RESULTING_VERSION_ID = "resulting_version_id"
    BLOCK_INSERT = "block_insert"


# Provenance keys that every audit of a proposal copies from its metadata.
AUDITED_PROVENANCE_KEYS: tuple[str, ...] = (
    PatchMetadataKey.INSTRUCTION_MESSAGE_ID,
    PatchMetadataKey.INITIATOR,
    PatchMetadataKey.PRODUCING_MODEL_ID,
)


@dataclass(frozen=True)
class PatchProvenance:
    """A read-only snapshot of the provenance a proposal's metadata holds."""

    source_run_id: Any = None
    action_run_id: Any = None
    caller_run_id: Any = None
    instruction_message_id: Any = None
    initiator: Any = None
    producing_model_id: Any = None
    resulting_version_id: Any = None


class _PublishedPatchMetadata(ReadOnlyMetadata):
    _mutation_error = "published patch metadata is read-only"


def _is_patch_proposal_range(value: object) -> TypeGuard[tuple[int, int] | list[int]]:
    return (
        isinstance(value, (tuple, list))
        and len(value) == 2
        and all(type(bound) is int for bound in value)
    )


@dataclass(frozen=True)
class PatchProposal:
    patch_id: str
    target_document_id: str
    target_range: tuple[int, int]
    original_text: str
    proposed_text: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("patch_id", "target_document_id", "original_text", "proposed_text"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"{name} must be a string")
        target_range = self.target_range
        if not _is_patch_proposal_range(target_range):
            raise TypeError("target_range must be a pair of integers")
        if not isinstance(target_range, tuple):
            object.__setattr__(self, "target_range", tuple(target_range))
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata must be a dictionary")
        if any(not isinstance(key, str) for key in self.metadata):
            raise TypeError("metadata keys must be string types")
        if not isinstance(self.metadata, _PublishedPatchMetadata):
            object.__setattr__(self, "metadata", _PublishedPatchMetadata(self.metadata))
        # Range ordering is left to PatchService.validate_proposal, which
        # records an audited outcome for an invalid proposal.

    @property
    def provenance(self) -> PatchProvenance:
        """Return the provenance currently recorded in the metadata."""
        meta = self.metadata
        return PatchProvenance(
            source_run_id=meta.get(PatchMetadataKey.SOURCE_RUN_ID),
            action_run_id=meta.get(PatchMetadataKey.ACTION_RUN_ID),
            caller_run_id=meta.get(PatchMetadataKey.CALLER_RUN_ID),
            instruction_message_id=meta.get(PatchMetadataKey.INSTRUCTION_MESSAGE_ID),
            initiator=meta.get(PatchMetadataKey.INITIATOR),
            producing_model_id=meta.get(PatchMetadataKey.PRODUCING_MODEL_ID),
            resulting_version_id=meta.get(PatchMetadataKey.RESULTING_VERSION_ID),
        )

    @property
    def block_insert(self) -> bool:
        """Whether the proposed text is framed as a section-body block when applied."""
        return self.metadata.get(PatchMetadataKey.BLOCK_INSERT) is True
