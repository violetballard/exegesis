"""Pure segment-lineage attribution for the trust store's document versions.

Every canonical write records which origin (human, model, system or import
identity, keyed by the version that introduced it) owns each character of the
new content.  Which retained text keeps which prior origin is decided here,
over explicit inputs only: the new content, the commit identity, the declared
parent snapshots (version id, content and decoded lineage spans) and the
caller's explicit block moves.

``plan_segment_lineage`` applies these steps in order; once a character is
assigned it is never reassigned, and once a parent character is consumed it is
never reused:

1. explicit ``block_moves`` (``{old index: new index}``), first declared
   parent only, when the paragraph text is identical;
2. paragraphs whose text is unique in both the new content and a parent;
3. ``difflib`` equal runs per parent: runs of two or more paragraphs, or a
   single paragraph unique on both sides;
4. repeated paragraphs with one unused candidate, or one candidate with a
   strictly best positive neighbour score (ties claim nothing);
5. repeated paragraphs whose unused candidates all carry the same identity
   take the first; a paragraph still unassigned while any parent has more
   than one unused candidate gets the commit identity with
   ``needs_review: True`` -- ambiguity is never resolved by guessing;
6. wholly unconsumed lineage ranges of a parent, longest first, whose text
   occurs exactly once unconsumed in the parent and exactly once unassigned
   in the new content;
7. token alignment: the shared token prefix and suffix, then ``difflib`` over
   the middle when neither side exceeds ``LINEAGE_TOKEN_MATCH_LIMIT`` tokens;
   similar tokens keep their matching characters.

Parents are visited in declared order, so the first declared parent claims
text that two parents share.  This differs on purpose from the block-identity
basis, which sorts parent version ids (``_block_identity``).  Characters left
unassigned keep the commit identity.  Parent characters outside every decoded
span carry an ``import`` identity attributed to that parent version.  The
per-character label arrays are kept on purpose: the steps above are defined
character by character, and labels are shared identity references copied by
slice.  The assigned/consumed flags are one byte per character and are tested
by C-level ``find`` over a range; the sub-block range search of step 6 looks
for each range's text in a copy whose claimed characters are masked out
(``MaskedUnclaimedText``), so it does not visit occurrences that are already
claimed.  Any further optimization must first be measured and held to the
store-level characterization and the recorded plan digest.

It is pure: no database, filesystem, environment or lock access, and inputs
are not mutated.  ``lineage_restore_request`` reads a write's restore intent
from its metadata.  :mod:`exegesis_engine.storage.sqlite_store` keeps the
declared-parent resolution, the restore-snapshot selection (an exact restore
reuses the recorded snapshot and never reaches this plan), parent snapshot
loading and span decoding with its fail-closed errors, and publication of the
projection and its ``document_lineage.projected`` audit event.  The lineage
keys and the block-offset helper stay on ``TrustStoreDB`` and are passed in,
so the class remains their single owner.  Spans are persisted, hashed into
audit events and read back as history, so the steps, their order and the
identity keys must not change without a migration.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from exegesis_engine.storage._block_identity import split_canonical_paragraphs


# Upper bound on the rewritten token run handed to the quadratic difflib matcher
# when projecting document lineage; larger rewrites keep the committing identity.
LINEAGE_TOKEN_MATCH_LIMIT = 6000

BlockOffsets = Callable[[str, list[str]], list[tuple[int, int]]]
"""``(content, paragraphs) -> [(start, end), ...]`` of each paragraph."""


def lineage_block_positions(blocks: Sequence[str]) -> dict[str, list[int]]:
    """Map each block text to its ascending block indices.

    Lineage matching asks "how many blocks have this text" and "which unused
    blocks have this text" for every block; this index answers both without
    rescanning the block list.
    """
    positions: dict[str, list[int]] = {}
    for index, text in enumerate(blocks):
        positions.setdefault(text, []).append(index)
    return positions


def unclaimed_occurrences(
    haystack: str,
    needle: str,
    claimed: Sequence[int],
    *,
    limit: int,
) -> list[int]:
    """Ascending start offsets of ``needle`` in ``haystack`` with no claimed character.

    Overlapping occurrences count, exactly as a scan of every offset would find
    them. The search stops once ``limit`` unclaimed occurrences are found.
    ``needle`` must be non-empty.
    """
    found: list[int] = []
    size = len(needle)
    pos = haystack.find(needle)
    while pos != -1:
        if not any(claimed[pos:pos + size]):
            found.append(pos)
            if len(found) >= limit:
                break
        pos = haystack.find(needle, pos + 1)
    return found


_CLAIM_MASK = "\0"
_SET = b"\x01"


def _any_set(flags: bytearray, start: int, end: int) -> bool:
    """Whether any flag in ``flags[start:end]`` is set (``any`` of the slice)."""
    return flags.find(1, start, end) != -1


def _all_set(flags: bytearray, start: int, end: int) -> bool:
    """Whether every flag in ``flags[start:end]`` is set (``all`` of the slice)."""
    return flags.find(0, start, end) == -1


class MaskedUnclaimedText:
    """A text whose claimed characters are replaced by NUL, for range search.

    ``occurrences`` returns exactly what ``unclaimed_occurrences`` returns for
    the same text and flags: a match in the masked copy cannot cover a masked
    character, because the needle holds no NUL, so it is an occurrence with no
    claimed character; and every such occurrence is unchanged in the copy.  A
    needle that itself holds a NUL falls back to the occurrence walk.  The
    caller reports every claim it makes on the flags through ``claim``.
    """

    def __init__(self, text: str, claimed: bytearray) -> None:
        self._text = text
        pieces: list[str] = []
        pos = 0
        size = len(text)
        while pos < size:
            start = claimed.find(1, pos, size)
            if start == -1:
                pieces.append(text[pos:])
                break
            end = claimed.find(0, start, size)
            if end == -1:
                end = size
            pieces.append(text[pos:start])
            pieces.append(_CLAIM_MASK * (end - start))
            pos = end
        self._masked = "".join(pieces)

    def occurrences(self, needle: str, claimed: bytearray, *, limit: int) -> list[int]:
        """Ascending start offsets of unclaimed ``needle`` occurrences, up to ``limit``."""
        if _CLAIM_MASK in needle:
            return unclaimed_occurrences(self._text, needle, claimed, limit=limit)
        found: list[int] = []
        pos = self._masked.find(needle)
        while pos != -1:
            found.append(pos)
            if len(found) >= limit:
                break
            pos = self._masked.find(needle, pos + 1)
        return found

    def claim(self, start: int, end: int) -> None:
        """Mask ``text[start:end]`` (slice semantics) after the caller set those flags."""
        start, end, _ = slice(start, end).indices(len(self._masked))
        if start < end:
            self._masked = self._masked[:start] + _CLAIM_MASK * (end - start) + self._masked[end:]


def _same_identities(
    labels: Sequence[Mapping[str, Any]],
    first: tuple[int, int],
    other: tuple[int, int],
    lineage_keys: Sequence[str],
) -> bool:
    """Whether two label ranges carry equal lineage-key identities, character by character.

    Equal to comparing the two lists of per-character ``lineage_keys``
    projections; each label's projection is computed once and a pair of
    labels already compared is not compared again.
    """
    first_labels = labels[first[0]:first[1]]
    other_labels = labels[other[0]:other[1]]
    if len(first_labels) != len(other_labels):
        return False
    projections: dict[int, dict[str, Any]] = {}

    def project(label: Mapping[str, Any]) -> dict[str, Any]:
        key = id(label)
        projected = projections.get(key)
        if projected is None:
            projected = {k: v for k, v in label.items() if k in lineage_keys}
            projections[key] = projected
        return projected

    previous: tuple[object, object] | None = None
    for left, right in zip(first_labels, other_labels):
        if previous is not None and left is previous[0] and right is previous[1]:
            continue
        if project(left) != project(right):
            return False
        previous = (left, right)
    return True


@dataclass(frozen=True)
class LineageParentSnapshot:
    """One declared parent as the store loaded it.

    ``ranges`` are the parent's decoded and validated lineage spans (empty
    when the parent has no recorded lineage); ``content`` is the parent text
    those spans tile.
    """

    version_id: str
    content: str
    ranges: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class LineageRestoreRequest:
    """What a write's metadata says about restoring a recorded lineage.

    ``is_restore`` is true for a ``restore``/``revert`` operation or any of
    the restore markers.  ``target_version_id`` is the raw metadata value of
    the version whose recorded snapshot should be reused: an explicit
    ``restored_from_version_id`` or ``restore_version_id`` (read even when the
    write is not a restore, as it always was, though only a restore uses it),
    else for a restore a ``source_version_id`` other than the new version.
    The store validates the target against the document and the content.
    """

    is_restore: bool
    target_version_id: Any = None


def lineage_restore_request(meta: Mapping[str, Any], version_id: str) -> LineageRestoreRequest:
    """Read the restore intent of a write from its *meta* dict."""
    is_restore = bool(
        meta.get("operation") in {"restore", "revert"}
        or meta.get("is_restore") is True
        or meta.get("restore_operation_id")
        or meta.get("restored_from_version_id")
        or meta.get("restore_version_id")
    )
    target_version_id = (
        meta.get("restored_from_version_id")
        or meta.get("restore_version_id")
    )
    if not target_version_id and is_restore:
        src_ver = meta.get("source_version_id")
        if src_ver and src_ver != version_id:
            target_version_id = src_ver
    return LineageRestoreRequest(is_restore=is_restore, target_version_id=target_version_id)


def _parent_matching_state(
    snapshot: LineageParentSnapshot,
    *,
    lineage_keys: Sequence[str],
    block_offsets: BlockOffsets,
) -> dict[str, Any]:
    """Build the mutable per-parent matching state from an immutable snapshot."""
    p_vid = snapshot.version_id
    p_content = snapshot.content
    p_ranges = list(snapshot.ranges)
    fallback_identity = {
        "origin_actor_kind": "import",
        "actor_kind": "import",
        "source_version_id": p_vid,
    }
    # Identities are read-only; edits replace label entries, never their fields.
    p_labels = [fallback_identity] * len(p_content)
    if p_ranges:
        for lr in p_ranges:
            s_idx = lr["start_char"]
            e_idx = min(lr["end_char"], len(p_labels))
            if s_idx < e_idx:
                ident = {
                    k: lr[k]
                    for k in lineage_keys
                    if k in lr
                }
                p_labels[s_idx:e_idx] = [ident] * (e_idx - s_idx)

    p_blocks = split_canonical_paragraphs(p_content)
    p_offsets = block_offsets(p_content, p_blocks)

    return {
        "version_id": p_vid,
        "content": p_content,
        "ranges": p_ranges or [],
        "labels": p_labels,
        "blocks": p_blocks,
        "block_positions": lineage_block_positions(p_blocks),
        "offsets": p_offsets,
        "consumed": bytearray(len(p_content)),
        "used_old_blocks": set(),
    }


def plan_segment_lineage(
    new_content: str,
    parents: Sequence[LineageParentSnapshot],
    commit_identity: Mapping[str, Any],
    *,
    block_moves: object,
    lineage_keys: Sequence[str],
    block_offsets: BlockOffsets,
) -> list[dict[str, Any]]:
    """Return the lineage spans of *new_content* over declared *parents*.

    *parents* are in declared order.  *commit_identity* labels every
    character that no step attributes to a parent.  *block_moves* is the
    caller's raw explicit-move value; anything other than a dict is ignored,
    as are entries that are not integer indices of identical paragraphs.
    The result tiles ``[0, len(new_content))`` with contiguous spans, each
    carrying ``start_char``, ``end_char`` and its identity keys.
    """
    parent_snapshots = [
        _parent_matching_state(parent, lineage_keys=lineage_keys, block_offsets=block_offsets)
        for parent in parents
    ]
    if not parent_snapshots:
        # Initial content has one origin, regardless of document size.
        if new_content:
            return [
                {
                    "start_char": 0,
                    "end_char": len(new_content),
                    **commit_identity,
                }
            ]
        return []

    new_labels = [commit_identity] * len(new_content)
    assigned = bytearray(len(new_content))
    new_blocks = split_canonical_paragraphs(new_content)
    new_offsets = block_offsets(new_content, new_blocks)
    new_block_positions = lineage_block_positions(new_blocks)
    m = len(new_blocks)
    used_new_blocks: set[int] = set()
    # Step 1: Explicit operation provenance in metadata
    explicit_moves = block_moves
    if isinstance(explicit_moves, dict):
        p0 = parent_snapshots[0]
        n0 = len(p0["blocks"])
        for k, v in explicit_moves.items():
            try:
                oi = int(k)
                nj = int(v)
                if 0 <= oi < n0 and 0 <= nj < m and p0["blocks"][oi] == new_blocks[nj]:
                    old_start, old_end = p0["offsets"][oi]
                    new_start, new_end = new_offsets[nj]
                    new_labels[new_start:new_end] = p0["labels"][old_start:old_end]
                    assigned[new_start:new_end] = _SET * (new_end - new_start)
                    p0["consumed"][old_start:old_end] = _SET * (old_end - old_start)
                    p0["used_old_blocks"].add(oi)
                    used_new_blocks.add(nj)
            except (ValueError, TypeError):
                pass

    # Step 2: Unique block text matches across parents
    for P in parent_snapshots:
        for j in range(m):
            if j in used_new_blocks:
                continue
            text = new_blocks[j]
            old_positions = P["block_positions"].get(text, ())
            if len(new_block_positions[text]) == 1 and len(old_positions) == 1:
                oi = old_positions[0]
                if oi not in P["used_old_blocks"]:
                    old_start, old_end = P["offsets"][oi]
                    new_start, new_end = new_offsets[j]
                    new_labels[new_start:new_end] = P["labels"][old_start:old_end]
                    assigned[new_start:new_end] = _SET * (new_end - new_start)
                    P["consumed"][old_start:old_end] = _SET * (old_end - old_start)
                    P["used_old_blocks"].add(oi)
                    used_new_blocks.add(j)

    # Step 3: SequenceMatcher contiguous run matching across parents
    for P in parent_snapshots:
        sm = difflib.SequenceMatcher(None, P["blocks"], new_blocks)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                run_len = i2 - i1
                for k_run in range(run_len):
                    oi = i1 + k_run
                    nj = j1 + k_run
                    if oi not in P["used_old_blocks"] and nj not in used_new_blocks:
                        if run_len >= 2 or (
                            len(P["block_positions"][P["blocks"][oi]]) == 1
                            and len(new_block_positions[new_blocks[nj]]) == 1
                        ):
                            old_start, old_end = P["offsets"][oi]
                            new_start, new_end = new_offsets[nj]
                            new_labels[new_start:new_end] = P["labels"][old_start:old_end]
                            assigned[new_start:new_end] = _SET * (new_end - new_start)
                            P["consumed"][old_start:old_end] = _SET * (old_end - old_start)
                            P["used_old_blocks"].add(oi)
                            used_new_blocks.add(nj)

    # Step 4: Neighbor context matching for remaining repeated blocks across parents
    for P in parent_snapshots:
        n_p = len(P["blocks"])
        for j in range(m):
            if j in used_new_blocks:
                continue
            cands = [
                oi for oi in P["block_positions"].get(new_blocks[j], ())
                if oi not in P["used_old_blocks"]
            ]
            if len(cands) == 1:
                oi = cands[0]
                old_start, old_end = P["offsets"][oi]
                new_start, new_end = new_offsets[j]
                new_labels[new_start:new_end] = P["labels"][old_start:old_end]
                assigned[new_start:new_end] = _SET * (new_end - new_start)
                P["consumed"][old_start:old_end] = _SET * (old_end - old_start)
                P["used_old_blocks"].add(oi)
                used_new_blocks.add(j)
            elif len(cands) > 1:
                best_score = -1
                best_oi = None
                for oi in cands:
                    score = 0
                    if oi > 0 and j > 0 and P["blocks"][oi - 1] == new_blocks[j - 1]:
                        score += 2
                        if (oi - 1) in P["used_old_blocks"] and (j - 1) in used_new_blocks:
                            score += 2
                    if oi < n_p - 1 and j < m - 1 and P["blocks"][oi + 1] == new_blocks[j + 1]:
                        score += 2
                        if (oi + 1) in P["used_old_blocks"] and (j + 1) in used_new_blocks:
                            score += 2
                    if score > best_score:
                        best_score = score
                        best_oi = oi
                    elif score == best_score:
                        best_oi = None
                if best_oi is not None and best_score > 0:
                    old_start, old_end = P["offsets"][best_oi]
                    new_start, new_end = new_offsets[j]
                    new_labels[new_start:new_end] = P["labels"][old_start:old_end]
                    assigned[new_start:new_end] = _SET * (new_end - new_start)
                    P["consumed"][old_start:old_end] = _SET * (old_end - old_start)
                    P["used_old_blocks"].add(best_oi)
                    used_new_blocks.add(j)

    # Step 5: Ambiguity check across parents
    for P in parent_snapshots:
        for j in range(m):
            if j in used_new_blocks:
                continue
            new_start, new_end = new_offsets[j]
            if not _all_set(assigned, new_start, new_end):
                text = new_blocks[j]
                unconsumed_cands = [
                    oi for oi in P["block_positions"].get(text, ())
                    if oi not in P["used_old_blocks"]
                ]
                if unconsumed_cands:
                    first_span = P["offsets"][unconsumed_cands[0]]
                    all_equal = all(
                        _same_identities(P["labels"], first_span, P["offsets"][oi], lineage_keys)
                        for oi in unconsumed_cands[1:]
                    )
                    if all_equal:
                        chosen_oi = unconsumed_cands[0]
                        os_start, os_end = P["offsets"][chosen_oi]
                        new_labels[new_start:new_end] = P["labels"][os_start:os_end]
                        assigned[new_start:new_end] = _SET * (new_end - new_start)
                        P["consumed"][os_start:os_end] = _SET * (os_end - os_start)
                        P["used_old_blocks"].add(chosen_oi)
                        used_new_blocks.add(j)

    for j in range(m):
        if j not in used_new_blocks:
            new_start, new_end = new_offsets[j]
            if not _all_set(assigned, new_start, new_end):
                has_ambiguity = False
                for P in parent_snapshots:
                    unconsumed_cands = [
                        oi for oi in P["block_positions"].get(new_blocks[j], ())
                        if oi not in P["used_old_blocks"]
                    ]
                    if len(unconsumed_cands) > 1:
                        has_ambiguity = True
                        break
                if has_ambiguity:
                    for idx in range(new_start, new_end):
                        lbl = dict(commit_identity)
                        lbl["needs_review"] = True
                        new_labels[idx] = lbl
                        assigned[idx] = 1
                    used_new_blocks.add(j)

    # Step 6: Sub-block lineage range moves across parents
    unassigned_text = MaskedUnclaimedText(new_content, assigned)
    for P in parent_snapshots:
        unconsumed_text = MaskedUnclaimedText(P["content"], P["consumed"])
        for lineage_range in sorted(
            P["ranges"] or [],
            key=lambda item: item["end_char"] - item["start_char"],
            reverse=True,
        ):
            old_start = lineage_range["start_char"]
            old_end = lineage_range["end_char"]
            if _any_set(P["consumed"], old_start, old_end):
                continue
            text = P["content"][old_start:old_end]
            if not text:
                continue
            # Only "exactly one" matters, so stop at the second match.
            unassigned_new = unassigned_text.occurrences(text, assigned, limit=2)
            unconsumed_old = unconsumed_text.occurrences(text, P["consumed"], limit=2)
            if len(unassigned_new) == 1 and len(unconsumed_old) == 1:
                new_start = unassigned_new[0]
                size = len(text)
                new_labels[new_start:new_start + size] = P["labels"][old_start:old_end]
                assigned[new_start:new_start + size] = _SET * size
                P["consumed"][old_start:old_end] = _SET * size
                unassigned_text.claim(new_start, new_start + size)
                unconsumed_text.claim(old_start, old_end)

    # Step 7: Token-level matching across parents
    token_pattern = re.compile(r"\w+|[^\w]+")
    for P in parent_snapshots:
        old_tokens = [
            (match.group(), match.start(), match.end())
            for match in token_pattern.finditer(P["content"])
            if not _all_set(P["consumed"], match.start(), match.end())
        ]
        new_tokens = [
            (match.group(), match.start(), match.end())
            for match in token_pattern.finditer(new_content)
            if not _all_set(assigned, match.start(), match.end())
        ]
        if not old_tokens or not new_tokens:
            continue
        prefix = 0
        shortest = min(len(old_tokens), len(new_tokens))
        while prefix < shortest and old_tokens[prefix][0] == new_tokens[prefix][0]:
            prefix += 1
        suffix = 0
        while (
            suffix < shortest - prefix
            and old_tokens[len(old_tokens) - 1 - suffix][0]
            == new_tokens[len(new_tokens) - 1 - suffix][0]
        ):
            suffix += 1
        old_middle = old_tokens[prefix:len(old_tokens) - suffix]
        new_middle = new_tokens[prefix:len(new_tokens) - suffix]
        token_pairs: list[tuple[tuple[str, int, int], tuple[str, int, int]]] = list(
            zip(old_tokens[:prefix], new_tokens[:prefix])
        )
        if suffix:
            token_pairs.extend(
                zip(old_tokens[-suffix:], new_tokens[-suffix:])
            )
        if max(len(old_middle), len(new_middle)) <= LINEAGE_TOKEN_MATCH_LIMIT:
            token_matcher = difflib.SequenceMatcher(
                None,
                [token[0] for token in old_middle],
                [token[0] for token in new_middle],
                autojunk=False,
            )
            for tag, old_first, old_last, new_first, new_last in token_matcher.get_opcodes():
                if tag == "equal" or (
                    tag == "replace"
                    and old_last - old_first == new_last - new_first
                ):
                    token_pairs.extend(
                        zip(
                            old_middle[old_first:old_last],
                            new_middle[new_first:new_last],
                        )
                    )
        for old_token, new_token in token_pairs:
            old_text, old_start, _ = old_token
            new_text, new_start, _ = new_token
            if old_text == new_text:
                matching_blocks = [(0, 0, len(old_text))]
            elif (
                old_text[:1].isalnum() == new_text[:1].isalnum()
                and (
                    old_text.startswith(new_text)
                    or new_text.startswith(old_text)
                    or old_text.endswith(new_text)
                    or new_text.endswith(old_text)
                    or difflib.SequenceMatcher(
                        None, old_text, new_text, autojunk=False
                    ).ratio() >= 0.6
                )
            ):
                matching_blocks = difflib.SequenceMatcher(
                    None, old_text, new_text, autojunk=False
                ).get_matching_blocks()
            else:
                matching_blocks = []
            for old_offset, new_offset, size in matching_blocks:
                for offset in range(size):
                    target = new_start + new_offset + offset
                    src_pos = old_start + old_offset + offset
                    if not assigned[target] and not P["consumed"][src_pos]:
                        new_labels[target] = P["labels"][src_pos]
                        assigned[target] = 1
                        P["consumed"][src_pos] = 1

    new_ranges = []
    range_start = 0
    for index in range(1, len(new_labels) + 1):
        if index == len(new_labels) or (
            new_labels[index] is not new_labels[range_start]
            and new_labels[index] != new_labels[range_start]
        ):
            new_ranges.append({
                "start_char": range_start,
                "end_char": index,
                **new_labels[range_start],
            })
            range_start = index
    return new_ranges
