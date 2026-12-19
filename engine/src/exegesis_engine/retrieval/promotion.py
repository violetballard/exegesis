"""Basket promotion: its vocabulary, the admission of a promotion item, and the promotion check.

A promotion item carries one keyword excerpt of a retrieval result into the
context basket.  This module holds every rule on that path: the closed table
of keys and value kinds an item may carry, the admission function that
validates an item and returns the basket fields it admits, the document
source record an item embeds, the check that decides which hits of a result
may be promoted, and the builder of the items for those hits.  None of it uses
service state.  The functions that take a ``result`` are bound as methods of
RetrievalResult; they call the result's own methods, so a caller that
replaces one of those on the result is still the one that runs.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import math
import re
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Literal, cast

from exegesis_engine.retrieval import fingerprints as _fp
from exegesis_engine.retrieval.constants import (
    FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE as _FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE,
    FTS_PROMOTION_RETRIEVAL_BACKENDS as _FTS_PROMOTION_RETRIEVAL_BACKENDS,
    RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES as _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES,
    SOURCE_REF_KEYS as _SOURCE_REF_KEYS,
    SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES as _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES,
    basket_item_id_for_excerpt as _basket_item_id_for_excerpt,
)
from exegesis_engine.retrieval.models import (
    RetrievalDocHit,
    RetrievalHit,
    RetrievalQuery,
    _FTS_SOURCE_STRATEGY,
    _SUPPORTED_RETRIEVAL_INTENTS,
    _date_range_list,
    _optional_text,
    _query_constraints_snapshot,
    _required_compact_text,
)
from exegesis_engine.retrieval.payload import RETRIEVAL_DEMO_PATH_STEPS
from exegesis_engine.retrieval.provenance_records import (
    DocumentFingerprintClaims,
    ExcerptFingerprintClaims,
    FinalRankProvenance,
)

if TYPE_CHECKING:
    from exegesis_engine.retrieval.results import RetrievalResult

# The four optional values that record a document's last lifecycle
# transition.  Each is copied only when it is a string, in this order.
_LIFECYCLE_TRANSITION_KEYS = (
    "lifecycle_updated_at",
    "lifecycle_transition_fingerprint",
    "lifecycle_transition_source_hash",
    "lifecycle_previous_status",
)

_DEFAULT_DOC_LIFECYCLE_STATUS = "current"
_ALLOWED_DOC_LIFECYCLE_STATUSES = _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES | {
    _DEFAULT_DOC_LIFECYCLE_STATUS,
    "changed",
    "restored",
    "needs_review",
}
_DOC_LIFECYCLE_STATUS_ALIASES = {
    "archive": "archived",
    "delete": "logically_deleted",
    "hide": "hidden",
    "logical_delete": "logically_deleted",
    "permanent_delete": "permanently_deleted",
    "permanent_deleted": "permanently_deleted",
    "purge": "purged",
    "restore": "restored",
    "soft_delete": "logically_deleted",
    "soft_deleted": "logically_deleted",
    "source_delete": "source_deleted",
    "tombstone": "tombstoned",
    "trash": "trashed",
}
_FTS_RESULT_BASKET_PROMOTION_SOURCE = "fts_retrieval_result"

# The promotion values an excerpt lookup copies into its provenance when the
# excerpt is promotable.
_EXCERPT_LOOKUP_PROMOTION_PROVENANCE_KEYS = (
    "basket_promotion_source",
    "basket_item_fingerprint",
    "promotion_item_fingerprint",
    "doc_source_record",
    "doc_source_record_fingerprint",
    "basket_item_id",
    "basket_item_ids",
    "basket_item_fingerprints",
    "basket_promotion_item",
    "basket_promotion_items",
    "retrieval_basket_promotion_bundle",
)
_SUPPORTED_FTS_BASKET_PROMOTION_SOURCES = frozenset(
    {
        _FTS_RESULT_BASKET_PROMOTION_SOURCE,
        _FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE,
    }
)

# Promotion payloads cross into durable basket lifecycle metadata.  Keep that
# boundary closed to caller-invented fields: fingerprints can prove a value was
# not changed, but they cannot prove an unknown value is content-free.
#
# Every key a promotion item may carry, with the kind of value it may hold.
# The allowed key set is derived from this table, so no key can be admitted
# without a rule.  The kinds:
#   required_text     a non-empty string without leading or trailing whitespace
#   required_digest   a lowercase hex SHA-256 digest (the fingerprints this
#                     function recomputes stay required_text: equality with
#                     the recomputed value already makes them digests)
#   required_content  a non-empty string kept as written (excerpt text)
#   text              absent, None, or a non-empty string without leading or
#                     trailing whitespace
#   bounded_text      as text, no longer than _PROMOTION_TEXT_MAX_CHARS gives
#   digest            absent, None, or a lowercase hex SHA-256 digest
#   vocabulary        absent, None, or one of _PROMOTION_FIELD_VOCABULARIES[key]
#   timestamp         absent, None, or an ISO 8601 date and time
#   ref               absent, None, an int, or a non-empty string without
#                     leading or trailing whitespace
#   number            absent, None, or a finite int or float
#   count             absent, None, or a non-negative int
#   flag              absent, None, or a bool
#   positive_count    absent, None, or a positive int
#   text_list         absent, None, or a list or tuple of strings that are not
#                     empty or only whitespace (kept as written)
#   date_pair         absent, None, or a two-item list or tuple whose items
#                     are strings, ints or None
#   clean_date_pair   as date_pair, its strings without leading or trailing
#                     whitespace
#   mapping           absent, None, or a dict holding only the keys
#                     _PROMOTION_MAPPING_KEY_KINDS[key] lists, each value of
#                     the kind given there
#   rule              a fixed value or a structure tied to other fields,
#                     checked by its own code in
#                     _basket_item_add_kwargs_from_promotion_item
# A list kind is stored as a list, a mapping as the keys it carried, each in
# its stored form; every other kind is stored as given.
# The required kinds are checked in table order.  Only the excerpt text, the
# snippet (which must equal it), the title hint, the identifiers and the
# query scope can hold free text; every other value is a digest, a number or
# a word from a fixed vocabulary.  None of this authenticates an item: every
# digest is an unkeyed hash of values the item carries, so a passing item is
# consistent with itself, not proven to come from this service.
_BASKET_PROMOTION_ITEM_KEY_KINDS: dict[str, str] = {
    "item_id": "required_text",
    "basket_item_id": "required_text",
    "doc_id": "required_text",
    "excerpt_id": "required_text",
    "excerpt_text": "required_content",
    "snippet": "required_content",
    "source_hash": "required_digest",
    "doc_fingerprint": "required_digest",
    "doc_identity_fingerprint": "required_digest",
    "doc_source_record_fingerprint": "required_text",
    "excerpt_fingerprint": "required_text",
    "excerpt_lookup_fingerprint": "required_text",
    "excerpt_text_hash": "required_text",
    "snippet_text_hash": "required_text",
    "basket_item_fingerprint": "required_text",
    "promotion_item_fingerprint": "required_text",
    "query_fingerprint": "required_digest",
    "fts_match_query_fingerprint": "required_digest",
    "result_fingerprint": "required_digest",
    "doc_type": "text",
    "source_type": "text",
    "title_hint": "text",
    "hash": "digest",
    "lifecycle_status": "vocabulary",
    "lifecycle_previous_status": "vocabulary",
    "lifecycle_updated_at": "timestamp",
    "lifecycle_filter_fingerprint": "digest",
    "lifecycle_transition_fingerprint": "digest",
    "lifecycle_transition_source_hash": "digest",
    "lookup_resolution": "vocabulary",
    "query_constraints_fingerprint": "digest",
    "query_intent": "vocabulary",
    "query_scope": "bounded_text",
    "retrieval_evidence_fingerprint": "digest",
    "retrieval_resolution": "vocabulary",
    "doc_version": "ref",
    "block_id": "ref",
    "anchor_id": "ref",
    "chunk_id": "ref",
    "model_run_id": "ref",
    "accepted_model_run_id": "ref",
    "rank": "number",
    "doc_rank": "number",
    "fts_rank": "number",
    "score": "number",
    "match_count": "count",
    "basket_promotion_count": "count",
    "basket_promotion_ready": "flag",
    "query_date_range": "clean_date_pair",
    "citation_status": "mapping",
    "query_constraints": "mapping",
    "retrieval_policy": "mapping",
    "basket_item_fingerprints": "rule",
    "basket_item_ids": "rule",
    "basket_promotion_source": "rule",
    "canonical_demo_path_steps": "rule",
    "doc_source_record": "rule",
    "item_type": "rule",
    "matched_terms": "rule",
    "retrieval_backend": "rule",
    "retrieval_mode": "rule",
    "retrieval_source_strategy": "rule",
    "source_ref_scope": "rule",
    "source_strategy": "rule",
    "span": "rule",
}
_ALLOWED_BASKET_PROMOTION_ITEM_KEYS = frozenset(_BASKET_PROMOTION_ITEM_KEY_KINDS)
_REQUIRED_BASKET_PROMOTION_TEXT_FIELDS = tuple(
    key
    for key, kind in _BASKET_PROMOTION_ITEM_KEY_KINDS.items()
    if kind in ("required_text", "required_digest", "required_content")
)

# The same table for the document source record a promotion item embeds.
# Every value of the record must also be a JSON primitive.  Its digests need
# no digest kind: the record's fingerprint is recomputed, and its source hash
# and document fingerprints must equal the item's own, which are checked.
_DOC_SOURCE_RECORD_KEY_KINDS: dict[str, str] = {
    "doc_id": "required_text",
    "doc_type": "required_text",
    "source_type": "required_text",
    "source_hash": "required_text",
    "doc_fingerprint": "required_text",
    "doc_identity_fingerprint": "required_text",
    "source_strategy": "required_text",
    "retrieval_source_strategy": "required_text",
    "retrieval_backend": "required_text",
    "retrieval_mode": "required_text",
    "doc_source_record_fingerprint": "required_text",
    "title_hint": "text",
    "lifecycle_status": "vocabulary",
    **dict.fromkeys(_SOURCE_REF_KEYS, "ref"),
}
_ALLOWED_DOC_SOURCE_RECORD_KEYS = frozenset(_DOC_SOURCE_RECORD_KEY_KINDS)
_REQUIRED_DOC_SOURCE_RECORD_TEXT_FIELDS = tuple(
    key
    for key, kind in _DOC_SOURCE_RECORD_KEY_KINDS.items()
    if kind in ("required_text", "required_digest")
)

# The values every producer writes for the vocabulary kind: the query intents
# RetrievalQuery accepts, the four resolutions of the retrieval pipeline, the
# one lookup resolution, and the canonical lifecycle statuses (aliases are
# normalized before they are stored, so a stored alias is refused).
_PROMOTION_FIELD_VOCABULARIES: dict[str, frozenset[str]] = {
    "query_intent": frozenset(_SUPPORTED_RETRIEVAL_INTENTS),
    "retrieval_resolution": frozenset({"fts_only", "hybrid", "hybrid_fts_fallback", "hybrid_no_vector_hits"}),
    "lookup_resolution": frozenset({"fts"}),
    "lifecycle_status": frozenset(_ALLOWED_DOC_LIFECYCLE_STATUSES),
    "lifecycle_previous_status": frozenset(_ALLOWED_DOC_LIFECYCLE_STATUSES),
}

# The longest value of the bounded_text kind: RetrievalQuery's own limit.
_PROMOTION_TEXT_MAX_CHARS: dict[str, int] = {"query_scope": 100}
_SHA256_HEX_DIGEST_RE = re.compile(r"[0-9a-f]{64}")

# How a promotion item's own fields relate to its document source record.
# These must equal the record's value when the item carries them as text:
_PROMOTION_FIELDS_MATCHING_DOC_SOURCE_RECORD = (
    "doc_id",
    "doc_type",
    "source_type",
    "source_hash",
    "doc_fingerprint",
    "doc_identity_fingerprint",
    "source_strategy",
    "retrieval_source_strategy",
    "retrieval_backend",
    "retrieval_mode",
)

# These must equal the record's value, absence included:
_PROMOTION_FIELDS_EQUAL_TO_DOC_SOURCE_RECORD = ("title_hint", "lifecycle_status")

# These document-level references must equal the record's value and type,
# absence included:
_PROMOTION_REFS_EQUAL_TO_DOC_SOURCE_RECORD = ("doc_version", "model_run_id", "accepted_model_run_id")

# The keys, and their kinds, of each mapping a promotion item may carry; no
# other key is admitted.  A stored mapping keeps its keys in this order.  The
# policy's backend and mode must also equal the item's own (a rule).
_PROMOTION_MAPPING_KEY_KINDS: dict[str, dict[str, str]] = {
    "query_constraints": {
        "max_results": "positive_count",
        "doc_types": "text_list",
        "date_range": "date_pair",
        "require_citations": "flag",
        "section_hint": "text",
        "prefer_exact_matches": "flag",
    },
    "retrieval_policy": {
        "active_strategy_ids": "text_list",
        "deferred_strategy_ids": "text_list",
        "retrieval_backend": "text",
        "retrieval_mode": "text",
    },
    "citation_status": {
        "required": "flag",
        "available": "flag",
        "satisfied": "flag",
        "doc_count": "count",
        "excerpt_count": "count",
    },
}


def _is_finite_number(value: object) -> bool:
    """Return True for an int or a float that is finite and fits a float.

    ``math.isfinite`` converts an int to a float before testing it and raises
    OverflowError for one too large to convert.  Such a value is no usable
    rank or score, so it is reported as not finite instead of raising.
    """

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _matched_terms_rejection_reason(
    matched_terms: tuple[str, ...],
    match_count: object,
    *,
    require_match_count: bool,
    excerpt_text: str | None,
    query_terms: tuple[str, ...] | None = None,
) -> str | None:
    # Check canonical words before distinctness so case variants cannot conceal duplicates.
    if any(not _fp.is_canonical_query_term(term) for term in matched_terms):
        return "noncanonical_matched_terms"
    if len(set(matched_terms)) != len(matched_terms):
        return "duplicate_matched_terms"
    if (require_match_count or match_count is not None) and (
        not isinstance(match_count, int)
        or isinstance(match_count, bool)
        or match_count != len(matched_terms)
    ):
        return "stale_match_count"
    expected_terms = matched_terms if query_terms is None else query_terms
    if excerpt_text is not None and _fp.matched_query_terms(expected_terms, excerpt_text) != matched_terms:
        return "stale_matched_terms"
    return None


def _fts_hit_match_rejection_reason(
    *,
    rank: object,
    fts_rank: object,
    matched_terms: object,
    match_count: object,
    excerpt_text: str | None = None,
    query_terms: tuple[str, ...] | None = None,
    final_rank_claims: tuple[object, ...] = (),
) -> str | None:
    if FinalRankProvenance.read_rank(rank, *final_rank_claims) is None:
        return "invalid_rank"
    if fts_rank is not None and not _is_finite_number(fts_rank):
        return "invalid_fts_rank"
    if (
        not isinstance(matched_terms, list)
        or not matched_terms
        or any(not isinstance(term, str) or not term for term in matched_terms)
    ):
        return "missing_matched_terms"
    return _matched_terms_rejection_reason(
        tuple(matched_terms),
        match_count,
        require_match_count=True,
        excerpt_text=excerpt_text,
        query_terms=query_terms,
    )


def _promotion_match_and_text_rejection_reason(
    match_reason: str | None,
    excerpt_text: str | None,
    excerpt_text_hash: object,
) -> str | None:
    """Order the match and excerpt digest checks once their inputs are available."""
    if match_reason is not None:
        return match_reason
    if not excerpt_text:
        return "missing_excerpt_text"
    if excerpt_text_hash != hashlib.sha256(excerpt_text.encode("utf-8")).hexdigest():
        return "stale_excerpt_text_hash"
    return None


def _promotion_fts_routing_rejection_reason(
    source_strategies: tuple[object, ...],
    retrieval_backend: object,
    retrieval_mode: object,
) -> str | None:
    if any(strategy != _FTS_SOURCE_STRATEGY for strategy in source_strategies):
        return "non_fts_source_strategy"
    if retrieval_backend not in _FTS_PROMOTION_RETRIEVAL_BACKENDS:
        return "non_fts_backend"
    if not isinstance(retrieval_mode, str) or retrieval_mode not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES:
        return "non_fts_mode"
    return None


def _promotion_snippet_rejection_reason(
    excerpt_text: str,
    excerpt_text_hash: str,
    snippet: str | None,
    snippet_text_hash: object,
    *,
    verify_supplied_snippet_digest: bool = False,
) -> str | None:
    if snippet is not None and snippet != excerpt_text:
        # At serialized boundaries the digest is a claim about the bytes supplied
        # as the snippet. Preserve that refusal before testing excerpt equality.
        if verify_supplied_snippet_digest and snippet_text_hash != hashlib.sha256(snippet.encode("utf-8")).hexdigest():
            return "stale_snippet_text_hash"
        return "stale_snippet"
    if snippet_text_hash != excerpt_text_hash:
        return "stale_snippet_text_hash"
    return None


@dataclass(frozen=True)
class _VerifiedPromotionDocumentRefusals:
    """Document disagreements established independently of the disputed offer."""

    lifecycle: str | None = None
    source_record: str | None = None


def _promotion_evidence_rejection_reason(
    *,
    match_refusal: str | None = None,
    document: _VerifiedPromotionDocumentRefusals | None = None,
    snippet_refusal: str | None = None,
) -> str | None:
    """Order comparable claims once the caller has established their authority."""
    if match_refusal is not None:
        return match_refusal
    if document is not None:
        return document.lifecycle or document.source_record or snippet_refusal
    return snippet_refusal


def _promotion_doc_source_record_fingerprint(record: Mapping[str, object]) -> str:
    return _fp.stable_fingerprint(
        {key: value for key, value in record.items() if key != "doc_source_record_fingerprint"}
    )


def _promotion_excerpt_fingerprint_rejection_reason(
    *,
    doc_id: str,
    excerpt_id: str | None,
    source_hash: str,
    span: dict[str, object],
    text_hash: str,
    retrieval_backend: str,
    retrieval_modes: tuple[str, ...],
    excerpt_fingerprint: object,
    excerpt_lookup_fingerprint: object,
) -> str | None:
    if excerpt_fingerprint is not None and excerpt_fingerprint != _fp.build_excerpt_fingerprint(
        doc_id=doc_id, excerpt_id=excerpt_id, span=span, text_hash=text_hash, source_hash=source_hash,
    ):
        return "stale_excerpt_fingerprint"
    if excerpt_lookup_fingerprint is not None and not any(
        excerpt_lookup_fingerprint == _fp.build_excerpt_lookup_fingerprint(
            excerpt_id=excerpt_id,
            doc_id=doc_id,
            source_hash=source_hash,
            span=span,
            text_hash=text_hash,
            source_strategy=_FTS_SOURCE_STRATEGY,
            retrieval_backend=retrieval_backend,
            retrieval_mode=mode,
            lookup_resolution="fts",
        )
        for mode in retrieval_modes
    ):
        return "stale_excerpt_lookup_fingerprint"
    return None


@dataclass(frozen=True)
class _PromotionExcerptEvidence:
    """Comparable excerpt claims after the route establishes its source authority."""

    excerpt_text: str
    text_hash: str
    snippet: str | None
    snippet_text_hash: object
    doc_id: str | None
    excerpt_id: str | None
    source_hash: str | None
    retrieval_backend: str
    retrieval_modes: tuple[str, ...]
    excerpt_fingerprint: object
    excerpt_lookup_fingerprint: object = None

    def check(
        self,
        read_span: Callable[[], tuple[dict[str, object] | None, str | None]],
        *,
        snippet_form: Literal["issued", "supplied", "sparse"] = "issued",
        document_refusals: _VerifiedPromotionDocumentRefusals | None = None,
    ) -> tuple[dict[str, object] | None, str | None]:
        """Check snippet, span, and fingerprints in their common order.

        Span readers retain each route's own representational requirements.
        Raw replay can prioritize an independently bound document refusal over
        a conflicting snippet; its caller retains the other replay priorities.
        """
        if snippet_form != "sparse" or self.snippet is not None:
            if snippet_form == "sparse" and self.snippet_text_hash is None:
                return None, "missing_snippet_text_hash"
            reason = _promotion_snippet_rejection_reason(
                self.excerpt_text,
                self.text_hash,
                self.snippet,
                self.snippet_text_hash,
                verify_supplied_snippet_digest=snippet_form != "issued",
            )
            if reason is not None:
                if snippet_form == "sparse" and reason == "stale_snippet":
                    reason = "incomplete_sparse_promotion_provenance"
                return None, _promotion_evidence_rejection_reason(
                    document=document_refusals, snippet_refusal=reason,
                )
        span, reason = read_span()
        if reason is not None:
            return None, reason
        if self.doc_id is None:
            return None, "missing_doc_id"
        if self.excerpt_id is None:
            return None, "missing_excerpt_id"
        if self.source_hash is None:
            return None, "missing_source_hash"
        assert span is not None
        reason = _promotion_excerpt_fingerprint_rejection_reason(
            doc_id=self.doc_id,
            excerpt_id=self.excerpt_id,
            source_hash=self.source_hash,
            span=span,
            text_hash=self.text_hash,
            retrieval_backend=self.retrieval_backend,
            retrieval_modes=self.retrieval_modes,
            excerpt_fingerprint=self.excerpt_fingerprint,
            excerpt_lookup_fingerprint=self.excerpt_lookup_fingerprint,
        )
        return span, reason


def _read_admission_span(raw_span: object) -> tuple[dict[str, object] | None, str | None]:
    if not isinstance(raw_span, dict):
        return None, "missing_span"
    if set(raw_span.keys()) != {"char_range"}:
        return None, "unexpected_span_fields"
    char_range = raw_span.get("char_range")
    if not isinstance(char_range, dict) or set(char_range.keys()) != {"start", "end"}:
        return None, "unexpected_span_range_fields"
    span = _fp.canonicalize_span(raw_span)
    if span is None:
        return None, "invalid_span"
    return span, None


def _read_live_promotion_span(
    hit_span: object, provenance_span: object,
) -> tuple[dict[str, object] | None, str | None]:
    if hit_span is None or provenance_span is None:
        return None, "missing_span"
    canonical_hit_span = _fp.canonicalize_span(hit_span)
    canonical_provenance_span = _fp.canonicalize_span(provenance_span)
    if canonical_hit_span is None or canonical_provenance_span is None:
        return None, "invalid_span"
    if canonical_hit_span != canonical_provenance_span:
        return None, "stale_span"
    return canonical_provenance_span, None


_PROMOTION_RULE_MESSAGES = {
    "noncanonical_matched_terms": "matched_terms elements must be casefolded words of the excerpt",
    "duplicate_matched_terms": "matched_terms must not repeat a term",
    "stale_match_count": "match_count must equal the number of matched_terms",
    "stale_matched_terms": "matched_terms elements must be casefolded words of the excerpt",
    "missing_excerpt_text": "must carry a non-empty excerpt_text",
    "stale_excerpt_text_hash": "excerpt_text_hash is stale",
    "stale_snippet": "snippet must equal excerpt_text",
    "stale_snippet_text_hash": "snippet_text_hash is stale",
    "missing_span": "must carry a valid span dictionary",
    "unexpected_span_fields": "span contains forbidden fields",
    "unexpected_span_range_fields": "span char_range contains forbidden fields",
    "invalid_span": "span char_range start/end must be non-negative integers with start < end",
    "stale_excerpt_fingerprint": "excerpt_fingerprint is stale",
    "stale_excerpt_lookup_fingerprint": "excerpt_lookup_fingerprint is stale",
}


def _source_type_from_provenance(provenance: Mapping[str, object]) -> str | None:
    return _optional_text(provenance.get("source_type"))


def _first_optional_text(*values: object) -> str | None:
    for value in values:
        text = _optional_text(value)
        if text is not None:
            return text
    return None


def _first_text_as_stored(*values: object) -> str | None:
    """Return the first non-blank string exactly as it is stored.

    Excerpt text and snippets are hashed, measured and promoted as stored, and
    a keyword segment can begin or end with whitespace.  Selecting one with
    ``_first_optional_text`` would return a trimmed copy that no longer matches
    the recorded hash or the excerpt it is compared with.
    """

    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return None


def _optional_ref_text(value: object) -> str | None:
    if value is not None and isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        if text:
            return text
    return None


def _first_optional_ref_text(*values: object) -> str | None:
    for value in values:
        text = _optional_ref_text(value)
        if text is not None:
            return text
    return None


def _is_valid_ref_value(value: object) -> bool:
    """Return True if value is None or a valid non-empty, non-whitespace-padded string or integer reference."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, str):
        return len(value) > 0 and value == value.strip()
    return False


def _provenance_text_hash(provenance: Mapping[str, object]) -> object:
    """Return a hit's excerpt text hash, falling back to its plain hash key."""
    return provenance.get("excerpt_text_hash") or provenance.get("hash")


def _present_text_values(values: Iterator[object]) -> list[str]:
    normalized: list[str] = []
    for value in values:
        text = _optional_text(value)
        if text is not None:
            normalized.append(text)
    return normalized


def _hit_fingerprint_lists(
    documents: list[DocumentFingerprintClaims],
    excerpts: list[ExcerptFingerprintClaims],
) -> dict[str, list[str]]:
    """Summarize ordered fingerprint claims, omitting absent and non-text values."""
    return {
        "doc_fingerprints": _present_text_values(claims.doc_fingerprint for claims in documents),
        "doc_identity_fingerprints": _present_text_values(
            claims.doc_identity_fingerprint for claims in documents
        ),
        "doc_source_record_fingerprints": _present_text_values(
            claims.doc_source_record_fingerprint for claims in documents
        ),
        "top_excerpt_fingerprints": _present_text_values(
            claims.top_excerpt_fingerprint for claims in documents
        ),
        "top_basket_item_ids": _present_text_values(claims.top_basket_item_id for claims in documents),
        "top_excerpt_lookup_fingerprints": _present_text_values(
            claims.top_excerpt_lookup_fingerprint for claims in documents
        ),
        "top_excerpt_text_hashes": _present_text_values(
            claims.top_excerpt_text_hash for claims in documents
        ),
        "excerpt_fingerprints": _present_text_values(claims.excerpt_fingerprint for claims in excerpts),
        "excerpt_lookup_fingerprints": _present_text_values(
            claims.excerpt_lookup_fingerprint for claims in excerpts
        ),
        "excerpt_text_hashes": _present_text_values(claims.excerpt_text_hash for claims in excerpts),
    }


def _normalize_lifecycle_status(value: object, *, field_name: str = "lifecycle_status") -> str:
    normalized = _required_compact_text(value, field_name=field_name).casefold()
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")
    normalized = _DOC_LIFECYCLE_STATUS_ALIASES.get(normalized, normalized)
    if normalized not in _ALLOWED_DOC_LIFECYCLE_STATUSES:
        raise ValueError(f"unsupported {field_name}: {normalized}")
    return normalized


def _promotion_lifecycle_rejection_reason(*lifecycle_values: object) -> str | None:
    """Check the stated statuses using the current lifecycle vocabulary."""
    normalized_lifecycle_statuses: list[str] = []
    for lifecycle_value in lifecycle_values:
        if lifecycle_value is None:
            continue
        try:
            normalized_lifecycle_status = _normalize_lifecycle_status(lifecycle_value)
        except (ValueError, TypeError):
            return "invalid_lifecycle_status"
        if normalized_lifecycle_status in _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES:
            return "excluded_lifecycle_status"
        normalized_lifecycle_statuses.append(normalized_lifecycle_status)
    if len(set(normalized_lifecycle_statuses)) > 1:
        return "stale_lifecycle_status"
    return None


def _basket_item_ids_from_items(items: list[dict[str, object]]) -> list[str]:
    return [
        str(item["basket_item_id"])
        for item in items
        if _optional_text(item.get("basket_item_id")) is not None
    ]


def _basket_item_ids_from_hits(hits: list["RetrievalHit"]) -> list[str]:
    return [
        basket_item_id
        for hit in hits
        if (
            basket_item_id := _basket_item_id_for_excerpt(
                source_strategy=hit.source_strategy,
                excerpt_id=hit.excerpt_id,
            )
        )
        is not None
    ]


def _is_clean_text(value: object) -> bool:
    """Whether value is a non-empty string without leading or trailing whitespace."""
    return isinstance(value, str) and bool(value) and value == value.strip()


def _is_iso_datetime(value: str) -> bool:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _check_promotion_value_kind(owner: str, key: str, kind: str, value: object) -> None:
    """Raise ValueError unless value is absent or a value of an optional kind.

    ``owner`` begins the message.  The required kinds and ``rule`` are checked
    by the admission function itself, so they pass here.
    """
    if value is None:
        return
    if kind in ("required_digest", "digest"):
        if not isinstance(value, str) or _SHA256_HEX_DIGEST_RE.fullmatch(value) is None:
            raise ValueError(f"{owner} {key} must be a lowercase hex SHA-256 digest")
    elif kind in ("text", "bounded_text"):
        if not _is_clean_text(value):
            raise ValueError(f"{owner} {key} must be a non-empty string without leading or trailing whitespace")
        if kind == "bounded_text" and len(cast(str, value)) > _PROMOTION_TEXT_MAX_CHARS[key]:
            raise ValueError(f"{owner} {key} must not exceed {_PROMOTION_TEXT_MAX_CHARS[key]} characters")
    elif kind == "vocabulary":
        if not isinstance(value, str) or value not in _PROMOTION_FIELD_VOCABULARIES[key]:
            raise ValueError(f"{owner} {key} is not a recognised value")
    elif kind == "timestamp":
        if not _is_clean_text(value) or not _is_iso_datetime(cast(str, value)):
            raise ValueError(f"{owner} {key} must be an ISO 8601 date and time")
    elif kind == "ref":
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError(f"{owner} {key} must be a valid reference string or integer")
        if isinstance(value, str) and not _is_clean_text(value):
            raise ValueError(f"{owner} {key} must not contain leading or trailing whitespace")
    elif kind == "number":
        if not _is_finite_number(value):
            raise ValueError(f"{owner} {key} must be a finite number")
    elif kind == "count":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{owner} {key} must be a non-negative integer")
    elif kind == "flag":
        if not isinstance(value, bool):
            raise ValueError(f"{owner} {key} must be a boolean")
    elif kind == "positive_count":
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{owner} {key} must be a positive integer")
    elif kind == "text_list":
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{owner} {key} must be a list or tuple")
        for elem in value:
            if not isinstance(elem, str) or not elem.strip():
                raise ValueError(f"{owner} {key} elements must be non-empty strings")
    elif kind in ("date_pair", "clean_date_pair"):
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError(f"{owner} {key} must be a 2-element list or tuple")
        for elem in value:
            if elem is None:
                continue
            if isinstance(elem, bool) or not isinstance(elem, (str, int)):
                raise ValueError(f"{owner} {key} elements must be string, int, or None")
            if kind == "clean_date_pair" and isinstance(elem, str) and not _is_clean_text(elem):
                raise ValueError(f"{owner} {key} string elements must not contain whitespace padding")
    elif kind == "mapping":
        if not isinstance(value, dict):
            raise ValueError(f"{owner} {key} must be a dict")
        kinds = _PROMOTION_MAPPING_KEY_KINDS[key]
        unexpected_keys = set(value).difference(kinds)
        if unexpected_keys:
            fields = ", ".join(sorted(str(field) for field in unexpected_keys))
            raise ValueError(f"{owner} {key} contains forbidden keys: {fields}")
        for sub_key, sub_kind in kinds.items():
            if sub_key in value:
                _check_promotion_value_kind(f"{owner} {key}", sub_key, sub_kind, value[sub_key])


def _promotion_value_as_stored(key: str, kind: str, value: object) -> object:
    """Return the stored form of a value _check_promotion_value_kind accepted."""
    if value is None:
        return None
    if kind == "text_list":
        return [str(elem) for elem in cast("list[object] | tuple[object, ...]", value)]
    if kind in ("date_pair", "clean_date_pair"):
        return list(cast("list[object] | tuple[object, ...]", value))
    if kind == "mapping":
        mapping = cast("dict[str, object]", value)
        return {
            sub_key: _promotion_value_as_stored(sub_key, sub_kind, mapping[sub_key])
            for sub_key, sub_kind in _PROMOTION_MAPPING_KEY_KINDS[key].items()
            if sub_key in mapping
        }
    return value


_STALE_PROMOTION_QUERY_DATE_RANGE = "stale_query_date_range"


def _promotion_query_date_range_conflict(
    item: Mapping[str, object],
    *,
    expected: list[object] | None = None,
) -> tuple[list[object], ...] | None:
    """Return date claims that disagree with each other or with a proven range."""
    constraints = item.get("query_constraints")
    top_level = item.get("query_date_range")
    nested = constraints.get("date_range") if isinstance(constraints, dict) else None
    claims: list[list[object]] = []
    try:
        if top_level is not None:
            _check_promotion_value_kind("promotion_item", "query_date_range", "clean_date_pair", top_level)
            claims.append(list(cast("list[object] | tuple[object, ...]", top_level)))
        if nested is not None:
            _check_promotion_value_kind("promotion_item query_constraints", "date_range", "date_pair", nested)
            claims.append(list(cast("list[object] | tuple[object, ...]", nested)))
    except ValueError:
        return None
    if not claims:
        return None
    reference = expected if expected is not None else claims[0]
    return tuple(claims) if any(claim != reference for claim in claims) else None


def _basket_item_add_kwargs_from_promotion_item(
    promotion_item: dict[str, object],
) -> dict[str, object]:
    unexpected_fields = set(promotion_item).difference(
        _ALLOWED_BASKET_PROMOTION_ITEM_KEYS
    )
    if unexpected_fields:
        fields = ", ".join(sorted(str(field) for field in unexpected_fields))
        raise ValueError(f"promotion_item contains forbidden fields: {fields}")
    for field_name in _REQUIRED_BASKET_PROMOTION_TEXT_FIELDS:
        val = promotion_item.get(field_name)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"promotion_item must carry a non-empty {field_name}")
        if _BASKET_PROMOTION_ITEM_KEY_KINDS[field_name] != "required_content" and val != val.strip():
            raise ValueError(f"promotion_item {field_name} must not contain leading or trailing whitespace")
    # Every optional value, list and mapping is refused here when it has the
    # wrong shape, so that the comparisons below, which read text tolerantly,
    # cannot let a list or a mapping skip them and enter the stored payload.
    for key, kind in _BASKET_PROMOTION_ITEM_KEY_KINDS.items():
        _check_promotion_value_kind("promotion_item", key, kind, promotion_item.get(key))
    basket_item_id = cast(str, promotion_item["basket_item_id"])
    if promotion_item["item_id"] != basket_item_id:
        raise ValueError("promotion_item item_id must match basket_item_id")
    expected_basket_item_id = _basket_item_id_for_excerpt(
        source_strategy=promotion_item.get("source_strategy"),
        excerpt_id=promotion_item.get("excerpt_id"),
    )
    if basket_item_id != expected_basket_item_id:
        raise ValueError("promotion_item basket_item_id must match FTS excerpt_id")
    routing_reason = _promotion_fts_routing_rejection_reason(
        (promotion_item.get("source_strategy"), promotion_item.get("retrieval_source_strategy")),
        promotion_item.get("retrieval_backend"),
        promotion_item.get("retrieval_mode"),
    )
    if routing_reason == "non_fts_source_strategy":
        if promotion_item.get("source_strategy") != _FTS_SOURCE_STRATEGY:
            raise ValueError("promotion_item must come from FTS source_strategy")
        raise ValueError("promotion_item must carry FTS retrieval_source_strategy")
    if routing_reason == "non_fts_backend":
        raise ValueError("promotion_item must carry sqlite_fts retrieval_backend")
    if routing_reason == "non_fts_mode":
        raise ValueError("promotion_item must carry fts_first retrieval_mode (or hybrid)")
    basket_promotion_source = promotion_item.get("basket_promotion_source")
    if (
        not isinstance(basket_promotion_source, str)
        or basket_promotion_source not in _SUPPORTED_FTS_BASKET_PROMOTION_SOURCES
    ):
        raise ValueError("promotion_item must carry FTS basket_promotion_source")
    if promotion_item.get("item_type") != "excerpt":
        raise ValueError("promotion_item must carry excerpt item_type")
    excerpt_text = cast(str, promotion_item["excerpt_text"])
    canonical_matched_terms: list[str] | None = None
    match_reason = None
    matched_terms = promotion_item.get("matched_terms")
    if matched_terms is not None:
        # Shape was checked before comparing claims.
        terms = cast("list[str] | tuple[str, ...]", matched_terms)
        match_reason = _matched_terms_rejection_reason(
            tuple(terms),
            promotion_item.get("match_count"),
            require_match_count=False,
            excerpt_text=excerpt_text,
        )
        canonical_matched_terms = [str(term) for term in terms]

    excerpt_text_hash = cast(str, promotion_item["excerpt_text_hash"])
    reason = _promotion_match_and_text_rejection_reason(match_reason, excerpt_text, excerpt_text_hash)
    if reason is not None:
        detail = _PROMOTION_RULE_MESSAGES[reason]
        if match_reason is not None:
            detail = f"{detail} ({reason})"
        raise ValueError(f"promotion_item {detail}")
    hash_val = promotion_item.get("hash")
    if hash_val is not None and hash_val != excerpt_text_hash:
        raise ValueError("promotion_item hash must match excerpt_text_hash")

    doc_source_record = promotion_item.get("doc_source_record")
    if not isinstance(doc_source_record, dict) or not doc_source_record:
        raise ValueError("promotion_item must carry a non-empty doc_source_record")
    unexpected_dsr_fields = set(doc_source_record.keys()).difference(_ALLOWED_DOC_SOURCE_RECORD_KEYS)
    if unexpected_dsr_fields:
        fields = ", ".join(sorted(str(field) for field in unexpected_dsr_fields))
        raise ValueError(f"promotion_item doc_source_record contains forbidden keys: {fields}")
    for field_name in _REQUIRED_DOC_SOURCE_RECORD_TEXT_FIELDS:
        val = doc_source_record.get(field_name)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"promotion_item doc_source_record must carry a non-empty {field_name}")
        if val != val.strip():
            raise ValueError(f"promotion_item doc_source_record {field_name} must not contain leading or trailing whitespace")
    for key, kind in _DOC_SOURCE_RECORD_KEY_KINDS.items():
        _check_promotion_value_kind("promotion_item doc_source_record", key, kind, doc_source_record.get(key))
    canonical_dsr: dict[str, object] = {}
    for key in sorted(doc_source_record.keys()):
        val = doc_source_record[key]
        if val is not None and not isinstance(val, (str, int, float, bool)):
            raise ValueError(f"promotion_item doc_source_record {key} must be a primitive value")
        canonical_dsr[key] = val

    embedded_doc_source_fingerprint = cast(str, doc_source_record["doc_source_record_fingerprint"])
    if promotion_item["doc_source_record_fingerprint"] != embedded_doc_source_fingerprint:
        raise ValueError("promotion_item doc_source_record_fingerprint must match doc_source_record")
    expected_doc_source_fingerprint = _promotion_doc_source_record_fingerprint(canonical_dsr)
    if embedded_doc_source_fingerprint != expected_doc_source_fingerprint:
        raise ValueError("promotion_item doc_source_record_fingerprint is stale")
    for field_name in _PROMOTION_FIELDS_MATCHING_DOC_SOURCE_RECORD:
        promotion_value = _optional_text(promotion_item.get(field_name))
        if promotion_value is not None:
            if _optional_text(doc_source_record.get(field_name)) != promotion_value:
                raise ValueError(f"promotion_item doc_source_record must match {field_name}")
    for field_name in _PROMOTION_FIELDS_EQUAL_TO_DOC_SOURCE_RECORD:
        if _optional_text(doc_source_record.get(field_name)) != _optional_text(promotion_item.get(field_name)):
            raise ValueError(f"promotion_item doc_source_record must match {field_name}")
    for ref_key in _PROMOTION_REFS_EQUAL_TO_DOC_SOURCE_RECORD:
        prom_ref_val = promotion_item.get(ref_key)
        dsr_ref_val = doc_source_record.get(ref_key)
        if type(prom_ref_val) is not type(dsr_ref_val) or prom_ref_val != dsr_ref_val:
            raise ValueError(f"promotion_item doc_source_record must match {ref_key}")

    lifecycle_status = _first_optional_text(
        promotion_item.get("lifecycle_status"),
        doc_source_record.get("lifecycle_status"),
    )
    if lifecycle_status is not None:
        normalized_lifecycle_status = _normalize_lifecycle_status(lifecycle_status)
        if normalized_lifecycle_status in _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES:
            raise ValueError("promotion_item lifecycle_status is not retrievable")
    canonical_span, reason = _PromotionExcerptEvidence(
        excerpt_text=excerpt_text,
        text_hash=excerpt_text_hash,
        snippet=cast(str, promotion_item["snippet"]),
        snippet_text_hash=promotion_item["snippet_text_hash"],
        doc_id=cast(str, promotion_item["doc_id"]),
        excerpt_id=cast(str, promotion_item["excerpt_id"]),
        source_hash=cast(str, promotion_item["source_hash"]),
        retrieval_backend=cast(str, promotion_item["retrieval_backend"]),
        retrieval_modes=(cast(str, promotion_item["retrieval_mode"]),),
        excerpt_fingerprint=promotion_item["excerpt_fingerprint"],
        excerpt_lookup_fingerprint=promotion_item["excerpt_lookup_fingerprint"],
    ).check(lambda: _read_admission_span(promotion_item.get("span")), snippet_form="supplied")
    if reason is not None:
        raise ValueError(f"promotion_item {_PROMOTION_RULE_MESSAGES[reason]}")
    assert canonical_span is not None

    # The mapping kinds were checked with the other optional values; what
    # remains here are their rules against other fields.
    query_constraints = promotion_item.get("query_constraints")
    query_constraints_fingerprint = promotion_item.get("query_constraints_fingerprint")
    if query_constraints is not None or query_constraints_fingerprint is not None:
        if not isinstance(query_constraints, dict):
            raise ValueError("promotion_item must carry query_constraints for query_constraints_fingerprint")
        expected_query_constraints_fingerprint = _fp.stable_fingerprint(
            _promotion_value_as_stored("query_constraints", "mapping", query_constraints)
        )
        if query_constraints_fingerprint is None:
            raise ValueError("promotion_item must carry query_constraints_fingerprint")
        if query_constraints_fingerprint != expected_query_constraints_fingerprint:
            raise ValueError("promotion_item query_constraints_fingerprint is stale")
    if _promotion_query_date_range_conflict(promotion_item) is not None:
        raise ValueError(_STALE_PROMOTION_QUERY_DATE_RANGE)

    retrieval_policy = promotion_item.get("retrieval_policy")
    if retrieval_policy is not None:
        for str_key in ("retrieval_backend", "retrieval_mode"):
            policy_value = cast("dict[str, object]", retrieval_policy).get(str_key)
            if policy_value is not None and policy_value != promotion_item.get(str_key):
                raise ValueError(f"promotion_item retrieval_policy {str_key} must match top-level {str_key}")

    emitted_ref_keys = {
        ref_key
        for ref_key in _SOURCE_REF_KEYS
        if promotion_item.get(ref_key) is not None or doc_source_record.get(ref_key) is not None
    }

    canonical_source_ref_scope: dict[str, str] | None = None
    if emitted_ref_keys and "source_ref_scope" not in promotion_item:
        raise ValueError("promotion_item emitted references require source_ref_scope")
    if "source_ref_scope" in promotion_item:
        srs = promotion_item["source_ref_scope"]
        if srs is None:
            if emitted_ref_keys:
                raise ValueError("promotion_item emitted references require source_ref_scope")
        else:
            if not isinstance(srs, dict):
                raise ValueError("promotion_item source_ref_scope must be a dict")
            unexpected_srs_keys = set(srs.keys()).difference(_SOURCE_REF_KEYS)
            if unexpected_srs_keys:
                fields = ", ".join(sorted(str(field) for field in unexpected_srs_keys))
                raise ValueError(f"promotion_item source_ref_scope contains forbidden keys: {fields}")
            canonical_srs: dict[str, str] = {}
            for k in sorted(srs.keys()):
                val = srs[k]
                if not isinstance(val, str) or val not in ("excerpt", "document"):
                    raise ValueError(f"promotion_item source_ref_scope {k} must be 'excerpt' or 'document'")
                if promotion_item.get(k) is None and doc_source_record.get(k) is None:
                    raise ValueError(f"promotion_item source_ref_scope contains orphan key: {k}")
                if val == "document":
                    dsr_val = doc_source_record.get(k)
                    if dsr_val is None:
                        raise ValueError(f"promotion_item document-scoped {k} is missing from doc_source_record")
                    prom_val = promotion_item.get(k)
                    if prom_val is not None and prom_val != dsr_val:
                        raise ValueError(f"promotion_item document-scoped {k} must match doc_source_record")
                elif val == "excerpt":
                    prom_val = promotion_item.get(k)
                    if prom_val is None:
                        raise ValueError(f"promotion_item excerpt-scoped {k} must be present in promotion_item")
                canonical_srs[k] = val

            for ref_key in sorted(emitted_ref_keys):
                if ref_key not in canonical_srs:
                    raise ValueError(f"promotion_item reference {ref_key} must be included in source_ref_scope")

            canonical_source_ref_scope = canonical_srs

    expected_basket_item_fingerprint = _fp.basket_item_fingerprint(promotion_item)
    if promotion_item["basket_item_fingerprint"] != expected_basket_item_fingerprint:
        raise ValueError("promotion_item basket_item_fingerprint is stale")

    basket_item_ids = promotion_item.get("basket_item_ids")
    if basket_item_ids is not None:
        if not isinstance(basket_item_ids, list):
            raise ValueError("promotion_item basket_item_ids must be a list")
        if basket_item_ids != [basket_item_id]:
            raise ValueError("promotion_item basket_item_ids must equal [basket_item_id]")

    basket_item_fingerprints = promotion_item.get("basket_item_fingerprints")
    if not isinstance(basket_item_fingerprints, list):
        raise ValueError("promotion_item basket_item_fingerprints must be a list")
    if basket_item_fingerprints != [expected_basket_item_fingerprint]:
        raise ValueError("promotion_item basket_item_fingerprints must equal [expected_basket_item_fingerprint]")

    canonical_demo_path_steps: list[str] | None = None
    if "canonical_demo_path_steps" in promotion_item:
        cdps = promotion_item["canonical_demo_path_steps"]
        if cdps is not None:
            if not isinstance(cdps, (list, tuple)):
                raise ValueError("promotion_item canonical_demo_path_steps must be a list or tuple")
            if list(cdps) != list(RETRIEVAL_DEMO_PATH_STEPS):
                raise ValueError("promotion_item canonical_demo_path_steps must equal canonical demo path steps")
            canonical_demo_path_steps = list(RETRIEVAL_DEMO_PATH_STEPS)

    expected_promotion_item_fingerprint = _fp.stable_fingerprint(
        {
            key: value
            for key, value in promotion_item.items()
            if key != "promotion_item_fingerprint"
        }
    )
    if promotion_item["promotion_item_fingerprint"] != expected_promotion_item_fingerprint:
        raise ValueError("promotion_item promotion_item_fingerprint is stale")

    # The stored form of each key with a rule; every other key is stored in
    # the form its kind gives.
    canonical_values: dict[str, object] = {
        "doc_source_record": canonical_dsr,
        "span": canonical_span,
        "source_ref_scope": canonical_source_ref_scope,
        # An item may carry the key with no value.  Store it that way: the
        # item's fingerprint covers what it carried, and a payload stored
        # with a value put in its place would fail this check when read back.
        "basket_item_ids": [basket_item_id] if basket_item_ids is not None else None,
        "basket_item_fingerprints": [expected_basket_item_fingerprint],
        "matched_terms": canonical_matched_terms,
        "canonical_demo_path_steps": canonical_demo_path_steps,
    }
    canonical_promotion_item: dict[str, object] = {
        key: (
            canonical_values[key]
            if key in canonical_values
            else _promotion_value_as_stored(key, _BASKET_PROMOTION_ITEM_KEY_KINDS[key], promotion_item[key])
        )
        for key in sorted(promotion_item.keys())
    }

    try:
        json_bytes = json.dumps(canonical_promotion_item, allow_nan=False)
        roundtripped = json.loads(json_bytes)
    except (TypeError, ValueError) as err:
        raise ValueError(f"promotion_item does not survive JSON representation: {err}") from err
    if roundtripped != canonical_promotion_item:
        raise ValueError("promotion_item does not survive JSON representation")

    title_hint = promotion_item.get("title_hint")
    label = title_hint if isinstance(title_hint, str) and title_hint.strip() else basket_item_id
    return {
        "item_id": basket_item_id,
        "item_type": str(promotion_item.get("item_type") or "excerpt"),
        "label": label,
        "payload": canonical_promotion_item,
    }


def _basket_item_add_kwargs_from_promotion_items(
    promotion_items: list[dict[str, object]],
) -> list[dict[str, object]]:
    return [_basket_item_add_kwargs_from_promotion_item(item) for item in promotion_items]


_DOC_SOURCE_RECORD_PER_EXCERPT_KEYS = frozenset(
    {
        "doc_version",
        "model_run_id",
        "accepted_model_run_id",
        "doc_source_record_fingerprint",
        "source_strategy",
        "retrieval_source_strategy",
    }
)


def _doc_source_record_identity(record: dict[str, object]) -> dict[str, object]:
    """Return the document-level values of a source record.

    Leaves out the values an excerpt may carry for itself: its version and
    model-run references, the strategy that found it, and the fingerprint
    over them.
    """

    return {key: value for key, value in record.items() if key not in _DOC_SOURCE_RECORD_PER_EXCERPT_KEYS}


def _doc_source_record_from_values(
    *,
    doc_id: object,
    doc_type: object,
    source_type: object,
    title_hint: object,
    source_hash: object,
    doc_fingerprint: object,
    doc_identity_fingerprint: object,
    lifecycle_status: object,
    source_strategy: object,
    retrieval_source_strategy: object,
    retrieval_backend: object,
    retrieval_mode: object,
    doc_version: object = None,
    block_id: object = None,
    anchor_id: object = None,
    chunk_id: object = None,
    model_run_id: object = None,
    accepted_model_run_id: object = None,
) -> dict[str, object]:
    record = {
        "doc_id": doc_id,
        "doc_type": doc_type,
        "source_type": source_type,
        "title_hint": title_hint,
        "source_hash": source_hash,
        "doc_fingerprint": doc_fingerprint,
        "doc_identity_fingerprint": doc_identity_fingerprint,
        "lifecycle_status": lifecycle_status,
        "source_strategy": source_strategy,
        "retrieval_source_strategy": retrieval_source_strategy,
        "retrieval_backend": retrieval_backend,
        "retrieval_mode": retrieval_mode,
    }
    for ref_key, ref_val in (
        ("doc_version", doc_version),
        ("block_id", block_id),
        ("anchor_id", anchor_id),
        ("chunk_id", chunk_id),
        ("model_run_id", model_run_id),
        ("accepted_model_run_id", accepted_model_run_id),
    ):
        val = _optional_ref_text(ref_val)
        if val is not None:
            record[ref_key] = val
    record["doc_source_record_fingerprint"] = _promotion_doc_source_record_fingerprint(record)
    return record


def _doc_source_record_for_hit(
    hit: RetrievalHit,
    *,
    doc_provenance: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return the minimal doc identity record required to validate FTS promotion."""

    doc_provenance = doc_provenance or {}
    doc_source_record = doc_provenance.get("doc_source_record")
    doc_source_record_fingerprint = doc_provenance.get("doc_source_record_fingerprint")

    ref_values_valid = all(
        _is_valid_ref_value(hit.provenance.get(k))
        and _is_valid_ref_value(doc_provenance.get(k))
        and (not isinstance(doc_source_record, dict) or _is_valid_ref_value(doc_source_record.get(k)))
        for k in _SOURCE_REF_KEYS
    )

    hit_mrun = _first_optional_ref_text(hit.provenance.get("model_run_id"))
    hit_acrun = _first_optional_ref_text(hit.provenance.get("accepted_model_run_id"))
    hit_doc_ver = _first_optional_ref_text(hit.provenance.get("doc_version"))
    source_ref_scope = hit.provenance.get("source_ref_scope")
    canonical_document_ref_values = {
        ref_key: _first_optional_ref_text(hit.provenance.get(ref_key))
        for ref_key in ("block_id", "anchor_id", "chunk_id")
        if isinstance(source_ref_scope, dict)
        and source_ref_scope.get(ref_key) == "document"
    }

    canonical_doc_type = _first_optional_text(
        hit.provenance.get("doc_type"),
        doc_provenance.get("doc_type"),
    )
    canonical_source_type = (
        _source_type_from_provenance(hit.provenance)
        or _source_type_from_provenance(doc_provenance)
    )
    canonical_title_hint = (
        hit.title_hint
        if hit.title_hint is not None
        else doc_provenance.get("title_hint")
    )
    canonical_source_hash = _first_optional_text(
        hit.provenance.get("source_hash"),
        doc_provenance.get("source_hash"),
    )
    canonical_doc_fingerprint = _first_optional_text(
        hit.provenance.get("doc_fingerprint"),
        doc_provenance.get("doc_fingerprint"),
    )
    canonical_doc_identity_fingerprint = _first_optional_text(
        hit.provenance.get("doc_identity_fingerprint"),
        doc_provenance.get("doc_identity_fingerprint"),
    )
    canonical_lifecycle_status = _first_optional_text(
        hit.provenance.get("lifecycle_status"),
        doc_provenance.get("lifecycle_status"),
    )
    canonical_source_strategy = hit.source_strategy
    canonical_retrieval_source_strategy = _first_optional_text(
        hit.provenance.get("retrieval_source_strategy"),
        doc_provenance.get("retrieval_source_strategy"),
        hit.source_strategy,
    )
    canonical_retrieval_backend = _first_optional_text(
        hit.provenance.get("retrieval_backend"),
        doc_provenance.get("retrieval_backend"),
    )
    canonical_retrieval_mode = _first_optional_text(
        hit.provenance.get("retrieval_mode"),
        doc_provenance.get("retrieval_mode"),
    )

    canonical_non_override_values = {
        "doc_id": hit.doc_id,
        "doc_type": canonical_doc_type,
        "source_type": canonical_source_type,
        "title_hint": canonical_title_hint,
        "source_hash": canonical_source_hash,
        "doc_fingerprint": canonical_doc_fingerprint,
        "doc_identity_fingerprint": canonical_doc_identity_fingerprint,
        "lifecycle_status": canonical_lifecycle_status,
        "source_strategy": canonical_source_strategy,
        "retrieval_source_strategy": canonical_retrieval_source_strategy,
        "retrieval_backend": canonical_retrieval_backend,
        "retrieval_mode": canonical_retrieval_mode,
    }

    if (
        ref_values_valid
        and isinstance(doc_source_record, dict)
        and isinstance(doc_source_record_fingerprint, str)
        and doc_source_record_fingerprint
        and doc_source_record.get("doc_source_record_fingerprint") == doc_source_record_fingerprint
        and set(doc_source_record.keys()).issubset(_ALLOWED_DOC_SOURCE_RECORD_KEYS)
        and (hit_mrun is None or doc_source_record.get("model_run_id") == hit_mrun)
        and (hit_acrun is None or doc_source_record.get("accepted_model_run_id") == hit_acrun)
        and (hit_doc_ver is None or doc_source_record.get("doc_version") == hit_doc_ver)
        and all(
            doc_source_record.get(key) == value
            for key, value in canonical_document_ref_values.items()
        )
        and all(doc_source_record.get(k) == v for k, v in canonical_non_override_values.items())
    ):
        return copy.deepcopy(doc_source_record)

    return _doc_source_record_from_values(
        doc_id=hit.doc_id,
        doc_type=canonical_doc_type,
        source_type=canonical_source_type,
        title_hint=canonical_title_hint,
        source_hash=canonical_source_hash,
        doc_fingerprint=canonical_doc_fingerprint,
        doc_identity_fingerprint=canonical_doc_identity_fingerprint,
        lifecycle_status=canonical_lifecycle_status,
        source_strategy=canonical_source_strategy,
        retrieval_source_strategy=canonical_retrieval_source_strategy,
        retrieval_backend=canonical_retrieval_backend,
        retrieval_mode=canonical_retrieval_mode,
        doc_version=_first_optional_ref_text(
            hit.provenance.get("doc_version"), doc_provenance.get("doc_version")
        ),
        block_id=canonical_document_ref_values.get("block_id"),
        anchor_id=canonical_document_ref_values.get("anchor_id"),
        chunk_id=canonical_document_ref_values.get("chunk_id"),
        model_run_id=_first_optional_ref_text(
            hit.provenance.get("model_run_id"), doc_provenance.get("model_run_id")
        ),
        accepted_model_run_id=_first_optional_ref_text(
            hit.provenance.get("accepted_model_run_id"), doc_provenance.get("accepted_model_run_id")
        ),
    )


def _doc_source_record_from_excerpt_citation(item: dict[str, object]) -> dict[str, object]:
    """Project a lookup item's verified document claims into the shared source record."""
    source_ref_scope = item.get("source_ref_scope")
    document_refs = {
        key: item.get(key)
        for key in ("block_id", "anchor_id", "chunk_id")
        if isinstance(source_ref_scope, dict) and source_ref_scope.get(key) == "document"
    }
    return _doc_source_record_from_values(
        doc_id=item.get("doc_id"),
        doc_type=item.get("doc_type"),
        source_type=_optional_text(item.get("source_type")),
        title_hint=item.get("title_hint"),
        source_hash=item.get("source_hash"),
        doc_fingerprint=item.get("doc_fingerprint"),
        doc_identity_fingerprint=item.get("doc_identity_fingerprint"),
        lifecycle_status=item.get("lifecycle_status"),
        source_strategy=item.get("source_strategy"),
        retrieval_source_strategy=item.get("retrieval_source_strategy", item.get("source_strategy")),
        retrieval_backend=item.get("retrieval_backend"),
        retrieval_mode=item.get("retrieval_mode"),
        doc_version=item.get("doc_version"),
        block_id=document_refs.get("block_id"),
        anchor_id=document_refs.get("anchor_id"),
        chunk_id=document_refs.get("chunk_id"),
        model_run_id=item.get("model_run_id"),
        accepted_model_run_id=item.get("accepted_model_run_id"),
    )


def _with_basket_item_fingerprint(item: dict[str, object]) -> dict[str, object]:
    item["basket_item_fingerprint"] = _fp.basket_item_fingerprint(item)
    return item


def _with_promotion_item_fingerprint(item: dict[str, object]) -> dict[str, object]:
    item["promotion_item_fingerprint"] = _fp.stable_fingerprint(
        {
            key: value
            for key, value in item.items()
            if key != "promotion_item_fingerprint"
        }
    )
    return item


# Promotion work shared by the bundle methods of one result during one
# outermost call: the promotion check per hit, the promotion and rejection
# item lists, and the document-id indexes the check reads.  Keyed by the
# result's id(); the entry exists only while that call runs, and holds the
# result so the id cannot be reused within it.  See _shares_promotion_memo.
_RESULT_PROMOTION_MEMO: ContextVar[dict[int, tuple[object, dict[str, object]]] | None] = ContextVar(
    "exegesis_retrieval_result_promotion_memo",
    default=None,
)


def _shares_promotion_memo(method: Callable[..., Any]) -> Callable[..., Any]:
    """Run a RetrievalResult method with one promotion memo for the result.

    A bundle nests other bundles, and each of them used to rerun the
    promotion check for every hit and rebuild both item lists.  The memo
    lasts for the outermost decorated call only, so a result changed
    between calls is never served stale values; the item lists are handed
    out as deep copies, so a caller still gets fresh objects every call.
    """

    @functools.wraps(method)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        memos = _RESULT_PROMOTION_MEMO.get()
        if memos is not None and id(self) in memos:
            return method(self, *args, **kwargs)
        token = _RESULT_PROMOTION_MEMO.set({**(memos or {}), id(self): (self, {})})
        try:
            return method(self, *args, **kwargs)
        finally:
            _RESULT_PROMOTION_MEMO.reset(token)

    return wrapper


def _promotion_memo(result: RetrievalResult) -> dict[str, object] | None:
    """Return this result's promotion memo, or None outside a decorated call."""

    memos = _RESULT_PROMOTION_MEMO.get()
    entry = memos.get(id(result)) if memos is not None else None
    if entry is None or entry[0] is not result:
        return None
    return entry[1]


def _memoized_items(
    result: RetrievalResult,
    key: str,
    build: Callable[[], list[dict[str, object]]],
) -> list[dict[str, object]]:
    memo = result._promotion_memo()
    if memo is None:
        return build()
    if key not in memo:
        memo[key] = build()
    return copy.deepcopy(cast(list[dict[str, object]], memo[key]))


def _memoized_rejection_reason(result: RetrievalResult, hit: RetrievalHit) -> str | None:
    """Return the promotion check's verdict for ``hit``, computed once per memo."""

    memo = result._promotion_memo()
    if memo is None:
        return result._basket_promotion_rejection_reason(hit)
    reasons = cast(
        dict[int, tuple[RetrievalHit, str | None]],
        memo.setdefault("rejection_reasons", {}),
    )
    entry = reasons.get(id(hit))
    if entry is None or entry[0] is not hit:
        entry = (hit, result._basket_promotion_rejection_reason(hit))
        reasons[id(hit)] = entry
    return entry[1]


def _first_hits_by_doc_id(
    result: RetrievalResult,
) -> tuple[dict[str, RetrievalDocHit], dict[str, RetrievalHit]]:
    """Return the first document hit and the first excerpt hit of each document id.

    The promotion check reads both for every hit; without these maps it
    scanned both lists per hit.  First occurrence wins, as the scans did.
    """

    memo = result._promotion_memo()
    if memo is not None and "first_hits_by_doc_id" in memo:
        return cast(
            tuple[dict[str, RetrievalDocHit], dict[str, RetrievalHit]],
            memo["first_hits_by_doc_id"],
        )
    maps = _index_promotion_hits(result.doc_hits, result.hits)
    if memo is not None:
        memo["first_hits_by_doc_id"] = maps
    return maps


def _index_promotion_hits(
    doc_hits: list[RetrievalDocHit], hits: list[RetrievalHit],
) -> tuple[dict[str, RetrievalDocHit], dict[str, RetrievalHit]]:
    doc_hit_by_id: dict[str, RetrievalDocHit] = {}
    for doc_hit in doc_hits:
        if isinstance(doc_hit.doc_id, str):
            doc_hit_by_id.setdefault(doc_hit.doc_id, doc_hit)
    top_hit_by_id: dict[str, RetrievalHit] = {}
    for hit in hits:
        if isinstance(hit.doc_id, str):
            top_hit_by_id.setdefault(hit.doc_id, hit)
    return doc_hit_by_id, top_hit_by_id


def _copy_hit_source_refs_and_lifecycle_transition(item: dict[str, object], provenance: Mapping[str, object]) -> None:
    """Copy a hit's source refs, its ``source_ref_scope`` and its lifecycle transition onto a promotion item.

    A ref is copied only when it is non-blank text, the scope keeps only the
    source-ref keys, and each transition value only when it is a string, so
    an absent optional field does not change the item's shape.
    """

    for ref_key in _SOURCE_REF_KEYS:
        ref_value = _optional_ref_text(provenance.get(ref_key))
        if ref_value is not None:
            item[ref_key] = ref_value
    if isinstance(provenance.get("source_ref_scope"), dict):
        item["source_ref_scope"] = {
            k: v for k, v in provenance["source_ref_scope"].items()
            if k in _SOURCE_REF_KEYS
        }
    for lifecycle_key in _LIFECYCLE_TRANSITION_KEYS:
        lifecycle_value = provenance.get(lifecycle_key)
        if isinstance(lifecycle_value, str):
            item[lifecycle_key] = lifecycle_value


_GENERAL_REPLAY_OFFER_FIELDS = (
    "item_id",
    "item_type",
    "basket_item_id",
    "doc_id",
    "excerpt_id",
    "title_hint",
    "excerpt_text",
    "snippet",
    "snippet_text_hash",
    "span",
    "score",
    "doc_rank",
    "rank",
    "fts_rank",
    "source_strategy",
    "retrieval_source_strategy",
    "result_fingerprint",
    "query_fingerprint",
    "fts_match_query_fingerprint",
    "query_scope",
    "query_intent",
    "query_constraints",
    "query_constraints_fingerprint",
    "query_date_range",
    "citation_status",
    "retrieval_evidence_fingerprint",
    "retrieval_backend",
    "retrieval_mode",
    "source_hash",
    "doc_type",
    "source_type",
    "doc_fingerprint",
    "doc_identity_fingerprint",
    "doc_source_record",
    "doc_source_record_fingerprint",
    "excerpt_fingerprint",
    "excerpt_lookup_fingerprint",
    "excerpt_text_hash",
    "matched_terms",
    "match_count",
    "canonical_demo_path_steps",
)


def _build_basket_promotion_offer(
    *,
    basket_item_id: str | None,
    doc_id: object,
    doc_type: object,
    source_type: object,
    title_hint: str | None,
    source_hash: object,
    doc_fingerprint: object,
    doc_identity_fingerprint: object,
    doc_source_record: object,
    doc_source_record_fingerprint: object,
    excerpt_id: str | None,
    excerpt_text: str | None,
    snippet: str | None,
    snippet_text_hash: object,
    excerpt_fingerprint: object,
    excerpt_lookup_fingerprint: object,
    excerpt_text_hash: object,
    span: object,
    route_evidence: dict[str, object],
    publish_basket_fingerprint_vector: bool = False,
    general_replay: bool = False,
) -> dict[str, object]:
    """Build a new Basket offer from claims resolved by the calling route.

    Replay can project an incomplete excerpt, so the route remains responsible
    for checks of claim completeness and authority. Live Search and Lookup also
    publish the singleton Basket fingerprint vector on their issued offers.
    The general replay projection preserves its field order and is normalized
    later, after ranks and lookup fields are populated.
    """
    item = {
        "item_id": basket_item_id,
        "basket_item_id": basket_item_id,
        "item_type": "excerpt",
        "doc_id": doc_id,
        "doc_type": doc_type,
        "source_type": source_type,
        "title_hint": title_hint,
        "source_hash": source_hash,
        "doc_fingerprint": doc_fingerprint,
        "doc_identity_fingerprint": doc_identity_fingerprint,
        "doc_source_record": doc_source_record,
        "doc_source_record_fingerprint": doc_source_record_fingerprint,
        "excerpt_id": excerpt_id,
        "excerpt_text": excerpt_text,
        "snippet": snippet,
        "snippet_text_hash": snippet_text_hash,
        "excerpt_fingerprint": excerpt_fingerprint,
        "excerpt_lookup_fingerprint": excerpt_lookup_fingerprint,
        "excerpt_text_hash": excerpt_text_hash,
        "span": span,
        **route_evidence,
    }
    if general_replay:
        return _with_promotion_item_fingerprint({key: item[key] for key in _GENERAL_REPLAY_OFFER_FIELDS})
    _with_basket_item_fingerprint(item)
    if publish_basket_fingerprint_vector:
        item["basket_item_fingerprints"] = [item["basket_item_fingerprint"]]
    return _with_promotion_item_fingerprint(item)


_UNDECLARED_RETRIEVAL_STRATEGY = object()


@dataclass(frozen=True)
class _FTSPromotionExcerptClaims:
    """Raw comparable fields shared by FTS admission and publication.

    Preserve incoming values until the ordered checks can name the exact
    refusal. Lookup and Search keep their own authority and route evidence.
    """

    source_strategy: object
    retrieval_source_strategy: object
    retrieval_backend: object
    retrieval_mode: object
    retrieval_policy: object
    query_fingerprint: object
    fts_match_query_fingerprint: object
    doc_type: object
    source_type: str | None
    source_hash: object
    doc_identity_fingerprint: object
    excerpt_fingerprint: object
    excerpt_lookup_fingerprint: object
    excerpt_text_hash: object
    hash_alias: object
    snippet: str | None
    snippet_text_hash: object
    rank: object
    hybrid_rank: object
    fts_rank: object
    matched_terms: object
    match_count: object

    @classmethod
    def read(cls, fields: Mapping[str, object]) -> _FTSPromotionExcerptClaims:
        return cls(
            source_strategy=fields.get("source_strategy"),
            retrieval_source_strategy=fields.get("retrieval_source_strategy", _UNDECLARED_RETRIEVAL_STRATEGY),
            retrieval_backend=fields.get("retrieval_backend"),
            retrieval_mode=fields.get("retrieval_mode"),
            retrieval_policy=fields.get("retrieval_policy"),
            query_fingerprint=fields.get("query_fingerprint"),
            fts_match_query_fingerprint=fields.get("fts_match_query_fingerprint"),
            doc_type=fields.get("doc_type"),
            source_type=_source_type_from_provenance(fields),
            source_hash=fields.get("source_hash"),
            doc_identity_fingerprint=fields.get("doc_identity_fingerprint"),
            excerpt_fingerprint=fields.get("excerpt_fingerprint"),
            excerpt_lookup_fingerprint=fields.get("excerpt_lookup_fingerprint"),
            excerpt_text_hash=fields.get("excerpt_text_hash"),
            hash_alias=fields.get("hash"),
            snippet=_first_text_as_stored(fields.get("snippet")),
            snippet_text_hash=fields.get("snippet_text_hash"),
            rank=fields.get("rank"),
            hybrid_rank=fields.get("hybrid_rank"),
            fts_rank=fields.get("fts_rank"),
            matched_terms=fields.get("matched_terms"),
            match_count=fields.get("match_count"),
        )


def _memoized_fts_promotion_claims(result: RetrievalResult, hit: RetrievalHit) -> _FTSPromotionExcerptClaims:
    """Reuse the snapshot only for the duration of a decorated result call."""
    memo = result._promotion_memo()
    if memo is None:
        return _FTSPromotionExcerptClaims.read(hit.provenance)
    entries = cast(
        dict[int, tuple[RetrievalHit, _FTSPromotionExcerptClaims]],
        memo.setdefault("fts_promotion_claims", {}),
    )
    entry = entries.get(id(hit))
    if entry is None or entry[0] is not hit:
        entry = (hit, _FTSPromotionExcerptClaims.read(hit.provenance))
        entries[id(hit)] = entry
    return entry[1]


def _build_fts_promotion_item(
    *,
    basket_item_id: str,
    doc_source_record: dict[str, object],
    doc_fingerprint: object,
    title_hint: str | None,
    excerpt_id: str,
    excerpt_text: str,
    claims: _FTSPromotionExcerptClaims,
    span: object,
    source_strategy: str,
    basket_promotion_source: str,
    source_details: dict[str, object],
    route_evidence: dict[str, object],
) -> dict[str, object]:
    """Build a published promotion from checked source and route claims."""
    retrieval_source_strategy = claims.retrieval_source_strategy
    if retrieval_source_strategy is _UNDECLARED_RETRIEVAL_STRATEGY:
        retrieval_source_strategy = source_strategy
    return _build_basket_promotion_offer(
        basket_item_id=basket_item_id,
        doc_id=doc_source_record["doc_id"],
        doc_type=claims.doc_type,
        source_type=claims.source_type,
        title_hint=title_hint,
        source_hash=claims.source_hash,
        doc_fingerprint=doc_fingerprint,
        doc_identity_fingerprint=claims.doc_identity_fingerprint,
        doc_source_record=doc_source_record,
        doc_source_record_fingerprint=doc_source_record["doc_source_record_fingerprint"],
        excerpt_id=excerpt_id,
        excerpt_text=excerpt_text,
        snippet=claims.snippet or _first_text_as_stored(excerpt_text),
        snippet_text_hash=claims.snippet_text_hash,
        excerpt_fingerprint=claims.excerpt_fingerprint,
        excerpt_lookup_fingerprint=claims.excerpt_lookup_fingerprint,
        excerpt_text_hash=claims.excerpt_text_hash or claims.hash_alias,
        span=copy.deepcopy(span),
        route_evidence={
            "source_strategy": source_strategy,
            "retrieval_source_strategy": retrieval_source_strategy,
            "basket_promotion_source": basket_promotion_source,
            "retrieval_backend": claims.retrieval_backend,
            "retrieval_mode": claims.retrieval_mode,
            "retrieval_policy": copy.deepcopy(claims.retrieval_policy),
            "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
            **source_details,
            **route_evidence,
        },
        publish_basket_fingerprint_vector=True,
    )


def _build_basket_promotion_items(result: RetrievalResult) -> list[dict[str, object]]:
    def admitted_claims(hit: RetrievalHit) -> _FTSPromotionExcerptClaims | None:
        if result._memoized_rejection_reason(hit) is not None:
            return None
        return _memoized_fts_promotion_claims(result, hit)

    # An offer carries the run status recorded with its evidence. A later
    # projection can withhold a citation without reissuing sibling offers.
    citation_status = result.evidence.get("citation_status")
    if (
        result.evidence.get("result_fingerprint") != result.result_fingerprint
        or not isinstance(citation_status, dict)
    ):
        citation_status = result._citation_status_snapshot()
    return _build_promotion_items(
        query=result.query,
        doc_hits=result.doc_hits,
        hits=result.hits,
        diagnostics=result.diagnostics,
        citation_status=citation_status,
        result_fingerprint=result.result_fingerprint,
        admitted_claims=admitted_claims,
        retrieval_evidence_fingerprint=result.evidence.get("retrieval_evidence_fingerprint"),
    )


def _build_evidence_promotion_items(
    *,
    query: RetrievalQuery,
    doc_hits: list[RetrievalDocHit],
    hits: list[RetrievalHit],
    diagnostics: Mapping[str, object],
    citation_status: dict[str, object],
    result_fingerprint: str,
) -> list[dict[str, object]]:
    """Build the items covered by the evidence fingerprint before it exists."""
    hit_indexes = _index_promotion_hits(doc_hits, hits)
    query_terms = _fp.query_terms(query.query_text)

    def admitted_claims(hit: RetrievalHit) -> _FTSPromotionExcerptClaims | None:
        claims = _FTSPromotionExcerptClaims.read(hit.provenance)
        reason = _check_basket_promotion_hit(
            hit,
            claims=claims,
            hit_indexes=hit_indexes,
            diagnostics=diagnostics,
            query_terms=query_terms,
            result_fingerprint=result_fingerprint,
        )
        return claims if reason is None else None

    return _build_promotion_items(
        query=query,
        doc_hits=doc_hits,
        hits=hits,
        diagnostics=diagnostics,
        citation_status=citation_status,
        result_fingerprint=result_fingerprint,
        admitted_claims=admitted_claims,
    )


def _build_promotion_items(
    *,
    query: RetrievalQuery,
    doc_hits: list[RetrievalDocHit],
    hits: list[RetrievalHit],
    diagnostics: Mapping[str, object],
    citation_status: dict[str, object],
    result_fingerprint: str,
    admitted_claims: Callable[[RetrievalHit], _FTSPromotionExcerptClaims | None],
    retrieval_evidence_fingerprint: object = None,
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    query_constraints = _query_constraints_snapshot(query)
    query_constraints_fingerprint = _fp.stable_fingerprint(query_constraints)
    doc_rank_by_id = {
        doc_hit.doc_id: doc_hit.provenance.get("doc_rank")
        for doc_hit in doc_hits
    }
    doc_provenance_by_id = {
        doc_hit.doc_id: doc_hit.provenance
        for doc_hit in doc_hits
    }
    for hit in hits:
        if hit.excerpt_id is None:
            continue
        claims = admitted_claims(hit)
        if claims is None:
            continue
        basket_item_id = _basket_item_id_for_excerpt(
            source_strategy=hit.source_strategy,
            excerpt_id=hit.excerpt_id,
        )
        if basket_item_id is None:
            continue
        doc_provenance = doc_provenance_by_id.get(hit.doc_id, {})
        doc_source_record = _doc_source_record_for_hit(
            hit,
            doc_provenance=doc_provenance,
        )
        source_details = {"lifecycle_status": doc_source_record.get("lifecycle_status")}
        _copy_hit_source_refs_and_lifecycle_transition(source_details, hit.provenance)
        route_evidence = {
            "score": hit.score,
            "doc_rank": doc_rank_by_id.get(hit.doc_id),
            "rank": claims.rank,
            "fts_rank": claims.fts_rank,
            "matched_terms": copy.deepcopy(claims.matched_terms),
            "match_count": claims.match_count,
            "retrieval_resolution": diagnostics.get("retrieval_resolution"),
            "lifecycle_filter_fingerprint": diagnostics.get("lifecycle_filter_fingerprint"),
            "query_scope": query.scope,
            "query_intent": query.intent,
            "query_constraints": copy.deepcopy(query_constraints),
            "query_constraints_fingerprint": query_constraints_fingerprint,
            "query_date_range": _date_range_list(query.constraints.date_range),
            "query_fingerprint": claims.query_fingerprint,
            "fts_match_query_fingerprint": claims.fts_match_query_fingerprint,
            "citation_status": copy.deepcopy(citation_status),
            "result_fingerprint": result_fingerprint,
        }
        if isinstance(retrieval_evidence_fingerprint, str) and retrieval_evidence_fingerprint:
            route_evidence["retrieval_evidence_fingerprint"] = retrieval_evidence_fingerprint
        # Admission accepts only the char_range span the fingerprints cover.
        span = _fp.canonicalize_span(hit.provenance.get("span")) or hit.provenance.get("span")
        items.append(
            _build_fts_promotion_item(
                basket_item_id=basket_item_id,
                doc_source_record=doc_source_record,
                doc_fingerprint=doc_provenance.get("doc_fingerprint"),
                title_hint=hit.title_hint,
                excerpt_id=hit.excerpt_id,
                excerpt_text=hit.excerpt_text,
                claims=claims,
                span=span,
                source_strategy=hit.source_strategy,
                basket_promotion_source=_FTS_RESULT_BASKET_PROMOTION_SOURCE,
                source_details=source_details,
                route_evidence=route_evidence,
            )
        )
    return items


def _hit_has_complete_basket_promotion_provenance(result: RetrievalResult, hit: RetrievalHit) -> bool:
    return result._memoized_rejection_reason(hit) is None


def _basket_promotion_rejection_reason(result: RetrievalResult, hit: RetrievalHit) -> str | None:
    return _check_basket_promotion_hit(
        hit,
        claims=_memoized_fts_promotion_claims(result, hit),
        hit_indexes=result._first_hits_by_doc_id(),
        diagnostics=result.diagnostics,
        query_terms=_fp.query_terms(result.query.query_text),
        result_fingerprint=result.result_fingerprint,
    )


def _check_basket_promotion_hit(
    hit: RetrievalHit,
    *,
    claims: _FTSPromotionExcerptClaims,
    hit_indexes: tuple[dict[str, RetrievalDocHit], dict[str, RetrievalHit]],
    diagnostics: Mapping[str, object],
    query_terms: tuple[str, ...],
    result_fingerprint: str,
) -> str | None:
    provenance = hit.provenance
    provenance_doc_id = provenance.get("doc_id")
    if not isinstance(hit.doc_id, str) or not hit.doc_id:
        return "missing_doc_id"
    if not isinstance(provenance_doc_id, str) or provenance_doc_id != hit.doc_id:
        return "stale_doc_id"
    doc_hit_by_id, top_hit_by_id = hit_indexes
    matched_doc_hit = doc_hit_by_id.get(hit.doc_id)
    if matched_doc_hit is None:
        return "missing_doc_hit"
    doc_provenance = matched_doc_hit.provenance
    provenance_excerpt_id = provenance.get("excerpt_id")
    if not isinstance(provenance_excerpt_id, str) or provenance_excerpt_id != hit.excerpt_id:
        return "stale_excerpt_id"
    score = hit.score
    if not _is_finite_number(score):
        return "invalid_score"
    routing_reason = _promotion_fts_routing_rejection_reason(
        (claims.source_strategy, claims.retrieval_source_strategy, hit.source_strategy),
        claims.retrieval_backend,
        claims.retrieval_mode,
    )
    if routing_reason == "non_fts_source_strategy":
        return routing_reason
    if _basket_item_id_for_excerpt(source_strategy=hit.source_strategy, excerpt_id=hit.excerpt_id) is None:
        return "missing_basket_item_id"
    if routing_reason is not None:
        return "non_fts_backend"
    if claims.query_fingerprint != diagnostics.get("query_fingerprint"):
        return "stale_query_fingerprint"
    if claims.fts_match_query_fingerprint != diagnostics.get(
        "fts_match_query_fingerprint"
    ):
        return "stale_fts_match_query_fingerprint"
    provenance_result_fingerprint = provenance.get("result_fingerprint")
    if not isinstance(provenance_result_fingerprint, str) or not provenance_result_fingerprint:
        return "missing_result_fingerprint"
    if provenance_result_fingerprint != result_fingerprint:
        return "stale_result_fingerprint"
    required_text_fields = (
        (claims.source_hash, "missing_source_hash"),
        (claims.doc_identity_fingerprint, "missing_doc_identity_fingerprint"),
        (claims.excerpt_fingerprint, "missing_excerpt_fingerprint"),
        (claims.excerpt_lookup_fingerprint, "missing_excerpt_lookup_fingerprint"),
        (claims.excerpt_text_hash, "missing_excerpt_text_hash"),
        (claims.snippet_text_hash, "missing_snippet_text_hash"),
    )
    for value, reason in required_text_fields:
        if not isinstance(value, str) or not value:
            return reason
    excerpt_text = hit.excerpt_text if isinstance(hit.excerpt_text, str) else None
    match_reason = _fts_hit_match_rejection_reason(
        rank=claims.rank,
        fts_rank=claims.fts_rank,
        matched_terms=claims.matched_terms,
        match_count=claims.match_count,
        excerpt_text=excerpt_text or None,
        query_terms=query_terms,
        final_rank_claims=(claims.hybrid_rank,),
    )
    reason = _promotion_match_and_text_rejection_reason(
        match_reason, excerpt_text, claims.excerpt_text_hash,
    )
    if reason is not None:
        return reason
    expected_text_hash = cast(str, claims.excerpt_text_hash)
    hash_alias = claims.hash_alias
    if hash_alias is not None and (not isinstance(hash_alias, str) or hash_alias != expected_text_hash):
        return "stale_excerpt_hash"
    source_hash = cast(str, claims.source_hash)
    if doc_provenance.get("source_hash") != source_hash:
        return "stale_source_hash"
    doc_type = _optional_text(claims.doc_type)
    source_type = claims.source_type
    if doc_type is None or source_type is None:
        return "missing_source_type"
    if source_type != doc_type:
        return "stale_source_type"
    reason = _promotion_lifecycle_rejection_reason(
        provenance.get("lifecycle_status"), doc_provenance.get("lifecycle_status"),
    )
    if reason is not None:
        return reason
    expected_doc_identity_fingerprint = _fp.build_doc_identity_fingerprint(
        doc_id=hit.doc_id,
        source_hash=source_hash,
        doc_type=doc_type,
    )
    if claims.doc_identity_fingerprint != expected_doc_identity_fingerprint:
        return "stale_doc_identity_fingerprint"
    if doc_provenance.get("doc_identity_fingerprint") != expected_doc_identity_fingerprint:
        return "stale_doc_identity_fingerprint"
    doc_fingerprint = _optional_text(doc_provenance.get("doc_fingerprint"))
    if doc_fingerprint is None:
        return "missing_doc_fingerprint"
    hit_doc_fingerprint = _optional_text(provenance.get("doc_fingerprint"))
    if hit_doc_fingerprint is not None and hit_doc_fingerprint != doc_fingerprint:
        return "stale_doc_fingerprint"
    doc_provenance_type = _optional_text(doc_provenance.get("doc_type"))
    doc_source_type = _optional_text(doc_provenance.get("source_type"))
    if doc_provenance_type != doc_type:
        return "stale_doc_type"
    if doc_source_type != doc_type:
        return "stale_doc_source_type"
    # A document is recorded as found by the strategy of its top hit, and
    # its source record is the top hit's.  The excerpt itself must be a
    # keyword hit (checked above); a keyword excerpt of a document whose
    # top hit is semantic stays promotable, so the document's values are
    # checked against the result's top hit rather than against the
    # keyword strategy.
    top_hit = top_hit_by_id.get(hit.doc_id)
    if top_hit is None or not isinstance(top_hit.excerpt_id, str) or not top_hit.excerpt_id:
        return "stale_doc_source_record"
    expected_doc_source_strategy = top_hit.source_strategy
    doc_source_strategy = doc_provenance.get(
        "source_strategy",
        doc_provenance.get("retrieval_source_strategy"),
    )
    if (
        doc_source_strategy != expected_doc_source_strategy
        or doc_provenance.get("retrieval_source_strategy") != expected_doc_source_strategy
    ):
        return "stale_doc_source_strategy"
    if (
        doc_provenance.get("retrieval_backend") not in _FTS_PROMOTION_RETRIEVAL_BACKENDS
        or doc_provenance.get("retrieval_mode") not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES
    ):
        return "non_fts_doc_backend"
    expected_doc_source_record = _doc_source_record_for_hit(
        hit,
        doc_provenance=doc_provenance,
    )

    authoritative_top_excerpt_id = top_hit.excerpt_id
    doc_provenance_top_excerpt_id = doc_provenance.get("top_excerpt_id")
    if (
        not isinstance(doc_provenance_top_excerpt_id, str)
        or not doc_provenance_top_excerpt_id
        or doc_provenance_top_excerpt_id != authoritative_top_excerpt_id
    ):
        return "stale_doc_source_record"

    if (
        not isinstance(matched_doc_hit.top_excerpt_id, str)
        or not matched_doc_hit.top_excerpt_id
        or matched_doc_hit.top_excerpt_id != authoritative_top_excerpt_id
    ):
        return "stale_doc_source_record"

    is_top_excerpt = (hit.excerpt_id == authoritative_top_excerpt_id)

    if not _matches_expected_doc_source_record(
        provenance,
        expected_doc_source_record=expected_doc_source_record,
        allow_excerpt_ref_overrides=False,
    ):
        return "stale_doc_source_record"
    if is_top_excerpt:
        top_expected_dsr = expected_doc_source_record
    else:
        top_expected_dsr = _doc_source_record_for_hit(
            top_hit,
            doc_provenance=doc_provenance,
        )
        if not _matches_expected_doc_source_record(
            top_hit.provenance,
            expected_doc_source_record=top_expected_dsr,
            allow_excerpt_ref_overrides=False,
        ):
            return "stale_doc_source_record"
        # The excerpt and its document must describe the same document;
        # they may differ only in the excerpt's own references and in the
        # strategy that found each.
        if _doc_source_record_identity(expected_doc_source_record) != _doc_source_record_identity(
            top_expected_dsr
        ):
            return "stale_doc_source_record"
    if not _matches_expected_doc_source_record(
        doc_provenance,
        expected_doc_source_record=top_expected_dsr,
        allow_excerpt_ref_overrides=False,
    ):
        return "stale_doc_source_record"
    _, reason = _PromotionExcerptEvidence(
        excerpt_text=cast(str, excerpt_text),
        text_hash=expected_text_hash,
        snippet=claims.snippet,
        snippet_text_hash=claims.snippet_text_hash,
        doc_id=hit.doc_id,
        excerpt_id=hit.excerpt_id,
        source_hash=source_hash,
        retrieval_backend=str(claims.retrieval_backend),
        retrieval_modes=(str(claims.retrieval_mode),),
        excerpt_fingerprint=claims.excerpt_fingerprint,
        excerpt_lookup_fingerprint=claims.excerpt_lookup_fingerprint,
    ).check(lambda: _read_live_promotion_span(hit.span, provenance.get("span")))
    return reason


def _matches_expected_doc_source_record(
    source_snapshot: dict[str, object],
    *,
    expected_doc_source_record: dict[str, object],
    allow_excerpt_ref_overrides: bool = False,
) -> bool:
    embedded_record = source_snapshot.get("doc_source_record")
    if not isinstance(embedded_record, dict):
        return False
    if not set(embedded_record.keys()).issubset(_ALLOWED_DOC_SOURCE_RECORD_KEYS):
        return False
    record_fingerprint = source_snapshot.get("doc_source_record_fingerprint")
    embedded_fingerprint = embedded_record.get("doc_source_record_fingerprint")
    if not isinstance(record_fingerprint, str) or not record_fingerprint:
        return False
    if not isinstance(embedded_fingerprint, str) or not embedded_fingerprint:
        return False
    if record_fingerprint != embedded_fingerprint:
        return False
    expected_self_fingerprint = _promotion_doc_source_record_fingerprint(embedded_record)
    if embedded_fingerprint != expected_self_fingerprint:
        return False

    if not all(
        _is_valid_ref_value(source_snapshot.get(k))
        and _is_valid_ref_value(embedded_record.get(k))
        and _is_valid_ref_value(expected_doc_source_record.get(k))
        for k in _SOURCE_REF_KEYS
    ):
        return False

    ignored_override_keys = (
        "doc_version",
        "model_run_id",
        "accepted_model_run_id",
        "doc_source_record_fingerprint",
    )
    if (
        embedded_record == expected_doc_source_record
        and record_fingerprint == expected_doc_source_record.get("doc_source_record_fingerprint")
    ):
        return True

    if allow_excerpt_ref_overrides:
        filtered_embedded = {k: v for k, v in embedded_record.items() if k not in ignored_override_keys}
        filtered_expected = {k: v for k, v in expected_doc_source_record.items() if k not in ignored_override_keys}
        return filtered_embedded == filtered_expected

    return False
