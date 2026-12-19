"""Rank and deduplicate keyword and semantic retrieval hits."""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from exegesis_engine.retrieval import fingerprints as _fp
from exegesis_engine.retrieval.constants import SOURCE_REF_KEYS as _SOURCE_REF_KEYS
from exegesis_engine.retrieval.fingerprints import key_or_attr as _safe_get_key_or_attr
from exegesis_engine.retrieval.interface import StrategyRun
from exegesis_engine.retrieval.models import (
    RetrievalHit,
    RetrievalQuery,
    _FTS_SOURCE_STRATEGY,
    _SUPPORTED_RESULT_SOURCE_STRATEGIES,
    _VECTOR_SOURCE_STRATEGY,
    _optional_text,
)
from exegesis_engine.retrieval.promotion import _optional_ref_text, _provenance_text_hash
from exegesis_engine.retrieval.provenance_records import (
    CandidateEvidenceRef,
    FinalRankProvenance,
    MergedHitIdentity,
    RunProvenance,
)

if TYPE_CHECKING:
    from exegesis_engine.retrieval.service import RetrievalService

_HYBRID_EXACT_FTS_SCORE_CLOSE_DELTA = 0.1
_RECOGNIZED_READING_ORDER_KEYS = (
    "reading_order",
    "order",
    "sequence",
    "section_order",
    "block_order",
    "chunk_index",
    "block_index",
    "index",
)


def _safe_int(val: Any) -> int:
    if val is None:
        return -1
    try:
        return int(val)
    except (ValueError, TypeError):
        return -1


def _safe_float(val: Any) -> float:
    if val is None:
        return 0.0
    try:
        f_val = float(val)
        if not math.isfinite(f_val):
            return 0.0
        return f_val
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _digit_string_int(value: object) -> int | None:
    """Return the integer a digit string spells, or None.

    str.isdigit() accepts characters int() refuses (a superscript two) and
    int() refuses digit strings longer than the interpreter's conversion
    limit, so a value from a hit's span or provenance that cannot be
    converted is treated as absent instead of raising inside ranking.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.isdigit():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _reciprocal_rank_score(rank: int) -> float:
    """Score of the hit at a 1-based position: 1/rank to three places.

    It is the keyword strategy's own score and, after the merge, the
    presentation score of every hit (the strategy's score moves into
    provenance).  A vector hit arrives with whatever score its adapter
    returns, so before the merge the two strategies' scores share no common
    scale.  The value enters every result fingerprint.
    """
    return round(1.0 / rank, 3)


def _section_identity(
    node_path: object,
    provenance: Mapping[str, object],
    span: object,
) -> str | None:
    """A hit's section identity from its node path, then its provenance, then its span."""
    if isinstance(node_path, (list, tuple)):
        for node in reversed(node_path):
            if isinstance(node, Mapping):
                sec_id = node.get("id") or node.get("section_id") or node.get("title")
                if isinstance(sec_id, str) and sec_id.strip():
                    return sec_id.strip()
            elif isinstance(node, str) and node.strip():
                return node.strip()
    for key in ("section_id", "section", "section_hint", "section_title"):
        val = provenance.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    span_map = span if isinstance(span, Mapping) else {}
    for key in ("section_id", "section"):
        val = span_map.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _page_number(span: object, provenance: Mapping[str, object]) -> int | None:
    """A hit's page number from its span, then its provenance."""
    span_map = span if isinstance(span, Mapping) else {}
    for source, keys in (
        (span_map, ("page", "page_number", "page_start")),
        (provenance, ("page_number", "page", "page_start")),
    ):
        for key in keys:
            val = source.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return val
            digit_value = _digit_string_int(val)
            if digit_value is not None:
                return digit_value
    return None


def _hit_dedupe_key(hit: "RetrievalHit") -> str:
    """Return the document-qualified key under which merged hits are deduplicated."""
    if hit.excerpt_id is not None:
        return f"excerpt:{hit.doc_id}:{hit.excerpt_id}"
    return f"doc:{hit.doc_id}:{hit.source_strategy}"


def _normalize_strategy_hit_score(score: object) -> float:
    if isinstance(score, bool):
        raise ValueError("retrieval hit score must be a finite number")
    try:
        normalized_score = float(score)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("retrieval hit score must be a finite number") from exc
    if not math.isfinite(normalized_score):
        raise ValueError("retrieval hit score must be a finite number")
    return normalized_score


def _hit_has_exact_match(hit: RetrievalHit) -> bool:
    """Return True if the hit carries structured evidence of an exact-term match."""
    prov = hit.provenance
    if prov.get("exact_match") is True or prov.get("exact_term_match") is True:
        return True
    if hit.rationale in ("exact_match", "literal_match", "exact_term_match", "exact", "literal"):
        return True
    return False


def _hit_section_identity(hit: RetrievalHit) -> str | None:
    """Extract canonical section identity from node_path, provenance, or span."""
    return _section_identity(hit.node_path, hit.provenance, hit.span)


def _hit_page_number(hit: RetrievalHit) -> int | None:
    """Extract canonical page number from span or provenance."""
    return _page_number(hit.span, hit.provenance)


def _hit_reading_order(hit: RetrievalHit) -> int | None:
    """Extract explicit reading order metadata from span, provenance, or node_path."""
    span = hit.span if isinstance(hit.span, Mapping) else {}
    for key in _RECOGNIZED_READING_ORDER_KEYS:
        val = span.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        digit_value = _digit_string_int(val)
        if digit_value is not None:
            return digit_value
    prov = hit.provenance
    for key in _RECOGNIZED_READING_ORDER_KEYS:
        val = prov.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        digit_value = _digit_string_int(val)
        if digit_value is not None:
            return digit_value
    if isinstance(hit.node_path, (list, tuple)):
        for node in hit.node_path:
            if isinstance(node, Mapping):
                for key in _RECOGNIZED_READING_ORDER_KEYS:
                    val = node.get(key)
                    if isinstance(val, int) and not isinstance(val, bool):
                        return val
                    digit_value = _digit_string_int(val)
                    if digit_value is not None:
                        return digit_value
    return None


def _ranking_sort_key(hit: RetrievalHit,
    *,
    prefer_exact_matches: bool = False,
    closeness_threshold: float = _HYBRID_EXACT_FTS_SCORE_CLOSE_DELTA,
) -> tuple[float, int, str, str, tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int], str, str]:
    """Multi-level sort key handling exact-term preference, reading order ties, and section or page neighbors."""
    char_range = _safe_get_key_or_attr(hit.span, "char_range")
    is_exact = _hit_has_exact_match(hit) if prefer_exact_matches else False
    exact_order = 0 if is_exact else 1

    score_val = _safe_float(hit.score)
    boost = closeness_threshold if is_exact else 0.0
    effective_score = round(score_val + boost, 6)
    sort_score = 0.0 if effective_score == 0.0 else -effective_score

    reading_order_val = _hit_reading_order(hit)
    reading_order_key = (0, reading_order_val) if reading_order_val is not None else (1, 0)

    page_val = _hit_page_number(hit)
    page_key = (0, page_val) if page_val is not None else (1, 0)

    start_raw = _safe_get_key_or_attr(char_range, "start")
    if start_raw is None:
        start_raw = _safe_get_key_or_attr(hit.span, "char_start")
    if start_raw is None:
        start_raw = _safe_get_key_or_attr(hit.span, "start")
    if start_raw is None:
        start_raw = hit.provenance.get("char_start", hit.provenance.get("start"))
    start_val = _safe_int(start_raw)
    start_key = (0, start_val) if start_val >= 0 else (1, -1)

    end_raw = _safe_get_key_or_attr(char_range, "end")
    if end_raw is None:
        end_raw = _safe_get_key_or_attr(hit.span, "char_end")
    if end_raw is None:
        end_raw = _safe_get_key_or_attr(hit.span, "end")
    if end_raw is None:
        end_raw = hit.provenance.get("char_end", hit.provenance.get("end"))
    end_val = _safe_int(end_raw)
    end_key = (0, end_val) if end_val >= 0 else (1, -1)

    section_id = _hit_section_identity(hit) or ""

    return (
        sort_score,
        exact_order,
        hit.source_strategy,
        hit.doc_id,
        reading_order_key,
        page_key,
        start_key,
        end_key,
        section_id,
        hit.excerpt_id or "",
    )


def _deduped_hit_index(hits: list[RetrievalHit], *, dedupe_key: str) -> int:
    for index, hit in enumerate(hits):
        # Only the document-qualified key matches, so an excerpt id reused
        # by another document cannot select the wrong hit.
        if _hit_dedupe_key(hit) == dedupe_key:
            return index
    raise ValueError(f"missing deduped retrieval hit for key: {dedupe_key}")


def _source_rank_from_provenance(hit: RetrievalHit) -> int | None:
    source_rank = hit.provenance.get("rank")
    if isinstance(source_rank, int) and not isinstance(source_rank, bool):
        return source_rank
    return None


def _hybrid_overlap_source_evidence(hit: RetrievalHit) -> dict[str, object]:
    """Return compact source evidence for an FTS/vector overlap decision."""

    provenance = hit.provenance
    # Keep each overlap side independently auditable.  The surrounding
    # dedupe decision identifies the retained and suppressed strategies,
    # but consumers frequently persist or inspect this source-evidence
    # object by itself.  It therefore needs its own stable source identity
    # and source-local rank rather than relying on its parent record.
    evidence: dict[str, object] = {
        "doc_id": hit.doc_id,
        "excerpt_id": hit.excerpt_id,
        "source_strategy": hit.source_strategy,
        "source_rank": _source_rank_from_provenance(hit),
    }
    for key in (
        "doc_fingerprint",
        "doc_identity_fingerprint",
        "doc_source_record_fingerprint",
        "excerpt_fingerprint",
        "excerpt_lookup_fingerprint",
        "source_hash",
        "excerpt_text_hash",
        "snippet_text_hash",
        "query_fingerprint",
        "fts_match_query_fingerprint",
        "result_fingerprint",
        "source_document_id",
    ):
        value = _optional_text(provenance.get(key))
        if value is not None:
            evidence[key] = value
    for key in _SOURCE_REF_KEYS:
        value = _optional_ref_text(provenance.get(key))
        if value is not None:
            evidence[key] = value
    span = provenance.get("span", hit.span)
    if isinstance(span, dict):
        evidence["span"] = copy.deepcopy(span)
    return evidence


def _is_same_version_passage_duplicate(retained: RetrievalHit, candidate: RetrievalHit, version: str) -> bool:
    """Check strict Unicode offsets from the two product strategies."""
    if (
        candidate.source_strategy == retained.source_strategy
        or retained.provenance.get("doc_version") != version
    ):
        return False
    keyword, semantic = (
        (retained, candidate) if retained.source_strategy == _FTS_SOURCE_STRATEGY else (candidate, retained)
    )
    if keyword.excerpt_id is None or semantic.excerpt_id is not None:
        return False

    keyword_span = _fp.nested_character_range(keyword.span)
    semantic_span = _fp.nested_character_range(semantic.span)
    if keyword_span is None or semantic_span is None:
        return False
    keyword_start, keyword_end = map(_safe_int, keyword_span)
    semantic_start, semantic_end = map(_safe_int, semantic_span)
    start, end = max(keyword_start, semantic_start), min(keyword_end, semantic_end)
    # The intersection must cover four fifths of each passage, including the boundary.
    if 5 * (end - start) < 4 * max(keyword_end - keyword_start, semantic_end - semantic_start):
        return False

    # The FTS row and its metadata can be read across a concurrent write.
    # Require matching stored text in the shared range before hiding either hit.
    keyword_text, semantic_text = keyword.excerpt_text, semantic.excerpt_text
    return (
        keyword_text is not None
        and semantic_text is not None
        and len(keyword_text) == keyword_end - keyword_start
        and len(semantic_text) == semantic_end - semantic_start
        and keyword_text[start - keyword_start:end - keyword_start]
        == semantic_text[start - semantic_start:end - semantic_start]
    )


def _should_prefer_overlapping_fts_hit(hits: list[RetrievalHit],
    *,
    dedupe_key: str,
    fts_hit: RetrievalHit,
    prefer_exact_matches: bool = False,
    closeness_threshold: float | None = None,
) -> bool:
    if not prefer_exact_matches:
        return False
    if not _hit_has_exact_match(fts_hit):
        return False
    existing = hits[_deduped_hit_index(hits, dedupe_key=dedupe_key)]
    if existing.source_strategy != _VECTOR_SOURCE_STRATEGY:
        return False
    if existing.doc_id != fts_hit.doc_id:
        return False
    delta = (
        closeness_threshold
        if closeness_threshold is not None
        else _HYBRID_EXACT_FTS_SCORE_CLOSE_DELTA
    )
    return round(existing.score - fts_hit.score, 6) <= round(delta, 6)


def _with_overlap_dedupe_provenance(
    *,
    retained: RetrievalHit,
    suppressed: RetrievalHit,
    dedupe_key: str,
    reason: str,
) -> RetrievalHit:
    provenance = dict(retained.provenance)
    retained_prov = retained.provenance
    retained_has_refs = any(
        _optional_ref_text(retained_prov.get(ref_key)) is not None
        for ref_key in _SOURCE_REF_KEYS
    )
    if not retained_has_refs:
        supp_prov = suppressed.provenance
        same_doc_identity = (
            _optional_text(retained.doc_id) is not None
            and retained.doc_id == suppressed.doc_id
        )
        # The suppressed hit's references are copied only when both hits
        # name the same document, no identity field present on both
        # disagrees, and at least one of them agrees.
        identity_pairs = [
            (_optional_text(retained_prov.get(key)), _optional_text(supp_prov.get(key)))
            for key in ("doc_fingerprint", "source_hash", "doc_identity_fingerprint")
        ]
        identity_pairs.append(
            (
                _optional_ref_text(retained_prov.get("doc_version")),
                _optional_ref_text(supp_prov.get("doc_version")),
            )
        )
        no_identity_conflict = all(
            ret is None or supp is None or ret == supp for ret, supp in identity_pairs
        )
        has_affirmative_identity_match = any(
            ret is not None and ret == supp for ret, supp in identity_pairs
        )

        affirmatively_proven = (
            same_doc_identity
            and no_identity_conflict
            and has_affirmative_identity_match
        )

        if affirmatively_proven:
            for ref_key in ("doc_version", "block_id", "anchor_id", "chunk_id"):
                supp_val = _optional_ref_text(supp_prov.get(ref_key))
                if supp_val is not None:
                    provenance[ref_key] = supp_val

            if retained.source_strategy == suppressed.source_strategy:
                for ref_key in ("model_run_id", "accepted_model_run_id"):
                    supp_val = _optional_ref_text(supp_prov.get(ref_key))
                    if supp_val is not None:
                        provenance[ref_key] = supp_val
    provenance["hybrid_dedupe_reason"] = reason
    provenance["hybrid_dedupe_key"] = dedupe_key
    if reason == "prefer_exact_fts_overlap":
        provenance["exact_term_preference"] = True
    # ``hybrid_dedupe_key`` keeps the bare excerpt ID, the form stored
    # provenance already carries.  Persist the document-qualified identity
    # separately so an audit record cannot confuse two documents that
    # carry the same excerpt ID.
    provenance["hybrid_dedupe_identity"] = (
        f"excerpt:{retained.doc_id}:{dedupe_key}"
        if retained.excerpt_id is not None
        else f"doc:{retained.doc_id}:{retained.source_strategy}"
    )
    provenance["hybrid_retained_strategy"] = retained.source_strategy
    provenance["hybrid_retained_score"] = retained.score
    provenance["hybrid_retained_source_rank"] = _source_rank_from_provenance(retained)
    provenance["hybrid_retained_source_evidence"] = _hybrid_overlap_source_evidence(retained)
    provenance["hybrid_suppressed_strategy"] = suppressed.source_strategy
    provenance["hybrid_suppressed_score"] = suppressed.score
    provenance["hybrid_suppressed_source_rank"] = _source_rank_from_provenance(suppressed)
    provenance["hybrid_suppressed_excerpt_id"] = suppressed.excerpt_id
    provenance["hybrid_suppressed_doc_id"] = suppressed.doc_id
    provenance["hybrid_suppressed_source_evidence"] = _hybrid_overlap_source_evidence(suppressed)
    return replace(retained, provenance=provenance)


def _interleave_ranked(first: list[RetrievalHit], second: list[RetrievalHit]) -> list[RetrievalHit]:
    """Merge two ranked lists so equal ranks sit together, ``first`` before ``second``."""
    merged: list[RetrievalHit] = []
    for index in range(max(len(first), len(second))):
        if index < len(first):
            merged.append(first[index])
        if index < len(second):
            merged.append(second[index])
    return merged


def _with_final_output_ranks(hits: list[RetrievalHit],
    *,
    prefer_exact_matches: bool = False,
) -> list[RetrievalHit]:
    """Align final ranks while retaining each strategy's pre-merge score and neighbor metadata."""

    section_groups: dict[tuple[str, str], list[str]] = {}
    page_groups: dict[tuple[str, int], list[str]] = {}
    located_hits = []
    for hit in hits:
        section_id = _hit_section_identity(hit)
        page_number = _hit_page_number(hit)
        located_hits.append((hit, section_id, page_number))
        if hit.excerpt_id is not None:
            if section_id is not None:
                section_groups.setdefault((hit.doc_id, section_id), []).append(hit.excerpt_id)
            if page_number is not None:
                page_groups.setdefault((hit.doc_id, page_number), []).append(hit.excerpt_id)

    ranked: list[RetrievalHit] = []
    for rank, (hit, section_id, page_number) in enumerate(located_hits, start=1):
        # ``score`` becomes the deterministic presentation score below.  Keep
        # the finite strategy score that produced this ordering in provenance
        # so hybrid results remain explainable after rank normalization.
        final_rank = FinalRankProvenance(
            rank=rank,
            source_strategy=hit.provenance.get("retrieval_source_strategy", hit.source_strategy),
            strategy_score=hit.score if math.isfinite(hit.score) else None,
            source_rank=_source_rank_from_provenance(hit),
            section_id=section_id,
            section_neighbors=(
                tuple(eid for eid in section_groups.get((hit.doc_id, section_id), []) if eid != hit.excerpt_id)
                if section_id is not None
                else ()
            ),
            page_number=page_number,
            page_neighbors=(
                tuple(eid for eid in page_groups.get((hit.doc_id, page_number), []) if eid != hit.excerpt_id)
                if page_number is not None
                else ()
            ),
            exact_match=prefer_exact_matches and _hit_has_exact_match(hit),
        )
        ranked.append(
            replace(
                hit,
                provenance=final_rank.apply_to(hit.provenance),
                score=_reciprocal_rank_score(rank),
            )
        )
    return ranked


def _with_run_provenance(
    hits: list[RetrievalHit],
    *,
    query: RetrievalQuery,
    query_fingerprint: str,
    retrieval_policy: dict[str, object],
    candidate_doc_count: int,
    candidate_evidence: CandidateEvidenceRef,
    retrieval_resolution: str,
    vector_strategy_status: str,
    fallback_reason: str | None,
    fts_match_query_fingerprint: str | None = None,
) -> list[RetrievalHit]:
    """Return copies of the hits whose provenance carries what this run adds.

    The run's contribution is one ``RunProvenance`` record, built once; each
    hit receives its own copy of its keys, followed by the hit's strategy
    under both of its names.
    """
    if not hits:
        return []
    run = RunProvenance.from_policy(
        query_scope=query.scope,
        query_intent=query.intent,
        query_date_range=query.constraints.date_range,
        query_fingerprint=query_fingerprint,
        candidate_doc_count=candidate_doc_count,
        candidate_evidence=candidate_evidence,
        retrieval_policy=retrieval_policy,
        retrieval_resolution=retrieval_resolution,
        vector_strategy_status=vector_strategy_status,
        fallback_reason=fallback_reason,
    )
    enriched: list[RetrievalHit] = []
    for hit in hits:
        provenance = dict(hit.provenance)
        source_strategy = provenance.get(
            "source_strategy",
            provenance.get("retrieval_source_strategy", hit.source_strategy),
        )
        provenance.update(run.to_dict())
        provenance.update(
            {
                "source_strategy": source_strategy,
                "retrieval_source_strategy": source_strategy,
            }
        )
        if source_strategy == _FTS_SOURCE_STRATEGY and fts_match_query_fingerprint is not None:
            provenance.setdefault("fts_match_query_fingerprint", fts_match_query_fingerprint)
        if source_strategy == _FTS_SOURCE_STRATEGY and hit.excerpt_id is not None:
            source_hash = provenance.get("source_hash")
            text_hash = _provenance_text_hash(provenance)
            span = _fp.canonicalize_span(provenance.get("span", hit.span))
            if isinstance(source_hash, str) and isinstance(text_hash, str) and isinstance(span, dict):
                provenance["excerpt_lookup_fingerprint"] = _fp.build_excerpt_lookup_fingerprint(
                    excerpt_id=hit.excerpt_id,
                    doc_id=hit.doc_id,
                    source_hash=source_hash,
                    span=span,
                    text_hash=text_hash,
                    source_strategy=_FTS_SOURCE_STRATEGY,
                    retrieval_backend=str(run.retrieval_backend),
                    retrieval_mode=str(run.retrieval_mode),
                    lookup_resolution="fts",
                )
        enriched.append(replace(hit, provenance=provenance))
    return enriched


def _strategy_run_summary(
    runs: list[StrategyRun],
    *,
    final_hits: list[RetrievalHit],
    lifecycle_suppression: dict[str, object],
    vector_strategy_status: str,
) -> dict[str, object]:
    """Return compact per-strategy provenance for FTS/vector merge decisions."""

    final_counts: dict[str, int] = {}
    final_doc_ids: dict[str, set[str]] = {}
    final_ranks: dict[str, list[int]] = {}
    for hit in final_hits:
        strategy_id = hit.source_strategy
        final_counts[strategy_id] = final_counts.get(strategy_id, 0) + 1
        final_doc_ids.setdefault(strategy_id, set()).add(hit.doc_id)
        hybrid_rank = hit.provenance.get("hybrid_rank", hit.provenance.get("rank"))
        if isinstance(hybrid_rank, int) and not isinstance(hybrid_rank, bool):
            final_ranks.setdefault(strategy_id, []).append(hybrid_rank)

    suppressed_counts: dict[str, int] = {}
    suppressed_doc_ids: dict[str, set[str]] = {}
    suppressed_docs = lifecycle_suppression.get("suppressed_docs", [])
    if isinstance(suppressed_docs, list):
        for item in suppressed_docs:
            if not isinstance(item, dict):
                continue
            strategy_id = item.get("strategy_id")
            doc_id = item.get("doc_id")
            if not isinstance(strategy_id, str) or not strategy_id:
                continue
            suppressed_counts[strategy_id] = suppressed_counts.get(strategy_id, 0) + 1
            if isinstance(doc_id, str) and doc_id:
                suppressed_doc_ids.setdefault(strategy_id, set()).add(doc_id)

    strategy_runs: list[dict[str, object]] = []
    for run in runs:
        strategy_id = run.strategy_id
        if strategy_id == _VECTOR_SOURCE_STRATEGY:
            status = vector_strategy_status
        elif run.hits:
            status = "completed"
        else:
            status = "completed_empty"
        strategy_runs.append(
            {
                "strategy_id": strategy_id,
                "status": status,
                "raw_hit_count": len(run.hits),
                "final_hit_count": final_counts.get(strategy_id, 0),
                "suppressed_hit_count": suppressed_counts.get(strategy_id, 0),
                "final_doc_ids": sorted(final_doc_ids.get(strategy_id, set())),
                "final_ranks": sorted(final_ranks.get(strategy_id, [])),
                "suppressed_doc_ids": sorted(suppressed_doc_ids.get(strategy_id, set())),
                "cache_used": run.cache_used,
            }
        )

    return {
        "mode": "retrieval_strategy_runs",
        "strategy_count": len(strategy_runs),
        "strategies": strategy_runs,
        "final_strategy_ids": sorted(final_counts),
        "suppressed_strategy_ids": sorted(suppressed_counts),
    }


def _hybrid_dedupe_summary(hits: list[RetrievalHit]) -> dict[str, object]:
    """Return compact provenance for hybrid overlap decisions."""

    decisions: list[dict[str, object]] = []
    for hit in hits:
        provenance = hit.provenance
        reason = provenance.get("hybrid_dedupe_reason")
        if not isinstance(reason, str) or not reason:
            continue
        decision = {
            "reason": reason,
            "dedupe_key": provenance.get("hybrid_dedupe_key"),
            "dedupe_identity": provenance.get("hybrid_dedupe_identity"),
            "retained_strategy": provenance.get("hybrid_retained_strategy", hit.source_strategy),
            "suppressed_strategy": provenance.get("hybrid_suppressed_strategy"),
            "retained_source_evidence": copy.deepcopy(
                provenance.get("hybrid_retained_source_evidence", {})
            ),
            "suppressed_source_evidence": copy.deepcopy(
                provenance.get("hybrid_suppressed_source_evidence", {})
            ),
            "retained_doc_id": hit.doc_id,
            "retained_excerpt_id": hit.excerpt_id,
            "retained_source_rank": provenance.get("hybrid_retained_source_rank"),
            "retained_score": provenance.get("hybrid_retained_score", hit.score),
            "suppressed_doc_id": provenance.get("hybrid_suppressed_doc_id"),
            "suppressed_excerpt_id": provenance.get("hybrid_suppressed_excerpt_id"),
            "suppressed_source_rank": provenance.get("hybrid_suppressed_source_rank"),
            "suppressed_score": provenance.get("hybrid_suppressed_score"),
            "final_rank": provenance.get("hybrid_rank", provenance.get("rank")),
        }
        decisions.append(decision)

    return {
        "mode": "hybrid_overlap_dedupe",
        "decision_count": len(decisions),
        "decisions": decisions,
        "retained_strategy_ids": sorted(
            {
                str(decision["retained_strategy"])
                for decision in decisions
                if isinstance(decision.get("retained_strategy"), str)
                and decision.get("retained_strategy")
            }
        ),
        "suppressed_strategy_ids": sorted(
            {
                str(decision["suppressed_strategy"])
                for decision in decisions
                if isinstance(decision.get("suppressed_strategy"), str)
                and decision.get("suppressed_strategy")
            }
        ),
    }


def _merge_hits(
    service: RetrievalService,
    runs: list[StrategyRun],
    *,
    max_results: int,
    prefer_exact_matches: bool = True,
) -> list[RetrievalHit]:
    """Merge retrieval hits from different search strategies (e.g. FTS and vector).

    This method normalizes hits into RetrievalHit objects and filters out non-retrievable or
    deleted content.  It ranks the hits that carry an excerpt id and those that do not as two
    separate lists (by score with the exact-match boost, then reading order and position),
    interleaves the lists by rank and deduplicates verified overlapping keyword and semantic
    passages. Other hits are deduplicated by their document and excerpt or strategy keys.
    It limits the ranked hits to max_results and aligns the output ranks and scores.
    """
    combined: list[RetrievalHit] = []
    # One fresh read for the lifecycle check of every hit: the candidate
    # filters ran on the retrieval's earlier view, and a document trashed
    # since must not be returned.
    fresh_meta = service._verified_doc_meta() if any(run.hits for run in runs) else {}
    for run in runs:
        if run.strategy_id not in _SUPPORTED_RESULT_SOURCE_STRATEGIES:
            raise ValueError(f"unsupported retrieval run strategy: {run.strategy_id}")
        for hit in run.hits:
            if not isinstance(hit, RetrievalHit):
                # Every strategy returns RetrievalHit objects; any other shape is
                # refused rather than translated or silently dropped.
                raise TypeError("retrieval hit must be a RetrievalHit")
            if hit.source_strategy not in _SUPPORTED_RESULT_SOURCE_STRATEGIES:
                raise ValueError(f"unsupported retrieval strategy: {hit.source_strategy}")
            if hit.source_strategy != run.strategy_id:
                raise ValueError(
                    "retrieval hit source_strategy must match its strategy run"
                )
            hit_provenance = hit.provenance
            provenance_source_strategy = hit_provenance.get(
                "source_strategy",
                hit_provenance.get("retrieval_source_strategy", hit.source_strategy),
            )
            if provenance_source_strategy not in _SUPPORTED_RESULT_SOURCE_STRATEGIES:
                raise ValueError(f"unsupported retrieval provenance strategy: {provenance_source_strategy}")
            if provenance_source_strategy != hit.source_strategy:
                raise ValueError(
                    "retrieval hit provenance strategy must match its source strategy"
                )
            provenance_retrieval_source_strategy = hit_provenance.get(
                "retrieval_source_strategy", hit.source_strategy
            )
            if provenance_retrieval_source_strategy != hit.source_strategy:
                raise ValueError(
                    "retrieval hit provenance strategy must match its source strategy"
                )
            raw_doc_id = hit.doc_id
            if not isinstance(raw_doc_id, str):
                raise ValueError("retrieval hit doc_id must be a string")
            doc_id = service._normalize_and_validate_doc_id(raw_doc_id)
            excerpt_id = hit.excerpt_id
            if excerpt_id is not None:
                excerpt_id = service._normalize_excerpt_id(excerpt_id)
            if not service._doc_meta_is_retrievable(fresh_meta.get(doc_id)):
                continue
            if not service._hit_matches_current_version(hit, fresh_meta[doc_id]):
                continue
            # Result provenance is the durable source identity used by
            # basket promotion.  Once this boundary accepts a hit, it must
            # agree with the normalized document and excerpt ids used by
            # ranking and hybrid deduplication, even when the strategy's
            # provenance omitted them or carried a padded or stale value.
            provenance = {
                **hit_provenance,
                **MergedHitIdentity(
                    doc_id=doc_id,
                    excerpt_id=excerpt_id,
                    source_strategy=hit.source_strategy,
                ).to_dict(),
            }
            combined.append(
                replace(
                    hit,
                    doc_id=doc_id,
                    excerpt_id=excerpt_id,
                    score=service._normalize_strategy_hit_score(hit.score),
                    provenance=provenance,
                )
            )
    with_excerpt = [hit for hit in combined if hit.excerpt_id is not None]
    without_excerpt = [hit for hit in combined if hit.excerpt_id is None]
    closeness_threshold = service.exact_score_close_threshold
    ranked_with_excerpt = sorted(
        with_excerpt,
        key=lambda h: service._ranking_sort_key(
            h,
            prefer_exact_matches=prefer_exact_matches,
            closeness_threshold=closeness_threshold,
        ),
    )
    ranked_without_excerpt = sorted(
        without_excerpt,
        key=lambda h: service._ranking_sort_key(
            h,
            prefer_exact_matches=prefer_exact_matches,
            closeness_threshold=closeness_threshold,
        ),
    )
    # Keyword scores are 1/rank and document-level semantic scores are an
    # adapter's similarity. Interleave the lists by rank to give both
    # strategies the same opportunity: their n-th hits sit beside each
    # other, the excerpt-bearing hit first. Appending every semantic
    # hit after every keyword hit let an ordinary multi-word query fill
    # max_results with keyword hits and drop the semantic ones.
    ordered = service._interleave_ranked(ranked_with_excerpt, ranked_without_excerpt)
    seen: set[str] = set()
    passage_indices: dict[tuple[str, str], list[int]] = {}
    out: list[RetrievalHit] = []
    for hit in ordered:
        version = _optional_ref_text(hit.provenance.get("doc_version"))
        if version != fresh_meta.get(hit.doc_id, {}).get("doc_version"):
            version = None
        if version is not None:
            other_strategy = _VECTOR_SOURCE_STRATEGY if hit.source_strategy == _FTS_SOURCE_STRATEGY else _FTS_SOURCE_STRATEGY
            duplicate_index = next(
                (
                    index for index in passage_indices.get((hit.doc_id, other_strategy), ())
                    if _is_same_version_passage_duplicate(out[index], hit, version)
                ),
                None,
            )
            if duplicate_index is not None:
                retained = out[duplicate_index]
                exact_keyword_tie = (
                    prefer_exact_matches
                    and retained.source_strategy == _FTS_SOURCE_STRATEGY
                    and service._hit_has_exact_match(retained)
                    and _source_rank_from_provenance(retained) == _source_rank_from_provenance(hit)
                )
                keyword_excerpt_id = retained.excerpt_id or hit.excerpt_id
                assert keyword_excerpt_id is not None
                out[duplicate_index] = service._with_overlap_dedupe_provenance(
                    retained=retained,
                    suppressed=hit,
                    dedupe_key=keyword_excerpt_id,
                    reason="prefer_exact_fts_overlap" if exact_keyword_tie else "retain_ranked_hybrid_overlap",
                )
                continue
        # Excerpt IDs are unique only within a document: two documents
        # can carry the same excerpt ID.  Do not let that collision hide a
        # separately retrievable source or merge its provenance into the
        # wrong document's basket-promotion record.
        dedupe_key = _hit_dedupe_key(hit)
        if dedupe_key in seen:
            deduped_index = service._deduped_hit_index(out, dedupe_key=dedupe_key)
            if (
                hit.excerpt_id is not None
                and hit.source_strategy == _FTS_SOURCE_STRATEGY
                and out
                and service._should_prefer_overlapping_fts_hit(
                    out,
                    dedupe_key=dedupe_key,
                    fts_hit=hit,
                    prefer_exact_matches=prefer_exact_matches,
                    closeness_threshold=closeness_threshold,
                )
            ):
                out[deduped_index] = service._with_overlap_dedupe_provenance(
                    retained=hit,
                    suppressed=out[deduped_index],
                    dedupe_key=hit.excerpt_id,
                    reason="prefer_exact_fts_overlap",
                )
            elif out[deduped_index].source_strategy != hit.source_strategy:
                is_exact_overlap_pref = (
                    prefer_exact_matches
                    and out[deduped_index].source_strategy == _FTS_SOURCE_STRATEGY
                    and hit.source_strategy == _VECTOR_SOURCE_STRATEGY
                    and service._hit_has_exact_match(out[deduped_index])
                    and hit.score > out[deduped_index].score
                    and round(hit.score - out[deduped_index].score, 6) <= round(closeness_threshold, 6)
                )
                overlap_reason = (
                    "prefer_exact_fts_overlap"
                    if is_exact_overlap_pref
                    else "retain_ranked_hybrid_overlap"
                )
                out[deduped_index] = service._with_overlap_dedupe_provenance(
                    retained=out[deduped_index],
                    suppressed=hit,
                    dedupe_key=hit.excerpt_id,
                    reason=overlap_reason,
                )
            continue
        seen.add(dedupe_key)
        if version is not None:
            passage_indices.setdefault((hit.doc_id, hit.source_strategy), []).append(len(out))
        out.append(hit)
    return service._with_final_output_ranks(
        out[:max(0, max_results)], prefer_exact_matches=prefer_exact_matches
    )
