"""Serialized views of a retrieval result: the downstream payload and its bundles.

The product reads a ``RetrievalResult``'s fields (hits, diagnostics, audit
reference, query, result fingerprint) and its basket promotion items; the
promotion check that decides those items stays with the result in
``retrieval.service``.  Everything here builds a dict view of a result for
callers that want one: the downstream payload, the citation, source,
provenance, doc, excerpt, context and basket promotion bundles, the rejected
promotion items, and the dict form of each hit.

Each function takes the result (or hit) it serializes.  The result and hit
classes keep their methods (``RetrievalResult.citation_bundle`` and the rest,
``RetrievalHit.as_dict``) as one-line calls into this module, so callers and
tests that use the methods are unchanged.  A bundle that nests another bundle
reaches it through the result's method, as it always has, so one promotion
memo covers the outermost call and a patched method is still the one used.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Iterator
from typing import cast

from exegesis_engine.retrieval import fingerprints as _fp
from exegesis_engine.retrieval.constants import (
    basket_item_id_for_excerpt as _basket_item_id_for_excerpt,
)
from exegesis_engine.retrieval.payload import (
    RETRIEVAL_DEMO_PATH_STEPS,
    _accepted_model_run_links_from_basket_items,
    _basket_promotion_links_from_items,
    _basket_promotion_provenance_from_snapshot,
    _build_retrieval_downstream_payload,
    _context_bundle_from_parts,
)
from exegesis_engine.retrieval.payload_rebuild import (
    _compact_nested_manifest,
    _compact_source_bundle_citations,
    _project_nested_bundle_candidate_evidence,
    _project_provenance_candidate_evidence,
)
from exegesis_engine.retrieval.provenance_records import (
    CandidateEvidenceRef,
    CitationClaims,
    DocumentFingerprintClaims,
    ExcerptFingerprintClaims,
    DOC_HIT_PROMOTED_FIELDS as _DOC_HIT_PROMOTED_FIELDS,
    HIT_PROMOTED_FIELDS as _HIT_PROMOTED_FIELDS,
    promoted_provenance_fields as _promoted_provenance_fields,
)
from exegesis_engine.retrieval.service import (
    _FTS_RESULT_BASKET_PROMOTION_SOURCE,
    RetrievalDocHit,
    RetrievalHit,
    RetrievalResult,
    RetrievalService,
    _basket_item_add_kwargs_from_promotion_items,
    _basket_item_ids_from_items,
    _date_range_list,
    _hit_fingerprint_lists,
    _optional_text,
    _present_text_values,
    _provenance_text_hash,
    _shares_promotion_memo,
    _source_type_from_provenance,
)
from exegesis_engine.retrieval.source_backing import _LiveSourceBackingV1

# Warnings that report why the local embeddings were unavailable describe the
# local installation (extension, model cache, manifest) rather than the
# retrieval, so payloads built from a result leave them out.  The two strategy
# failure warnings ("embeddings availability check failed: <type>" and
# "embeddings query failed: <type>") carry an exception type only, and the
# same failure text is recorded as fallback_reason, so they are kept.
_PAYLOAD_OMITTED_WARNING_PREFIXES = ("embeddings unavailable:",)


def _payload_warnings(warnings: Iterable[object]) -> list[object]:
    """Return the result warnings that payloads built from a result carry."""
    return [w for w in warnings if not str(w).startswith(_PAYLOAD_OMITTED_WARNING_PREFIXES)]


def _basket_item_fingerprints_from_items(items: list[dict[str, object]]) -> list[str]:
    return _present_text_values(item.get("basket_item_fingerprint") for item in items)


def _same_promotion_input(snapshot: object, current: object) -> bool:
    """Compare ordered claims without coercing values accepted by Python equality."""

    if type(snapshot) is not type(current):
        return False
    if type(snapshot) is dict and type(current) is dict:
        return len(snapshot) == len(current) and all(
            type(saved_key) is str and type(key) is str
            and saved_key == key and _same_promotion_input(saved_value, value)
            for (saved_key, saved_value), (key, value) in zip(snapshot.items(), current.items(), strict=True)
        )
    if (type(snapshot) is list or type(snapshot) is tuple) and isinstance(current, (list, tuple)):
        return len(snapshot) == len(current) and all(
            _same_promotion_input(saved_value, value)
            for saved_value, value in zip(snapshot, current, strict=True)
        )
    if type(snapshot) is float and type(current) is float:
        return snapshot.hex() == current.hex()
    return type(snapshot) in (str, int, bool, type(None)) and snapshot == current


def _bundle_basket_item_add_kwargs(
    result: RetrievalResult, items: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Share verified Add arguments for matching copies of one promotion snapshot."""

    memo = result._promotion_memo()
    if memo is None or not _same_promotion_input(memo.get("basket_promotion_items"), items):
        return _basket_item_add_kwargs_from_promotion_items(items)
    return result._memoized_items(
        "basket_item_add_kwargs",
        lambda: _basket_item_add_kwargs_from_promotion_items(items),
    )


def _promotion_item_fingerprints_from_items(items: list[dict[str, object]]) -> list[str]:
    return _present_text_values(item.get("promotion_item_fingerprint") for item in items)


def _basket_promotion_rejection_fingerprints_from_items(items: list[dict[str, object]]) -> list[str]:
    return _present_text_values(item.get("basket_promotion_rejection_fingerprint") for item in items)


def _basket_promotion_rejection_reason_counts_from_items(items: list[dict[str, object]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        reason = _optional_text(item.get("basket_promotion_rejection_reason"))
        if reason is not None:
            counts[reason] = counts.get(reason, 0) + 1
    return counts


def _unique_text_values(values: Iterator[object]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = _optional_text(value)
        if text is None or text in seen:
            continue
        seen.add(text)
        normalized.append(text)
    return normalized



def hit_payload(hit: RetrievalHit) -> dict[str, object]:
    payload = {
        "doc_id": hit.doc_id,
        "excerpt_id": hit.excerpt_id,
        "excerpt_text": hit.excerpt_text,
        "snippet": hit.excerpt_text,
        "span": copy.deepcopy(hit.span),
        "title_hint": hit.title_hint,
        "score": hit.score,
        "source_strategy": hit.source_strategy,
        "retrieval_source_strategy": hit.source_strategy,
        "rationale": hit.rationale,
        "node_path": copy.deepcopy(hit.node_path),
        "provenance": copy.deepcopy(hit.provenance),
    }
    basket_item_id = _basket_item_id_for_excerpt(
        source_strategy=hit.source_strategy,
        excerpt_id=hit.excerpt_id,
    )
    if basket_item_id is not None:
        payload["basket_item_id"] = basket_item_id
        payload["basket_item_ids"] = [basket_item_id]
        provenance = payload.get("provenance")
        if isinstance(provenance, dict):
            provenance["basket_item_id"] = basket_item_id
            provenance["basket_item_ids"] = [basket_item_id]
    payload.update(_promoted_provenance_fields(hit.provenance, _HIT_PROMOTED_FIELDS))
    return payload


def doc_hit_payload(doc_hit: RetrievalDocHit) -> dict[str, object]:
    payload = {
        "doc_id": doc_hit.doc_id,
        "title_hint": doc_hit.title_hint,
        "source_hash": doc_hit.source_hash,
        "top_excerpt_id": doc_hit.top_excerpt_id,
        "top_score": doc_hit.top_score,
        "source_strategy": doc_hit.source_strategy,
        "retrieval_source_strategy": doc_hit.source_strategy,
        "excerpt_count": doc_hit.excerpt_count,
        "provenance": copy.deepcopy(doc_hit.provenance),
    }
    payload.update(_promoted_provenance_fields(doc_hit.provenance, _DOC_HIT_PROMOTED_FIELDS))
    return payload


@_shares_promotion_memo
def to_downstream_payload(result: RetrievalResult) -> dict[str, object]:
    """Return the stable retrieval contract for drafting/patching/research.

    The payload keeps the canonical query, policy, doc hits, excerpt hits,
    manifest, and evidence in one deterministic structure so downstream
    engine flows do not have to reassemble or reinterpret retrieval state.
    """
    query = _query_snapshot(result)
    retrieval_policy = _retrieval_policy_snapshot(result)
    citation_bundle_snapshot = _citation_for_nested_views(result)
    retrieval_doc_bundle = result.retrieval_doc_bundle()
    retrieval_excerpt_bundle = result.retrieval_excerpt_bundle()
    citation_status = dict(citation_bundle_snapshot["citation_status"])
    retrieval_summary = _retrieval_summary_snapshot(
        result,
        retrieval_policy=retrieval_policy,
        citation_status=citation_status,
    )
    retrieval_provenance = _retrieval_provenance_snapshot(
        result,
        citation_bundle=citation_bundle_snapshot,
        citation_status=citation_status,
        retrieval_policy=retrieval_policy,
    )
    retrieval_basket_promotion_bundle = result.retrieval_basket_promotion_bundle()
    # The downstream builder publishes separate copies of these two views.
    doc_hits = [doc_hit.as_dict() for doc_hit in result.doc_hits]
    excerpt_hits = _excerpt_hit_snapshots(result)
    retrieval_source_bundle = _retrieval_source_bundle_snapshot(
        result,
        query=query,
        retrieval_policy=retrieval_policy,
        citation_bundle=citation_bundle_snapshot,
        citation_status=citation_status,
        retrieval_summary=retrieval_summary,
        retrieval_provenance=retrieval_provenance,
        retrieval_doc_bundle=retrieval_doc_bundle,
        retrieval_excerpt_bundle=retrieval_excerpt_bundle,
        retrieval_basket_promotion_bundle=retrieval_basket_promotion_bundle,
        doc_hits=doc_hits,
        excerpt_hits=excerpt_hits,
    )
    basket_promotion_items = result.basket_promotion_items()
    return _build_retrieval_downstream_payload(
        query=query,
        policy=retrieval_policy,
        audit_ref=result.audit_ref,
        result_fingerprint=result.result_fingerprint,
        retrieval_backend=result.diagnostics["retrieval_backend"],
        retrieval_mode=result.diagnostics["retrieval_mode"],
        citation_status=citation_status,
        retrieval_citation_bundle=citation_bundle_snapshot,
        retrieval_doc_bundle=retrieval_doc_bundle,
        retrieval_excerpt_bundle=retrieval_excerpt_bundle,
        retrieval_summary=retrieval_summary,
        doc_hits=doc_hits,
        excerpt_hits=excerpt_hits,
        retrieval_diagnostics={
            **result.diagnostics,
            "warnings": _payload_warnings(result.diagnostics.get("warnings", [])),
        },
        retrieval_manifest=dict(result.diagnostics["retrieval_manifest"]),
        retrieval_evidence=dict(result.evidence),
        retrieval_provenance=retrieval_provenance,
        retrieval_basket_promotion_bundle=retrieval_basket_promotion_bundle,
        retrieval_source_bundle=retrieval_source_bundle,
        basket_promotion_items=basket_promotion_items,
    )


@_shares_promotion_memo
def citation_bundle(result: RetrievalResult, *, strict: bool = True) -> dict[str, object]:
    """Return deterministic doc/excerpt citations and query context for downstream flows."""
    active_strategy_ids = list(result.diagnostics["active_strategy_ids"])
    deferred_strategy_ids = list(result.diagnostics["deferred_strategy_ids"])
    documents, excerpts = result._checked_citations(strict=strict)
    citation_status = result._citation_status_snapshot()
    basket_promotion_items = result.basket_promotion_items()
    basket_promotion_count = len(basket_promotion_items)
    basket_item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_item_fingerprints = _promotion_item_fingerprints_from_items(basket_promotion_items)
    query_date_range = _date_range_list(result.query.constraints.date_range)
    diagnostics = result.diagnostics
    candidate_resolution = diagnostics.get("candidate_resolution")
    candidate_fields: dict[str, object] = {
        "candidate_resolution": copy.deepcopy(candidate_resolution) if isinstance(candidate_resolution, dict) else None
    }
    if "candidate_evidence_schema_version" in diagnostics:
        candidate_fields.update({key: diagnostics[key] for key in CandidateEvidenceRef.FIELDS})
    else:
        shortlist = diagnostics.get("fts_shortlist_doc_ids", [])
        candidate_fields.update({
            "fts_shortlist_doc_ids": copy.deepcopy(list(shortlist)) if isinstance(shortlist, (list, tuple)) else [],
            "lifecycle_filter": copy.deepcopy(diagnostics.get("lifecycle_filter")),
            "lifecycle_excluded_doc_ids": list(diagnostics.get("lifecycle_excluded_doc_ids", [])),
        })
    return {
        "query_fingerprint": result.diagnostics["query_fingerprint"],
        "fts_match_query_fingerprint": result.diagnostics["fts_match_query_fingerprint"],
        "result_fingerprint": result.result_fingerprint,
        "query_scope": result.query.scope,
        "query_intent": result.query.intent,
        "query_constraints": RetrievalService._query_constraints_snapshot(result.query),
        "query_date_range": query_date_range,
        "candidate_doc_count": result.diagnostics.get("candidate_doc_count"),
        **candidate_fields,
        "lifecycle_excluded_doc_count": result.diagnostics.get("lifecycle_excluded_doc_count"),
        "retrieval_backend": result.diagnostics["retrieval_backend"],
        "retrieval_mode": result.diagnostics["retrieval_mode"],
        "retrieval_policy": copy.deepcopy(result.diagnostics["retrieval_policy"]),
        "active_strategy_ids": active_strategy_ids,
        "deferred_strategy_ids": deferred_strategy_ids,
        "strategy_run_summary": copy.deepcopy(result.diagnostics.get("strategy_run_summary")),
        "citation_status": citation_status,
        "retrieval_evidence_fingerprint": result.evidence.get("retrieval_evidence_fingerprint"),
        "doc_count": len(result.doc_hits),
        "excerpt_count": len(result.hits),
        "basket_promotion_items": copy.deepcopy(basket_promotion_items),
        "basket_promotion_count": basket_promotion_count,
        "basket_promotion_ready": basket_promotion_count > 0,
        "basket_item_ids": _basket_item_ids_from_items(basket_promotion_items),
        "basket_item_fingerprints": basket_item_fingerprints,
        "basket_promotion_item_fingerprints": basket_promotion_item_fingerprints,
        "doc_hits_fingerprint": result.diagnostics["doc_hits_fingerprint"],
        "excerpt_hits_fingerprint": result.diagnostics["excerpt_hits_fingerprint"],
        "doc_citations": _doc_citation_snapshots(result, documents),
        "excerpt_citations": _excerpt_citation_snapshots(result, excerpts),
    }


def _citation_for_nested_views(result: RetrievalResult) -> dict[str, object]:
    """A refused citation does not suppress independently eligible Basket offers."""
    return citation_bundle(result, strict=False)


@_shares_promotion_memo
def source_bundle(result: RetrievalResult) -> dict[str, object]:
    """Return the deterministic retrieval source snapshot for downstream engine flows."""

    return _retrieval_source_bundle_snapshot(result).verify(
        audit_ref=result.audit_ref,
        result_fingerprint=result.result_fingerprint,
        diagnostics=result.diagnostics,
    ).detailed()


def compact_source_bundle(result: RetrievalResult, *, format_version: int) -> dict[str, object]:
    return _retrieval_source_bundle_snapshot(result).compact(
        audit_ref=result.audit_ref,
        result_fingerprint=result.result_fingerprint,
        diagnostics=result.diagnostics,
        format_version=format_version,
    )


@_shares_promotion_memo
def retrieval_provenance_bundle(result: RetrievalResult) -> dict[str, object]:
    """Return detailed provenance with the same checked citation rows as the downstream payload."""

    documents, excerpts = result._checked_citations()
    citation_rows = {
        "doc_count": len(result.doc_hits),
        "excerpt_count": len(result.hits),
        "doc_citations": _doc_citation_snapshots(result, documents),
        "excerpt_citations": _excerpt_citation_snapshots(result, excerpts),
    }
    return copy.deepcopy(
        _retrieval_provenance_snapshot(
            result,
            citation_bundle=citation_rows,
            citation_status=result._citation_status_snapshot(),
            retrieval_policy=_retrieval_policy_snapshot(result),
        )
    )


@_shares_promotion_memo
def retrieval_doc_bundle(result: RetrievalResult) -> dict[str, object]:
    """Return the deterministic doc-focused snapshot for downstream engine flows."""

    bundle_context = _retrieval_bundle_context_snapshot(result)
    return {
        **bundle_context,
        "doc_count": len(result.doc_hits),
        "doc_hits": [doc_hit.as_dict() for doc_hit in result.doc_hits],
        "doc_citations": copy.deepcopy(
            cast(dict[str, object], bundle_context["retrieval_citation_bundle"])["doc_citations"]
        ),
    }


@_shares_promotion_memo
def retrieval_excerpt_bundle(result: RetrievalResult) -> dict[str, object]:
    """Return the deterministic excerpt-focused snapshot for downstream engine flows."""

    bundle_context = _retrieval_bundle_context_snapshot(result)
    basket_promotion_items = result.basket_promotion_items()
    basket_promotion_rejection_items = result.basket_promotion_rejection_items()
    basket_promotion_rejection_reasons = _unique_text_values(
        item.get("basket_promotion_rejection_reason")
        for item in basket_promotion_rejection_items
    )
    basket_promotion_count = len(basket_promotion_items)
    basket_item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_item_fingerprints = _promotion_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_rejection_fingerprints = _basket_promotion_rejection_fingerprints_from_items(
        basket_promotion_rejection_items
    )
    basket_promotion_rejection_reason_counts = (
        _basket_promotion_rejection_reason_counts_from_items(basket_promotion_rejection_items)
    )
    return {
        **bundle_context,
        "doc_count": len(result.doc_hits),
        "excerpt_count": len(result.hits),
        "excerpt_hits": _excerpt_hit_snapshots(result),
        "excerpt_citations": copy.deepcopy(
            cast(dict[str, object], bundle_context["retrieval_citation_bundle"])["excerpt_citations"]
        ),
        "basket_promotion_items": copy.deepcopy(basket_promotion_items),
        "basket_promotion_rejection_items": copy.deepcopy(basket_promotion_rejection_items),
        "basket_promotion_rejection_count": len(basket_promotion_rejection_items),
        "basket_promotion_rejection_reasons": basket_promotion_rejection_reasons,
        "basket_promotion_rejection_reason_counts": basket_promotion_rejection_reason_counts,
        "basket_promotion_count": basket_promotion_count,
        "basket_promotion_ready": basket_promotion_count > 0,
        "basket_item_ids": _basket_item_ids_from_items(basket_promotion_items),
        "basket_item_fingerprints": basket_item_fingerprints,
        "basket_promotion_item_fingerprints": basket_promotion_item_fingerprints,
        "basket_promotion_rejection_fingerprints": basket_promotion_rejection_fingerprints,
    }


@_shares_promotion_memo
def retrieval_context_bundle(result: RetrievalResult) -> dict[str, object]:
    """Return the canonical retrieval context for drafting, patching, and research flows."""

    # The fresh downstream tree can be published directly; sibling views still need copies.
    downstream_payload = result.to_downstream_payload()
    basket_promotion_items = result.basket_promotion_items()
    basket_promotion_rejection_items = result.basket_promotion_rejection_items()
    basket_promotion_count = len(basket_promotion_items)
    basket_item_ids = _basket_item_ids_from_items(basket_promotion_items)
    basket_item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_bundle = downstream_payload["retrieval_basket_promotion_bundle"]
    basket_promotion_provenance = _basket_promotion_provenance_from_snapshot(
        downstream_payload,
        basket_promotion_bundle=basket_promotion_bundle,
        basket_promotion_items=basket_promotion_items,
        basket_promotion_rejection_items=basket_promotion_rejection_items,
        basket_promotion_count=basket_promotion_count,
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
        source_bundle_fingerprint=downstream_payload.get("source_bundle_fingerprint"),
    )
    return _context_bundle_from_parts(
        audit_ref=result.audit_ref,
        result_fingerprint=result.result_fingerprint,
        query_fingerprint=downstream_payload.get("query_fingerprint"),
        fts_match_query_fingerprint=downstream_payload.get("fts_match_query_fingerprint"),
        query=copy.deepcopy(downstream_payload["query"]),
        retrieval_policy=copy.deepcopy(downstream_payload["retrieval_policy"]),
        retrieval_manifest=copy.deepcopy(downstream_payload["retrieval_manifest"]),
        retrieval_summary=copy.deepcopy(downstream_payload["retrieval_summary"]),
        citation_status=copy.deepcopy(downstream_payload["citation_status"]),
        downstream_payload=downstream_payload,
        citation_bundle=copy.deepcopy(downstream_payload["retrieval_citation_bundle"]),
        doc_bundle=copy.deepcopy(downstream_payload["retrieval_doc_bundle"]),
        excerpt_bundle=copy.deepcopy(downstream_payload["retrieval_excerpt_bundle"]),
        provenance=copy.deepcopy(downstream_payload["retrieval_provenance"]),
        basket_promotion_bundle=copy.deepcopy(basket_promotion_bundle),
        source_bundle=copy.deepcopy(downstream_payload["retrieval_source_bundle"]),
        evidence=copy.deepcopy(downstream_payload["retrieval_evidence"]),
        basket_promotion_provenance=basket_promotion_provenance,
        basket_promotion_items=copy.deepcopy(basket_promotion_items),
        basket_item_add_kwargs=_bundle_basket_item_add_kwargs(result, basket_promotion_items),
        basket_promotion_rejection_items=copy.deepcopy(basket_promotion_rejection_items),
        basket_promotion_count=basket_promotion_count,
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
    )


@_shares_promotion_memo
def retrieval_basket_promotion_bundle(result: RetrievalResult) -> dict[str, object]:
    """Return deterministic FTS evidence ready for context-basket promotion.

    This bundle provides retrieval-side evidence and linkage for basket promotion
    without claiming closure. Accepted-model-run linkage remains to be established
    by the feat-engine-runs workflow.
    """

    bundle_context = _retrieval_bundle_context_snapshot(result)
    basket_promotion_items = result.basket_promotion_items()
    basket_promotion_rejection_items = result.basket_promotion_rejection_items()
    basket_promotion_rejection_reasons = _unique_text_values(
        item.get("basket_promotion_rejection_reason")
        for item in basket_promotion_rejection_items
    )
    basket_promotion_count = len(basket_promotion_items)
    basket_item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_links = _basket_promotion_links_from_items(basket_promotion_items)
    accepted_model_run_links = _accepted_model_run_links_from_basket_items(
        basket_promotion_items
    )
    promotion_item_fingerprints = _promotion_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_rejection_fingerprints = _basket_promotion_rejection_fingerprints_from_items(
        basket_promotion_rejection_items
    )
    basket_promotion_rejection_reason_counts = (
        _basket_promotion_rejection_reason_counts_from_items(basket_promotion_rejection_items)
    )
    promotion_bundle_fingerprint = _fp.stable_fingerprint(
        {
            "promotion_target": "context_basket",
            "result_fingerprint": result.result_fingerprint,
            "query_fingerprint": bundle_context["query_fingerprint"],
            "retrieval_evidence_fingerprint": bundle_context["retrieval_evidence_fingerprint"],
            "promotion_item_fingerprints": promotion_item_fingerprints,
            "basket_promotion_item_fingerprints": promotion_item_fingerprints,
            "basket_promotion_links": basket_promotion_links,
            "accepted_model_run_links": accepted_model_run_links,
            "basket_promotion_rejection_fingerprints": basket_promotion_rejection_fingerprints,
            "basket_promotion_rejection_reasons": basket_promotion_rejection_reasons,
            "basket_promotion_rejection_reason_counts": basket_promotion_rejection_reason_counts,
        }
    )
    return {
        **bundle_context,
        "promotion_target": "context_basket",
        "basket_promotion_source": _FTS_RESULT_BASKET_PROMOTION_SOURCE,
        "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
        "promotion_item_count": basket_promotion_count,
        "promotion_items": basket_promotion_items,
        "basket_promotion_items": copy.deepcopy(basket_promotion_items),
        "basket_promotion_links": basket_promotion_links,
        "accepted_model_run_links": accepted_model_run_links,
        "accepted_model_run_link_count": len(accepted_model_run_links),
        "basket_item_add_kwargs": _bundle_basket_item_add_kwargs(result, basket_promotion_items),
        "basket_promotion_rejection_items": copy.deepcopy(basket_promotion_rejection_items),
        "basket_promotion_rejection_count": len(basket_promotion_rejection_items),
        "basket_promotion_rejection_reasons": basket_promotion_rejection_reasons,
        "basket_promotion_rejection_reason_counts": basket_promotion_rejection_reason_counts,
        "basket_promotion_count": basket_promotion_count,
        "basket_promotion_ready": basket_promotion_count > 0,
        "basket_item_ids": _basket_item_ids_from_items(basket_promotion_items),
        "basket_item_fingerprints": basket_item_fingerprints,
        "promotion_item_fingerprints": promotion_item_fingerprints,
        "basket_promotion_item_fingerprints": list(promotion_item_fingerprints),
        "basket_promotion_rejection_fingerprints": basket_promotion_rejection_fingerprints,
        "promotion_bundle_fingerprint": promotion_bundle_fingerprint,
    }


def build_basket_promotion_rejection_items(result: RetrievalResult) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    doc_provenance_by_id = {
        doc_hit.doc_id: doc_hit.provenance
        for doc_hit in result.doc_hits
    }
    for hit in result.hits:
        if hit.excerpt_id is None:
            continue
        reason = result._memoized_rejection_reason(hit)
        if reason is None:
            continue
        doc_provenance = doc_provenance_by_id.get(hit.doc_id)
        expected_doc_source_record = None
        if doc_provenance is not None:
            expected_doc_source_record = RetrievalService._doc_source_record_for_hit(
                hit,
                doc_provenance=doc_provenance,
            )
        item = {
            "doc_id": hit.doc_id,
            "excerpt_id": hit.excerpt_id,
            "title_hint": hit.title_hint,
            "source_strategy": hit.source_strategy,
            "retrieval_source_strategy": hit.provenance.get(
                "retrieval_source_strategy",
                hit.source_strategy,
            ),
            "basket_item_id": _basket_item_id_for_excerpt(
                source_strategy=hit.source_strategy,
                excerpt_id=hit.excerpt_id,
            ),
            "score": hit.score,
            "rejection_reason": reason,
            "basket_promotion_rejection_reason": reason,
            "basket_promotion_source": _FTS_RESULT_BASKET_PROMOTION_SOURCE,
            "source_hash": hit.provenance.get("source_hash"),
            "doc_type": hit.provenance.get("doc_type"),
            "source_type": _source_type_from_provenance(hit.provenance),
            "doc_fingerprint": hit.provenance.get("doc_fingerprint"),
            "doc_identity_fingerprint": hit.provenance.get("doc_identity_fingerprint"),
            "doc_source_record": copy.deepcopy(hit.provenance.get("doc_source_record")),
            "doc_source_record_fingerprint": hit.provenance.get(
                "doc_source_record_fingerprint"
            ),
            "span": copy.deepcopy(hit.provenance.get("span")),
            "excerpt_text_hash": hit.provenance.get("excerpt_text_hash")
            or hit.provenance.get("hash"),
            "snippet_text_hash": hit.provenance.get("snippet_text_hash"),
            "excerpt_fingerprint": hit.provenance.get("excerpt_fingerprint"),
            "excerpt_lookup_fingerprint": hit.provenance.get("excerpt_lookup_fingerprint"),
            "retrieval_backend": hit.provenance.get("retrieval_backend"),
            "retrieval_mode": hit.provenance.get("retrieval_mode"),
            "rank": hit.provenance.get("rank"),
            "fts_rank": hit.provenance.get("fts_rank"),
            "matched_terms": copy.deepcopy(hit.provenance.get("matched_terms")),
            "match_count": hit.provenance.get("match_count"),
            "query_fingerprint": hit.provenance.get("query_fingerprint"),
            "fts_match_query_fingerprint": hit.provenance.get("fts_match_query_fingerprint"),
            "expected_query_fingerprint": result.diagnostics.get("query_fingerprint"),
            "expected_fts_match_query_fingerprint": result.diagnostics.get(
                "fts_match_query_fingerprint"
            ),
            "result_fingerprint": result.result_fingerprint,
            "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
        }
        if expected_doc_source_record is not None:
            item["expected_doc_source_record"] = copy.deepcopy(expected_doc_source_record)
            item["expected_doc_source_record_fingerprint"] = expected_doc_source_record[
                "doc_source_record_fingerprint"
            ]
            doc_source_mismatch_fields = _doc_source_record_mismatch_fields(
                hit.provenance,
                expected_doc_source_record=expected_doc_source_record,
            )
            if doc_source_mismatch_fields:
                item["doc_source_mismatch_fields"] = doc_source_mismatch_fields
            if doc_provenance is not None:
                doc_hit_source_mismatch_fields = _doc_source_record_mismatch_fields(
                    doc_provenance,
                    expected_doc_source_record=expected_doc_source_record,
                )
                if doc_hit_source_mismatch_fields:
                    item["doc_hit_source_mismatch_fields"] = doc_hit_source_mismatch_fields
        expected_matched_terms = list(
            _fp.matched_query_terms(
                _fp.query_terms(result.query.query_text),
                hit.excerpt_text,
            )
        )
        item["expected_matched_terms"] = expected_matched_terms
        item["expected_match_count"] = len(expected_matched_terms)
        match_mismatch_fields = _match_mismatch_fields(
            item,
            expected_matched_terms=expected_matched_terms,
        )
        if match_mismatch_fields:
            item["match_mismatch_fields"] = match_mismatch_fields
        query_mismatch_fields = _fp.fingerprint_mismatch_fields(item, _QUERY_FINGERPRINT_FIELDS)
        if query_mismatch_fields:
            item["query_mismatch_fields"] = query_mismatch_fields
        items.append(_fp.fingerprint_promotion_rejection(item))
    return items


def _match_mismatch_fields(
    item: dict[str, object],
    *,
    expected_matched_terms: list[str],
) -> list[str]:
    mismatch_fields: list[str] = []
    matched_terms = item.get("matched_terms")
    if matched_terms != expected_matched_terms:
        mismatch_fields.append("matched_terms")
    match_count = item.get("match_count")
    if match_count != len(expected_matched_terms):
        mismatch_fields.append("match_count")
    return mismatch_fields


# The query fingerprints a rejected promotion item reports against the run's.
_QUERY_FINGERPRINT_FIELDS = ("query_fingerprint", "fts_match_query_fingerprint")


def _doc_source_record_mismatch_fields(
    source_snapshot: dict[str, object],
    *,
    expected_doc_source_record: dict[str, object],
) -> list[str]:
    mismatch_fields: list[str] = []
    embedded_record = source_snapshot.get("doc_source_record")
    if not isinstance(embedded_record, dict):
        mismatch_fields.append("doc_source_record")
    else:
        record_keys = sorted(set(embedded_record) | set(expected_doc_source_record))
        for key in record_keys:
            if embedded_record.get(key) != expected_doc_source_record.get(key):
                mismatch_fields.append(f"doc_source_record.{key}")
    record_fingerprint = source_snapshot.get("doc_source_record_fingerprint")
    expected_fingerprint = expected_doc_source_record.get("doc_source_record_fingerprint")
    if record_fingerprint != expected_fingerprint:
        mismatch_fields.append("doc_source_record_fingerprint")
    return mismatch_fields


@_shares_promotion_memo
def _excerpt_hit_snapshots(result: RetrievalResult) -> list[dict[str, object]]:
    basket_items_by_excerpt_id = {
        str(item["excerpt_id"]): item
        for item in result.basket_promotion_items()
        if isinstance(item.get("excerpt_id"), str)
    }
    rejection_items_by_excerpt_id = {
        str(item["excerpt_id"]): item
        for item in result.basket_promotion_rejection_items()
        if isinstance(item.get("excerpt_id"), str)
    }
    snapshots: list[dict[str, object]] = []
    for hit in result.hits:
        snapshot = hit.as_dict()
        if hit.excerpt_id is not None:
            basket_item = basket_items_by_excerpt_id.get(hit.excerpt_id)
            if basket_item is not None and isinstance(basket_item.get("basket_item_fingerprint"), str):
                basket_item_id = basket_item.get("basket_item_id")
                if isinstance(basket_item_id, str) and basket_item_id:
                    snapshot["basket_item_id"] = basket_item_id
                    snapshot["basket_item_ids"] = [basket_item_id]
                doc_source_record = basket_item.get("doc_source_record")
                if isinstance(doc_source_record, dict):
                    snapshot["doc_source_record"] = copy.deepcopy(doc_source_record)
                doc_source_record_fingerprint = basket_item.get("doc_source_record_fingerprint")
                if isinstance(doc_source_record_fingerprint, str) and doc_source_record_fingerprint:
                    snapshot["doc_source_record_fingerprint"] = doc_source_record_fingerprint
                snapshot["basket_item_fingerprint"] = basket_item["basket_item_fingerprint"]
                snapshot["basket_item_fingerprints"] = [basket_item["basket_item_fingerprint"]]
                snapshot["promotion_item_fingerprint"] = basket_item["promotion_item_fingerprint"]
                snapshot["basket_promotion_item"] = copy.deepcopy(basket_item)
                snapshot["basket_promotion_items"] = [copy.deepcopy(basket_item)]
                provenance = snapshot.get("provenance")
                if isinstance(provenance, dict):
                    if isinstance(basket_item_id, str) and basket_item_id:
                        provenance["basket_item_id"] = basket_item_id
                        provenance["basket_item_ids"] = [basket_item_id]
                    if isinstance(doc_source_record, dict):
                        provenance["doc_source_record"] = copy.deepcopy(doc_source_record)
                    if isinstance(doc_source_record_fingerprint, str) and doc_source_record_fingerprint:
                        provenance["doc_source_record_fingerprint"] = doc_source_record_fingerprint
                    provenance["basket_item_fingerprint"] = basket_item["basket_item_fingerprint"]
                    provenance["basket_item_fingerprints"] = [basket_item["basket_item_fingerprint"]]
                    provenance["promotion_item_fingerprint"] = basket_item[
                        "promotion_item_fingerprint"
                    ]
                    provenance["basket_promotion_item"] = copy.deepcopy(basket_item)
                    provenance["basket_promotion_items"] = [copy.deepcopy(basket_item)]
            rejection_item = rejection_items_by_excerpt_id.get(hit.excerpt_id)
            if rejection_item is not None:
                rejection_reason = rejection_item.get("basket_promotion_rejection_reason")
                rejection_fingerprint = rejection_item.get("basket_promotion_rejection_fingerprint")
                if isinstance(rejection_reason, str) and rejection_reason:
                    snapshot["basket_promotion_rejection_reason"] = rejection_reason
                    snapshot["rejection_reason"] = rejection_reason
                if isinstance(rejection_fingerprint, str) and rejection_fingerprint:
                    snapshot["basket_promotion_rejection_fingerprint"] = rejection_fingerprint
                snapshot["basket_promotion_rejection_item"] = copy.deepcopy(rejection_item)
                snapshot["basket_promotion_rejection_items"] = [copy.deepcopy(rejection_item)]
                provenance = snapshot.get("provenance")
                if isinstance(provenance, dict):
                    if isinstance(rejection_reason, str) and rejection_reason:
                        provenance["basket_promotion_rejection_reason"] = rejection_reason
                        provenance["rejection_reason"] = rejection_reason
                    if isinstance(rejection_fingerprint, str) and rejection_fingerprint:
                        provenance["basket_promotion_rejection_fingerprint"] = rejection_fingerprint
                    provenance["basket_promotion_rejection_item"] = copy.deepcopy(rejection_item)
                    provenance["basket_promotion_rejection_items"] = [
                        copy.deepcopy(rejection_item)
                    ]
        snapshots.append(snapshot)
    return snapshots


def _query_snapshot(result: RetrievalResult) -> dict[str, object]:
    return {
        "query_text": result.query.query_text,
        "scope": result.query.scope,
        "intent": result.query.intent,
        "constraints": RetrievalService._query_constraints_snapshot(result.query),
        "confidentiality_profile": result.query.confidentiality_profile,
    }


def _retrieval_policy_snapshot(result: RetrievalResult) -> dict[str, object]:
    return copy.deepcopy(result.diagnostics["retrieval_policy"])


def _diagnostics_resolution_fields(result: RetrievalResult) -> dict[str, object]:
    """The four keys that say how the retrieval resolved, as the snapshots carry them."""

    return {
        "retrieval_resolution": result.diagnostics.get("retrieval_resolution"),
        "fts_only_request_prefix": result.diagnostics.get("fts_only_request_prefix"),
        "vector_strategy_status": result.diagnostics.get("vector_strategy_status"),
        "fallback_reason": result.diagnostics.get("fallback_reason"),
    }


def _diagnostics_lifecycle_filter_fields(result: RetrievalResult) -> dict[str, object]:
    return {
        "lifecycle_filter": copy.deepcopy(result.diagnostics.get("lifecycle_filter")),
        "lifecycle_filter_fingerprint": result.diagnostics.get("lifecycle_filter_fingerprint"),
        "lifecycle_excluded_doc_count": result.diagnostics.get("lifecycle_excluded_doc_count"),
        "lifecycle_excluded_doc_ids": list(result.diagnostics.get("lifecycle_excluded_doc_ids", [])),
    }


def _diagnostics_lifecycle_suppression_fields(result: RetrievalResult) -> dict[str, object]:
    return {
        "lifecycle_suppression": copy.deepcopy(result.diagnostics.get("lifecycle_suppression")),
        "lifecycle_suppression_fingerprint": result.diagnostics.get("lifecycle_suppression_fingerprint"),
        "lifecycle_suppressed_hit_count": result.diagnostics.get("lifecycle_suppressed_hit_count"),
        "lifecycle_suppressed_hit_doc_ids": list(
            result.diagnostics.get("lifecycle_suppressed_hit_doc_ids", [])
        ),
    }


def _diagnostics_lifecycle_fields(result: RetrievalResult) -> dict[str, object]:
    return {
        **_diagnostics_lifecycle_filter_fields(result),
        **_diagnostics_lifecycle_suppression_fields(result),
    }


def _doc_citation_snapshots(
    result: RetrievalResult, documents: list[tuple[RetrievalDocHit, CitationClaims]],
) -> list[dict[str, object]]:
    return [
        {
            "doc_id": doc_hit.doc_id,
            "doc_type": claims.doc_type,
            "title_hint": doc_hit.title_hint,
            "source_hash": doc_hit.source_hash,
            "doc_fingerprint": doc_hit.provenance.get("doc_fingerprint"),
            "doc_identity_fingerprint": doc_hit.provenance.get("doc_identity_fingerprint"),
            "query_fingerprint": result.diagnostics["query_fingerprint"],
            "result_fingerprint": result.result_fingerprint,
            "doc_rank": doc_hit.provenance.get("doc_rank"),
            "top_excerpt_id": doc_hit.top_excerpt_id,
            "top_basket_item_id": doc_hit.provenance.get("top_basket_item_id"),
            "top_excerpt_fingerprint": doc_hit.provenance.get("top_excerpt_fingerprint"),
            "top_excerpt_lookup_fingerprint": doc_hit.provenance.get("top_excerpt_lookup_fingerprint"),
            "top_excerpt_text_hash": doc_hit.provenance.get("top_excerpt_text_hash"),
            "top_excerpt_span": copy.deepcopy(doc_hit.provenance.get("top_excerpt_span")),
            "top_matched_terms": copy.deepcopy(doc_hit.provenance.get("top_matched_terms")),
            "top_match_count": doc_hit.provenance.get("top_match_count"),
            "retrieval_backend": doc_hit.provenance.get("retrieval_backend"),
            "retrieval_mode": doc_hit.provenance.get("retrieval_mode"),
            "source_strategy": doc_hit.provenance.get("source_strategy"),
            "retrieval_source_strategy": doc_hit.provenance.get(
                "retrieval_source_strategy",
                doc_hit.provenance.get("source_strategy"),
            ),
        }
        for doc_hit, claims in documents
    ]


def _excerpt_citation_snapshots(
    result: RetrievalResult, excerpts: list[tuple[RetrievalHit, CitationClaims]],
) -> list[dict[str, object]]:
    doc_rank_by_id = {
        doc_hit.doc_id: doc_hit.provenance.get("doc_rank")
        for doc_hit in result.doc_hits
    }
    return [
        {
            "doc_id": hit.doc_id,
            "excerpt_id": hit.excerpt_id,
            "basket_item_id": _basket_item_id_for_excerpt(
                source_strategy=claims.strategy or hit.source_strategy,
                excerpt_id=hit.excerpt_id,
            ),
            "doc_type": claims.doc_type,
            "source_hash": hit.provenance.get("source_hash"),
            "doc_identity_fingerprint": hit.provenance.get("doc_identity_fingerprint"),
            "excerpt_fingerprint": hit.provenance.get("excerpt_fingerprint"),
            "excerpt_lookup_fingerprint": hit.provenance.get("excerpt_lookup_fingerprint"),
            "excerpt_text_hash": claims.digest,
            "query_fingerprint": result.diagnostics["query_fingerprint"],
            "result_fingerprint": result.result_fingerprint,
            "doc_rank": doc_rank_by_id.get(hit.doc_id),
            "match_count": hit.provenance.get("match_count"),
            "matched_terms": copy.deepcopy(hit.provenance.get("matched_terms")),
            "fts_rank": hit.provenance.get("fts_rank"),
            "rank": claims.final_rank if hit.provenance.get("rank") is not None else None,
            "span": copy.deepcopy(hit.provenance.get("span")),
            "source_strategy": hit.provenance.get("source_strategy"),
            "retrieval_source_strategy": hit.provenance.get(
                "retrieval_source_strategy",
                hit.provenance.get("source_strategy"),
            ),
            "retrieval_backend": hit.provenance.get("retrieval_backend"),
            "retrieval_mode": hit.provenance.get("retrieval_mode"),
        }
        for hit, claims in excerpts
    ]


def _retrieval_summary_snapshot(
    result: RetrievalResult,
    *,
    retrieval_policy: dict[str, object],
    citation_status: dict[str, object],
) -> dict[str, object]:
    basket_promotion_items = result.basket_promotion_items()
    basket_promotion_count = len(basket_promotion_items)
    basket_item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_item_fingerprints = _promotion_item_fingerprints_from_items(basket_promotion_items)
    documents = [DocumentFingerprintClaims.read(hit.provenance) for hit in result.doc_hits]
    excerpts = [
        (hit.excerpt_id, ExcerptFingerprintClaims.read(hit.provenance))
        for index, hit in enumerate(result.hits)
        if index == 0 or hit.excerpt_id is not None
    ]
    fingerprint_lists = _hit_fingerprint_lists(
        documents,
        [claims for excerpt_id, claims in excerpts if excerpt_id is not None],
    )
    primary_document = documents[0] if documents else None
    primary_excerpt = excerpts[0][1] if excerpts else None
    return {
        "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
        "query_fingerprint": result.diagnostics["query_fingerprint"],
        "fts_match_query_fingerprint": result.diagnostics["fts_match_query_fingerprint"],
        "result_fingerprint": result.result_fingerprint,
        "retrieval_backend": result.diagnostics["retrieval_backend"],
        "retrieval_mode": result.diagnostics["retrieval_mode"],
        **_diagnostics_resolution_fields(result),
        "retrieval_policy": copy.deepcopy(retrieval_policy),
        "strategy_run_summary": copy.deepcopy(result.diagnostics.get("strategy_run_summary")),
        "lifecycle_filter_fingerprint": result.diagnostics.get("lifecycle_filter_fingerprint"),
        "lifecycle_excluded_doc_count": result.diagnostics.get("lifecycle_excluded_doc_count"),
        **_diagnostics_lifecycle_suppression_fields(result),
        "doc_count": len(result.doc_hits),
        "excerpt_count": len(result.hits),
        "warnings": _payload_warnings(result.diagnostics.get("warnings", [])),
        "basket_promotion_count": basket_promotion_count,
        "basket_promotion_ready": basket_promotion_count > 0,
        "basket_item_ids": _basket_item_ids_from_items(basket_promotion_items),
        "basket_item_fingerprints": basket_item_fingerprints,
        "basket_promotion_item_fingerprints": basket_promotion_item_fingerprints,
        "doc_ids": [doc_hit.doc_id for doc_hit in result.doc_hits],
        "doc_fingerprints": fingerprint_lists["doc_fingerprints"],
        "doc_identity_fingerprints": fingerprint_lists["doc_identity_fingerprints"],
        "doc_source_record_fingerprints": fingerprint_lists["doc_source_record_fingerprints"],
        "excerpt_ids": [hit.excerpt_id for hit in result.hits if hit.excerpt_id is not None],
        "excerpt_fingerprints": fingerprint_lists["excerpt_fingerprints"],
        "excerpt_lookup_fingerprints": fingerprint_lists["excerpt_lookup_fingerprints"],
        "excerpt_text_hashes": fingerprint_lists["excerpt_text_hashes"],
        "top_excerpt_fingerprints": fingerprint_lists["top_excerpt_fingerprints"],
        "top_basket_item_ids": fingerprint_lists["top_basket_item_ids"],
        "top_excerpt_lookup_fingerprints": fingerprint_lists["top_excerpt_lookup_fingerprints"],
        "top_excerpt_text_hashes": fingerprint_lists["top_excerpt_text_hashes"],
        "primary_doc_id": result.doc_hits[0].doc_id if result.doc_hits else None,
        "primary_excerpt_id": result.hits[0].excerpt_id if result.hits else None,
        "primary_basket_item_id": result.hits[0].as_dict().get("basket_item_id") if result.hits else None,
        "primary_doc_fingerprint": primary_document.doc_fingerprint if primary_document else None,
        "primary_doc_identity_fingerprint": (
            primary_document.doc_identity_fingerprint if primary_document else None
        ),
        "primary_doc_source_record_fingerprint": (
            primary_document.doc_source_record_fingerprint if primary_document else None
        ),
        "primary_excerpt_fingerprint": primary_excerpt.excerpt_fingerprint if primary_excerpt else None,
        "primary_excerpt_lookup_fingerprint": (
            primary_excerpt.excerpt_lookup_fingerprint if primary_excerpt else None
        ),
        "primary_excerpt_text_hash": primary_excerpt.excerpt_text_hash if primary_excerpt else None,
        "doc_hits_fingerprint": result.diagnostics["doc_hits_fingerprint"],
        "excerpt_hits_fingerprint": result.diagnostics["excerpt_hits_fingerprint"],
        "active_strategy_ids": list(result.diagnostics["active_strategy_ids"]),
        "deferred_strategy_ids": list(result.diagnostics["deferred_strategy_ids"]),
        "citation_status": citation_status,
        "retrieval_evidence_fingerprint": result.evidence.get("retrieval_evidence_fingerprint"),
    }


def _retrieval_provenance_snapshot(
    result: RetrievalResult,
    *,
    citation_bundle: dict[str, object],
    citation_status: dict[str, object],
    retrieval_policy: dict[str, object],
) -> dict[str, object]:
    primary_doc_hit = result.doc_hits[0] if result.doc_hits else None
    primary_excerpt_hit = result.hits[0] if result.hits else None
    basket_promotion_items = result.basket_promotion_items()
    basket_promotion_count = len(basket_promotion_items)
    basket_item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_item_fingerprints = _promotion_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_links = _basket_promotion_links_from_items(basket_promotion_items)
    doc_source_record_fingerprints = _present_text_values(
        doc_hit.provenance.get("doc_source_record_fingerprint") for doc_hit in result.doc_hits
    )
    retrieved_lifecycle_transitions = [
        {
            "doc_id": doc_hit.doc_id,
            "lifecycle_status": doc_hit.provenance.get("lifecycle_status"),
            "lifecycle_updated_at": doc_hit.provenance.get("lifecycle_updated_at"),
            "lifecycle_transition_fingerprint": doc_hit.provenance.get(
                "lifecycle_transition_fingerprint"
            ),
            "lifecycle_transition_source_hash": doc_hit.provenance.get(
                "lifecycle_transition_source_hash"
            ),
            "lifecycle_previous_status": doc_hit.provenance.get(
                "lifecycle_previous_status"
            ),
        }
        for doc_hit in result.doc_hits
        if doc_hit.provenance.get("lifecycle_status") is not None
    ]
    return {
        "query_fingerprint": result.diagnostics["query_fingerprint"],
        "query_scope": result.query.scope,
        "query_intent": result.query.intent,
        "query_constraints": RetrievalService._query_constraints_snapshot(result.query),
        "query_date_range": _date_range_list(result.query.constraints.date_range),
        "result_fingerprint": result.result_fingerprint,
        "retrieval_backend": result.diagnostics["retrieval_backend"],
        "retrieval_mode": result.diagnostics["retrieval_mode"],
        **_diagnostics_resolution_fields(result),
        "warnings": _payload_warnings(result.diagnostics.get("warnings", [])),
        "retrieval_policy": retrieval_policy,
        "strategy_run_summary": copy.deepcopy(result.diagnostics.get("strategy_run_summary")),
        "active_strategy_ids": list(result.diagnostics["active_strategy_ids"]),
        "deferred_strategy_ids": list(result.diagnostics["deferred_strategy_ids"]),
        "doc_hits_fingerprint": result.diagnostics["doc_hits_fingerprint"],
        "excerpt_hits_fingerprint": result.diagnostics["excerpt_hits_fingerprint"],
        "candidate_doc_count": result.diagnostics.get("candidate_doc_count"),
        "candidate_resolution": copy.deepcopy(result.diagnostics.get("candidate_resolution")),
        "fts_shortlist_doc_ids": list(result.diagnostics.get("fts_shortlist_doc_ids", [])),
        **_diagnostics_lifecycle_fields(result),
        # Searchable sources may have been restored from a hidden state.
        # Preserve the durable transition record independently of the
        # citation payload so basket/context assembly can explain why the
        # source is eligible without reintroducing excluded documents.
        "retrieved_lifecycle_transitions": retrieved_lifecycle_transitions,
        "primary_doc_id": primary_doc_hit.doc_id if primary_doc_hit is not None else None,
        "primary_doc_fingerprint": primary_doc_hit.provenance.get("doc_fingerprint") if primary_doc_hit is not None else None,
        "primary_doc_identity_fingerprint": primary_doc_hit.provenance.get("doc_identity_fingerprint")
        if primary_doc_hit is not None
        else None,
        "primary_doc_source_record_fingerprint": (
            primary_doc_hit.provenance.get("doc_source_record_fingerprint")
            if primary_doc_hit is not None
            else None
        ),
        "doc_source_record_fingerprints": doc_source_record_fingerprints,
        "primary_excerpt_id": primary_excerpt_hit.excerpt_id if primary_excerpt_hit is not None else None,
        "primary_basket_item_id": (
            primary_excerpt_hit.as_dict().get("basket_item_id")
            if primary_excerpt_hit is not None
            else None
        ),
        "top_basket_item_ids": _present_text_values(
            doc_hit.provenance.get("top_basket_item_id")
            for doc_hit in result.doc_hits
        ),
        "primary_excerpt_fingerprint": primary_excerpt_hit.provenance.get("excerpt_fingerprint")
        if primary_excerpt_hit is not None
        else None,
        "primary_excerpt_lookup_fingerprint": (
            primary_excerpt_hit.provenance.get("excerpt_lookup_fingerprint")
            if primary_excerpt_hit is not None
            else None
        ),
        "primary_excerpt_text_hash": (
            _provenance_text_hash(primary_excerpt_hit.provenance)
            if primary_excerpt_hit is not None
            else None
        ),
        "basket_promotion_count": basket_promotion_count,
        "basket_promotion_ready": basket_promotion_count > 0,
        "basket_item_ids": _basket_item_ids_from_items(basket_promotion_items),
        "basket_item_fingerprints": basket_item_fingerprints,
        "basket_promotion_item_fingerprints": basket_promotion_item_fingerprints,
        "basket_promotion_links": basket_promotion_links,
        "citation_status": citation_status,
        "retrieval_evidence_fingerprint": result.evidence.get("retrieval_evidence_fingerprint"),
        "doc_count": citation_bundle["doc_count"],
        "excerpt_count": citation_bundle["excerpt_count"],
        "doc_citations": citation_bundle["doc_citations"],
        "excerpt_citations": citation_bundle["excerpt_citations"],
    }


def _retrieval_bundle_context_snapshot(result: RetrievalResult) -> dict[str, object]:
    """Build the common doc, excerpt and promotion context once per bundle call."""

    memo = result._promotion_memo()
    if memo is not None and "bundle_context" in memo:
        return copy.deepcopy(cast(dict[str, object], memo["bundle_context"]))

    query_date_range = _date_range_list(result.query.constraints.date_range)
    citation_bundle_snapshot = _citation_for_nested_views(result)
    citation_status = dict(citation_bundle_snapshot["citation_status"])
    retrieval_policy = _retrieval_policy_snapshot(result)
    retrieval_provenance = _retrieval_provenance_snapshot(
        result,
        citation_bundle=citation_bundle_snapshot,
        citation_status=citation_status,
        retrieval_policy=retrieval_policy,
    )
    query_constraints = RetrievalService._query_constraints_snapshot(result.query)
    snapshot: dict[str, object] = {
        "result_fingerprint": result.result_fingerprint,
        "query_fingerprint": result.diagnostics["query_fingerprint"],
        "query_scope": result.query.scope,
        "query_intent": result.query.intent,
        "query_constraints": query_constraints,
        "query_constraints_fingerprint": _fp.stable_fingerprint(query_constraints),
        "query_date_range": query_date_range,
        "retrieval_backend": result.diagnostics["retrieval_backend"],
        "retrieval_mode": result.diagnostics["retrieval_mode"],
        **_diagnostics_resolution_fields(result),
        "retrieval_policy": copy.deepcopy(retrieval_policy),
        "active_strategy_ids": list(result.diagnostics["active_strategy_ids"]),
        "deferred_strategy_ids": list(result.diagnostics["deferred_strategy_ids"]),
        "strategy_run_summary": copy.deepcopy(result.diagnostics.get("strategy_run_summary")),
        "lifecycle_filter_fingerprint": result.diagnostics.get("lifecycle_filter_fingerprint"),
        "citation_status": citation_status,
        "retrieval_evidence_fingerprint": result.evidence.get("retrieval_evidence_fingerprint"),
        # Keep the citation bundle inline so doc/excerpt snapshots remain
        # result-contained for downstream drafting and patching flows.
        "retrieval_citation_bundle": copy.deepcopy(citation_bundle_snapshot),
        "retrieval_manifest": copy.deepcopy(result.diagnostics["retrieval_manifest"]),
        "retrieval_provenance": copy.deepcopy(retrieval_provenance),
        "retrieval_evidence": copy.deepcopy(result.evidence),
    }
    if memo is not None:
        memo["bundle_context"] = snapshot
    return snapshot


def _retrieval_source_bundle_snapshot(
    result: RetrievalResult,
    *,
    query: dict[str, object] | None = None,
    retrieval_policy: dict[str, object] | None = None,
    citation_bundle: dict[str, object] | None = None,
    citation_status: dict[str, object] | None = None,
    retrieval_summary: dict[str, object] | None = None,
    retrieval_provenance: dict[str, object] | None = None,
    retrieval_doc_bundle: dict[str, object] | None = None,
    retrieval_excerpt_bundle: dict[str, object] | None = None,
    retrieval_basket_promotion_bundle: dict[str, object] | None = None,
    doc_hits: list[dict[str, object]] | None = None,
    excerpt_hits: list[dict[str, object]] | None = None,
) -> _LiveSourceBackingV1:
    query_snapshot = query if query is not None else _query_snapshot(result)
    retrieval_policy_snapshot = retrieval_policy if retrieval_policy is not None else _retrieval_policy_snapshot(result)
    citation_bundle_snapshot = citation_bundle if citation_bundle is not None else _citation_for_nested_views(result)
    citation_status_snapshot = (
        citation_status if citation_status is not None else dict(citation_bundle_snapshot["citation_status"])
    )
    retrieval_summary_snapshot = (
        retrieval_summary
        if retrieval_summary is not None
        else _retrieval_summary_snapshot(
            result,
            retrieval_policy=retrieval_policy_snapshot,
            citation_status=citation_status_snapshot,
        )
    )
    basket_promotion_items = result.basket_promotion_items()
    basket_promotion_count = len(basket_promotion_items)
    basket_item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_item_fingerprints = _promotion_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_links = _basket_promotion_links_from_items(basket_promotion_items)
    basket_promotion_bundle_snapshot = dict(
        retrieval_basket_promotion_bundle
        if retrieval_basket_promotion_bundle is not None
        else result.retrieval_basket_promotion_bundle()
    )
    _compact_nested_manifest(basket_promotion_bundle_snapshot)
    basket_promotion_rejection_items = copy.deepcopy(
        basket_promotion_bundle_snapshot.get("basket_promotion_rejection_items", [])
    )
    basket_promotion_rejection_reasons = _unique_text_values(
        item.get("basket_promotion_rejection_reason")
        for item in basket_promotion_rejection_items
        if isinstance(item, dict)
    )
    basket_promotion_rejection_fingerprints = _basket_promotion_rejection_fingerprints_from_items(
        basket_promotion_rejection_items
    )
    basket_promotion_rejection_reason_counts = (
        _basket_promotion_rejection_reason_counts_from_items(basket_promotion_rejection_items)
    )
    candidate_reference = CandidateEvidenceRef.claimed_fields(citation_bundle_snapshot)
    # Compaction changes only the root. Downstream publication copies each view.
    source_provenance = (
        dict(retrieval_provenance)
        if retrieval_provenance is not None
        else _retrieval_provenance_snapshot(
            result,
            citation_bundle=citation_bundle_snapshot,
            citation_status=citation_status_snapshot,
            retrieval_policy=retrieval_policy_snapshot,
        )
    )
    _project_provenance_candidate_evidence(source_provenance, citation_bundle_snapshot, compact=True)
    doc_bundle = dict(
        retrieval_doc_bundle if retrieval_doc_bundle is not None else result.retrieval_doc_bundle()
    )
    excerpt_bundle = dict(
        retrieval_excerpt_bundle
        if retrieval_excerpt_bundle is not None
        else result.retrieval_excerpt_bundle()
    )
    for bundle in (doc_bundle, excerpt_bundle):
        provenance = bundle.get("retrieval_provenance")
        if isinstance(provenance, dict):
            bundle["retrieval_provenance"] = dict(provenance)
        _project_nested_bundle_candidate_evidence(bundle, source_citation=citation_bundle_snapshot)
        _compact_nested_manifest(bundle)
    source_bundle = {
        "result_fingerprint": result.result_fingerprint,
        "query_fingerprint": result.diagnostics["query_fingerprint"],
        "fts_match_query_fingerprint": result.diagnostics["fts_match_query_fingerprint"],
        "query": query_snapshot,
        "policy": copy.deepcopy(retrieval_policy_snapshot),
        "retrieval_backend": result.diagnostics["retrieval_backend"],
        "retrieval_mode": result.diagnostics["retrieval_mode"],
        **_diagnostics_resolution_fields(result),
        "strategy_run_summary": copy.deepcopy(result.diagnostics.get("strategy_run_summary")),
        **(candidate_reference or _diagnostics_lifecycle_filter_fields(result)),
        **_diagnostics_lifecycle_suppression_fields(result),
        "vector_candidate_filter": copy.deepcopy(result.diagnostics.get("vector_candidate_filter")),
        "vector_candidate_filter_fingerprint": result.diagnostics.get("vector_candidate_filter_fingerprint"),
        "raw_fts_shortlist_doc_ids": list(result.diagnostics.get("raw_fts_shortlist_doc_ids", [])),
        "raw_fts_shortlist_count": result.diagnostics.get("raw_fts_shortlist_count", 0),
        "citation_status": copy.deepcopy(citation_status_snapshot),
        "retrieval_evidence_fingerprint": result.evidence.get("retrieval_evidence_fingerprint"),
        "retrieval_citation_bundle": copy.deepcopy(citation_bundle_snapshot),
        "retrieval_summary": retrieval_summary_snapshot,
        "retrieval_doc_bundle": doc_bundle,
        "retrieval_excerpt_bundle": excerpt_bundle,
        "doc_hits": doc_hits if doc_hits is not None else [doc_hit.as_dict() for doc_hit in result.doc_hits],
        "excerpt_hits": excerpt_hits if excerpt_hits is not None else _excerpt_hit_snapshots(result),
        "retrieval_manifest": copy.deepcopy(result.diagnostics["retrieval_manifest"]),
        "retrieval_evidence": result.evidence,
        "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
        "basket_promotion_items": copy.deepcopy(basket_promotion_items),
        "basket_item_add_kwargs": _bundle_basket_item_add_kwargs(result, basket_promotion_items),
        "basket_promotion_rejection_items": basket_promotion_rejection_items,
        "basket_promotion_rejection_count": len(basket_promotion_rejection_items),
        "basket_promotion_rejection_reasons": basket_promotion_rejection_reasons,
        "basket_promotion_rejection_reason_counts": basket_promotion_rejection_reason_counts,
        "basket_promotion_count": basket_promotion_count,
        "basket_promotion_ready": basket_promotion_count > 0,
        "basket_item_ids": _basket_item_ids_from_items(basket_promotion_items),
        "basket_item_fingerprints": basket_item_fingerprints,
        "basket_promotion_item_fingerprints": basket_promotion_item_fingerprints,
        "basket_promotion_links": basket_promotion_links,
        "basket_promotion_rejection_fingerprints": basket_promotion_rejection_fingerprints,
        "retrieval_provenance": source_provenance,
        "retrieval_basket_promotion_bundle": basket_promotion_bundle_snapshot,
        "warnings": _payload_warnings(result.diagnostics.get("warnings", [])),
    }
    _compact_source_bundle_citations(source_bundle)
    return _LiveSourceBackingV1(
        source_bundle, audit_ref=result.audit_ref, equivalent=_same_promotion_input
    )
