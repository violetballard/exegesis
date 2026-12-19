"""Deterministic fingerprints and query-text normalisation for retrieval records.

These functions use no service state and import nothing from the rest of the
retrieval package, so the service, the payload validators and the application
can share one definition of each fingerprint. A fingerprint is the SHA-256 of
the canonical JSON of its inputs (sorted keys, compact separators, ASCII), so
the key order of an input mapping never changes the value.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Any

# The fields of a basket item that its basket_item_fingerprint covers.
BASKET_ITEM_FINGERPRINT_KEYS: tuple[str, ...] = (
    "item_id",
    "basket_item_id",
    "item_type",
    "doc_id",
    "doc_type",
    "source_type",
    "title_hint",
    "source_hash",
    "doc_fingerprint",
    "doc_identity_fingerprint",
    "doc_source_record_fingerprint",
    "doc_version",
    "model_run_id",
    "accepted_model_run_id",
    "block_id",
    "anchor_id",
    "chunk_id",
    "excerpt_id",
    "excerpt_fingerprint",
    "excerpt_lookup_fingerprint",
    "excerpt_text_hash",
    "span",
    "doc_rank",
    "source_strategy",
    "retrieval_source_strategy",
    "rank",
    "fts_rank",
    "matched_terms",
    "match_count",
    "retrieval_backend",
    "retrieval_mode",
    "retrieval_policy",
    "query_constraints",
    "query_constraints_fingerprint",
    "query_fingerprint",
    "fts_match_query_fingerprint",
    "result_fingerprint",
)


def stable_fingerprint(payload: object) -> str:
    """SHA-256 hex digest of the canonical JSON form of ``payload``."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _diagnostic_value(value: object) -> object:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _diagnostic_value(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [_diagnostic_value(nested) for nested in value]
    return value


def fingerprint_promotion_rejection(item: dict[str, object]) -> dict[str, object]:
    """Use JSON null for invalid numbers in an already rejected promotion."""
    diagnostic = {key: _diagnostic_value(value) for key, value in item.items()}
    diagnostic["basket_promotion_rejection_fingerprint"] = stable_fingerprint(diagnostic)
    return diagnostic


def key_or_attr(obj: Any, key: str) -> Any:
    """Read ``key`` from a mapping or an attribute, or ``None``; never raises."""
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        try:
            if key in obj:
                return obj[key]
        except Exception:
            pass
    try:
        if hasattr(obj, key):
            return getattr(obj, key)
    except Exception:
        pass
    return None


def nested_character_range(span: object) -> tuple[int, int] | None:
    """Read the nested character range from a span.

    Returns ``None`` unless both ends are non-boolean integers with
    ``0 <= start < end``.
    """
    char_range = key_or_attr(span, "char_range")
    if char_range is None:
        return None
    start = key_or_attr(char_range, "start")
    end = key_or_attr(char_range, "end")
    if (
        not isinstance(start, int)
        or isinstance(start, bool)
        or not isinstance(end, int)
        or isinstance(end, bool)
        or start < 0
        or end <= start
    ):
        return None
    return start, end


def canonicalize_span(span: object) -> dict[str, object] | None:
    """The span's character range as ``{"char_range": {"start", "end"}}``."""
    offsets = nested_character_range(span)
    if offsets is None:
        return None
    start, end = offsets
    return {
        "char_range": {
            "start": start,
            "end": end,
        }
    }


def build_doc_identity_fingerprint(
    *,
    doc_id: str,
    source_hash: str,
    doc_type: str,
) -> str:
    return stable_fingerprint(
        {
            "doc_id": doc_id,
            "source_hash": source_hash,
            "doc_type": doc_type,
        }
    )


def build_lookup_doc_fingerprint(
    *,
    doc_id: str,
    source_hash: str,
    doc_type: str,
) -> str:
    return stable_fingerprint(
        {
            "doc_id": doc_id,
            "source_hash": source_hash,
            "doc_type": doc_type,
            "retrieval_backend": "sqlite_fts",
            "retrieval_mode": "fts_first",
        }
    )


def build_excerpt_fingerprint(
    *,
    doc_id: str | None,
    excerpt_id: str | None,
    span: dict[str, object] | None,
    text_hash: str | None,
    source_hash: str | None = None,
) -> str:
    return stable_fingerprint(
        {
            "doc_id": doc_id,
            "excerpt_id": excerpt_id,
            "span": span,
            "text_hash": text_hash,
            "source_hash": source_hash,
        }
    )


def build_excerpt_lookup_fingerprint(
    *,
    excerpt_id: object,
    doc_id: object,
    source_hash: object,
    span: dict[str, object] | None,
    text_hash: object,
    source_strategy: str,
    retrieval_backend: str,
    retrieval_mode: str,
    lookup_resolution: str,
) -> str:
    return stable_fingerprint(
        {
            "excerpt_id": excerpt_id,
            "doc_id": doc_id,
            "source_hash": source_hash,
            "span": span,
            "text_hash": text_hash,
            "source_strategy": source_strategy,
            "retrieval_backend": retrieval_backend,
            "retrieval_mode": retrieval_mode,
            "lookup_resolution": lookup_resolution,
        }
    )


def build_excerpt_lookup_promotion_fingerprints(
    *,
    excerpt_id: object,
    doc_id: object,
    source_hash: object,
    excerpt_fingerprint: object,
    excerpt_lookup_fingerprint: object,
    source_strategy: str,
    retrieval_backend: str,
    retrieval_mode: str,
    lookup_resolution: str,
) -> tuple[str, str]:
    """Return the query and result anchors of a deterministic excerpt lookup."""
    query_fingerprint = stable_fingerprint(
        {
            "excerpt_id": excerpt_id,
            "source_strategy": source_strategy,
            "retrieval_backend": retrieval_backend,
            "retrieval_mode": retrieval_mode,
            "lookup_resolution": lookup_resolution,
            "excerpt_lookup_fingerprint": excerpt_lookup_fingerprint,
        }
    )
    result_fingerprint = stable_fingerprint(
        {
            "doc_id": doc_id,
            "excerpt_id": excerpt_id,
            "source_hash": source_hash,
            "excerpt_fingerprint": excerpt_fingerprint,
            "excerpt_lookup_fingerprint": excerpt_lookup_fingerprint,
            "query_fingerprint": query_fingerprint,
        }
    )
    return query_fingerprint, result_fingerprint


# The constraint fields of a retrieval query: what a query-constraints snapshot
# holds and what a query fingerprint covers.  The live query and the payload
# rebuild each build these fields; ``query_fingerprint`` refuses any other set.
QUERY_CONSTRAINT_KEYS: tuple[str, ...] = (
    "max_results",
    "doc_types",
    "date_range",
    "require_citations",
    "section_hint",
    "prefer_exact_matches",
)


def query_fingerprint(
    *,
    query_text: str,
    scope: str,
    intent: str,
    constraints: Mapping[str, object],
    confidentiality_profile: str,
) -> str:
    """Fingerprint of a retrieval query from its already-normalised parts.

    ``query_text`` is the casefolded, whitespace-collapsed text
    (``normalized_query_text``).  ``constraints`` must hold exactly
    ``QUERY_CONSTRAINT_KEYS``; any other key set raises ``ValueError``.
    """
    if set(constraints) != set(QUERY_CONSTRAINT_KEYS):
        raise ValueError("query fingerprint constraints must hold exactly the query constraint fields")
    return stable_fingerprint(
        {
            "query_text": query_text,
            "scope": scope,
            "intent": intent,
            "constraints": {key: constraints[key] for key in QUERY_CONSTRAINT_KEYS},
            "confidentiality_profile": confidentiality_profile,
        }
    )


def basket_item_fingerprint(item: Mapping[str, object]) -> str:
    """Fingerprint of a basket item over ``BASKET_ITEM_FINGERPRINT_KEYS``.

    An absent field counts as ``None``.
    """
    return stable_fingerprint({key: item.get(key) for key in BASKET_ITEM_FINGERPRINT_KEYS})


def expected_fingerprint_problem(actual: str | None, expected: str | None) -> str | None:
    """Say how a stated fingerprint fails the one its run expects.

    When an expected fingerprint is known, any other value, a missing one
    included, is ``"stale"``.  When none is known, a missing fingerprint is
    ``"missing"``.  None means the fingerprint is acceptable.  Both values
    must already be stripped texts or None.
    """
    if expected is not None:
        return None if actual == expected else "stale"
    return "missing" if actual is None else None


def fingerprint_mismatch_fields(item: Mapping[str, object], names: tuple[str, ...]) -> list[str]:
    """The named fingerprints of ``item`` that fail their ``expected_<name>`` value.

    Each value is read stripped, a blank one as missing, and judged by
    ``expected_fingerprint_problem``; the result keeps the order of ``names``.
    """
    return [
        name
        for name in names
        if expected_fingerprint_problem(
            _stripped_text(item.get(name)),
            _stripped_text(item.get(f"expected_{name}")),
        )
        is not None
    ]


def _stripped_text(value: object) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


# A query term is one ``\w+`` word of the casefolded query text.  The match
# path tokenizes with this pattern, and the promotion and payload-rebuild
# checks accept a stored matched term only when it has this form.
QUERY_TERM_PATTERN = re.compile(r"\w+")


def is_canonical_query_term(term: str) -> bool:
    """True when ``term`` is a word ``query_terms`` could produce.

    That is a single casefolded ``\\w+`` word with nothing around it.
    """
    return term == term.casefold() and QUERY_TERM_PATTERN.fullmatch(term) is not None


def query_terms(query_text: str) -> tuple[str, ...]:
    """The distinct casefolded ``\\w+`` words of ``query_text`` in first-seen order."""
    terms: list[str] = []
    seen: set[str] = set()
    for term in QUERY_TERM_PATTERN.findall(query_text.casefold()):
        if term in seen:
            continue
        seen.add(term)
        terms.append(term)
    return tuple(terms)


def matched_query_terms(terms: tuple[str, ...], text: str) -> tuple[str, ...]:
    """The members of ``terms`` that occur as words of ``text``, in ``terms`` order."""
    text_terms = set(query_terms(text))
    return tuple(term for term in terms if term in text_terms)


def fts_match_expression(terms: tuple[str, ...]) -> str:
    """The canonical FTS expression for the ordered query terms."""
    if not terms:
        raise ValueError("query_text must contain at least one searchable term")
    return " OR ".join(f'"{term}"' for term in terms)


def fts_match_query_fingerprint(terms: tuple[str, ...]) -> str:
    return stable_fingerprint(
        {
            "retrieval_backend": "sqlite_fts",
            "retrieval_mode": "fts_first",
            "match_query": fts_match_expression(terms),
            "query_terms": list(terms),
        }
    )


def normalized_query_text(query_text: str) -> str:
    """``query_text`` casefolded with runs of whitespace collapsed to one space."""
    return " ".join(query_text.casefold().split())
