"""Pure text helpers behind the document pane's inline proposal review.

Two concerns live here, neither of which touches a widget:

* cleaning model output before it reaches a preview: proposal labels, markdown
  fences, generic preambles and headings the document already has;
* rendering and applying a pending proposal: the inline review block and the
  range math that places generated text in the document.

``exegesis_textual.panes.document_pane`` re-exports the public names, so callers
can keep importing them from there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rich.text import Text

from exegesis_engine.api import apply_block_insertion


@dataclass(frozen=True)
class PendingRewritePreview:
    patch_id: str
    document_slug: str
    target_range: tuple[int, int]
    original_text: str
    proposed_text: str
    instruction_text: str
    source_chat_slug: str
    block_insert: bool = False


def render_review_document_text(document_text: str, preview: PendingRewritePreview) -> str:
    return render_review_document_rich(document_text, preview).plain


def render_review_document_rich(document_text: str, preview: PendingRewritePreview) -> Text:
    applied = apply_preview_to_content(document_text, preview)
    proposed_range = applied_generated_text_range(
        document_text, preview.proposed_text, preview.target_range, block_insert=preview.block_insert,
    )
    if proposed_range is None:
        return Text(applied, tab_size=4)
    start, end = proposed_range
    # Place the markers on their own lines, not in the document's text columns.
    first_line = applied.rfind("\n", 0, start) + 1
    next_line = applied.find("\n", end)
    next_line = len(applied) if next_line < 0 else next_line + 1
    is_draft = preview.patch_id.startswith("draft-")
    label = "Draft Proposal" if is_draft else "Revision Proposal"
    marker_style = "bold #ff5f5f"
    original_style = "bold #5fd787"
    rich_text = Text(applied[:first_line], tab_size=4)
    rich_text.append(f"┌─ {label}\n", style=marker_style)
    if not is_draft:
        rich_text.append("│ Original\n", style=original_style)
        rich_text.append(preview.original_text, style="white on #14532d")
        if not preview.original_text.endswith("\n"):
            rich_text.append("\n")
        rich_text.append("│ Proposed\n", style=marker_style)
    rich_text.append(applied[first_line:start])
    rich_text.append(applied[start:end], style="white on #7f1d1d")
    rich_text.append(applied[end:next_line])
    if applied[next_line - 1] != "\n":
        rich_text.append("\n")
    rich_text.append(f"└─ End {label}", style=marker_style)
    after = applied[next_line:]
    if after:
        rich_text.append("\n")
        rich_text.append(after)
    return rich_text


def apply_preview_to_content(document_text: str, preview: PendingRewritePreview) -> str:
    start, end = preview.target_range
    return insert_generated_text_at_range(document_text, preview.proposed_text, (start, end), block_insert=preview.block_insert)


def applied_generated_text_range(
    document_text: str,
    generated_text: str,
    target_range: tuple[int, int] | None,
    *,
    block_insert: bool = False,
) -> tuple[int, int] | None:
    clean_text = generated_text.strip("\n")
    if not clean_text:
        return None
    if target_range is None:
        if not document_text:
            start = 0
        else:
            separator = "" if document_text.endswith("\n\n") else "\n" if document_text.endswith("\n") else "\n\n"
            start = len(document_text) + len(separator)
    else:
        start, end = target_range
        if end < start:
            start, end = end, start
        start = max(0, min(start, len(document_text)))
        if block_insert and _previous_line_is_heading(document_text, start):
            start += 1
    return (start, start + len(clean_text))


def review_preview_start_location(document_text: str, preview: PendingRewritePreview) -> tuple[int, int]:
    """Return the TextArea location where the inline review block begins."""
    start = max(0, min(preview.target_range[0], len(document_text)))
    before = document_text[:start]
    return (before.count("\n") + 1, 0)


def generated_text_insert_location(
    document_text: str,
    generated_text: str,
    target_range: tuple[int, int] | None,
    *,
    block_insert: bool = False,
) -> tuple[int, int] | None:
    insert_range = applied_generated_text_range(document_text, generated_text, target_range, block_insert=block_insert)
    if insert_range is None:
        return None
    start = insert_range[0]
    before = insert_generated_text_at_range(document_text, generated_text, target_range, block_insert=block_insert)[:start]
    return (before.count("\n"), len(before.rsplit("\n", 1)[-1]))


def insert_generated_text_at_range(
    document_text: str,
    generated_text: str,
    target_range: tuple[int, int] | None,
    *,
    block_insert: bool = False,
) -> str:
    clean_text = generated_text.strip("\n")
    if not clean_text:
        return document_text
    if target_range is None:
        if not document_text:
            return clean_text
        separator = "" if document_text.endswith("\n\n") else "\n" if document_text.endswith("\n") else "\n\n"
        return f"{document_text}{separator}{clean_text}"
    start, end = target_range
    if end < start:
        start, end = end, start
    if block_insert:
        return apply_block_insertion(document_text, clean_text, start, end)
    return f"{document_text[:start]}{clean_text}{document_text[end:]}"


def _previous_line_is_heading(document_text: str, offset: int) -> bool:
    if offset <= 0:
        return False
    line_end = max(0, offset - 1)
    line_start = document_text.rfind("\n", 0, line_end) + 1
    return document_text[line_start:line_end].strip().startswith("#")


_PROPOSAL_CONTENT_LABELS = {
    "proposed",
    "proposed draft",
    "proposed revision",
    "proposed rewrite",
    "proposed text",
    "proposal",
    "draft",
    "draft proposal",
    "generated draft",
    "generated text",
    "revision proposal",
    "rewrite proposal",
}
_PROPOSAL_METADATA_LABELS = {
    "instruction",
    "instructions",
    "insertion point",
    "original",
    "original text",
    "target",
    "target section",
    "current document",
}
_MARKDOWN_FENCE_RE = re.compile(r"^```\s*(?:markdown|md)?\s*$", re.IGNORECASE)
_GENERIC_GENERATION_PREAMBLE_RE = re.compile(
    r"^(?:sure[,.! -]*|here(?:'s| is)|below is|the following is)\b.*"
    r"\b(?:markdown|draft|rewrite|revision|proposal|section|abstract|text)\b.*:?\s*$",
    re.IGNORECASE,
)


def _normalized_heading_text(line: str) -> str:
    normalized = line.strip()
    normalized = normalized.lstrip("#").strip()
    normalized = normalized.strip("*_`").strip()
    while (
        (normalized.startswith("**") and normalized.endswith("**"))
        or (normalized.startswith("__") and normalized.endswith("__"))
        or (normalized.startswith("*") and normalized.endswith("*"))
        or (normalized.startswith("_") and normalized.endswith("_"))
    ):
        normalized = normalized.strip("*_").strip()
    normalized = normalized.rstrip(":").strip()
    return " ".join(normalized.split()).casefold()


def _strip_outer_markdown_fence(lines: list[str]) -> list[str]:
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and _MARKDOWN_FENCE_RE.match(lines[0].strip()):
        lines = lines[1:]
        while lines and not lines[0].strip():
            lines.pop(0)
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        while lines and not lines[-1].strip():
            lines.pop()
    return lines


def _is_generic_generation_preamble(raw_line: str) -> bool:
    return bool(_GENERIC_GENERATION_PREAMBLE_RE.match(raw_line.strip()))


def _strip_leading_generation_preamble(lines: list[str]) -> list[str]:
    while lines:
        stripped = lines[0].strip()
        if not stripped or _is_generic_generation_preamble(stripped):
            lines.pop(0)
            continue
        break
    return lines


def _strip_generated_proposal_scaffolding(generated_text: str) -> str:
    """Drop model-facing proposal labels before text reaches document previews."""
    lines = _strip_outer_markdown_fence(generated_text.strip("\n").splitlines())
    lines = _strip_leading_generation_preamble(lines)
    lines = _strip_outer_markdown_fence(lines)
    cleaned: list[str] = []
    saw_content_label = False
    for raw_line in lines:
        stripped = raw_line.strip()
        lowered = _normalized_heading_text(stripped)
        if not stripped:
            if cleaned:
                cleaned.append(raw_line)
            continue
        if not cleaned and _is_generic_generation_preamble(stripped):
            continue
        if lowered in _PROPOSAL_CONTENT_LABELS:
            saw_content_label = True
            cleaned = []
            continue
        if _normalized_heading_text(stripped.partition(":")[0]) in _PROPOSAL_CONTENT_LABELS and ":" in stripped:
            _, _, remainder = raw_line.partition(":")
            saw_content_label = True
            cleaned = [remainder.strip()] if remainder.strip() else []
            continue
        if lowered in _PROPOSAL_METADATA_LABELS:
            continue
        if _normalized_heading_text(stripped.partition(":")[0]) in _PROPOSAL_METADATA_LABELS and ":" in stripped:
            continue
        cleaned.append(raw_line)
    return "\n".join(cleaned if (saw_content_label or len(cleaned) != len(lines)) else lines).strip("\n")


def clean_generated_draft_text(document_text: str, generated_text: str) -> str:
    """Trim proposal scaffolding and duplicate existing headings from body drafts."""
    return _strip_duplicate_leading_headings(document_text, _strip_generated_proposal_scaffolding(generated_text))


def _strip_duplicate_leading_headings(document_text: str, generated_text: str) -> str:
    heading_titles = {
        _normalized_heading_text(line)
        for line in document_text.splitlines()
        if line.lstrip().startswith("#") and _normalized_heading_text(line)
    }
    if not heading_titles:
        return generated_text.strip("\n")
    lines = generated_text.strip("\n").splitlines()
    while lines:
        normalized = _normalized_heading_text(lines[0])
        if normalized and normalized in heading_titles:
            lines.pop(0)
            while lines and not lines[0].strip():
                lines.pop(0)
            continue
        break
    return "\n".join(lines).strip("\n")


def clean_generated_rewrite_text(document_text: str, generated_text: str) -> str:
    """Trim proposal scaffolding and duplicate headings from model rewrite output.

    Rewrite output is stripped in two passes on purpose. The first pass drops
    the content label ("Proposed revision:"); a markdown fence or preamble that
    sat beneath that label only becomes the outer layer afterwards, so the
    second pass is what removes it.
    """
    single_pass = _strip_generated_proposal_scaffolding(generated_text)
    return _strip_duplicate_leading_headings(document_text, _strip_generated_proposal_scaffolding(single_pass))


def draft_repeats_neighboring_paragraph(document_text: str, offset: int, proposed_text: str) -> bool:
    """Catch exact copies of a nearby paragraph at a paragraph insertion point."""
    before, after = document_text[:offset], document_text[offset:]
    trailing_space = before[len(before.rstrip()):]
    leading_space = after[:len(after) - len(after.lstrip())]
    paragraph_break = r"\n[^\S\n]*\n"
    if before.strip() and after.strip() and not re.search(paragraph_break, trailing_space + leading_space):
        return False

    def paragraphs(text: str) -> list[str]:
        return [" ".join(block.split()) for block in re.split(paragraph_break, text.strip())]

    neighbors = {paragraphs(before)[-1], paragraphs(after)[0]}
    # Match complete paragraphs; ignore short phrases that can recur naturally.
    return any(len(block) >= 32 and block in neighbors for block in paragraphs(proposed_text))


__all__ = [
    "PendingRewritePreview",
    "apply_preview_to_content",
    "applied_generated_text_range",
    "clean_generated_draft_text",
    "clean_generated_rewrite_text",
    "draft_repeats_neighboring_paragraph",
    "generated_text_insert_location",
    "insert_generated_text_at_range",
    "render_review_document_rich",
    "render_review_document_text",
    "review_preview_start_location",
]
