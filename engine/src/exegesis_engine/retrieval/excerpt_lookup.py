"""The excerpt lookup's payload: normalising a looked-up excerpt and its promotion item.

An excerpt lookup reads one keyword excerpt by id.  The normaliser here turns
the stored row into the lookup's payload (provenance, fingerprints, the
promotion item and bundle when the excerpt is promotable).  The two functions
that read service state (the document metadata, the document-id rule, the
source hash, the retrievable test and the retrieval policy) take the service
as their first argument and are bound as methods of RetrievalService, so a
subclass's or a test's replacement of what they call is still the one called.
"""

from __future__ import annotations

import copy
import hashlib
from typing import TYPE_CHECKING, Literal, cast

from exegesis_engine.retrieval import fingerprints as _fp
from exegesis_engine.retrieval.constants import (
    FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE as _FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE,
    FTS_FIRST_RETRIEVAL_MODE as _FTS_FIRST_RETRIEVAL_MODE,
    FTS_RETRIEVAL_BACKEND as _FTS_RETRIEVAL_BACKEND,
    SOURCE_REF_KEYS as _SOURCE_REF_KEYS,
    basket_item_id_for_excerpt as _basket_item_id_for_excerpt,
)
from exegesis_engine.retrieval.models import _optional_text
from exegesis_engine.retrieval.payload import RETRIEVAL_DEMO_PATH_STEPS
from exegesis_engine.retrieval.promotion import (
    _EXCERPT_LOOKUP_PROMOTION_PROVENANCE_KEYS,
    _FTSPromotionExcerptClaims,
    _LIFECYCLE_TRANSITION_KEYS,
    _PromotionExcerptEvidence,
    _basket_item_add_kwargs_from_promotion_item,
    _build_fts_promotion_item,
    _doc_source_record_from_excerpt_citation,
    _first_optional_ref_text,
    _first_optional_text,
    _first_text_as_stored,
    _optional_ref_text,
)

if TYPE_CHECKING:
    from exegesis_engine.retrieval.service import RetrievalService


def _normalize_excerpt_payload(
    service: RetrievalService,
    excerpt: dict[str, object],
    *,
    source_strategy: Literal["fts"],
    lookup_resolution: str,
    verified_doc_meta: dict[str, object] | None = None,
) -> dict[str, object]:
    if source_strategy != "fts":
        raise ValueError("excerpt lookup payloads must use the canonical FTS strategy")
    has_explicit_provenance = isinstance(excerpt.get("provenance"), dict)
    provenance = excerpt.get("provenance", {})
    if not isinstance(provenance, dict):
        provenance = {}
    normalized = dict(excerpt)
    normalized["source_strategy"] = source_strategy
    normalized["retrieval_source_strategy"] = source_strategy
    normalized["lookup_resolution"] = lookup_resolution
    excerpt_id_value = _optional_text(normalized.get("excerpt_id") or provenance.get("excerpt_id"))
    if excerpt_id_value is not None:
        normalized["excerpt_id"] = excerpt_id_value
        basket_item_id = _basket_item_id_for_excerpt(
            source_strategy=source_strategy,
            excerpt_id=excerpt_id_value,
        )
        if basket_item_id is not None:
            normalized["basket_item_id"] = basket_item_id
    # The hash of the excerpt's own text is authoritative; a supplied hash
    # that disagrees with it is refused rather than carried forward.
    text_hash = provenance.get("hash") or provenance.get("excerpt_text_hash") or normalized.get("text_hash")
    text_value = normalized.get("text")
    if isinstance(text_value, str) and text_value:
        computed_text_hash = hashlib.sha256(text_value.encode("utf-8")).hexdigest()
        for supplied_text_hash in (
            provenance.get("hash"),
            provenance.get("excerpt_text_hash"),
            normalized.get("text_hash"),
            normalized.get("excerpt_text_hash"),
        ):
            if supplied_text_hash not in (None, "") and supplied_text_hash != computed_text_hash:
                raise ValueError("stale FTS text hash for excerpt lookup")
        text_hash = computed_text_hash
    normalized["text_hash"] = text_hash
    normalized["excerpt_text_hash"] = text_hash
    doc_id_value = normalized.get("doc_id")
    if (not isinstance(doc_id_value, str) or not doc_id_value) and isinstance(provenance.get("doc_id"), str):
        doc_id_value = str(provenance["doc_id"])
        normalized["doc_id"] = doc_id_value
    elif isinstance(doc_id_value, str) and doc_id_value:
        doc_id_value = str(doc_id_value)
    else:
        doc_id_value = None

    if doc_id_value is not None:
        doc_id_value = service._normalize_and_validate_doc_id(doc_id_value)
        normalized["doc_id"] = doc_id_value

    doc_meta = verified_doc_meta
    if doc_meta is None:
        doc_meta = service._load_doc_meta().get(doc_id_value, {}) if doc_id_value is not None else {}

    raw_source_hash = normalized.get("source_hash")
    provenance_source_hash = provenance.get("source_hash")
    has_explicit_source_hash = isinstance(raw_source_hash, str) and bool(raw_source_hash)
    has_explicit_provenance_source_hash = isinstance(provenance_source_hash, str) and bool(
        provenance_source_hash
    )
    source_hash = raw_source_hash
    authoritative_source_hash = service._doc_source_hash(doc_id_value, doc_meta=doc_meta) if doc_id_value is not None else ""
    if (
        isinstance(source_hash, str)
        and source_hash
        and authoritative_source_hash
        and source_hash != authoritative_source_hash
    ):
        raise ValueError("stale FTS source_hash for excerpt lookup")
    if (
        isinstance(provenance_source_hash, str)
        and provenance_source_hash
        and authoritative_source_hash
        and provenance_source_hash != authoritative_source_hash
    ):
        raise ValueError("stale FTS source_hash for excerpt lookup")
    if isinstance(authoritative_source_hash, str) and authoritative_source_hash:
        source_hash = authoritative_source_hash
    elif not isinstance(source_hash, str) or not source_hash:
        if isinstance(provenance_source_hash, str) and provenance_source_hash:
            source_hash = provenance_source_hash
    if isinstance(source_hash, str) and source_hash:
        normalized["source_hash"] = source_hash
    else:
        source_hash = None

    meta_doc_type = doc_meta.get("doc_type")
    doc_type = normalized.get("doc_type")
    if isinstance(meta_doc_type, str) and meta_doc_type:
        doc_type = meta_doc_type
    elif not isinstance(doc_type, str) or not doc_type:
        provenance_doc_type = provenance.get("doc_type")
        if isinstance(provenance_doc_type, str) and provenance_doc_type:
            doc_type = provenance_doc_type
    if isinstance(doc_type, str) and doc_type:
        normalized["doc_type"] = doc_type
    else:
        doc_type = None
    title_hint = normalized.get("title_hint")
    if isinstance(title_hint, str):
        title_hint = title_hint.strip() or None
    else:
        title_hint = None
    provenance_title_hint = provenance.get("title_hint")
    provenance_title_hint = (
        provenance_title_hint.strip() or None if isinstance(provenance_title_hint, str) else None
    )
    if title_hint is not None and provenance_title_hint is not None and title_hint != provenance_title_hint:
        raise ValueError("conflicting title_hint for excerpt lookup")
    if title_hint is None:
        title_hint = provenance_title_hint
    if title_hint is None:
        meta_title_hint = doc_meta.get("title_hint")
        if isinstance(meta_title_hint, str):
            title_hint = meta_title_hint.strip() or None
    if title_hint is not None:
        normalized["title_hint"] = title_hint

    doc_identity_fingerprint = normalized.get("doc_identity_fingerprint")
    provenance_doc_identity_fingerprint = provenance.get("doc_identity_fingerprint")
    if (
        isinstance(doc_identity_fingerprint, str)
        and doc_identity_fingerprint
        and isinstance(provenance_doc_identity_fingerprint, str)
        and provenance_doc_identity_fingerprint
        and doc_identity_fingerprint != provenance_doc_identity_fingerprint
    ):
        raise ValueError("stale FTS doc_identity_fingerprint for excerpt lookup")
    if not isinstance(doc_identity_fingerprint, str) or not doc_identity_fingerprint:
        if isinstance(provenance_doc_identity_fingerprint, str) and provenance_doc_identity_fingerprint:
            doc_identity_fingerprint = provenance_doc_identity_fingerprint
    expected_doc_identity_fingerprint = None
    if (
        doc_id_value is not None
        and isinstance(source_hash, str)
        and source_hash
        and isinstance(doc_type, str)
        and doc_type
    ):
        expected_doc_identity_fingerprint = _fp.build_doc_identity_fingerprint(
            doc_id=doc_id_value,
            source_hash=source_hash,
            doc_type=doc_type,
        )
    if (
        isinstance(doc_identity_fingerprint, str)
        and doc_identity_fingerprint
        and expected_doc_identity_fingerprint is not None
        and doc_identity_fingerprint != expected_doc_identity_fingerprint
    ):
        raise ValueError("stale FTS doc_identity_fingerprint for excerpt lookup")
    if (
        (not isinstance(doc_identity_fingerprint, str) or not doc_identity_fingerprint)
        and expected_doc_identity_fingerprint is not None
    ):
        doc_identity_fingerprint = expected_doc_identity_fingerprint
    if isinstance(doc_identity_fingerprint, str) and doc_identity_fingerprint:
        normalized["doc_identity_fingerprint"] = doc_identity_fingerprint

    doc_fingerprint = _first_optional_text(
        normalized.get("doc_fingerprint"),
        provenance.get("doc_fingerprint"),
        doc_meta.get("doc_fingerprint"),
    )
    expected_doc_fingerprint = None
    if (
        doc_id_value is not None
        and isinstance(source_hash, str)
        and source_hash
        and isinstance(doc_type, str)
        and doc_type
    ):
        expected_doc_fingerprint = _fp.build_lookup_doc_fingerprint(
            doc_id=doc_id_value,
            source_hash=source_hash,
            doc_type=doc_type,
        )
    if doc_fingerprint is not None and expected_doc_fingerprint is not None:
        if doc_fingerprint != expected_doc_fingerprint:
            doc_fingerprint = None
            normalized.pop("doc_fingerprint", None)
    elif doc_fingerprint is None and expected_doc_fingerprint is not None:
        doc_fingerprint = expected_doc_fingerprint
    if doc_fingerprint is not None:
        normalized["doc_fingerprint"] = doc_fingerprint

    source_type = _first_optional_text(normalized.get("source_type"), provenance.get("source_type"))
    if source_type is None and not has_explicit_provenance and isinstance(doc_type, str) and doc_type:
        source_type = doc_type
    if source_type is not None:
        normalized["source_type"] = source_type
    else:
        normalized.pop("source_type", None)

    for ref_key in _SOURCE_REF_KEYS:
        payload_ref_val = _optional_ref_text(normalized.get(ref_key))
        provenance_ref_val = _optional_ref_text(provenance.get(ref_key))
        if (
            payload_ref_val is not None
            and provenance_ref_val is not None
            and payload_ref_val != provenance_ref_val
        ):
            raise ValueError(f"conflicting {ref_key} for excerpt lookup")
        ref_val = _first_optional_ref_text(payload_ref_val, provenance_ref_val)
        if ref_val is not None:
            normalized[ref_key] = ref_val

    canonical_span = _fp.canonicalize_span(normalized.get("span"))
    if canonical_span is None and isinstance(normalized.get("span"), dict):
        canonical_span = dict(normalized["span"])
    if canonical_span is None and isinstance(provenance.get("span"), dict):
        canonical_span = _fp.canonicalize_span(provenance["span"])
        if canonical_span is None:
            canonical_span = dict(provenance["span"])
    if canonical_span is not None:
        normalized["span"] = canonical_span
    retrieval_policy = service._retrieval_policy.as_snapshot()
    retrieval_backend = cast(str, retrieval_policy["retrieval_backend"])
    retrieval_mode = cast(str, retrieval_policy["retrieval_mode"])
    normalized["retrieval_backend"] = retrieval_backend
    normalized["retrieval_mode"] = retrieval_mode
    normalized["retrieval_policy"] = copy.deepcopy(retrieval_policy)
    normalized["canonical_demo_path_steps"] = list(RETRIEVAL_DEMO_PATH_STEPS)
    text_value = normalized.get("text")
    excerpt_text_value = normalized.get("excerpt_text")
    if not isinstance(excerpt_text_value, str) and isinstance(text_value, str):
        normalized["excerpt_text"] = text_value
    elif not isinstance(text_value, str) and isinstance(excerpt_text_value, str):
        normalized["text"] = excerpt_text_value
    snippet = _first_text_as_stored(
        normalized.get("snippet"),
        provenance.get("snippet"),
        normalized.get("excerpt_text"),
    )
    if snippet is not None:
        normalized["snippet"] = snippet
        normalized["snippet_text_hash"] = hashlib.sha256(snippet.encode("utf-8")).hexdigest()
    # A supplied excerpt fingerprint is carried as given: the basket
    # promotion check below recomputes it and withholds promotion when it
    # is stale.
    excerpt_fingerprint = normalized.get("excerpt_fingerprint")
    if not isinstance(excerpt_fingerprint, str) or not excerpt_fingerprint:
        provenance_excerpt_fingerprint = provenance.get("excerpt_fingerprint")
        if isinstance(provenance_excerpt_fingerprint, str) and provenance_excerpt_fingerprint:
            excerpt_fingerprint = provenance_excerpt_fingerprint
    if not isinstance(excerpt_fingerprint, str) or not excerpt_fingerprint:
        excerpt_fingerprint = _fp.build_excerpt_fingerprint(
            doc_id=str(normalized.get("doc_id") or provenance.get("doc_id") or ""),
            excerpt_id=str(normalized.get("excerpt_id") or provenance.get("excerpt_id") or ""),
            span=canonical_span,
            text_hash=str(text_hash or ""),
            source_hash=str(normalized.get("source_hash") or provenance.get("source_hash") or ""),
        )
    normalized["excerpt_fingerprint"] = excerpt_fingerprint
    excerpt_lookup_fingerprint = _fp.build_excerpt_lookup_fingerprint(
        excerpt_id=normalized.get("excerpt_id"),
        doc_id=doc_id_value,
        source_hash=source_hash,
        span=canonical_span,
        text_hash=text_hash,
        source_strategy=source_strategy,
        retrieval_backend=retrieval_backend,
        retrieval_mode=retrieval_mode,
        lookup_resolution=lookup_resolution,
    )
    normalized["excerpt_lookup_fingerprint"] = excerpt_lookup_fingerprint
    basket_promotion_item = service._excerpt_lookup_basket_promotion_item(
        normalized,
        doc_id=doc_id_value,
        doc_type=doc_type,
        title_hint=title_hint,
        source_hash=source_hash,
        doc_fingerprint=doc_fingerprint,
        span=canonical_span,
        text_hash=text_hash,
        source_strategy=source_strategy,
        retrieval_backend=retrieval_backend,
        retrieval_mode=retrieval_mode,
        lookup_resolution=lookup_resolution,
        excerpt_lookup_fingerprint=excerpt_lookup_fingerprint,
    )
    if basket_promotion_item is not None:
        retrieval_basket_promotion_bundle = service._excerpt_lookup_basket_promotion_bundle(
            basket_promotion_item
        )
        normalized["basket_promotion_item"] = basket_promotion_item
        normalized["basket_promotion_source"] = basket_promotion_item["basket_promotion_source"]
        normalized["basket_item_id"] = basket_promotion_item["basket_item_id"]
        normalized["basket_item_fingerprint"] = basket_promotion_item["basket_item_fingerprint"]
        normalized["promotion_item_fingerprint"] = basket_promotion_item["promotion_item_fingerprint"]
        normalized["doc_source_record"] = copy.deepcopy(basket_promotion_item["doc_source_record"])
        normalized["doc_source_record_fingerprint"] = basket_promotion_item[
            "doc_source_record_fingerprint"
        ]
        normalized["basket_promotion_items"] = [copy.deepcopy(basket_promotion_item)]
        normalized["basket_promotion_count"] = 1
        normalized["basket_promotion_ready"] = True
        normalized["basket_item_ids"] = [basket_promotion_item["basket_item_id"]]
        normalized["basket_item_fingerprints"] = [basket_promotion_item["basket_item_fingerprint"]]
        normalized["retrieval_basket_promotion_bundle"] = retrieval_basket_promotion_bundle
        normalized["basket_item_add_kwargs"] = copy.deepcopy(
            retrieval_basket_promotion_bundle["basket_item_add_kwargs"]
        )
    else:
        for key in (
            "basket_promotion_item",
            "basket_promotion_items",
            "basket_promotion_source",
            "basket_item_id",
            "basket_item_ids",
            "basket_item_fingerprint",
            "basket_item_fingerprints",
            "promotion_item_fingerprint",
            "doc_source_record",
            "doc_source_record_fingerprint",
            "retrieval_basket_promotion_bundle",
            "basket_item_add_kwargs",
        ):
            normalized.pop(key, None)
        normalized["basket_promotion_count"] = 0
        normalized["basket_promotion_ready"] = False
    normalized_provenance = {
        **provenance,
        "source_strategy": source_strategy,
    }
    if basket_promotion_item is None:
        # A supplied provenance may come from an earlier normalization in
        # which the excerpt was promotable; none of its promotion values
        # may outlive the top-level ones removed above.
        for key in _EXCERPT_LOOKUP_PROMOTION_PROVENANCE_KEYS:
            normalized_provenance.pop(key, None)
    excerpt_id_value = normalized.get("excerpt_id")
    if isinstance(excerpt_id_value, str) and excerpt_id_value:
        normalized_provenance["excerpt_id"] = excerpt_id_value
    if doc_id_value is not None:
        normalized_provenance["doc_id"] = doc_id_value
    if isinstance(source_hash, str) and source_hash:
        normalized_provenance["source_hash"] = source_hash
    if isinstance(doc_type, str) and doc_type:
        normalized_provenance["doc_type"] = doc_type
    if source_type is not None:
        normalized_provenance["source_type"] = source_type
    if title_hint is not None:
        normalized_provenance["title_hint"] = title_hint
    if snippet is not None:
        normalized_provenance["snippet"] = snippet
        normalized_provenance["snippet_text_hash"] = normalized["snippet_text_hash"]
    if canonical_span is not None:
        normalized_provenance["span"] = canonical_span
    normalized_provenance["text_hash"] = text_hash
    if isinstance(text_hash, str) and text_hash:
        normalized_provenance["hash"] = text_hash
        normalized_provenance["excerpt_text_hash"] = text_hash
    normalized_provenance["excerpt_fingerprint"] = excerpt_fingerprint
    if isinstance(doc_identity_fingerprint, str) and doc_identity_fingerprint:
        normalized_provenance["doc_identity_fingerprint"] = doc_identity_fingerprint
    if isinstance(doc_fingerprint, str) and doc_fingerprint:
        normalized_provenance["doc_fingerprint"] = doc_fingerprint
    normalized_provenance["retrieval_backend"] = retrieval_backend
    normalized_provenance["retrieval_mode"] = retrieval_mode
    normalized_provenance["retrieval_policy"] = copy.deepcopy(retrieval_policy)
    normalized_provenance["retrieval_source_strategy"] = source_strategy
    normalized_provenance["lookup_resolution"] = lookup_resolution
    normalized_provenance["excerpt_lookup_fingerprint"] = excerpt_lookup_fingerprint
    normalized_provenance["canonical_demo_path_steps"] = list(RETRIEVAL_DEMO_PATH_STEPS)
    if isinstance(normalized.get("basket_promotion_source"), str):
        normalized_provenance["basket_promotion_source"] = normalized["basket_promotion_source"]
    if isinstance(normalized.get("basket_promotion_count"), int):
        normalized_provenance["basket_promotion_count"] = normalized["basket_promotion_count"]
    if isinstance(normalized.get("basket_promotion_ready"), bool):
        normalized_provenance["basket_promotion_ready"] = normalized["basket_promotion_ready"]
    if isinstance(normalized.get("basket_item_fingerprint"), str):
        normalized_provenance["basket_item_fingerprint"] = normalized["basket_item_fingerprint"]
    if isinstance(normalized.get("promotion_item_fingerprint"), str):
        normalized_provenance["promotion_item_fingerprint"] = normalized["promotion_item_fingerprint"]
    if isinstance(normalized.get("doc_source_record"), dict):
        normalized_provenance["doc_source_record"] = copy.deepcopy(normalized["doc_source_record"])
    if isinstance(normalized.get("doc_source_record_fingerprint"), str):
        normalized_provenance["doc_source_record_fingerprint"] = normalized[
            "doc_source_record_fingerprint"
        ]
    if isinstance(normalized.get("basket_item_id"), str):
        normalized_provenance["basket_item_id"] = normalized["basket_item_id"]
    if isinstance(normalized.get("basket_item_ids"), list):
        normalized_provenance["basket_item_ids"] = copy.deepcopy(normalized["basket_item_ids"])
    if isinstance(normalized.get("basket_item_fingerprints"), list):
        normalized_provenance["basket_item_fingerprints"] = copy.deepcopy(normalized["basket_item_fingerprints"])
    if isinstance(normalized.get("basket_promotion_item"), dict):
        normalized_provenance["basket_promotion_item"] = copy.deepcopy(
            normalized["basket_promotion_item"]
        )
    if isinstance(normalized.get("basket_promotion_items"), list):
        normalized_provenance["basket_promotion_items"] = copy.deepcopy(
            normalized["basket_promotion_items"]
        )
    if isinstance(normalized.get("retrieval_basket_promotion_bundle"), dict):
        normalized_provenance["retrieval_basket_promotion_bundle"] = copy.deepcopy(
            normalized["retrieval_basket_promotion_bundle"]
        )
    normalized["provenance"] = normalized_provenance
    return normalized


def _excerpt_lookup_basket_promotion_item(
    service: RetrievalService,
    excerpt: dict[str, object],
    *,
    doc_id: str | None,
    doc_type: str | None,
    title_hint: str | None,
    source_hash: str | None,
    doc_fingerprint: str | None,
    span: dict[str, object] | None,
    text_hash: object,
    source_strategy: Literal["fts"],
    retrieval_backend: str,
    retrieval_mode: str,
    lookup_resolution: str,
    excerpt_lookup_fingerprint: str,
) -> dict[str, object] | None:
    excerpt_id = excerpt.get("excerpt_id")
    if not isinstance(excerpt_id, str) or not excerpt_id:
        return None
    # Normalization may also be used without the public lookup's lifecycle
    # checks. Withhold promotion from a source that was just withdrawn.
    if doc_id is None or not service._doc_is_retrievable(doc_id):
        return None
    source_type = _optional_text(excerpt.get("source_type"))
    if (
        doc_id is None
        or doc_type is None
        or source_type is None
        or source_hash is None
        or doc_fingerprint is None
        or span is None
        or not isinstance(text_hash, str)
        or not text_hash
        or retrieval_backend != _FTS_RETRIEVAL_BACKEND
        or retrieval_mode != _FTS_FIRST_RETRIEVAL_MODE
        or lookup_resolution != "fts"
        or source_type != doc_type
    ):
        return None
    excerpt_text = excerpt.get("excerpt_text")
    snippet = _first_text_as_stored(excerpt.get("snippet"), excerpt_text)
    if not isinstance(excerpt_text, str) or not excerpt_text or snippet is None:
        return None
    basket_item_id = _basket_item_id_for_excerpt(
        source_strategy=source_strategy,
        excerpt_id=excerpt_id,
    )
    excerpt_fingerprint = excerpt.get("excerpt_fingerprint")
    if basket_item_id is None or excerpt_fingerprint is None:
        return None
    _, reason = _PromotionExcerptEvidence(
        excerpt_text=excerpt_text,
        text_hash=text_hash,
        snippet=snippet,
        snippet_text_hash=excerpt.get("snippet_text_hash"),
        doc_id=doc_id,
        excerpt_id=excerpt_id,
        source_hash=source_hash,
        retrieval_backend=retrieval_backend,
        retrieval_modes=(retrieval_mode,),
        excerpt_fingerprint=excerpt_fingerprint,
    ).check(lambda: (span, None))
    if reason is not None:
        return None
    lookup_query_fingerprint, lookup_result_fingerprint = _fp.build_excerpt_lookup_promotion_fingerprints(
        excerpt_id=excerpt_id,
        doc_id=doc_id,
        source_hash=source_hash,
        excerpt_fingerprint=excerpt.get("excerpt_fingerprint"),
        excerpt_lookup_fingerprint=excerpt_lookup_fingerprint,
        source_strategy=source_strategy,
        retrieval_backend=retrieval_backend,
        retrieval_mode=retrieval_mode,
        lookup_resolution=lookup_resolution,
    )
    provenance = excerpt.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {}
    source_details: dict[str, object] = {}
    lifecycle_status = _first_optional_text(
        excerpt.get("lifecycle_status"), provenance.get("lifecycle_status")
    )
    if lifecycle_status is not None:
        source_details["lifecycle_status"] = lifecycle_status
    for lifecycle_key in _LIFECYCLE_TRANSITION_KEYS:
        lifecycle_value = _first_optional_text(
            excerpt.get(lifecycle_key), provenance.get(lifecycle_key)
        )
        if lifecycle_value is not None:
            source_details[lifecycle_key] = lifecycle_value
    for ref_key in _SOURCE_REF_KEYS:
        ref_value = _first_optional_ref_text(
            excerpt.get(ref_key), provenance.get(ref_key)
        )
        if ref_value is not None:
            source_details[ref_key] = ref_value
    if isinstance(provenance.get("source_ref_scope"), dict):
        source_details["source_ref_scope"] = copy.deepcopy(provenance["source_ref_scope"])
    doc_source_record = _doc_source_record_from_excerpt_citation(
        {
            "doc_id": doc_id,
            "doc_type": doc_type,
            "source_type": source_type,
            "title_hint": title_hint,
            "source_hash": source_hash,
            "doc_fingerprint": doc_fingerprint,
            "doc_identity_fingerprint": excerpt.get("doc_identity_fingerprint"),
            "source_strategy": source_strategy,
            "retrieval_source_strategy": source_strategy,
            "retrieval_backend": retrieval_backend,
            "retrieval_mode": retrieval_mode,
            **source_details,
        }
    )
    return _build_fts_promotion_item(
        basket_item_id=basket_item_id,
        doc_source_record=doc_source_record,
        doc_fingerprint=doc_fingerprint,
        title_hint=title_hint,
        excerpt_id=excerpt_id,
        excerpt_text=excerpt_text,
        claims=_FTSPromotionExcerptClaims.read(excerpt),
        span=span,
        source_strategy=source_strategy,
        basket_promotion_source=_FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE,
        source_details=source_details,
        route_evidence={
            "lookup_resolution": lookup_resolution,
            "result_fingerprint": lookup_result_fingerprint,
            "query_fingerprint": lookup_query_fingerprint,
            "fts_match_query_fingerprint": lookup_query_fingerprint,
            "basket_item_ids": [basket_item_id],
            "basket_promotion_count": 1,
            "basket_promotion_ready": True,
        },
    )


def _excerpt_lookup_basket_promotion_bundle(item: dict[str, object]) -> dict[str, object]:
    """Return the single-excerpt lookup bundle."""

    promotion_item = copy.deepcopy(item)
    basket_item_add_kwargs = [_basket_item_add_kwargs_from_promotion_item(promotion_item)]
    promotion_item_fingerprints = [item["promotion_item_fingerprint"]]
    promotion_bundle_fingerprint = _fp.stable_fingerprint(
        {
            "promotion_target": "context_basket",
            "basket_promotion_source": item.get("basket_promotion_source"),
            "excerpt_lookup_fingerprint": item.get("excerpt_lookup_fingerprint"),
            "promotion_item_fingerprints": promotion_item_fingerprints,
            "basket_promotion_item_fingerprints": promotion_item_fingerprints,
        }
    )
    return {
        "promotion_target": "context_basket",
        "basket_promotion_source": item.get("basket_promotion_source"),
        "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
        "retrieval_backend": item.get("retrieval_backend"),
        "retrieval_mode": item.get("retrieval_mode"),
        "retrieval_policy": copy.deepcopy(item.get("retrieval_policy")),
        "lookup_resolution": item.get("lookup_resolution"),
        "excerpt_lookup_fingerprint": item.get("excerpt_lookup_fingerprint"),
        "promotion_item_count": 1,
        "promotion_items": [promotion_item],
        "basket_promotion_items": [copy.deepcopy(item)],
        "basket_promotion_count": 1,
        "basket_promotion_ready": True,
        "basket_item_ids": [item["basket_item_id"]],
        "basket_item_fingerprints": [item["basket_item_fingerprint"]],
        "promotion_item_fingerprints": promotion_item_fingerprints,
        "basket_promotion_item_fingerprints": list(promotion_item_fingerprints),
        "basket_item_add_kwargs": basket_item_add_kwargs,
        "promotion_bundle_fingerprint": promotion_bundle_fingerprint,
    }
