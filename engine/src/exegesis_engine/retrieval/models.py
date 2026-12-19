"""The query, hit and document-hit records of a retrieval, and the query's snapshot.

These are the values a retrieval takes and returns, with the validation each
applies when it is built.  They use no service state, so the service, the
promotion rules and the result can share them without an import cycle.  The
serialized views of a hit are built in ``retrieval.bundles``, which imports the
service; each ``as_dict`` imports it when called.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from exegesis_engine.retrieval import fingerprints as _fp
from exegesis_engine.retrieval.constants import (
    FTS_SOURCE_STRATEGY as _FTS_SOURCE_STRATEGY,
)
from exegesis_engine.services.confidentiality_profile import ConfidentialityProfile, parse_confidentiality_profile

_SUPPORTED_RETRIEVAL_INTENTS = {"lookup", "compare", "summarize", "quote_find", "outline_support"}
_VECTOR_SOURCE_STRATEGY = "vector"
_SUPPORTED_RESULT_SOURCE_STRATEGIES = frozenset({_FTS_SOURCE_STRATEGY, _VECTOR_SOURCE_STRATEGY})
_DOC_ID_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _canonicalize_doc_types(doc_types: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    normalized: list[str] = []
    for doc_type in doc_types:
        value = str(doc_type).strip().casefold()
        if not value or value in seen:
            continue
        seen.add(value)
        normalized.append(value)
    return tuple(sorted(normalized))


def _optional_text(value: object) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


def _required_compact_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be text")
    text = " ".join(value.split())
    if not text:
        raise ValueError(f"{field_name} is required")
    return text


def _normalize_document_id(doc_id: str) -> str:
    """Validate retrieval IDs with errors that describe the rule without the label."""
    # Check for controls before whitespace compaction can erase them.
    if isinstance(doc_id, str):
        if "\x00" in doc_id:
            raise ValueError("invalid doc_id containing null byte")
        if any(unicodedata.category(char) in _DOC_ID_FORBIDDEN_CATEGORIES for char in doc_id):
            raise ValueError("invalid doc_id containing control characters or line breaks")
    normalized = _required_compact_text(doc_id, field_name="doc_id")
    if len(normalized) > 250:
        raise ValueError("doc_id must not exceed 250 characters")
    check_path = normalized.replace("\\", "/")
    if (
        ".." in Path(check_path).parts
        or ".." in check_path.split("/")
        or check_path.startswith("/")
        or Path(check_path).is_absolute()
        or (len(check_path) > 1 and check_path[1] == ":")
    ):
        raise ValueError("invalid doc_id containing path traversal or absolute path")
    return normalized


def _require_document_label(label: str) -> str:
    """Require a label that retrieval can use unchanged as an index key."""
    if _normalize_document_id(label) != label:
        raise ValueError("doc_id must be an unchanged label")
    return label


def _parse_date_constraint_value(value: str, *, field_name: str) -> date:
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{field_name} must contain ISO date values") from exc


def _normalize_supported_value(value: object, *, field_name: str, allowed: set[str]) -> str:
    normalized = str(value).strip().casefold()
    if normalized not in allowed:
        raise ValueError(f"unsupported {field_name}: {normalized}")
    return normalized


def _date_range_list(date_range: tuple[str, str] | None) -> list[str] | None:
    """Return a query's date range as the list form recorded in provenance."""
    return list(date_range) if date_range is not None else None


def _normalize_date_constraint_range(date_range: Iterable[object]) -> tuple[str, str]:
    if isinstance(date_range, (set, dict)):
        raise TypeError("date_range must be an ordered iterable")
    if isinstance(date_range, (str, bytes, bytearray)):
        raise TypeError("date_range must be a tuple or list of strings")
    try:
        iter(date_range)
    except TypeError as exc:
        raise TypeError("date_range must be an iterable of values or None") from exc
    elements = list(date_range)
    if len(elements) != 2:
        raise ValueError("date_range must contain exactly two non-empty values")
    start, end = elements
    if not isinstance(start, str) or not isinstance(end, str):
        raise TypeError("each date_range value must be a string")
    normalized = start.strip(), end.strip()
    if any(not value for value in normalized):
        raise ValueError("date_range must contain exactly two non-empty values")
    if any(len(value) > 50 for value in normalized):
        raise ValueError("each date_range value must not exceed 50 characters")
    start_date = _parse_date_constraint_value(normalized[0], field_name="date_range")
    end_date = _parse_date_constraint_value(normalized[1], field_name="date_range")
    if start_date > end_date:
        raise ValueError("date_range start must be on or before end")
    return normalized


@dataclass(frozen=True)
class RetrievalConstraints:
    max_results: int = 10
    doc_types: tuple[str, ...] = ()
    date_range: tuple[str, str] | None = None
    require_citations: bool = False
    section_hint: str | None = None
    prefer_exact_matches: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.max_results, bool) or not isinstance(self.max_results, int):
            raise TypeError("max_results must be an integer retrieval limit, not bool or non-int")
        if self.max_results < 1:
            raise ValueError("max_results must be greater than zero")
        if self.max_results > 1000:
            raise ValueError("max_results must not exceed 1000")
        if not isinstance(self.require_citations, bool):
            raise TypeError("require_citations must be a boolean flag")
        if not isinstance(self.prefer_exact_matches, bool):
            raise TypeError("prefer_exact_matches must be a boolean flag")
        if not isinstance(self.doc_types, (tuple, list)):
            raise TypeError("doc_types must be a tuple or list of strings")
        for dt in self.doc_types:
            if not isinstance(dt, str):
                raise TypeError("each doc_type filter must be a string")
            if "\x00" in dt:
                raise ValueError("each doc_type filter must not contain null bytes")
            if any(unicodedata.category(c) == "Cc" for c in dt):
                raise ValueError("each doc_type filter must not contain control characters or line breaks")
        object.__setattr__(self, "doc_types", _canonicalize_doc_types(self.doc_types))
        if len(self.doc_types) > 20:
            raise ValueError("doc_types must not exceed 20 unique filters")
        for dt in self.doc_types:
            if len(dt) > 50:
                raise ValueError("each doc_type filter must not exceed 50 characters")
        if self.date_range is not None:
            object.__setattr__(self, "date_range", _normalize_date_constraint_range(self.date_range))
        if self.section_hint is not None and not isinstance(self.section_hint, str):
            raise TypeError("section_hint must be a string")
        raw_hint = self.section_hint
        if raw_hint is not None:
            if "\x00" in raw_hint:
                raise ValueError("section_hint must not contain null bytes")
            if any(unicodedata.category(c) == "Cc" for c in raw_hint):
                raise ValueError("section_hint must not contain control characters or line breaks")
        hint = _optional_text(raw_hint)
        if hint is not None:
            if len(hint) > 100:
                raise ValueError("section_hint must not exceed 100 characters")
        object.__setattr__(self, "section_hint", hint)


@dataclass(frozen=True)
class RetrievalQuery:
    query_text: str
    scope: str
    intent: Literal["lookup", "compare", "summarize", "quote_find", "outline_support"]
    constraints: RetrievalConstraints = field(default_factory=RetrievalConstraints)
    confidentiality_profile: ConfidentialityProfile = "confidential"

    def __post_init__(self) -> None:
        compact_query = _required_compact_text(self.query_text, field_name="query_text")
        if len(compact_query) > 1000:
            raise ValueError("query_text must not exceed 1000 characters")
        object.__setattr__(self, "query_text", compact_query)
        compact_scope = _required_compact_text(self.scope, field_name="scope")
        if len(compact_scope) > 100:
            raise ValueError("scope must not exceed 100 characters")
        object.__setattr__(self, "scope", compact_scope)
        object.__setattr__(
            self,
            "intent",
            _normalize_supported_value(
                self.intent,
                field_name="intent",
                allowed=_SUPPORTED_RETRIEVAL_INTENTS,
            ),
        )
        object.__setattr__(
            self,
            "confidentiality_profile",
            parse_confidentiality_profile(self.confidentiality_profile),
        )


@dataclass(frozen=True)
class RetrievalHit:
    doc_id: str
    excerpt_id: str | None
    excerpt_text: str | None
    span: dict[str, object]
    title_hint: str | None
    score: float
    source_strategy: Literal["fts", "vector"]
    rationale: str | None
    node_path: list[dict[str, str]] | None
    provenance: dict[str, object]

    def __post_init__(self) -> None:
        if self.source_strategy not in _SUPPORTED_RESULT_SOURCE_STRATEGIES:
            raise ValueError("source_strategy must be fts or vector for hybrid retrieval")
        # Ranking, deduplication and promotion read provenance without a
        # fallback, so a hit without a provenance dict is refused here.
        if not isinstance(self.provenance, dict):
            raise TypeError("retrieval hit provenance must be a dict")

    def as_dict(self) -> dict[str, object]:
        from exegesis_engine.retrieval import bundles as _bundles

        return _bundles.hit_payload(self)


@dataclass(frozen=True)
class RetrievalDocHit:
    doc_id: str
    title_hint: str | None
    source_hash: str
    top_excerpt_id: str | None
    top_score: float
    source_strategy: Literal["fts", "vector"]
    excerpt_count: int
    provenance: dict[str, object]

    def __post_init__(self) -> None:
        if self.source_strategy not in _SUPPORTED_RESULT_SOURCE_STRATEGIES:
            raise ValueError("source_strategy must be fts or vector for hybrid retrieval")

    def as_dict(self) -> dict[str, object]:
        from exegesis_engine.retrieval import bundles as _bundles

        return _bundles.doc_hit_payload(self)


def _query_fingerprint(query: RetrievalQuery) -> str:
    return _fp.query_fingerprint(
        query_text=_fp.normalized_query_text(query.query_text),
        scope=query.scope,
        intent=query.intent,
        constraints=_query_constraints_snapshot(query),
        confidentiality_profile=query.confidentiality_profile,
    )


def _query_constraints_snapshot(query: RetrievalQuery) -> dict[str, object]:
    return {
        "max_results": query.constraints.max_results,
        "doc_types": list(_canonicalize_doc_types(query.constraints.doc_types)),
        "date_range": _date_range_list(query.constraints.date_range),
        "require_citations": query.constraints.require_citations,
        "section_hint": query.constraints.section_hint,
        "prefer_exact_matches": query.constraints.prefer_exact_matches,
    }
