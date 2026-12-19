"""Pure block-identity planning for the trust store's document projection.

A canonical write replaces a document's ``document_blocks`` rows.  Which
paragraph keeps which durable ``block_id`` (and which ``split_from`` /
``merged_from`` metadata it carries) is decided here, over explicit inputs
only:

* ``split_canonical_paragraphs`` -- the paragraph split every projection uses
  (blank-line separated, whitespace-only paragraphs dropped, whole content as
  the single paragraph when nothing remains).
* ``parent_basis_version_order`` and ``merge_parent_block_snapshots`` -- the
  block basis for declared parent versions: parents are read in sorted
  version-id order, never declared or arrival order, so replicas that learn
  of the same parents in a different order derive the same basis; the first
  occurrence of a block id wins, and non-empty current-projection metadata
  is laid over the frozen snapshot metadata.
* ``plan_document_blocks`` -- the matching plan from that basis to the new
  paragraphs: reorder of the same multiset, unique-text and neighbour
  matching for repeated text, same-position in-place edits, sequence
  alignment, single-block split/merge and the one-left-over rule, then
  deterministic uuid5 identities for unmatched paragraphs that never reuse an
  identity already retained by a moved block.

It is pure: no database, filesystem, environment or lock access, and inputs
are not mutated.  :mod:`exegesis_engine.storage.sqlite_store` keeps snapshot
loading (duplicate-position detection, current metadata, parent snapshot
reads and the legacy current-projection fallback, returned as a typed
``BlockProjectionBasis``) and publication (the ``document_blocks`` replace and
the immutable version-block freeze) on the caller-owned connection.  Block ids and metadata are persisted and referenced
by anchors and historical version snapshots, so the seeds, matching order and
metadata keys must not change without a migration.  Segment-lineage
attribution and anchor migration use their own matching policies and are
deliberately not routed through this plan.
"""

from __future__ import annotations

import difflib
import json
import uuid
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence


BlockBasisRow = tuple[str, str, str, int]
"""``(block_id, content, metadata_json, block_index)`` of a basis block."""

PlannedBlockRow = tuple[str, str, int, str, str]
"""``(block_id, document_id, block_index, content, metadata_json)`` to publish."""


# Which snapshot supplied a projection's prior blocks.  The store tries them in
# this order and stops at the first that applies; the tag is in-memory
# observation data and is never persisted.
EXPLICIT_ROOT_BASIS = "explicit_root"
"""The write declared an empty parent list: no prior identity is reused."""

DECLARED_PARENTS_BASIS = "declared_parents"
"""Frozen version-block snapshots of the declared parents, merged."""

CURRENT_PROJECTION_BASIS = "current_projection"
"""Legacy fallback: the document's current ``document_blocks`` rows."""

NO_BASIS = "none"
"""Nothing applied (no parent snapshot rows, and no current rows or a
duplicate persisted position that makes the current rows untrustworthy)."""


@dataclass(frozen=True)
class BlockProjectionBasis:
    """The explicit input the store loaded for one block projection.

    ``duplicate_positions`` reports a duplicate persisted ``block_index`` in
    the current projection (the write then rebuilds every identity and the
    caller learns it was rebuilt).  ``prior_blocks`` are the basis rows in the
    order ``plan_document_blocks`` consumes them, and ``rule`` names which
    snapshot supplied them.
    """

    duplicate_positions: bool
    rule: str
    prior_blocks: tuple[BlockBasisRow, ...] = ()


def split_canonical_paragraphs(content: str) -> list[str]:
    """Return the projection paragraphs of *content*."""
    return [p for p in content.split("\n\n") if p.strip()] or [content]


def parent_basis_version_order(parent_version_ids: Iterable[object]) -> list[str]:
    """Return the order in which declared parent snapshots form the basis.

    Ids are stripped, blanks dropped, duplicates removed and the rest sorted,
    so the basis does not depend on declared or arrival order.
    """
    return sorted({str(value).strip() for value in parent_version_ids if str(value).strip()})


def merge_parent_block_snapshots(
    snapshots: Iterable[Sequence[BlockBasisRow]],
    current_meta_by_id: Mapping[str, str] | None,
) -> list[BlockBasisRow]:
    """Merge parent version-block snapshots into one de-duplicated basis.

    *snapshots* are the frozen rows of each parent, in
    ``parent_basis_version_order`` and ``block_index`` order.  The first
    occurrence of a block id wins.  When *current_meta_by_id* holds
    non-empty metadata for a block, it is laid over the snapshot metadata
    (current keys win); if either side is not a JSON object, or cannot be
    parsed, the current metadata replaces the snapshot metadata.
    """
    blocks: list[BlockBasisRow] = []
    seen_block_ids: set[str] = set()
    for rows in snapshots:
        for row in rows:
            b_id = row[0]
            if b_id not in seen_block_ids:
                meta = row[2]
                if current_meta_by_id and b_id in current_meta_by_id:
                    cur_meta = current_meta_by_id[b_id]
                    if cur_meta and cur_meta != "{}":
                        if meta and meta != "{}":
                            try:
                                m_dict = json.loads(meta)
                                c_dict = json.loads(cur_meta)
                                if isinstance(m_dict, dict) and isinstance(c_dict, dict):
                                    m_dict.update(c_dict)
                                    meta = json.dumps(m_dict)
                                else:
                                    meta = cur_meta
                            except Exception:
                                meta = cur_meta
                        else:
                            meta = cur_meta
                blocks.append((b_id, row[1], meta, row[3]))
                seen_block_ids.add(b_id)
    return blocks


def plan_document_blocks(
    document_id: str,
    old_blocks: Sequence[BlockBasisRow],
    paragraphs: Sequence[str],
    *,
    duplicate_positions: bool,
) -> list[PlannedBlockRow]:
    """Plan the published blocks for *paragraphs* against the *old_blocks* basis.

    With no basis, or when the current projection has a duplicate persisted
    position (*duplicate_positions*), every paragraph receives a fresh
    position/text-derived identity and empty metadata: an ambiguous
    projection's identities and metadata are never reused.  Otherwise
    retained paragraphs keep their basis ``block_id`` and metadata, split
    paragraphs record ``split_from``, a merged paragraph records
    ``merged_from``, and unmatched paragraphs receive a position/text-derived
    identity, re-seeded with a collision counter when a moved block already
    retains that identity.
    """
    n = len(old_blocks)
    m = len(paragraphs)
    old_texts = [b[1] for b in old_blocks]
    new_texts = list(paragraphs)

    new_blocks: list[tuple[str, str, int, str, str]] = []

    if not old_blocks or duplicate_positions:
        for index, p_content in enumerate(paragraphs):
            b_id = str(uuid.uuid5(uuid.NAMESPACE_OID, f"document-block:{document_id}:{index}:{p_content}"))
            new_blocks.append((b_id, document_id, index, p_content, json.dumps({})))
    else:
        assigned: dict[int, tuple[str, str]] = {}
        used_old: set[int] = set()
        used_new: set[int] = set()

        # 1. Permutation / Reorder of exact same multiset of blocks
        if n == m and sorted(old_texts) == sorted(new_texts):
            if old_texts == new_texts:
                for i in range(n):
                    assigned[i] = (old_blocks[i][0], old_blocks[i][2] or json.dumps({}))
                    used_old.add(i)
                    used_new.add(i)
            elif len(set(old_texts)) == n:
                old_by_text = {b[1]: b for b in old_blocks}
                for index, p_content in enumerate(new_texts):
                    matched = old_by_text[p_content]
                    assigned[index] = (matched[0], matched[2] or json.dumps({}))
                    used_old.add(index)
                    used_new.add(index)
            else:
                for j in range(m):
                    text = new_texts[j]
                    if new_texts.count(text) == 1 and old_texts.count(text) == 1:
                        oi = old_texts.index(text)
                        if oi not in used_old:
                            assigned[j] = (old_blocks[oi][0], old_blocks[oi][2] or json.dumps({}))
                            used_old.add(oi)
                            used_new.add(j)
                sm = difflib.SequenceMatcher(None, old_texts, new_texts)
                for tag, i1, i2, j1, j2 in sm.get_opcodes():
                    if tag == "equal":
                        run_len = i2 - i1
                        for k in range(run_len):
                            oi = i1 + k
                            nj = j1 + k
                            if oi not in used_old and nj not in used_new:
                                if run_len >= 2 or (old_texts.count(old_texts[oi]) == 1 and new_texts.count(new_texts[nj]) == 1):
                                    assigned[nj] = (old_blocks[oi][0], old_blocks[oi][2] or json.dumps({}))
                                    used_old.add(oi)
                                    used_new.add(nj)
                for j in range(m):
                    if j in used_new:
                        continue
                    cand = [oi for oi in range(n) if oi not in used_old and old_texts[oi] == new_texts[j]]
                    if len(cand) == 1:
                        oi = cand[0]
                        assigned[j] = (old_blocks[oi][0], old_blocks[oi][2] or json.dumps({}))
                        used_old.add(oi)
                        used_new.add(j)
                    elif len(cand) > 1:
                        best_score = -1
                        best_oi = None
                        for oi in cand:
                            score = 0
                            if oi > 0 and j > 0 and old_texts[oi - 1] == new_texts[j - 1]:
                                score += 2
                                if (oi - 1) in used_old and (j - 1) in used_new and assigned.get(j - 1, (None,))[0] == old_blocks[oi - 1][0]:
                                    score += 2
                            if oi < n - 1 and j < m - 1 and old_texts[oi + 1] == new_texts[j + 1]:
                                score += 2
                                if (oi + 1) in used_old and (j + 1) in used_new and assigned.get(j + 1, (None,))[0] == old_blocks[oi + 1][0]:
                                    score += 2
                            if score > best_score:
                                best_score = score
                                best_oi = oi
                            elif score == best_score:
                                best_oi = None
                        if best_oi is not None and best_score > 0:
                            assigned[j] = (old_blocks[best_oi][0], old_blocks[best_oi][2] or json.dumps({}))
                            used_old.add(best_oi)
                            used_new.add(j)
        else:
            # 2. Positional matches when block count is unchanged (n == m)
            if n == m:
                # 2a. Exact match at same position
                for i in range(n):
                    if old_texts[i] == new_texts[i]:
                        assigned[i] = (old_blocks[i][0], old_blocks[i][2] or json.dumps({}))
                        used_old.add(i)
                        used_new.add(i)

                # 2b. In-place prefix/suffix edit at same position (e.g. "Paragraph 2" -> "Paragraph 2 modified")
                for i in range(n):
                    if i not in used_old and i not in used_new:
                        ot, nt = old_texts[i], new_texts[i]
                        if len(ot) >= 5 and (nt.startswith(ot) or ot.startswith(nt) or nt.endswith(ot) or ot.endswith(nt)):
                            assigned[i] = (old_blocks[i][0], old_blocks[i][2] or json.dumps({}))
                            used_old.add(i)
                            used_new.add(i)

            # 3. SequenceMatcher for structure
            sm = difflib.SequenceMatcher(None, old_texts, new_texts)
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag == "equal":
                    for k in range(i2 - i1):
                        oi = i1 + k
                        nj = j1 + k
                        if oi not in used_old and nj not in used_new:
                            assigned[nj] = (old_blocks[oi][0], old_blocks[oi][2] or json.dumps({}))
                            used_old.add(oi)
                            used_new.add(nj)

            # 4. Exact matches elsewhere for unique texts
            for j in range(m):
                if j in used_new:
                    continue
                cand = [oi for oi in range(n) if oi not in used_old and old_texts[oi] == new_texts[j]]
                if len(cand) == 1:
                    oi = cand[0]
                    assigned[j] = (old_blocks[oi][0], old_blocks[oi][2] or json.dumps({}))
                    used_old.add(oi)
                    used_new.add(j)

            # 6. Handle replace / split / merge
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag == "replace":
                    len_o = i2 - i1
                    len_n = j2 - j1
                    if len_o == 1 and len_n > 1:
                        oi = i1
                        if oi not in used_old and j1 not in used_new:
                            assigned[j1] = (old_blocks[oi][0], old_blocks[oi][2] or json.dumps({}))
                            used_old.add(oi)
                            used_new.add(j1)
                            base_meta = json.loads(old_blocks[oi][2]) if old_blocks[oi][2] else {}
                            for k in range(1, len_n):
                                nj = j1 + k
                                if nj not in used_new:
                                    meta = dict(base_meta)
                                    meta["split_from"] = old_blocks[oi][0]
                                    b_id = str(uuid.uuid5(uuid.NAMESPACE_OID, f"document-block-split:{document_id}:{nj}:{new_texts[nj]}"))
                                    assigned[nj] = (b_id, json.dumps(meta))
                                    used_new.add(nj)
                    elif len_o > 1 and len_n == 1:
                        nj = j1
                        if nj not in used_new:
                            oi = i1
                            base_meta = json.loads(old_blocks[oi][2]) if old_blocks[oi][2] else {}
                            base_meta["merged_from"] = [old_blocks[i1 + k][0] for k in range(len_o)]
                            assigned[nj] = (old_blocks[oi][0], json.dumps(base_meta))
                            for k in range(len_o):
                                used_old.add(i1 + k)
                            used_new.add(nj)
                    elif len_o == 1 and len_n == 1:
                        oi, nj = i1, j1
                        if oi not in used_old and nj not in used_new:
                            ot, nt = old_texts[oi], new_texts[nj]
                            if (
                                used_old
                                or (len(ot) >= 5 and (nt.startswith(ot) or ot.startswith(nt) or nt.endswith(ot) or ot.endswith(nt)))
                                or difflib.SequenceMatcher(None, ot, nt).ratio() >= 0.6
                            ):
                                assigned[nj] = (old_blocks[oi][0], old_blocks[oi][2] or json.dumps({}))
                                used_old.add(oi)
                                used_new.add(nj)

            # 7. If some blocks were matched and exactly one old block is left and one new block at same position
            if used_old:
                if len(old_blocks) - len(used_old) == 1 and m - len(used_new) == 1:
                    remaining_old = [i for i in range(n) if i not in used_old][0]
                    remaining_new = [j for j in range(m) if j not in used_new][0]
                    if remaining_old == remaining_new:
                        assigned[remaining_new] = (old_blocks[remaining_old][0], old_blocks[remaining_old][2] or json.dumps({}))
                        used_old.add(remaining_old)
                        used_new.add(remaining_new)

        allocated_ids = {block[0] for block in assigned.values()}
        for j in range(m):
            if j not in assigned:
                block_seed = f"document-block:{document_id}:{j}:{new_texts[j]}"
                b_id = str(uuid.uuid5(uuid.NAMESPACE_OID, block_seed))
                # A moved block may still own this position/text-derived ID.
                collision_index = 0
                while b_id in allocated_ids:
                    collision_index += 1
                    b_id = str(uuid.uuid5(uuid.NAMESPACE_OID, f"{block_seed}:collision:{collision_index}"))
                assigned[j] = (b_id, json.dumps({}))
                allocated_ids.add(b_id)

        for index, p_content in enumerate(new_texts):
            b_id, meta = assigned[index]
            new_blocks.append((b_id, document_id, index, p_content, meta))

    return new_blocks
