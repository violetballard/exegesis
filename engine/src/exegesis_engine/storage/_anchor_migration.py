"""Pure segment-anchor migration decisions for the trust store.

After a canonical write replaces a document's ``document_blocks`` rows, every
captured segment anchor of that document is re-placed in the new content.
What may keep an anchor current, and what must send it to review, is decided
here over explicit inputs only (the stored anchor row values, the new content,
the new block rows and their offsets):

* ``parse_persisted_anchor_spans`` -- stored JSON validation.  The ``spans``
  column wins; legacy ``metadata["spans"]`` is read only when the column is
  empty.  Wrong JSON shapes, non-dict spans, bad block ids, offsets, text
  lengths or block order, and spans whose text does not tile the captured
  anchor text mark the anchor malformed, and a malformed anchor is quarantined
  (``needs_review``) without any placement attempt.
* ``iter_anchor_placements`` -- the preserving evidence, in priority order:

  1. ``RETAINED_BLOCKS``: every stored span's block survives and its text
     occurs exactly once inside that block, and the re-joined range equals the
     captured text.  Text repeated elsewhere in the document does not matter.
  2. ``UNIQUE_WHOLE_TEXT``: the captured text occurs exactly once in the new
     content.  Spans are recomputed over the new blocks, and lineage is copied
     only when each recomputed span lies inside exactly one original span
     (``reapply_recomputed_span_lineage``); crossing an original provenance
     boundary yields no placement rather than inventing authorship.

  Each candidate is validated by the store's span canonicalizer, exactly as at
  admission, and a ``TypeError``/``ValueError`` there drops the candidate.
  The iterator is lazy: the whole-text candidate is computed only if the
  caller asks for the next placement.
* ``anchor_migration_audit_payload`` -- exactly when a
  ``segment_anchor.migrated`` observation is written and what it holds: a
  preserved placement is observed when it moved or the anchor was in review; a
  ``needs_review`` outcome only when the anchor was not already in review.
  The payload is content-free and its keys and order are persisted, so they
  must not change.

It is pure: no database, filesystem, environment or lock access, and stored
spans are not mutated.  The block-offset helper, the span recomputation and
the admission canonicalizer stay on ``TrustStoreDB`` and are passed in, so the
class remains their single owner.  :mod:`exegesis_engine.storage.sqlite_store`
keeps the anchor and block reads and one connection-owned adapter that applies
an outcome (the ``segment_anchors`` UPDATE, then the audit insert).  The store
tries each placement in order and treats a ``TypeError``/``ValueError`` raised
while recording it like a rejected candidate, falling through to the next
placement and finally to ``needs_review``; that historical catch scope is kept
deliberately, because narrowing it would change which writes roll back.  The
anchor matching policy is distinct from block identity and segment-lineage
attribution and is deliberately not shared with them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Mapping, Sequence


RETAINED_BLOCKS = "retained_blocks"
"""Placement evidence: every stored span's block survived with unique text."""

UNIQUE_WHOLE_TEXT = "unique_whole_text"
"""Placement evidence: the captured text occurs exactly once in the new content."""


@dataclass(frozen=True)
class PersistedAnchorSpans:
    """Stored spans of one anchor after validation.

    ``spans`` is ``None`` when no spans were stored (or the legacy metadata is
    unreadable); ``malformed`` means the anchor must be quarantined.
    """

    spans: list[Any] | None
    malformed: bool


@dataclass(frozen=True)
class AnchorPlacement:
    """A validated, preserving placement of an anchor in the new content."""

    evidence: str
    start_char: int
    end_char: int
    spans: list[dict[str, Any]]


def parse_persisted_anchor_spans(
    spans_raw: Any,
    meta_raw: Any,
    anchor_content: str,
) -> PersistedAnchorSpans:
    """Read and validate an anchor's stored spans against its captured text."""
    persisted_spans: list[Any] | None = None
    spans_malformed = False

    if spans_raw is not None and spans_raw != "":
        try:
            parsed = json.loads(spans_raw)
            if isinstance(parsed, list):
                persisted_spans = parsed
            else:
                spans_malformed = True
        except Exception:
            spans_malformed = True

    if persisted_spans is None and not spans_malformed and meta_raw:
        try:
            m = json.loads(meta_raw)
            if isinstance(m, dict) and "spans" in m:
                if isinstance(m["spans"], list):
                    persisted_spans = m["spans"]
                else:
                    spans_malformed = True
        except Exception:
            pass

    if persisted_spans is not None and not spans_malformed:
        for s in persisted_spans:
            if not isinstance(s, dict):
                spans_malformed = True
                break
            b_id = s.get("block_id")
            s_text = s.get("text")
            s_start = s.get("start_offset")
            s_end = s.get("end_offset")
            if not isinstance(b_id, str) or not b_id.strip():
                spans_malformed = True
                break
            if not isinstance(s_text, str):
                spans_malformed = True
                break
            if not isinstance(s_start, int) or isinstance(s_start, bool) or s_start < 0:
                spans_malformed = True
                break
            if not isinstance(s_end, int) or isinstance(s_end, bool) or s_end < 0:
                spans_malformed = True
                break
            if s_start > s_end:
                spans_malformed = True
                break
            if len(s_text) != (s_end - s_start):
                spans_malformed = True
                break
            if "block_index" in s:
                s_idx = s["block_index"]
                if not isinstance(s_idx, int) or isinstance(s_idx, bool) or s_idx < 0:
                    spans_malformed = True
                    break

        if not spans_malformed and len(persisted_spans) > 1:
            prev_idx: int | None = None
            for s in persisted_spans:
                if "block_index" in s:
                    cur_idx = s["block_index"]
                    if prev_idx is not None and cur_idx <= prev_idx:
                        spans_malformed = True
                        break
                    prev_idx = cur_idx

        if not spans_malformed:
            if len(persisted_spans) == 1:
                if persisted_spans[0]["text"] != anchor_content:
                    spans_malformed = True
            elif len(persisted_spans) > 1:
                pos = 0
                for s in persisted_spans:
                    s_t = s["text"]
                    if s_t:
                        idx = anchor_content.find(s_t, pos)
                        if idx == -1:
                            spans_malformed = True
                            break
                        pos = idx + len(s_t)
                if not spans_malformed:
                    first_t = persisted_spans[0]["text"]
                    last_t = persisted_spans[-1]["text"]
                    if not anchor_content.startswith(first_t) or not anchor_content.endswith(last_t):
                        spans_malformed = True
            elif len(persisted_spans) == 0 and anchor_content != "":
                spans_malformed = True

    return PersistedAnchorSpans(spans=persisted_spans, malformed=spans_malformed)


def reapply_recomputed_span_lineage(
    computed_spans: list[dict[str, Any]],
    persisted_spans: list[dict[str, Any]],
    anchor_content: str,
    lineage_keys: Sequence[str],
) -> bool:
    """Copy lineage only when each recomputed span maps to one original span.

    Block IDs can legitimately change during structural migration.  Text
    offsets within the immutable anchor content are the remaining proof of
    identity: a split inside one original span is safe, while a recomputed
    span that crosses original provenance boundaries is ambiguous.
    """

    def _content_ranges(
        spans: list[dict[str, Any]],
    ) -> list[tuple[int, int, dict[str, Any]]] | None:
        cursor = 0
        ranges: list[tuple[int, int, dict[str, Any]]] = []
        for span in spans:
            text = span.get("text")
            if not isinstance(text, str) or not text:
                return None
            start = anchor_content.find(text, cursor)
            if start < 0:
                return None
            end = start + len(text)
            ranges.append((start, end, span))
            cursor = end
        if not ranges or ranges[0][0] != 0 or ranges[-1][1] != len(anchor_content):
            return None
        return ranges

    original_ranges = _content_ranges(persisted_spans)
    recomputed_ranges = _content_ranges(computed_spans)
    if original_ranges is None or recomputed_ranges is None:
        return False

    mapped_spans: list[dict[str, Any]] = []
    for recomputed_start, recomputed_end, recomputed_span in recomputed_ranges:
        sources = [
            original_span
            for original_start, original_end, original_span in original_ranges
            if original_start <= recomputed_start and recomputed_end <= original_end
        ]
        if len(sources) != 1:
            return False
        mapped_span = dict(recomputed_span)
        for key in lineage_keys:
            if key in sources[0]:
                mapped_span[key] = sources[0][key]
        mapped_spans.append(mapped_span)

    computed_spans[:] = mapped_spans
    return True


def _retained_block_candidate(
    persisted_spans: list[Any] | None,
    anchor_content: str,
    new_content: str,
    block_map: Mapping[str, tuple[int, str]],
    block_offsets: Sequence[tuple[int, int]],
    lineage_keys: Sequence[str],
) -> tuple[int, int, list[dict[str, Any]]] | None:
    """Return the unvalidated retained-block range and spans, or ``None``."""
    if not (persisted_spans and new_content.strip()):
        return None
    all_matched = True
    updated_spans: list[dict[str, Any]] = []
    for s in persisted_spans:
        b_id = s["block_id"]
        s_text = s["text"]
        old_s_start = s["start_offset"]

        if b_id not in block_map:
            all_matched = False
            break

        b_idx, b_content = block_map[b_id]

        if not s_text:
            if not anchor_content and not new_content.strip():
                all_matched = False
                break
            new_s_start = min(len(b_content), old_s_start)
            new_s_end = new_s_start
        elif b_content.count(s_text) == 1:
            new_s_start = b_content.index(s_text)
            new_s_end = new_s_start + len(s_text)
        else:
            all_matched = False
            break

        updated_span: dict[str, Any] = {
            "block_id": b_id,
            "block_index": b_idx,
            "start_offset": new_s_start,
            "end_offset": new_s_end,
            "text": s_text,
        }
        for k in lineage_keys:
            if k in s:
                updated_span[k] = s[k]
        updated_spans.append(updated_span)

    if not (all_matched and updated_spans):
        return None
    first_span = updated_spans[0]
    last_span = updated_spans[-1]
    first_b_start, _ = block_offsets[first_span["block_index"]]
    last_b_start, _ = block_offsets[last_span["block_index"]]
    new_start_char = first_b_start + first_span["start_offset"]
    new_end_char = last_b_start + last_span["end_offset"]

    if not (
        0 <= new_start_char <= new_end_char <= len(new_content)
        and new_content[new_start_char:new_end_char] == anchor_content
    ):
        return None
    return new_start_char, new_end_char, updated_spans


def iter_anchor_placements(
    persisted_spans: list[Any] | None,
    anchor_content: str,
    new_content: str,
    new_blocks: Sequence[tuple[str, int, str]],
    block_map: Mapping[str, tuple[int, str]],
    block_offsets: Sequence[tuple[int, int]],
    *,
    lineage_keys: Sequence[str],
    compute_spans: Callable[..., list[dict[str, Any]]],
    canonicalize_spans: Callable[..., list[dict[str, Any]]],
) -> Iterator[AnchorPlacement]:
    """Yield validated preserving placements of a well-formed anchor, best first.

    *persisted_spans* must come from a non-malformed
    :func:`parse_persisted_anchor_spans` result.  An exhausted iterator means
    the anchor needs review.  Exceptions other than ``TypeError`` and
    ``ValueError`` from the passed-in helpers propagate unchanged.
    """
    retained = _retained_block_candidate(
        persisted_spans, anchor_content, new_content, block_map, block_offsets, lineage_keys
    )
    if retained is not None:
        new_start_char, new_end_char, updated_spans = retained
        try:
            valid_spans = canonicalize_spans(
                updated_spans,
                new_content,
                new_blocks,
                block_offsets,
                new_start_char,
                new_end_char,
                anchor_content,
            )
        except (TypeError, ValueError):
            pass
        else:
            yield AnchorPlacement(RETAINED_BLOCKS, new_start_char, new_end_char, valid_spans)

    if not (anchor_content and new_content.count(anchor_content) == 1):
        return
    new_start = new_content.index(anchor_content)
    new_end = new_start + len(anchor_content)
    computed_spans = compute_spans(new_blocks, block_offsets, new_start, new_end, anchor_content)
    try:
        if persisted_spans and not reapply_recomputed_span_lineage(
            computed_spans,
            persisted_spans,
            anchor_content,
            lineage_keys,
        ):
            raise ValueError(
                "recomputed spans cross original lineage boundaries"
            )
        valid_spans = canonicalize_spans(
            computed_spans,
            new_content,
            new_blocks,
            block_offsets,
            new_start,
            new_end,
            anchor_content,
        )
    except (TypeError, ValueError):
        return
    yield AnchorPlacement(UNIQUE_WHOLE_TEXT, new_start, new_end, valid_spans)


def anchor_migration_audit_payload(
    *,
    anchor_id: Any,
    document_id: str,
    old_start: Any,
    old_end: Any,
    old_needs_review: Any,
    placement: AnchorPlacement | None,
) -> dict[str, Any] | None:
    """Return the ``segment_anchor.migrated`` payload, or ``None`` when silent.

    ``placement`` is the recorded preserving placement, or ``None`` for a
    ``needs_review`` outcome.
    """
    if placement is None:
        if old_needs_review:
            return None
        return {
            "anchor_id": anchor_id,
            "document_id": document_id,
            "outcome": "needs_review",
            "old_start_char": old_start,
            "old_end_char": old_end,
            "old_needs_review": False,
            "new_needs_review": True,
        }
    if not (
        old_start != placement.start_char
        or old_end != placement.end_char
        or old_needs_review
    ):
        return None
    return {
        "anchor_id": anchor_id,
        "document_id": document_id,
        "outcome": "preserved",
        "old_start_char": old_start,
        "old_end_char": old_end,
        "new_start_char": placement.start_char,
        "new_end_char": placement.end_char,
        "old_needs_review": bool(old_needs_review),
        "new_needs_review": False,
    }
