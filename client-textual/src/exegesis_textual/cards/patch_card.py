from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PatchReviewCardData:
    patch_id: str
    document_title: str
    instruction_text: str
    source_chat_slug: str
    original_text: str = ""
    proposed_text: str = ""
    document_slug: str = ""
    target_range: tuple[int, int] | None = None
    block_insert: bool = False


__all__ = [
    "PatchReviewCardData",
]
