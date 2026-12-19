"""Rebuild retrieval bundles from a ``RetrievalResult`` or a stored payload snapshot.

These are the ``build_retrieval_*_from_result`` builders that the retrieval
facade exports, together with their validators and normalizers.
``RetrievalResult`` builds its own bundles and shares the candidate evidence
projection with the rebuild path. The downstream payload builder, basket
promotion link builders, promotion provenance summary and shared fingerprints
live in ``retrieval.payload`` and ``retrieval.constants``.

The validators here detect stale or inconsistent snapshots.  They compare a
snapshot with itself through unkeyed hashes, so they cannot tell an altered
snapshot from an original and must not be used as tamper detection.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, replace
from typing import cast

from exegesis_engine.retrieval.constants import (
    FTS_FIRST_RETRIEVAL_MODE as _FTS_FIRST_RETRIEVAL_MODE,
    FTS_PROMOTION_RETRIEVAL_BACKENDS as _FTS_PROMOTION_RETRIEVAL_BACKENDS,
    FTS_RETRIEVAL_BACKEND as _FTS_RETRIEVAL_BACKEND,
    FTS_SOURCE_STRATEGY as _FTS_SOURCE_STRATEGY,
    HYBRID_RETRIEVAL_MODE as _HYBRID_RETRIEVAL_MODE,
    RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES as _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES,
    SOURCE_REF_KEYS as _DOC_SOURCE_RECORD_OPTIONAL_REF_KEYS,
    SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES as _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES,
    fts_candidate_scan_limit as _fts_candidate_scan_limit,
    fts_shortlist_limit as _fts_shortlist_limit,
)
from exegesis_engine.retrieval.fingerprints import (
    basket_item_fingerprint as _basket_item_fingerprint,
    build_excerpt_fingerprint as _build_excerpt_fingerprint,
    build_excerpt_lookup_fingerprint as _build_excerpt_lookup_fingerprint,
    expected_fingerprint_problem as _expected_fingerprint_problem,
    fingerprint_mismatch_fields as _fingerprint_mismatch_fields,
    fingerprint_promotion_rejection as _fingerprint_promotion_rejection,
    fts_match_query_fingerprint as _live_fts_match_query_fingerprint,
    normalized_query_text as _normalized_live_query_text,
    query_fingerprint as _live_query_fingerprint,
    query_terms as _query_terms,
)
from exegesis_engine.retrieval.models import (
    _SUPPORTED_RETRIEVAL_INTENTS,
    _normalize_date_constraint_range,
    _require_document_label,
)
from exegesis_engine.retrieval.payload import (
    RETRIEVAL_DEMO_PATH_STEPS,
    _accepted_model_run_links_from_basket_items,
    _basket_item_fingerprints_from_items,
    _basket_item_id_for_excerpt,
    _basket_item_ids_from_items,
    _basket_promotion_count_from_items,
    _basket_promotion_links_from_items,
    _basket_promotion_provenance_from_snapshot,
    _basket_promotion_ready_from_count,
    _basket_promotion_rejection_reason_counts,
    _canonical_basket_item_id_for_promotion_item,
    _context_bundle_fingerprint,
    _context_bundle_from_parts,
    _first_text_value,
    _is_count,
    _normalize_bool_like,
    _normalize_citation_status_snapshot,
    _normalize_fts_basket_item_id,
    _normalize_list_like,
    _normalize_optional_ref_text,
    _normalize_optional_text,
    _normalize_query_bool,
    _stable_fingerprint,
    _stable_text_values,
)
from exegesis_engine.retrieval.policy import FTS_FIRST_POLICY, HYBRID_POLICY, completed_strategy_ids
from exegesis_engine.retrieval.promotion import (
    _STALE_PROMOTION_QUERY_DATE_RANGE,
    _PromotionExcerptEvidence,
    _VerifiedPromotionDocumentRefusals,
    _build_basket_promotion_offer,
    _fts_hit_match_rejection_reason,
    _is_finite_number,
    _promotion_doc_source_record_fingerprint,
    _promotion_evidence_rejection_reason,
    _promotion_fts_routing_rejection_reason,
    _promotion_lifecycle_rejection_reason,
    _promotion_match_and_text_rejection_reason,
    _promotion_query_date_range_conflict,
)
from exegesis_engine.retrieval.provenance_records import (
    CandidateEvidenceRef,
    CitationClaims,
    FinalRankProvenance,
)
from exegesis_engine.retrieval.source_backing import _COMPACT_SOURCE_VERSION_FIELD
from exegesis_engine.services.confidentiality_profile import CONFIDENTIAL_PROFILE, parse_confidentiality_profile


_REQUIRED_SPARSE_DOC_SOURCE_ROUTING = (
    ("source_strategy", _FTS_SOURCE_STRATEGY),
    ("retrieval_source_strategy", _FTS_SOURCE_STRATEGY),
    ("retrieval_backend", _FTS_RETRIEVAL_BACKEND),
    ("retrieval_mode", _FTS_FIRST_RETRIEVAL_MODE),
)
_DOC_SOURCE_RECORD_ROUTING_SKIP = frozenset({"retrieval_source_strategy"})
# Backends a promotable FTS record may name: the ones basket admission accepts.
_SUPPORTED_FTS_PROMOTION_RETRIEVAL_BACKENDS = _FTS_PROMOTION_RETRIEVAL_BACKENDS
# The text fields every canonical doc source record must carry, in record order.
_DOC_SOURCE_RECORD_REQUIRED_KEYS = (
    "doc_id",
    "source_hash",
    "doc_fingerprint",
    "doc_identity_fingerprint",
    "doc_type",
    "source_type",
    "source_strategy",
    "retrieval_source_strategy",
    "retrieval_backend",
    "retrieval_mode",
)
# The exact key set of a canonical doc source record before its optional
# reference keys and lifecycle status.
_DOC_SOURCE_RECORD_CANONICAL_KEYS = frozenset({
    *_DOC_SOURCE_RECORD_REQUIRED_KEYS,
    "title_hint",
    "doc_source_record_fingerprint",
})
# Identity fields a promotion item must share with its document's source record.
_DOC_SOURCE_IDENTITY_KEYS = ("source_hash", "doc_identity_fingerprint", "doc_type", "source_type")


def _normalize_optional_list_like(value: object) -> list[object] | None:
    if value is None:
        return None
    return _normalize_list_like(value)


def _normalize_ordered_optional_list_like(value: object, *, field_name: str) -> list[object] | None:
    if isinstance(value, Set):
        raise TypeError(f"{field_name} must be an ordered iterable of values")
    return _normalize_optional_list_like(value)


def _sparse_doc_source_routing_value_matches(key: str, value: object, required_value: object) -> bool:
    normalized_value = _normalize_optional_text(value)
    if key == "retrieval_mode":
        return normalized_value in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES
    return normalized_value == required_value


def _normalize_bool_map(value: object) -> dict[str, bool]:
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, bool] = {}
    for key, item in value.items():
        # Only a value _normalize_bool_like recognises can say True; anything else
        # (an unknown word, another number, None, a container) reads as False.
        normalized[str(key)] = _normalize_bool_like(item) is True
    return normalized


def _basket_item_add_kwargs_from_promotion_items(items: list[object]) -> list[dict[str, object]]:
    kwargs_items: list[dict[str, object]] = []
    for item in _without_incomplete_sparse_fts_promotion_records(items):
        if not isinstance(item, dict):
            continue
        item_id = _canonical_basket_item_id_for_promotion_item(item)
        if item_id is None:
            continue
        title_hint = item.get("title_hint")
        label = title_hint if isinstance(title_hint, str) and title_hint.strip() else item_id
        kwargs_items.append({
            "item_id": item_id,
            "item_type": str(item.get("item_type") or "excerpt"),
            "label": label,
            "payload": copy.deepcopy(item),
        })
    return kwargs_items


def _excerpt_id_from_fts_basket_item_id(value: object) -> str | None:
    item_id = _normalize_fts_basket_item_id(value)
    if item_id is None:
        return None
    return item_id[len("retrieval:fts:"):]


def _sparse_promotion_excerpt_id(item: dict[str, object]) -> str | None:
    return _first_text_value(
        _excerpt_id_from_fts_basket_item_id(item.get("basket_item_id")),
        _excerpt_id_from_fts_basket_item_id(item.get("item_id")),
        item.get("excerpt_id"),
    )


def _stable_fts_basket_item_ids(values: object) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for value in _normalize_list_like(values):
        item_id = _normalize_fts_basket_item_id(value)
        if item_id is None or item_id in seen:
            continue
        seen.add(item_id)
        normalized.append(item_id)
    return normalized


def _basket_item_ref_snapshot_candidates(snapshot: dict[str, object]) -> list[tuple[object, object]]:
    candidates: list[tuple[object, object]] = [
        (
            snapshot.get("basket_item_ids", []),
            snapshot.get("basket_item_fingerprints", []),
        )
    ]
    for bundle_key in ("retrieval_source_bundle", "source_bundle"):
        source_bundle = snapshot.get(bundle_key)
        if isinstance(source_bundle, dict):
            candidates.append(
                (
                    source_bundle.get("basket_item_ids", []),
                    source_bundle.get("basket_item_fingerprints", []),
                )
            )
    retrieval_summary = snapshot.get("retrieval_summary")
    if isinstance(retrieval_summary, dict):
        candidates.append(
            (
                retrieval_summary.get("basket_item_ids", []),
                retrieval_summary.get("basket_item_fingerprints", []),
            )
        )
    retrieval_manifest = snapshot.get("retrieval_manifest")
    if isinstance(retrieval_manifest, dict):
        candidates.append(
            (
                retrieval_manifest.get("basket_item_ids", []),
                retrieval_manifest.get("basket_item_fingerprints", []),
            )
        )
    return candidates


def _paired_basket_item_fingerprints(candidate_ids: object, candidate_fingerprints: object) -> list[str]:
    raw_item_ids = _normalize_list_like(candidate_ids)
    raw_fingerprints = _normalize_list_like(candidate_fingerprints)
    canonical_item_ids = _stable_fts_basket_item_ids(raw_item_ids)
    normalized_fingerprints = _stable_text_values(raw_fingerprints)
    if (
        len(normalized_fingerprints) == len(canonical_item_ids)
        and len(raw_fingerprints) != len(raw_item_ids)
        and len(canonical_item_ids) == len(raw_item_ids)
    ):
        return normalized_fingerprints

    paired_fingerprints: list[str] = []
    seen_item_ids: set[str] = set()
    for raw_item_id, raw_fingerprint in zip(raw_item_ids, raw_fingerprints):
        item_id = _normalize_fts_basket_item_id(raw_item_id)
        item_fingerprint = _normalize_optional_text(raw_fingerprint)
        if item_id is None or item_fingerprint is None or item_id in seen_item_ids:
            continue
        seen_item_ids.add(item_id)
        paired_fingerprints.append(item_fingerprint)
    return paired_fingerprints


def _top_basket_item_ids_from_doc_snapshots(*snapshots: object) -> list[str]:
    values: list[object] = []
    for snapshot in snapshots:
        for item in _normalize_list_like(snapshot):
            if isinstance(item, dict):
                values.append(item.get("top_basket_item_id"))
    return _stable_fts_basket_item_ids(values)


def _primary_basket_item_id_from_excerpt_snapshots(*snapshots: object) -> str | None:
    for snapshot in snapshots:
        for item in _normalize_list_like(snapshot):
            if not isinstance(item, dict):
                continue
            item_id = _normalize_fts_basket_item_id(item.get("basket_item_id"))
            if item_id is not None:
                return item_id
    return None


def _has_explicit_basket_promotion_item_snapshot(snapshot: dict[str, object]) -> bool:
    for key in ("basket_promotion_items", "promotion_items"):
        if _normalize_list_like(snapshot.get(key)):
            return True

    retrieval_evidence = snapshot.get("retrieval_evidence")
    if isinstance(retrieval_evidence, dict) and _normalize_list_like(
        retrieval_evidence.get("basket_promotion_items")
    ):
        return True

    for bundle_key in ("retrieval_basket_promotion_bundle", "retrieval_source_bundle", "source_bundle"):
        bundle = snapshot.get(bundle_key)
        if not isinstance(bundle, dict):
            continue
        if _normalize_list_like(bundle.get("basket_promotion_items")) or _normalize_list_like(
            bundle.get("promotion_items")
        ):
            return True

    return False


def _has_sparse_excerpt_promotion_source(snapshot: dict[str, object]) -> bool:
    return bool(
        _normalize_list_like(snapshot.get("excerpt_hits"))
        or _normalize_list_like(snapshot.get("excerpt_citations"))
    )


_COMPLETE_SPARSE_PROVENANCE_SNAPSHOT_KEY = "_requires_complete_sparse_promotion_provenance"


def _snapshot_requests_complete_sparse_provenance(snapshot: dict[str, object]) -> bool:
    """Whether an incoming snapshot carries the strict-validation key.

    Strictness is passed between the functions of this module as the
    ``require_complete_sparse_provenance`` keyword.  A snapshot that arrives
    with the key set is still honoured, because the key can only make
    validation stricter; nothing in this module writes it into data.
    """

    return bool(snapshot.get(_COMPLETE_SPARSE_PROVENANCE_SNAPSHOT_KEY))


def _requires_complete_sparse_promotion_provenance(snapshot: dict[str, object]) -> bool:
    return any(
        key in snapshot
        for key in (
            "basket_item_ids",
            "basket_item_fingerprints",
            "basket_promotion_items",
            "basket_promotion_count",
            "basket_promotion_ready",
            "promotion_items",
            "retrieval_basket_promotion_bundle",
        )
    )


def _is_sparse_fts_promotion_record(item: dict[str, object]) -> bool:
    source_strategy = _normalize_optional_text(
        item.get("source_strategy", item.get("retrieval_source_strategy"))
    )
    return (
        source_strategy == "fts"
        or _normalize_fts_basket_item_id(item.get("item_id")) is not None
        or _normalize_fts_basket_item_id(item.get("basket_item_id")) is not None
    )


def _has_sparse_fts_promotion_records(snapshot: dict[str, object]) -> bool:
    for list_key in ("promotion_items", "basket_promotion_items"):
        for item in _normalize_list_like(snapshot.get(list_key)):
            if isinstance(item, dict) and _is_sparse_fts_promotion_record(item):
                return True
    return False


def _without_incomplete_sparse_fts_promotion_records(items: list[object]) -> list[object]:
    filtered_items: list[object] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        doc_source_record = item.get("doc_source_record")
        if not isinstance(doc_source_record, dict):
            doc_source_record = {}

        def _promotion_value(key: str) -> object:
            value = item.get(key)
            if _normalize_optional_text(value) is not None:
                return value
            return doc_source_record.get(key)

        if _is_sparse_fts_promotion_record(item) and not _flat_promotion_record_is_complete(
            item,
            source_hash=_promotion_value("source_hash"),
            doc_fingerprint=_promotion_value("doc_fingerprint"),
            doc_identity_fingerprint=_promotion_value("doc_identity_fingerprint"),
            doc_type=_promotion_value("doc_type"),
            source_type=_promotion_value("source_type"),
        ):
            continue
        filtered_items.append(item)
    return filtered_items


def _fill_missing_evidence_fingerprint(snapshot: dict[str, object]) -> None:
    """Give a snapshot with no ``retrieval_evidence_fingerprint`` the fingerprint of its other keys."""

    if _is_missing_snapshot_value(snapshot.get("retrieval_evidence_fingerprint")):
        snapshot["retrieval_evidence_fingerprint"] = _stable_fingerprint(
            {key: value for key, value in snapshot.items() if key != "retrieval_evidence_fingerprint"}
        )


def _write_basket_promotion_identity(snapshot: dict[str, object]) -> None:
    """Derive the basket identity fields of a snapshot from its ``basket_promotion_items``.

    Writes ``basket_item_ids``, ``basket_item_fingerprints``,
    ``basket_promotion_count`` and ``basket_promotion_ready`` in that order.
    Each step reads the snapshot as the steps before it left it (the count
    falls back to the ids and fingerprints just written), so this is for
    normalisers that update a snapshot in place.  A builder that reads an
    unchanged snapshot uses ``_basket_promotion_identity_from_snapshot``.
    """

    items = snapshot["basket_promotion_items"]
    snapshot["basket_item_ids"] = _basket_item_ids_from_snapshot(snapshot, basket_promotion_items=items)
    snapshot["basket_item_fingerprints"] = _basket_item_fingerprints_from_snapshot(
        snapshot,
        basket_promotion_items=items,
    )
    snapshot["basket_promotion_count"] = _basket_promotion_count_from_snapshot(
        snapshot,
        basket_promotion_items=items,
    )
    snapshot["basket_promotion_ready"] = _basket_promotion_ready_from_count(snapshot["basket_promotion_count"])


def _basket_promotion_identity_from_snapshot(
    snapshot: dict[str, object],
    basket_promotion_items: list[object],
) -> tuple[list[object], list[object], int]:
    """Return the basket item ids, fingerprints and count for ``basket_promotion_items``.

    All three are read from the same, unchanged ``snapshot``.
    """

    return (
        _basket_item_ids_from_snapshot(snapshot, basket_promotion_items=basket_promotion_items),
        _basket_item_fingerprints_from_snapshot(snapshot, basket_promotion_items=basket_promotion_items),
        _basket_promotion_count_from_snapshot(snapshot, basket_promotion_items=basket_promotion_items),
    )


def _store_basket_promotion_fields(
    target: dict[str, object],
    *,
    basket_promotion_items: list[object],
    basket_item_ids: list[object],
    basket_item_fingerprints: list[object],
    basket_promotion_count: int,
) -> None:
    """Store copies of the basket promotion items and identity, and the readiness they give."""

    target["basket_promotion_items"] = copy.deepcopy(basket_promotion_items)
    target["basket_item_ids"] = copy.deepcopy(basket_item_ids)
    target["basket_item_fingerprints"] = copy.deepcopy(basket_item_fingerprints)
    target["basket_promotion_count"] = basket_promotion_count
    target["basket_promotion_ready"] = _basket_promotion_ready_from_count(basket_promotion_count)


def _without_refused_promotion_items(items: list[object], refused_excerpt_ids: set[str]) -> list[object]:
    return [
        item for item in items
        if not isinstance(item, dict) or _sparse_promotion_excerpt_id(item) not in refused_excerpt_ids
    ]


def _exclude_refused_promotions(
    snapshot: dict[str, object], refused_excerpt_ids: set[str]
) -> None:
    """Remove verified refusals from an eligibility view while retaining source evidence."""
    if not refused_excerpt_ids:
        return
    items = _without_refused_promotion_items(
        _normalize_list_like(snapshot.get("basket_promotion_items")), refused_excerpt_ids
    )
    _store_basket_promotion_fields(
        snapshot,
        basket_promotion_items=items,
        basket_item_ids=_basket_item_ids_from_items(items),
        basket_item_fingerprints=_basket_item_fingerprints_from_items(items),
        basket_promotion_count=_basket_promotion_count_from_items(items),
    )
    if "promotion_items" in snapshot:
        promotion_items = _without_refused_promotion_items(
            _normalize_list_like(snapshot["promotion_items"]), refused_excerpt_ids
        )
        snapshot["promotion_items"] = promotion_items
        snapshot["promotion_item_count"] = len(promotion_items)
    if "accepted_model_run_links" in snapshot:
        links = _accepted_model_run_links_from_basket_items(items)
        snapshot["accepted_model_run_links"] = links
        snapshot["accepted_model_run_link_count"] = len(links)


def _clear_basket_promotion_identity_surfaces(snapshot: dict[str, object]) -> None:
    snapshot["basket_promotion_items"] = []
    snapshot["promotion_items"] = []
    snapshot["promotion_item_count"] = 0
    snapshot["basket_item_ids"] = []
    snapshot["basket_item_fingerprints"] = []
    snapshot["basket_promotion_count"] = 0
    snapshot["basket_promotion_ready"] = False
    snapshot["accepted_model_run_links"] = []
    snapshot["accepted_model_run_link_count"] = 0


def _clear_nested_basket_promotion_identity_surfaces(snapshot: dict[str, object]) -> None:
    _clear_basket_promotion_identity_surfaces(snapshot)
    for bundle_key in (
        "retrieval_evidence",
        "retrieval_summary",
        "retrieval_manifest",
        "retrieval_downstream_payload",
        "retrieval_source_bundle",
        "source_bundle",
        "retrieval_excerpt_bundle",
        "retrieval_basket_promotion_bundle",
    ):
        bundle = snapshot.get(bundle_key)
        if isinstance(bundle, dict):
            _clear_basket_promotion_identity_surfaces(bundle)
            nested_excerpt_bundle = bundle.get("retrieval_excerpt_bundle")
            if isinstance(nested_excerpt_bundle, dict):
                _clear_basket_promotion_identity_surfaces(nested_excerpt_bundle)
            nested_promotion_bundle = bundle.get("retrieval_basket_promotion_bundle")
            if isinstance(nested_promotion_bundle, dict):
                _clear_basket_promotion_identity_surfaces(nested_promotion_bundle)


def _basket_promotion_count_from_snapshot(
    snapshot: dict[str, object],
    *,
    basket_promotion_items: list[object],
) -> int:
    item_count = _basket_promotion_count_from_items(basket_promotion_items)
    if item_count:
        return item_count
    if _has_sparse_excerpt_promotion_source(snapshot):
        return 0

    for candidate_ids, _candidate_fingerprints in _basket_item_ref_snapshot_candidates(snapshot):
        basket_item_ids = _stable_fts_basket_item_ids(candidate_ids)
        if basket_item_ids:
            return len(basket_item_ids)

    if any(
        _stable_text_values(candidate_ids) or _stable_text_values(candidate_fingerprints)
        for candidate_ids, candidate_fingerprints in _basket_item_ref_snapshot_candidates(snapshot)
    ):
        return 0

    if _has_explicit_basket_promotion_item_snapshot(snapshot):
        return 0

    count = snapshot.get("basket_promotion_count")
    if _is_count(count):
        return count

    for bundle_key in ("retrieval_source_bundle", "source_bundle"):
        source_bundle = snapshot.get(bundle_key)
        if isinstance(source_bundle, dict):
            count = source_bundle.get("basket_promotion_count")
            if _is_count(count):
                return count

    retrieval_summary = snapshot.get("retrieval_summary")
    if isinstance(retrieval_summary, dict):
        count = retrieval_summary.get("basket_promotion_count")
        if _is_count(count):
            return count

    return 0


def _fts_source_strategy_from_values(*values: object, context: str) -> str:
    for value in values:
        source_strategy = _normalize_optional_text(value)
        if source_strategy is None:
            continue
        if source_strategy.casefold() != "fts":
            raise ValueError(f"{context} must use fts source_strategy")
    return "fts"


def _explicit_fts_source_strategy_from_values(*values: object, context: str) -> str | None:
    matched = False
    for value in values:
        source_strategy = _normalize_optional_text(value)
        if source_strategy is None:
            continue
        if source_strategy.casefold() != "fts":
            raise ValueError(f"{context} must use fts source_strategy")
        matched = True
    if not matched:
        return None
    return "fts"


def _fts_source_strategy_from_retrieval_envelope(
    *,
    retrieval_backend: object,
    retrieval_mode: object,
    retrieval_policy: object,
) -> str | None:
    if _normalize_optional_text(retrieval_backend) not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_BACKENDS:
        return None
    if _normalize_optional_text(retrieval_mode) not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES:
        return None
    if isinstance(retrieval_policy, dict):
        active_strategy_ids = _normalize_active_strategy_ids(
            retrieval_policy.get("active_strategy_ids"),
            field_name="retrieval envelope",
        )
        if "fts" not in active_strategy_ids:
            return None
    return "fts"


def _fts_source_strategy_from_sparse_hit_envelope(
    *,
    hit: dict[str, object],
    provenance: dict[str, object],
    retrieval_backend: object,
    retrieval_mode: object,
    retrieval_policy: object,
) -> str | None:
    for value in (
        hit.get("source_strategy"),
        hit.get("retrieval_source_strategy"),
        provenance.get("source_strategy"),
        provenance.get("retrieval_source_strategy"),
    ):
        source_strategy = _normalize_optional_text(value)
        if source_strategy is not None and source_strategy.casefold() != "fts":
            return None
    hit_retrieval_policy = hit.get("retrieval_policy", provenance.get("retrieval_policy"))
    if not isinstance(hit_retrieval_policy, dict):
        hit_retrieval_policy = retrieval_policy
    return _fts_source_strategy_from_retrieval_envelope(
        retrieval_backend=_first_text_value(
            hit.get("retrieval_backend"),
            provenance.get("retrieval_backend"),
            retrieval_backend,
        ),
        retrieval_mode=_first_text_value(
            hit.get("retrieval_mode"),
            provenance.get("retrieval_mode"),
            retrieval_mode,
        ),
        retrieval_policy=hit_retrieval_policy,
    )


def _flat_promotion_record_is_complete(
    record: dict[str, object],
    *,
    expected_query_fingerprint: object = None,
    expected_fts_match_query_fingerprint: object = None,
    **overrides: object,
) -> bool:
    """Whether a flat promotion record is a complete ``_SparsePromotionCandidate``.

    Reads every field from the record under its own name (``hash`` as the hash
    alias, the excerpt id through ``_sparse_promotion_excerpt_id`` and the
    strategy from ``source_strategy`` or ``retrieval_source_strategy``).  A
    keyword in ``overrides`` replaces the value read for that field.
    """

    fields: dict[str, object] = {
        key: record.get(key) for key in _FLAT_PROMOTION_RECORD_CHECKED_KEYS
    }
    fields["excerpt_id"] = _sparse_promotion_excerpt_id(record)
    fields["hash_alias"] = record.get("hash")
    fields["source_strategy"] = record.get("source_strategy", record.get("retrieval_source_strategy"))
    fields.update(overrides)
    candidate = _SparsePromotionCandidate.parse(
        **fields,
        expected_query_fingerprint=expected_query_fingerprint,
        expected_fts_match_query_fingerprint=expected_fts_match_query_fingerprint,
    )
    return candidate.rejection_reason() is None


# The fields of a flat promotion record that the completeness check reads under
# the same name.
_FLAT_PROMOTION_RECORD_CHECKED_KEYS = (
    "doc_id",
    "source_hash",
    "doc_fingerprint",
    "doc_identity_fingerprint",
    "excerpt_fingerprint",
    "excerpt_lookup_fingerprint",
    "excerpt_text_hash",
    "snippet_text_hash",
    "span",
    "retrieval_backend",
    "retrieval_mode",
    "doc_type",
    "source_type",
    "excerpt_text",
    "snippet",
    "query_fingerprint",
    "fts_match_query_fingerprint",
    "rank",
    "fts_rank",
    "matched_terms",
    "match_count",
)

# Candidate fields held exactly as stored: their writer hashes and measures the
# texts as written, edge whitespace included.
_SPARSE_CANDIDATE_RAW_TEXT_FIELDS = frozenset({"excerpt_text", "snippet"})
# Candidate fields that are not texts and are held as given.
_SPARSE_CANDIDATE_VALUE_FIELDS = frozenset({"span", "rank", "fts_rank", "matched_terms", "match_count"})


@dataclass(frozen=True)
class _PromotionHitFields:
    """Resolve an excerpt hit's copied fields for validation and publication.

    Outer hit fields precede nested provenance. The recorded final rank is
    the exception; it precedes the outer rank and stays separate from the
    native FTS score and document rank. Callers pass only eligible fallbacks
    (for example run routing, never an unverified replacement identity).
    """

    hit: dict[str, object]
    provenance: dict[str, object]

    def _claims(self, key: str) -> tuple[object, object]:
        if key == "rank":
            return self.provenance.get(key), self.hit.get(key)
        return self.hit.get(key), self.provenance.get(key)

    def text(self, key: str, *fallbacks: object) -> str | None:
        return _first_text_value(*self._claims(key), *fallbacks)

    def snapshot(self, key: str, *fallbacks: object) -> object:
        return _first_snapshot_value(*self._claims(key), *fallbacks)

    def present(self, key: str, fallback: object = None) -> object:
        # Explicit empty aggregate values are meaningful in the stored wire.
        return self.hit.get(key, self.provenance.get(key, fallback))

    def excerpt_text(self) -> str | None:
        return _first_raw_text_value(*self._claims("excerpt_text"))

    def snippet(self) -> str | None:
        return _first_raw_text_value(*self._claims("snippet"), *self._claims("excerpt_text"))

    def excerpt_text_hash(self, *, include_rejected_outer_alias: bool = False) -> str | None:
        # The raw outer alias may be reported in a refusal; it does not
        # supply the digest required to admit an excerpt to the Basket.
        outer_alias = self.hit.get("hash") if include_rejected_outer_alias else None
        return self.text("excerpt_text_hash", outer_alias, self.provenance.get("hash"))


@dataclass(frozen=True)
class _SparsePromotionCandidate:
    """One sparse excerpt offered for basket promotion, read once.

    ``rejection_reason`` is the one rule for whether it can be promoted: it
    returns the first reason it cannot, or None, and a candidate is complete
    exactly when it has no reason.

    This is a consistency check for stale or partly rewritten snapshots, not
    tamper detection.  Every value it compares comes from the same snapshot,
    and the fingerprints and text hashes are unkeyed, so a record rewritten
    as a whole with recomputed hashes passes.  Callers must not treat a pass
    as proof that the record came from a retrieval run; the live promotion
    path applies its own check in ``retrieval.service``.

    Text fields are held stripped, None when blank, except the excerpt text
    and snippet, which are held as stored.  The ``expected_*`` fingerprints
    are the run's, when the snapshot states them.

    The excerpt text, and the snippet hash for a snippet, must be stated: a
    hash with nothing to recompute it from, or one derived from the text it
    is checked against, could never fail.
    """

    doc_id: str | None = None
    excerpt_id: str | None = None
    source_hash: str | None = None
    doc_fingerprint: str | None = None
    doc_identity_fingerprint: str | None = None
    doc_type: str | None = None
    source_type: str | None = None
    excerpt_fingerprint: str | None = None
    excerpt_lookup_fingerprint: str | None = None
    excerpt_text_hash: str | None = None
    snippet_text_hash: str | None = None
    hash_alias: str | None = None
    excerpt_text: str | None = None
    snippet: str | None = None
    span: object = None
    source_strategy: str | None = None
    retrieval_backend: str | None = None
    retrieval_mode: str | None = None
    query_fingerprint: str | None = None
    expected_query_fingerprint: str | None = None
    fts_match_query_fingerprint: str | None = None
    expected_fts_match_query_fingerprint: str | None = None
    result_fingerprint: str | None = None
    expected_result_fingerprint: str | None = None
    rank: object = None
    final_rank_claims: tuple[object, ...] = ()
    conflicting_source_claim: str | None = None
    fts_rank: object = None
    matched_terms: object = None
    match_count: object = None
    conflicting_match_claim: str | None = None

    @classmethod
    def parse(cls, **values: object) -> _SparsePromotionCandidate:
        """Build a candidate from loose values, normalizing each by its kind."""

        return cls(
            **{
                name: (
                    _raw_optional_text(value)
                    if name in _SPARSE_CANDIDATE_RAW_TEXT_FIELDS
                    else value
                    if name in _SPARSE_CANDIDATE_VALUE_FIELDS
                    else _normalize_optional_text(value)
                )
                for name, value in values.items()
            }
        )

    @classmethod
    def from_hit(
        cls,
        fields: _PromotionHitFields,
        *,
        source_strategy: object,
        context: Mapping[str, object],
    ) -> _SparsePromotionCandidate:
        """Read a candidate from an excerpt hit and its provenance.

        Each field comes from the hit first and then from its provenance,
        except the rank, which comes from the provenance first; the excerpt
        text hash falls back to the provenance ``hash``.  ``context`` holds
        the run's routing and fingerprints: each fills a field that neither
        states, and the run's fingerprints are the expected ones. Each stated
        copy of the final rank, source identity, snippet digest or verified
        match evidence must agree.
        The snippet defaults to the excerpt text, as the item built from the hit stores it.
        """

        hit, provenance = fields.hit, fields.provenance
        conflicting_source_claim = None
        for key in ("doc_id", "excerpt_id", "source_hash", "doc_type", "excerpt_text_hash", "snippet_text_hash"):
            if _conflicting_snapshot_text_claim(hit.get(key), provenance.get(key)):
                conflicting_source_claim = key
                break
        return cls(
            doc_id=fields.text("doc_id"),
            excerpt_id=fields.text("excerpt_id"),
            source_hash=fields.text("source_hash"),
            doc_fingerprint=fields.text("doc_fingerprint"),
            doc_identity_fingerprint=fields.text("doc_identity_fingerprint"),
            doc_type=fields.text("doc_type"),
            source_type=fields.text("source_type"),
            excerpt_fingerprint=fields.text("excerpt_fingerprint"),
            excerpt_lookup_fingerprint=fields.text("excerpt_lookup_fingerprint"),
            excerpt_text_hash=fields.excerpt_text_hash(),
            snippet_text_hash=fields.text("snippet_text_hash"),
            hash_alias=fields.text("hash"),
            excerpt_text=fields.excerpt_text(),
            snippet=fields.snippet(),
            span=fields.snapshot("span"),
            source_strategy=_normalize_optional_text(source_strategy),
            retrieval_backend=fields.text("retrieval_backend", context.get("retrieval_backend")),
            retrieval_mode=fields.text("retrieval_mode", context.get("retrieval_mode")),
            query_fingerprint=fields.text("query_fingerprint", context.get("query_fingerprint")),
            expected_query_fingerprint=_first_text_value(context.get("query_fingerprint")),
            fts_match_query_fingerprint=fields.text(
                "fts_match_query_fingerprint",
                context.get("fts_match_query_fingerprint"),
            ),
            expected_fts_match_query_fingerprint=_first_text_value(
                context.get("fts_match_query_fingerprint")
            ),
            result_fingerprint=fields.text("result_fingerprint"),
            expected_result_fingerprint=_first_text_value(context.get("result_fingerprint")),
            rank=fields.snapshot("rank"),
            final_rank_claims=(hit.get("rank"), hit.get("hybrid_rank"), provenance.get("hybrid_rank")),
            conflicting_source_claim=conflicting_source_claim,
            fts_rank=fields.snapshot("fts_rank"),
            matched_terms=fields.snapshot("matched_terms"),
            match_count=fields.snapshot("match_count"),
            conflicting_match_claim=_duplicate_fts_match_claim_rejection_reason(hit, provenance),
        )

    def rejection_reason(
        self,
        *,
        require_hit_evidence: bool = False,
        query_terms: tuple[str, ...] | None = None,
        verified_document_refusals: _VerifiedPromotionDocumentRefusals | None = None,
    ) -> str | None:
        """Return the first reason this candidate cannot be promoted, or None.

        ``require_hit_evidence`` is for an excerpt hit promoted from a
        retrieval payload: it must also state its result fingerprint and its
        match provenance, and its lookup fingerprint must name the stated
        retrieval mode.  Without it (a stored promotion record), the match
        provenance is checked only when some of it is stated, and a hybrid
        record's lookup fingerprint may name the fts_first mode instead.

        ``verified_document_refusals`` carries disagreements independently
        bound to this hit's citation.

        The checks after ``missing_doc_fingerprint`` have no reason of their
        own and report ``incomplete_sparse_promotion_provenance``.
        """

        routing_reason = _promotion_fts_routing_rejection_reason(
            (self.source_strategy,), self.retrieval_backend, self.retrieval_mode,
        )
        if routing_reason is not None:
            return "non_fts_source_strategy" if routing_reason == "non_fts_source_strategy" else "non_fts_backend"
        for name, actual, expected in (
            ("query_fingerprint", self.query_fingerprint, self.expected_query_fingerprint),
            (
                "fts_match_query_fingerprint",
                self.fts_match_query_fingerprint,
                self.expected_fts_match_query_fingerprint,
            ),
        ):
            problem = _expected_fingerprint_problem(actual, expected)
            if problem is not None:
                return f"{problem}_{name}"
        if require_hit_evidence:
            if self.result_fingerprint is None:
                return "missing_result_fingerprint"
            if _expected_fingerprint_problem(self.result_fingerprint, self.expected_result_fingerprint):
                return "stale_result_fingerprint"
        match_values = (self.rank, self.fts_rank, self.matched_terms, self.match_count)
        match_reason = None
        if require_hit_evidence or any(not _is_missing_snapshot_value(value) for value in match_values):
            match_reason = _fts_hit_match_rejection_reason(
                rank=self.rank,
                fts_rank=self.fts_rank,
                matched_terms=self.matched_terms,
                match_count=self.match_count,
                excerpt_text=self.excerpt_text,
                query_terms=query_terms,
                final_rank_claims=self.final_rank_claims,
            )
        if match_reason is None and query_terms is not None:
            match_reason = self.conflicting_match_claim
        reason = _promotion_match_and_text_rejection_reason(
            match_reason, self.excerpt_text, self.excerpt_text_hash,
        )
        if reason is not None:
            return reason
        assert self.excerpt_text is not None and self.excerpt_text_hash is not None
        text_hash = self.excerpt_text_hash
        assert self.retrieval_mode is not None and self.retrieval_backend is not None
        lookup_modes = (self.retrieval_mode,)
        if not require_hit_evidence and self.retrieval_mode == _HYBRID_RETRIEVAL_MODE:
            lookup_modes += (_FTS_FIRST_RETRIEVAL_MODE,)
        span, reason = _PromotionExcerptEvidence(
            excerpt_text=self.excerpt_text,
            text_hash=text_hash,
            snippet=self.snippet,
            snippet_text_hash=self.snippet_text_hash,
            doc_id=self.doc_id,
            excerpt_id=self.excerpt_id,
            source_hash=self.source_hash,
            retrieval_backend=self.retrieval_backend,
            retrieval_modes=lookup_modes,
            excerpt_fingerprint=self.excerpt_fingerprint,
            excerpt_lookup_fingerprint=self.excerpt_lookup_fingerprint,
        ).check(
            lambda: _read_sparse_promotion_span(self.span),
            snippet_form="sparse",
            document_refusals=verified_document_refusals,
        )
        if reason is not None:
            return reason
        assert span is not None
        if self.doc_identity_fingerprint is None:
            return "missing_doc_identity_fingerprint"
        if self.doc_type is None or self.source_type is None:
            return "missing_source_type"
        if self.source_type != self.doc_type:
            return "stale_source_type"
        if self.excerpt_fingerprint is None:
            return "missing_excerpt_fingerprint"
        if self.excerpt_lookup_fingerprint is None:
            return "missing_excerpt_lookup_fingerprint"
        if self.doc_fingerprint is None:
            return "missing_doc_fingerprint"
        # The live FTS path stores each excerpt as ``text[char_start:char_end]``
        # (see RetrievalService._iter_fts_segments), so the span width always
        # equals the excerpt text length.  A stored snapshot whose char_range
        # width disagrees with its own excerpt text could never have come from
        # that path: the span no longer locates the promoted text, which breaks
        # deterministic span<->text correspondence even when the fingerprints
        # are internally self-consistent.  Reject it as a stale source record.
        char_range = cast("dict[str, int]", span["char_range"])
        if (
            self.doc_identity_fingerprint
            != _stable_fingerprint(
                {"doc_id": self.doc_id, "source_hash": self.source_hash, "doc_type": self.doc_type}
            )
            or (self.snippet is None and self.snippet_text_hash is not None)
            or (self.hash_alias is not None and self.hash_alias != text_hash)
            or char_range["end"] - char_range["start"] != len(self.excerpt_text)
        ):
            return "incomplete_sparse_promotion_provenance"
        if self.conflicting_source_claim is not None:
            if self.conflicting_source_claim == "snippet_text_hash":
                return _promotion_evidence_rejection_reason(
                    document=verified_document_refusals, snippet_refusal="stale_snippet_text_hash",
                )
            return f"stale_{self.conflicting_source_claim}"
        return None


def _read_sparse_promotion_span(span: object) -> tuple[dict[str, object] | None, str | None]:
    if not isinstance(span, dict):
        return None, "invalid_span"
    char_range = span.get("char_range")
    if not isinstance(char_range, dict):
        return None, "invalid_span"
    start = char_range.get("start")
    end = char_range.get("end")
    if (
        not _is_count(start)
        or not _is_count(end)
        or end <= start
    ):
        return None, "invalid_span"
    return span, None


# Reserved item keys from an earlier design that marked items in band.  Nothing
# here writes them any more; an incoming item that carries one has it dropped
# on normalisation, and it never contributes to a promotion item fingerprint.
_INTERNAL_PROMOTION_ITEM_MARKERS = ("_has_explicit_basket_item_id",)


def _promotion_item_fingerprint(item: dict[str, object]) -> str:
    return _stable_fingerprint(
        {
            key: value
            for key, value in item.items()
            if key != "promotion_item_fingerprint"
            and key not in _INTERNAL_PROMOTION_ITEM_MARKERS
        }
    )


def _with_promotion_item_fingerprint(item: dict[str, object]) -> dict[str, object]:
    item["promotion_item_fingerprint"] = _promotion_item_fingerprint(item)
    return item


def _normalize_basket_promotion_items(items: list[object]) -> list[object]:
    """Normalise promotion items, keeping the first item for each canonical basket item id."""

    normalized: list[object] = []
    seen_item_ids: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            item_snapshot = copy.deepcopy(item)
            for marker in _INTERNAL_PROMOTION_ITEM_MARKERS:
                item_snapshot.pop(marker, None)
            item_id = _canonical_basket_item_id_for_promotion_item(item_snapshot)
            if item_id is None or item_id in seen_item_ids:
                continue
            seen_item_ids.add(item_id)
            item_snapshot["item_id"] = item_id
            item_snapshot["basket_item_id"] = item_id
            item_snapshot["item_type"] = "excerpt"
            item_snapshot["source_strategy"] = _fts_source_strategy_from_values(
                item_snapshot.get("source_strategy"),
                item_snapshot.get("retrieval_source_strategy"),
                context="basket promotion item",
            )
            item_snapshot["retrieval_source_strategy"] = item_snapshot["source_strategy"]
            if _is_missing_snapshot_value(item_snapshot.get("snippet")):
                snippet = _first_raw_text_value(item_snapshot.get("excerpt_text"))
                if snippet is not None:
                    item_snapshot["snippet"] = snippet
            item_snapshot["canonical_demo_path_steps"] = list(RETRIEVAL_DEMO_PATH_STEPS)
            query_constraints = item_snapshot.get("query_constraints")
            if isinstance(query_constraints, dict):
                item_snapshot["query_constraints"] = _normalize_query_constraints_snapshot(query_constraints)
                item_snapshot["query_constraints_fingerprint"] = _stable_fingerprint(
                    item_snapshot["query_constraints"]
                )
            retrieval_policy = item_snapshot.get("retrieval_policy")
            if isinstance(retrieval_policy, dict):
                item_snapshot["retrieval_policy"] = _normalize_policy_snapshot(retrieval_policy)
            if isinstance(item_snapshot.get("citation_status"), dict):
                item_snapshot["citation_status"] = _normalize_citation_status_snapshot(
                    item_snapshot.get("citation_status")
                )
            item_snapshot["basket_item_fingerprint"] = _basket_item_fingerprint(item_snapshot)
            _with_promotion_item_fingerprint(item_snapshot)
            normalized.append(item_snapshot)
    return normalized


def _normalize_basket_promotion_item_strategy_labels(item: dict[str, object]) -> None:
    has_source_strategy = not _is_missing_snapshot_value(item.get("source_strategy"))
    has_retrieval_source_strategy = not _is_missing_snapshot_value(item.get("retrieval_source_strategy"))
    source_strategy = _fts_source_strategy_from_values(
        item.get("source_strategy"),
        item.get("retrieval_source_strategy"),
        context="basket promotion item",
    )
    if has_source_strategy:
        item["source_strategy"] = source_strategy
    if has_retrieval_source_strategy:
        item["retrieval_source_strategy"] = source_strategy


def _basket_promotion_items_from_snapshot(
    snapshot: dict[str, object],
    *,
    require_complete_sparse_provenance: bool = False,
    use_explicit_promotion_items: bool = False,
) -> list[object]:
    """Return basket promotion refs from a sparse retrieval snapshot."""

    requires_complete_sparse_promotion = (
        require_complete_sparse_provenance
        or _snapshot_requests_complete_sparse_provenance(snapshot)
    )

    def normalize_promotion_items(items: list[object]) -> list[object]:
        normalized_items = _normalize_basket_promotion_items(items)
        if requires_complete_sparse_promotion and _has_sparse_excerpt_promotion_source(snapshot):
            normalized_items = _without_sparse_strategy_only_promotion_markers(normalized_items)
        verified_query_terms = _verified_replay_query_terms(snapshot)
        if verified_query_terms is not None:
            normalized_items = [
                item
                for item in normalized_items
                if not isinstance(item, dict)
                or _replay_promotion_item_match_rejection_reason(item, verified_query_terms) is None
            ]
        return normalized_items

    basket_promotion_items = _normalize_list_like(snapshot.get("basket_promotion_items", []))
    if basket_promotion_items or use_explicit_promotion_items:
        return normalize_promotion_items(basket_promotion_items)

    retrieval_evidence = snapshot.get("retrieval_evidence")
    if isinstance(retrieval_evidence, dict):
        basket_promotion_items = _normalize_list_like(
            retrieval_evidence.get("basket_promotion_items", [])
        )
        if basket_promotion_items:
            return normalize_promotion_items(basket_promotion_items)

    for bundle_key in ("retrieval_source_bundle", "source_bundle"):
        source_bundle = snapshot.get(bundle_key)
        if isinstance(source_bundle, dict):
            basket_promotion_items = _normalize_list_like(
                source_bundle.get("basket_promotion_items", [])
            )
            if basket_promotion_items:
                return normalize_promotion_items(basket_promotion_items)

    promotion_items = _normalize_list_like(snapshot.get("promotion_items", []))
    if promotion_items:
        return normalize_promotion_items(promotion_items)

    excerpt_hits = _normalize_list_like(snapshot.get("excerpt_hits", []))
    if not excerpt_hits:
        excerpt_bundle = snapshot.get("retrieval_excerpt_bundle")
        if isinstance(excerpt_bundle, dict):
            excerpt_hits = _normalize_list_like(excerpt_bundle.get("excerpt_hits", []))
    if excerpt_hits:
        return _basket_promotion_items_from_excerpt_hits(
            snapshot,
            excerpt_hits,
            require_complete_sparse_provenance=requires_complete_sparse_promotion,
        )

    excerpt_citations = _normalize_list_like(snapshot.get("excerpt_citations", []))
    if excerpt_citations:
        return _basket_promotion_items_from_excerpt_hits(
            snapshot,
            excerpt_citations,
            require_complete_sparse_provenance=requires_complete_sparse_promotion,
        )

    return []


def _without_sparse_strategy_only_promotion_markers(items: list[object]) -> list[object]:
    """Keep only the promotion items whose stored provenance is complete.

    A stated basket item id does not exempt an item: without the provenance
    no add-kwargs could be built for it, so keeping it would report a
    promotion that cannot be made.
    """

    filtered_items: list[object] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if not _flat_promotion_record_is_complete(item):
            continue
        filtered_items.append(item)
    return filtered_items


def _sparse_promotion_provenance_candidates(snapshot: dict[str, object]) -> list[dict[str, object]]:
    candidates: list[dict[str, object]] = []
    for source_key in ("basket_promotion_items", "excerpt_hits", "excerpt_citations"):
        for candidate in _normalize_list_like(snapshot.get(source_key)):
            if isinstance(candidate, dict):
                candidates.append(candidate)
                provenance = candidate.get("provenance")
                if isinstance(provenance, dict):
                    candidates.append(provenance)
                for nested_key in ("basket_promotion_items", "promotion_items"):
                    for nested_candidate in _normalize_list_like(candidate.get(nested_key)):
                        if isinstance(nested_candidate, dict):
                            candidates.append(nested_candidate)
    return candidates


def _promotion_item_matches_sparse_candidate(
    item: dict[str, object],
    candidate: dict[str, object],
) -> bool:
    for key in ("item_id", "basket_item_id", "excerpt_id", "excerpt_lookup_fingerprint"):
        item_value = _normalize_optional_text(item.get(key))
        candidate_value = _normalize_optional_text(candidate.get(key))
        if item_value is not None and candidate_value is not None and item_value == candidate_value:
            return True

    item_identity = _canonical_basket_item_id_for_promotion_item(item)
    candidate_identity = _canonical_basket_item_id_for_promotion_item(candidate)
    return item_identity is not None and item_identity == candidate_identity


def _sparse_promotion_item_identity_rejection_reason(item: dict[str, object]) -> str | None:
    explicit_item_ids = [
        item_id
        for item_id in (
            _normalize_fts_basket_item_id(item.get("basket_item_id")),
            _normalize_fts_basket_item_id(item.get("item_id")),
        )
        if item_id is not None
    ]
    if len(set(explicit_item_ids)) > 1:
        return "stale_basket_item_id"
    explicit_item_id = explicit_item_ids[0] if explicit_item_ids else None
    if explicit_item_id is None:
        return None
    expected_item_id = _basket_item_id_for_excerpt(
        source_strategy=_first_text_value(
            item.get("source_strategy"),
            item.get("retrieval_source_strategy"),
        ),
        excerpt_id=item.get("excerpt_id"),
    )
    if expected_item_id is not None and explicit_item_id != expected_item_id:
        return "stale_basket_item_id"
    return None


def _with_sparse_promotion_provenance_from_payload(
    item: dict[str, object],
    payload: dict[str, object],
    bundle_context: Mapping[str, object],
) -> dict[str, object]:
    enriched_item = copy.deepcopy(item)
    _normalize_basket_promotion_item_strategy_labels(enriched_item)
    _canonical_basket_item_id_for_promotion_item(enriched_item)
    for candidate in _sparse_promotion_provenance_candidates(payload):
        if not _promotion_item_matches_sparse_candidate(enriched_item, candidate):
            continue
        candidate_provenance = candidate.get("provenance")
        if not isinstance(candidate_provenance, dict):
            candidate_provenance = {}
        for key in (
            "doc_id",
            "source_hash",
            "doc_fingerprint",
            "doc_identity_fingerprint",
            "doc_source_record",
            "doc_source_record_fingerprint",
            "excerpt_fingerprint",
            "excerpt_lookup_fingerprint",
            "excerpt_text_hash",
            "span",
            "retrieval_backend",
            "retrieval_mode",
            "doc_type",
            "source_type",
            "excerpt_text",
            "snippet",
            "snippet_text_hash",
            "query_fingerprint",
            "fts_match_query_fingerprint",
        ):
            fallback_value = _first_snapshot_value(candidate.get(key), candidate_provenance.get(key))
            if key == "excerpt_text_hash" and _is_missing_snapshot_value(fallback_value):
                fallback_value = candidate_provenance.get("hash")
            if _is_missing_snapshot_value(enriched_item.get(key)) and not _is_missing_snapshot_value(fallback_value):
                enriched_item[key] = copy.deepcopy(fallback_value)
        embedded_record = enriched_item.get("doc_source_record")
        if isinstance(embedded_record, dict):
            for key in (
                "doc_id",
                "source_hash",
                "doc_fingerprint",
                "doc_identity_fingerprint",
                "doc_source_record_fingerprint",
                "doc_type",
                "source_type",
                "title_hint",
                *[
                    routing_key
                    for routing_key, _required_value in _REQUIRED_SPARSE_DOC_SOURCE_ROUTING
                    if routing_key not in _DOC_SOURCE_RECORD_ROUTING_SKIP
                ],
            ):
                if _is_missing_snapshot_value(enriched_item.get(key)):
                    embedded_value = embedded_record.get(key)
                    if not _is_missing_snapshot_value(embedded_value):
                        enriched_item[key] = copy.deepcopy(embedded_value)
        if _is_missing_snapshot_value(enriched_item.get("source_strategy")):
            source_strategy = _first_text_value(
                candidate.get("source_strategy"),
                candidate.get("retrieval_source_strategy"),
                candidate_provenance.get("source_strategy"),
                candidate_provenance.get("retrieval_source_strategy"),
            )
            if source_strategy is not None:
                enriched_item["source_strategy"] = source_strategy
        _normalize_basket_promotion_item_strategy_labels(enriched_item)
        if _flat_promotion_record_is_complete(
            enriched_item,
            expected_query_fingerprint=bundle_context.get("query_fingerprint"),
            expected_fts_match_query_fingerprint=bundle_context.get("fts_match_query_fingerprint"),
        ):
            return enriched_item
    return {}


def _basket_promotion_items_from_excerpt_hits(
    snapshot: dict[str, object],
    excerpt_hits: list[object],
    *,
    require_complete_sparse_provenance: bool = False,
) -> list[object]:
    """Rebuild deterministic basket refs when only excerpt-hit snapshots survive."""

    retrieval_summary = snapshot.get("retrieval_summary")
    if not isinstance(retrieval_summary, dict):
        retrieval_summary = {}
    retrieval_provenance = snapshot.get("retrieval_provenance")
    if not isinstance(retrieval_provenance, dict):
        retrieval_provenance = {}
    retrieval_citation_bundle = snapshot.get("retrieval_citation_bundle")
    if not isinstance(retrieval_citation_bundle, dict):
        retrieval_citation_bundle = {}
    retrieval_evidence = snapshot.get("retrieval_evidence")
    if not isinstance(retrieval_evidence, dict):
        retrieval_evidence = {}

    retrieval_policy = snapshot.get("retrieval_policy")
    if not isinstance(retrieval_policy, dict):
        retrieval_policy = snapshot.get("policy")
    if not isinstance(retrieval_policy, dict):
        retrieval_policy = retrieval_summary.get("retrieval_policy")
    if not isinstance(retrieval_policy, dict):
        retrieval_policy = retrieval_provenance.get("retrieval_policy")
    if not isinstance(retrieval_policy, dict):
        retrieval_policy = retrieval_citation_bundle.get("retrieval_policy")
    if not isinstance(retrieval_policy, dict):
        retrieval_policy = retrieval_evidence.get("retrieval_policy")
    normalized_retrieval_policy = _normalize_policy_snapshot(
        retrieval_policy if isinstance(retrieval_policy, dict) else {}
    )
    retrieval_backend = _first_text_value(
        snapshot.get("retrieval_backend"),
        retrieval_summary.get("retrieval_backend"),
        retrieval_provenance.get("retrieval_backend"),
        retrieval_citation_bundle.get("retrieval_backend"),
        retrieval_evidence.get("retrieval_backend"),
        normalized_retrieval_policy.get("retrieval_backend"),
    )
    retrieval_mode = _first_text_value(
        snapshot.get("retrieval_mode"),
        retrieval_summary.get("retrieval_mode"),
        retrieval_provenance.get("retrieval_mode"),
        retrieval_citation_bundle.get("retrieval_mode"),
        retrieval_evidence.get("retrieval_mode"),
        normalized_retrieval_policy.get("retrieval_mode"),
    )
    result_fingerprint = _first_text_value(
        snapshot.get("result_fingerprint"),
        retrieval_summary.get("result_fingerprint"),
        retrieval_provenance.get("result_fingerprint"),
        retrieval_citation_bundle.get("result_fingerprint"),
        retrieval_evidence.get("result_fingerprint"),
    )
    query = snapshot.get("query")
    if not isinstance(query, dict):
        query = {}
    query_constraints = query.get("constraints", {})
    if not isinstance(query_constraints, dict):
        query_constraints = {}
    normalized_query_constraints = _replay_run_query_constraints(
        snapshot,
        retrieval_provenance.get(
            "query_constraints",
            retrieval_citation_bundle.get(
                "query_constraints",
                retrieval_evidence.get("query_constraints", query_constraints),
            ),
        ),
    )
    query_fingerprint, fts_match_query_fingerprint = _replay_query_fingerprints(snapshot)
    verified_query_terms = _verified_replay_query_terms(snapshot)
    if query_fingerprint is None:
        query_fingerprint = _query_fingerprint_from_query_snapshot(query)
    query_scope = _replay_query_scope(snapshot)
    query_intent = _replay_query_intent(snapshot)
    query_date_range = _normalize_optional_list_like(
        normalized_query_constraints.get(
            "date_range",
            retrieval_summary.get(
                "query_date_range",
                retrieval_provenance.get(
                    "query_date_range",
                    retrieval_citation_bundle.get(
                        "query_date_range",
                        retrieval_evidence.get("query_date_range"),
                    ),
                ),
            ),
        )
    )
    citation_status = _replay_citation_status(snapshot)
    citation_status = _linked_replay_citation_status(snapshot, citation_status) or citation_status
    retrieval_evidence_fingerprint = _first_text_value(
        snapshot.get("retrieval_evidence_fingerprint"),
        retrieval_summary.get("retrieval_evidence_fingerprint"),
        retrieval_provenance.get("retrieval_evidence_fingerprint"),
        retrieval_citation_bundle.get("retrieval_evidence_fingerprint"),
        retrieval_evidence.get("retrieval_evidence_fingerprint"),
    )
    doc_rank_by_id = _doc_rank_by_id_from_snapshot(snapshot)
    fts_rank_by_excerpt_id = _fts_rank_by_excerpt_id_from_snapshot(snapshot)
    requires_complete_sparse_promotion = (
        require_complete_sparse_provenance
        or _snapshot_requests_complete_sparse_provenance(snapshot)
    )
    items: list[object] = []
    seen: set[str] = set()
    for hit in excerpt_hits:
        if not isinstance(hit, dict):
            continue
        provenance = hit.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {}
        fields = _PromotionHitFields(hit, provenance)
        if _conflicting_snapshot_text_claim(hit.get("excerpt_id"), provenance.get("excerpt_id")):
            continue
        if verified_query_terms is not None and _duplicate_fts_match_claim_rejection_reason(hit, provenance) is not None:
            continue
        excerpt_id = _first_text_value(hit.get("excerpt_id"))
        if excerpt_id is None or excerpt_id in seen:
            continue
        seen.add(excerpt_id)

        hit_scope, scope_reason = _replay_item_query_scope(hit, provenance, query_scope)
        if scope_reason is not None:
            continue
        hit_intent, intent_reason = _replay_item_query_intent(hit, provenance, query_intent)
        if intent_reason is not None:
            continue
        embedded_record_snapshot = fields.snapshot("doc_source_record")
        embedded_record = embedded_record_snapshot if isinstance(embedded_record_snapshot, dict) else {}
        try:
            source_strategy = _explicit_fts_source_strategy_from_values(
                hit.get("source_strategy"),
                hit.get("retrieval_source_strategy"),
                provenance.get("source_strategy"),
                provenance.get("retrieval_source_strategy"),
                context="sparse excerpt hit",
            )
        except ValueError:
            explicit_source_strategy = _first_text_value(
                hit.get("source_strategy"),
                hit.get("retrieval_source_strategy"),
                provenance.get("source_strategy"),
                provenance.get("retrieval_source_strategy"),
            )
            if (
                _normalize_optional_text(retrieval_mode) == _HYBRID_RETRIEVAL_MODE
                and explicit_source_strategy == "vector"
            ):
                continue
            raise
        hit_retrieval_policy = hit.get("retrieval_policy", provenance.get("retrieval_policy"))
        if not isinstance(hit_retrieval_policy, dict):
            hit_retrieval_policy = normalized_retrieval_policy
        if source_strategy is None:
            source_strategy = _fts_source_strategy_from_sparse_hit_envelope(
                hit=hit,
                provenance=provenance,
                retrieval_backend=retrieval_backend,
                retrieval_mode=retrieval_mode,
                retrieval_policy=normalized_retrieval_policy,
            )
            if source_strategy is None:
                continue
        doc_id = fields.text("doc_id")
        lifecycle_status = fields.text("lifecycle_status")
        if lifecycle_status is None:
            lifecycle_status = _first_text_value(embedded_record.get("lifecycle_status"))
        if lifecycle_status is not None and lifecycle_status.casefold() in _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES:
            continue
        source_hash = fields.text("source_hash")
        doc_fingerprint = fields.text("doc_fingerprint", embedded_record.get("doc_fingerprint"))
        excerpt_lookup_fingerprint = fields.text("excerpt_lookup_fingerprint")
        excerpt_text_hash = fields.excerpt_text_hash()
        snippet = fields.snippet()
        # The snippet hash is taken only as stated: a hash computed here from the
        # snippet would always match it, so the check below could not reject it.
        snippet_text_hash = fields.text("snippet_text_hash")
        span = fields.snapshot("span")
        # The match provenance is resolved once, so the item stores the values the
        # check below validated (the rank from the provenance first, the others
        # from the hit first, as _SparsePromotionCandidate.from_hit reads them).
        rank = fields.snapshot("rank")
        fts_rank = fields.snapshot("fts_rank")
        matched_terms = fields.snapshot("matched_terms")
        match_count = fields.snapshot("match_count")
        if requires_complete_sparse_promotion:
            # The item stores the doc fingerprint with the embedded source
            # record as a last fallback, so that is the value checked.
            candidate = replace(
                _SparsePromotionCandidate.from_hit(
                    fields,
                    source_strategy=source_strategy,
                    context={
                        "retrieval_backend": retrieval_backend,
                        "retrieval_mode": retrieval_mode,
                        "query_fingerprint": query_fingerprint,
                        "fts_match_query_fingerprint": fts_match_query_fingerprint,
                    },
                ),
                doc_fingerprint=doc_fingerprint,
            )
            if candidate.rejection_reason(query_terms=verified_query_terms) is not None:
                continue
        basket_item_id = _basket_item_id_for_excerpt(
            source_strategy=source_strategy,
            excerpt_id=excerpt_id,
        )
        items.append(
            _build_basket_promotion_offer(
                basket_item_id=basket_item_id,
                doc_id=doc_id,
                doc_type=fields.text("doc_type"),
                source_type=fields.text("source_type", fields.text("doc_type")),
                title_hint=fields.text("title_hint"),
                source_hash=source_hash,
                doc_fingerprint=doc_fingerprint,
                doc_identity_fingerprint=fields.text("doc_identity_fingerprint"),
                doc_source_record=embedded_record_snapshot,
                doc_source_record_fingerprint=fields.text("doc_source_record_fingerprint"),
                excerpt_id=excerpt_id,
                excerpt_text=fields.excerpt_text(),
                snippet=snippet,
                snippet_text_hash=snippet_text_hash,
                excerpt_fingerprint=fields.text("excerpt_fingerprint"),
                excerpt_lookup_fingerprint=excerpt_lookup_fingerprint,
                excerpt_text_hash=excerpt_text_hash,
                span=span,
                route_evidence={
                    "doc_rank": fields.present("doc_rank", doc_rank_by_id.get(doc_id)),
                    "rank": rank,
                    "fts_rank": (
                        fts_rank if fts_rank is not None else fts_rank_by_excerpt_id.get(excerpt_id)
                    ),
                    "matched_terms": matched_terms,
                    "match_count": match_count,
                    "source_strategy": source_strategy,
                    "retrieval_source_strategy": source_strategy,
                    "retrieval_backend": fields.text("retrieval_backend", retrieval_backend),
                    "retrieval_mode": fields.text("retrieval_mode", retrieval_mode),
                    "retrieval_policy": copy.deepcopy(
                        _normalize_policy_snapshot(hit_retrieval_policy)
                    ),
                    "query_scope": hit_scope,
                    "query_intent": hit_intent,
                    "query_date_range": _normalize_optional_list_like(
                        provenance.get(
                            "query_date_range",
                            normalized_query_constraints.get("date_range", query_date_range),
                        )
                    ),
                    "query_constraints": copy.deepcopy(normalized_query_constraints),
                    "query_constraints_fingerprint": _stable_fingerprint(normalized_query_constraints),
                    "query_fingerprint": _first_text_value(
                        provenance.get("query_fingerprint"),
                        query_fingerprint,
                    ),
                    "fts_match_query_fingerprint": fields.text(
                        "fts_match_query_fingerprint", fts_match_query_fingerprint
                    ),
                    "citation_status": copy.deepcopy(citation_status),
                    "retrieval_evidence_fingerprint": retrieval_evidence_fingerprint,
                    "result_fingerprint": _first_text_value(
                        provenance.get("result_fingerprint"),
                        result_fingerprint,
                    ),
                    "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
                },
            )
        )
    return items


def _doc_rank_by_id_from_snapshot(snapshot: dict[str, object]) -> dict[str, object]:
    """Return doc-rank hints from sparse doc-hit and doc-citation snapshots."""

    doc_rank_by_id: dict[str, object] = {}

    def record_doc_rank(item: object) -> None:
        if not isinstance(item, dict):
            return
        doc_id = _first_text_value(item.get("doc_id"))
        if doc_id is None or doc_id in doc_rank_by_id:
            return
        provenance = item.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {}
        doc_rank = item.get("doc_rank", provenance.get("doc_rank"))
        if isinstance(doc_rank, int):
            doc_rank_by_id[doc_id] = doc_rank

    for item in _normalize_list_like(snapshot.get("doc_hits", [])):
        record_doc_rank(item)
    for item in _normalize_list_like(snapshot.get("doc_citations", [])):
        record_doc_rank(item)

    for bundle_key in ("retrieval_doc_bundle", "retrieval_citation_bundle", "retrieval_provenance"):
        bundle = snapshot.get(bundle_key)
        if not isinstance(bundle, dict):
            continue
        for item in _normalize_list_like(bundle.get("doc_hits", [])):
            record_doc_rank(item)
        for item in _normalize_list_like(bundle.get("doc_citations", [])):
            record_doc_rank(item)

    for bundle_key in ("retrieval_source_bundle", "source_bundle", "retrieval_downstream_payload"):
        bundle = snapshot.get(bundle_key)
        if not isinstance(bundle, dict):
            continue
        for doc_id, doc_rank in _doc_rank_by_id_from_snapshot(bundle).items():
            doc_rank_by_id.setdefault(doc_id, doc_rank)

    return doc_rank_by_id


_INCOMPLETE_DOC_SOURCE_RECORD = "incomplete_doc_source_record"
_STALE_DOC_SOURCE_RECORD = "stale_doc_source_record"


class _DocSourceRecordTable(dict[str, dict[str, object]]):
    """Authoritative doc-source records by doc id, with invalid ids kept beside them.

    The records hold source identity fields only, so code that reads or
    compares a record never meets validation state inside it.
    ``invalid_reasons`` maps each doc id whose record failed a check to the
    reason, or to None when conflicting bundles made it invalid without one;
    ``invalid_reason`` reads None as stale. Type conflicts are tracked
    separately so their promotion refusals stay within the same run.
    """

    def __init__(self) -> None:
        super().__init__()
        self.invalid_reasons: dict[str, str | None] = {}
        self.doc_ids_with_type_conflicts: set[str] = set()

    def mark_invalid(self, doc_id: str, reason: str) -> None:
        """Record why ``doc_id`` is invalid; an incomplete record stays incomplete."""

        if self.invalid_reasons.get(doc_id) == _INCOMPLETE_DOC_SOURCE_RECORD:
            return
        self.invalid_reasons[doc_id] = reason

    def mark_conflicting(self, doc_id: str) -> None:
        """Make ``doc_id`` invalid without changing a reason it already has."""

        self.invalid_reasons.setdefault(doc_id, None)

    def merge_invalid_from(self, nested: _DocSourceRecordTable, doc_id: str) -> None:
        """Carry a nested bundle's invalid state for ``doc_id``; a reason already here wins."""

        if doc_id not in nested.invalid_reasons:
            return
        if self.invalid_reasons.get(doc_id) is None:
            self.invalid_reasons[doc_id] = nested.invalid_reasons[doc_id]

    def invalid_reason(self, doc_id: str) -> str | None:
        """Return the rejection reason for an invalid ``doc_id``, or None when it is valid."""

        if doc_id not in self.invalid_reasons and doc_id not in self.doc_ids_with_type_conflicts:
            return None
        reason = self.invalid_reasons.get(doc_id)
        if reason in {_INCOMPLETE_DOC_SOURCE_RECORD, _STALE_DOC_SOURCE_RECORD}:
            return reason
        return _STALE_DOC_SOURCE_RECORD


def _doc_source_record_invalid_reason(
    doc_source_records_by_id: dict[str, dict[str, object]],
    doc_id: str,
) -> str | None:
    """Return why ``doc_id``'s source record is invalid, or None when it is not.

    Only a table built by ``_doc_source_records_by_id_from_snapshot`` carries
    invalid ids; a plain mapping of records has none.
    """

    if isinstance(doc_source_records_by_id, _DocSourceRecordTable):
        return doc_source_records_by_id.invalid_reason(doc_id)
    return None


def _doc_source_records_by_id_from_snapshot(snapshot: dict[str, object]) -> _DocSourceRecordTable:
    """Return source identity hints from sparse doc-hit and doc-citation snapshots.

    Records that fail a check stay in the table, so later code still finds
    them by doc id, and their ids and reasons are kept in
    ``invalid_reasons`` beside the records.
    """

    records_by_id = _DocSourceRecordTable()
    run_identity = _replay_run_identity(snapshot)

    def record_doc_source(item: object, *, allow_top_level: bool = True) -> None:
        if not isinstance(item, dict):
            return
        canonical_doc_source_record_keys = _DOC_SOURCE_RECORD_CANONICAL_KEYS
        embedded_record = item.get("doc_source_record")
        if isinstance(embedded_record, dict):
            record_doc_source(embedded_record)
        if not allow_top_level:
            return
        doc_id = _first_text_value(item.get("doc_id"))
        if doc_id is None:
            return
        provenance = item.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {}
        record = records_by_id.setdefault(doc_id, {})

        def mark_invalid(reason: str) -> None:
            records_by_id.mark_invalid(doc_id, reason)

        if _promotion_aggregate_matches_run(item, run_identity) and any(
            _conflicting_snapshot_text_claim(item.get(key), provenance.get(key))
            for key in ("doc_type", "source_type")
        ):
            records_by_id.doc_ids_with_type_conflicts.add(doc_id)
        record.setdefault("doc_id", doc_id)
        item_record_fingerprint = _first_text_value(item.get("doc_source_record_fingerprint"))
        # Only verify the fingerprint when the item *is* a canonical doc-source
        # record (exact key set). A top-level doc-hit/citation legitimately
        # carries extra keys alongside doc_source_record_fingerprint, so a
        # key-set-shape mismatch must NOT be treated as staleness here -- doing
        # so falsely rejects authoritative rebuilds (see
        # test_rebuild_carries_authoritative_doc_source_record). A stale or
        # partly edited record is still caught via the embedded
        # doc_source_record below and the live promotion path (see
        # test_existing_bundle_normalization_rejects_stale_embedded_doc_source_record
        # and test_live_basket_promotion_rejects_stale_doc_source_record_fingerprint).
        item_keys = set(item)
        expected_keys = canonical_doc_source_record_keys | (
            item_keys & set(_DOC_SOURCE_RECORD_OPTIONAL_REF_KEYS)
        )
        if "lifecycle_status" in item_keys:
            expected_keys = expected_keys | {"lifecycle_status"}
        if item_record_fingerprint is not None and item_keys == expected_keys:
            expected_item_record_fingerprint = _promotion_doc_source_record_fingerprint(item)
            if item_record_fingerprint != expected_item_record_fingerprint:
                mark_invalid("stale_doc_source_record")
        if isinstance(embedded_record, dict):
            embedded_record_fingerprint = _first_text_value(embedded_record.get("doc_source_record_fingerprint"))
            expected_embedded_record_fingerprint = _promotion_doc_source_record_fingerprint(embedded_record)
            for key in _DOC_SOURCE_RECORD_REQUIRED_KEYS:
                if _first_text_value(embedded_record.get(key)) is None:
                    mark_invalid("incomplete_doc_source_record")
            embedded_doc_id = _first_text_value(embedded_record.get("doc_id"))
            if embedded_doc_id is None or embedded_doc_id != doc_id:
                mark_invalid("stale_doc_source_record")
            embedded_keys = set(embedded_record)
            expected_embedded_keys = canonical_doc_source_record_keys | (
                embedded_keys & set(_DOC_SOURCE_RECORD_OPTIONAL_REF_KEYS)
            )
            if "lifecycle_status" in embedded_keys:
                expected_embedded_keys = expected_embedded_keys | {"lifecycle_status"}
            if embedded_keys != expected_embedded_keys:
                mark_invalid("incomplete_doc_source_record")
            if (
                embedded_record_fingerprint is None
                or embedded_record_fingerprint != expected_embedded_record_fingerprint
            ):
                mark_invalid("stale_doc_source_record")
            if (
                item_record_fingerprint is not None
                and item_record_fingerprint != expected_embedded_record_fingerprint
            ):
                mark_invalid("stale_doc_source_record")
        for key in (
            "source_hash",
            "doc_fingerprint",
            "doc_identity_fingerprint",
            "doc_type",
            "source_type",
            "title_hint",
            "source_strategy",
            "retrieval_source_strategy",
            "retrieval_backend",
            "retrieval_mode",
            "lifecycle_status",
            *_DOC_SOURCE_RECORD_OPTIONAL_REF_KEYS,
        ):
            if key in _DOC_SOURCE_RECORD_OPTIONAL_REF_KEYS:
                value = next(
                    (
                        ref
                        for candidate in (item.get(key), provenance.get(key))
                        if (ref := _normalize_optional_ref_text(candidate)) is not None
                    ),
                    None,
                )
            else:
                value = _first_text_value(item.get(key), provenance.get(key))
            if value is None:
                continue
            existing_value = _first_text_value(record.get(key))
            if existing_value is None:
                record[key] = value
            elif existing_value != value:
                mark_invalid("stale_doc_source_record")

    for item in _normalize_list_like(snapshot.get("doc_hits", [])):
        record_doc_source(item)
    for item in _normalize_list_like(snapshot.get("doc_citations", [])):
        record_doc_source(item)
    for item in _normalize_list_like(snapshot.get("promotion_items", [])):
        record_doc_source(item, allow_top_level=False)
    for item in _normalize_list_like(snapshot.get("basket_promotion_items", [])):
        record_doc_source(item, allow_top_level=False)

    for bundle_key in ("retrieval_doc_bundle", "retrieval_citation_bundle", "retrieval_provenance"):
        bundle = snapshot.get(bundle_key)
        if not isinstance(bundle, dict):
            continue
        for item in _normalize_list_like(bundle.get("doc_hits", [])):
            record_doc_source(item)
        for item in _normalize_list_like(bundle.get("doc_citations", [])):
            record_doc_source(item)

    for bundle_key in ("retrieval_source_bundle", "source_bundle", "retrieval_downstream_payload"):
        bundle = snapshot.get(bundle_key)
        if not isinstance(bundle, dict):
            continue
        nested_records = _doc_source_records_by_id_from_snapshot(bundle)
        for doc_id, record in nested_records.items():
            current = records_by_id.setdefault(doc_id, {})
            for key, value in record.items():
                if _is_missing_snapshot_value(current.get(key)):
                    current[key] = value
                    continue
                if current.get(key) != value:
                    records_by_id.mark_conflicting(doc_id)
            records_by_id.merge_invalid_from(nested_records, doc_id)
        if _replay_run_identity(bundle) == run_identity:
            records_by_id.doc_ids_with_type_conflicts.update(nested_records.doc_ids_with_type_conflicts)

    return records_by_id


def _matches_sparse_doc_source_record(
    item: dict[str, object],
    records_by_id: dict[str, dict[str, object]],
) -> bool:
    """Return whether a sparse promotion record agrees with authoritative doc source identity."""

    return not _sparse_promotion_doc_source_mismatch_fields(item, records_by_id)


def _sparse_doc_source_embedded_records(
    item: dict[str, object],
    provenance: dict[str, object],
) -> list[dict[str, object]]:
    """Return embedded doc-source records carried by a sparse excerpt envelope."""

    records: list[dict[str, object]] = []
    for candidate in (item.get("doc_source_record"), provenance.get("doc_source_record")):
        if isinstance(candidate, dict):
            records.append(candidate)
    return records


def _promotion_doc_source_record_from_sparse_record(
    doc_source_records_by_id: dict[str, dict[str, object]],
    doc_id: str,
) -> dict[str, object] | None:
    """Return the canonical promotion record for ``doc_id``, or None when it is missing or invalid."""

    source_record = doc_source_records_by_id.get(doc_id)
    if (
        not isinstance(source_record, dict)
        or _doc_source_record_invalid_reason(doc_source_records_by_id, doc_id) is not None
    ):
        return None
    record: dict[str, object] = {}
    for key in _DOC_SOURCE_RECORD_REQUIRED_KEYS:
        value = _first_text_value(source_record.get(key))
        if value is None:
            return None
        record[key] = value
    record["title_hint"] = _first_text_value(source_record.get("title_hint"))
    lifecycle_status = _first_text_value(source_record.get("lifecycle_status"))
    if lifecycle_status is not None:
        record["lifecycle_status"] = lifecycle_status
    for key in _DOC_SOURCE_RECORD_OPTIONAL_REF_KEYS:
        value = _normalize_optional_ref_text(source_record.get(key))
        if value is not None:
            record[key] = value
    record["doc_source_record_fingerprint"] = _promotion_doc_source_record_fingerprint(record)
    return record


def _fts_rank_by_excerpt_id_from_snapshot(snapshot: dict[str, object]) -> dict[str, object]:
    """Return FTS-rank hints from sparse excerpt and basket-promotion snapshots."""

    fts_rank_by_excerpt_id: dict[str, object] = {}

    def record_fts_rank(item: object) -> None:
        if not isinstance(item, dict):
            return
        excerpt_id = _first_text_value(item.get("excerpt_id"))
        if excerpt_id is None or excerpt_id in fts_rank_by_excerpt_id:
            return
        provenance = item.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {}
        fts_rank = item.get("fts_rank", provenance.get("fts_rank"))
        if _is_finite_number(fts_rank):
            fts_rank_by_excerpt_id[excerpt_id] = fts_rank

    for list_key in ("excerpt_hits", "excerpt_citations", "basket_promotion_items", "promotion_items"):
        for item in _normalize_list_like(snapshot.get(list_key, [])):
            record_fts_rank(item)

    for bundle_key in (
        "retrieval_excerpt_bundle",
        "retrieval_citation_bundle",
        "retrieval_provenance",
        "retrieval_evidence",
        "retrieval_basket_promotion_bundle",
        "retrieval_source_bundle",
        "source_bundle",
        "retrieval_downstream_payload",
    ):
        bundle = snapshot.get(bundle_key)
        if not isinstance(bundle, dict):
            continue
        for excerpt_id, fts_rank in _fts_rank_by_excerpt_id_from_snapshot(bundle).items():
            fts_rank_by_excerpt_id.setdefault(excerpt_id, fts_rank)

    return fts_rank_by_excerpt_id


def _basket_item_ids_from_snapshot(
    snapshot: dict[str, object],
    *,
    basket_promotion_items: list[object],
) -> list[object]:
    item_ids = _basket_item_ids_from_items(basket_promotion_items)
    if item_ids:
        return item_ids

    if _has_sparse_excerpt_promotion_source(snapshot):
        return []

    for candidate_ids, _candidate_fingerprints in _basket_item_ref_snapshot_candidates(snapshot):
        basket_item_ids = _stable_fts_basket_item_ids(candidate_ids)
        if basket_item_ids:
            return basket_item_ids

    return []


def _basket_item_fingerprints_from_snapshot(
    snapshot: dict[str, object],
    *,
    basket_promotion_items: list[object],
) -> list[object]:
    item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
    if item_fingerprints:
        return item_fingerprints

    if _has_sparse_excerpt_promotion_source(snapshot):
        return []

    for candidate_ids, candidate_fingerprints in _basket_item_ref_snapshot_candidates(snapshot):
        basket_item_ids = _stable_fts_basket_item_ids(candidate_ids)
        if not basket_item_ids:
            continue
        basket_item_fingerprints = _paired_basket_item_fingerprints(candidate_ids, candidate_fingerprints)
        if len(basket_item_fingerprints) == len(basket_item_ids):
            return basket_item_fingerprints

    return []


def _raw_optional_text(value: object) -> str | None:
    """A text exactly as stored, or None when it is missing or blank.

    Excerpt text and snippets are hashed and measured by their writer as they
    are stored, edge whitespace included (a document's last segment usually
    ends with a newline).  Stripping them here before hashing rejected every
    such excerpt as stale.
    """
    if isinstance(value, str) and value.strip():
        return value
    return None


def _first_raw_text_value(*values: object) -> str | None:
    for value in values:
        text = _raw_optional_text(value)
        if text is not None:
            return text
    return None


def _first_snapshot_value(*values: object) -> object:
    for value in values:
        if not _is_missing_snapshot_value(value):
            return copy.deepcopy(value)
    return None


def _replay_citation_status(payload: dict[str, object]) -> dict[str, object]:
    """Read optional citation status in replay precedence order."""
    for source in (
        payload,
        payload.get("retrieval_provenance"),
        payload.get("retrieval_summary"),
        payload.get("retrieval_citation_bundle"),
        payload.get("retrieval_evidence"),
    ):
        if isinstance(source, dict) and not _is_missing_snapshot_value(source.get("citation_status")):
            return _normalize_citation_status_snapshot(source["citation_status"])
    return {}


def _linked_replay_citation_status(
    payload: dict[str, object], fallback: object = None,
) -> dict[str, object] | None:
    """Return the linked run's recorded status when it differs from the fallback."""
    evidence = payload.get("retrieval_evidence")
    if not isinstance(evidence, dict):
        return None
    recorded = evidence.get("citation_status")
    if not isinstance(recorded, dict) or not recorded or recorded == fallback:
        return None
    result, query, fts_match = _replay_run_identity(payload)
    if result is None or query is None or fts_match is None:
        return None
    run_fingerprints = {
        "result_fingerprint": result,
        "query_fingerprint": query,
        "fts_match_query_fingerprint": fts_match,
    }
    if _checked_replay_evidence(payload, run_fingerprints, require_link=True) is None:
        return None
    return _normalize_citation_status_snapshot(recorded)


def _normalized_query_text(value: object) -> str | None:
    text = _normalize_optional_text(value)
    if text is None:
        return None
    return _normalized_live_query_text(text)


# Defaults for payloads that omit policy fields come from the FTS-first
# fallback policy rather than a second copy of its values.
_DEFAULT_RETRIEVAL_BACKEND = FTS_FIRST_POLICY.retrieval_backend
_DEFAULT_RETRIEVAL_MODE = FTS_FIRST_POLICY.retrieval_mode
_DEFAULT_ACTIVE_STRATEGY_IDS = list(FTS_FIRST_POLICY.active_strategy_ids)
_DEFAULT_DEFERRED_STRATEGY_IDS = list(FTS_FIRST_POLICY.deferred_strategy_ids)
# The strategy lists a stored policy may carry: those of the two policies a
# run can record, in policy order.
_ALLOWED_ACTIVE_STRATEGY_ID_LISTS = tuple(
    list(policy.active_strategy_ids) for policy in (FTS_FIRST_POLICY, HYBRID_POLICY)
)
_ALLOWED_DEFERRED_STRATEGY_ID_LISTS = tuple(
    list(policy.deferred_strategy_ids) for policy in (FTS_FIRST_POLICY, HYBRID_POLICY)
)


def _normalize_retrieval_backend(value: object, *, field_name: str) -> str:
    retrieval_backend = _normalize_optional_text(value)
    if retrieval_backend is not None and retrieval_backend not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_BACKENDS:
        raise ValueError(f"{field_name} must use sqlite_fts backend")
    return retrieval_backend or _DEFAULT_RETRIEVAL_BACKEND


def _normalize_retrieval_mode(value: object, *, field_name: str) -> str:
    retrieval_mode = _normalize_optional_text(value)
    if retrieval_mode is not None and retrieval_mode not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES:
        raise ValueError(f"{field_name} must use fts_first mode (or hybrid)")
    return retrieval_mode or _DEFAULT_RETRIEVAL_MODE


def _normalize_active_strategy_ids(value: object, *, field_name: str) -> list[str]:
    if isinstance(value, Set):
        raise TypeError(f"{field_name} active strategies must be an ordered iterable of values")
    strategy_ids = _stable_text_values(value if value is not None else _DEFAULT_ACTIVE_STRATEGY_IDS)
    if not strategy_ids:
        return list(_DEFAULT_ACTIVE_STRATEGY_IDS)
    if strategy_ids not in _ALLOWED_ACTIVE_STRATEGY_ID_LISTS:
        raise ValueError(f"{field_name} active strategies must be fts-only or fts and vector")
    return strategy_ids


def _normalize_deferred_strategy_ids(value: object, *, field_name: str) -> list[str]:
    if isinstance(value, Set):
        raise TypeError(f"{field_name} deferred strategies must be an ordered iterable of values")
    strategy_ids = _stable_text_values(value if value is not None else _DEFAULT_DEFERRED_STRATEGY_IDS)
    if not strategy_ids:
        return list(_DEFAULT_DEFERRED_STRATEGY_IDS)
    if strategy_ids not in _ALLOWED_DEFERRED_STRATEGY_ID_LISTS:
        raise ValueError(f"{field_name} deferred strategies must be pageindex, embeddings (or pageindex alone)")
    return strategy_ids


_STRATEGY_ID_FIELDS = (
    ("active_strategy_ids", _normalize_active_strategy_ids),
    ("deferred_strategy_ids", _normalize_deferred_strategy_ids),
)


def _normalized_strategy_id_pair(
    read: Callable[[str], object],
    *,
    field_name: str,
) -> tuple[list[str], list[str]]:
    """Return the normalised active and deferred strategy ids, reading each raw value with ``read(key)``.

    The active list is normalised first, so a snapshot with both lists
    invalid reports the active one.
    """

    active = _normalize_active_strategy_ids(read("active_strategy_ids"), field_name=field_name)
    deferred = _normalize_deferred_strategy_ids(read("deferred_strategy_ids"), field_name=field_name)
    return active, deferred


def _normalize_strategy_id_fields(
    snapshot: dict[str, object],
    *,
    field_name: str,
    only_present: bool = False,
) -> None:
    """Normalise a snapshot's own active and deferred strategy ids in place.

    A missing list is normalised from None, which gives the default, unless
    ``only_present`` is set, in which case it stays missing.
    """

    for key, normalize in _STRATEGY_ID_FIELDS:
        if only_present and key not in snapshot:
            continue
        snapshot[key] = normalize(snapshot.get(key), field_name=field_name)


def _normalize_confidentiality_profile(value: object) -> str:
    try:
        return parse_confidentiality_profile(value)
    except ValueError:
        return CONFIDENTIAL_PROFILE


def _canonical_query_doc_types(value: object) -> list[str]:
    seen: set[str] = set()
    normalized: list[str] = []
    for item in _normalize_list_like(value):
        doc_type = str(item).strip().casefold()
        if not doc_type or doc_type in seen:
            continue
        seen.add(doc_type)
        normalized.append(doc_type)
    return sorted(normalized)



# RetrievalQueryConstraints rejects a max_results above this, so no live
# snapshot carries one.
_MAX_QUERY_MAX_RESULTS = 1000


def _normalize_query_max_results(value: object) -> int:
    if isinstance(value, bool):
        return 10
    try:
        max_results = int(value) if value is not None else 10
    except (TypeError, ValueError, OverflowError):
        return 10
    return min(_MAX_QUERY_MAX_RESULTS, max(1, max_results))


def _normalized_query_constraint_fields(constraints: object) -> dict[str, object]:
    """The query-constraint fields of a stored snapshot, each normalised.

    Holds exactly ``QUERY_CONSTRAINT_KEYS``.  A missing or non-mapping
    ``constraints`` yields the defaults.  Both the query fingerprint and the
    normalised query snapshot take their constraint fields from here.
    """
    if not isinstance(constraints, dict):
        constraints = {}
    return {
        "max_results": _normalize_query_max_results(constraints.get("max_results")),
        "doc_types": _canonical_query_doc_types(constraints.get("doc_types")),
        "date_range": _normalize_ordered_optional_list_like(
            constraints.get("date_range"),
            field_name="date_range",
        ),
        "require_citations": _normalize_query_bool(constraints.get("require_citations")),
        "section_hint": _normalize_optional_text(constraints.get("section_hint")),
        "prefer_exact_matches": _normalize_query_bool(constraints.get("prefer_exact_matches")),
    }


def _query_fingerprint_from_query_snapshot(query: dict[str, object]) -> str | None:
    query_text = _normalized_query_text(query.get("query_text"))
    scope = _normalize_query_scope(query.get("scope"))
    intent = _normalize_optional_text(query.get("intent"))
    if query_text is None or scope is None or intent is None:
        return None

    return _live_query_fingerprint(
        query_text=query_text,
        scope=scope,
        intent=intent.casefold(),
        constraints=_normalized_query_constraint_fields(query.get("constraints", {})),
        confidentiality_profile=_normalize_confidentiality_profile(
            query.get("confidentiality_profile")
        ),
    )


def _replay_query_fingerprints(snapshot: dict[str, object]) -> tuple[str | None, str | None]:
    sources = [snapshot]
    for key in (
        "retrieval_provenance",
        "retrieval_summary",
        "retrieval_citation_bundle",
        "retrieval_evidence",
        "retrieval_diagnostics",
    ):
        value = snapshot.get(key)
        if isinstance(value, dict):
            sources.append(value)
    return (
        _first_text_value(*(source.get("query_fingerprint") for source in sources)),
        _first_text_value(*(source.get("fts_match_query_fingerprint") for source in sources)),
    )


def _verified_replay_query_terms(snapshot: dict[str, object]) -> tuple[str, ...] | None:
    """Use query terms for replay only if both stored run digests corroborate them."""
    query = snapshot.get("query")
    if not isinstance(query, dict):
        return None
    query_fingerprint, fts_match_query_fingerprint = _replay_query_fingerprints(snapshot)
    if query_fingerprint is None:
        return None
    query_text = _normalized_query_text(query.get("query_text"))
    if query_text is None or _query_fingerprint_from_query_snapshot(query) != query_fingerprint:
        return None
    terms = _query_terms(query_text)
    if not terms or _live_fts_match_query_fingerprint(terms) != fts_match_query_fingerprint:
        return None
    return terms


def _replay_promotion_item_match_rejection_reason(
    item: dict[str, object],
    query_terms: tuple[str, ...] | None,
) -> str | None:
    if query_terms is None or item.get("matched_terms") is None:
        return None
    provenance = item.get("provenance")
    return _fts_hit_match_rejection_reason(
        rank=item.get("rank"),
        fts_rank=item.get("fts_rank"),
        matched_terms=item.get("matched_terms"),
        match_count=item.get("match_count"),
        excerpt_text=_first_raw_text_value(
            item.get("excerpt_text"),
            provenance.get("excerpt_text") if isinstance(provenance, dict) else None,
        ),
        query_terms=query_terms,
    )


def _duplicate_match_claim_rejection_reason(
    record: dict[str, object], provenance: object,
) -> str | None:
    """Compare the match evidence repeated on a current hit or offer."""
    if not isinstance(provenance, dict):
        return None
    for field in ("match_count", "matched_terms"):
        outer, nested = record.get(field), provenance.get(field)
        if (
            not _is_missing_snapshot_value(outer)
            and not _is_missing_snapshot_value(nested)
            and (type(outer) is not type(nested) or outer != nested)
        ):
            return f"stale_{field}"
    return None


def _duplicate_fts_match_claim_rejection_reason(
    record: dict[str, object], other: dict[str, object],
) -> str | None:
    reason = _duplicate_match_claim_rejection_reason(record, other)
    if reason is not None:
        return reason
    score, other_score = record.get("fts_rank"), other.get("fts_rank")
    # Both fields repeat the native BM25 score, independently of final rank.
    if _is_finite_number(score) and _is_finite_number(other_score) and score != other_score:
        return "invalid_fts_rank"
    return None


def _cached_fts_match_refusal(
    item: dict[str, object], verified_query_terms: tuple[str, ...] | None,
) -> tuple[str | None, bool]:
    """Return the ordered refusal and whether a verified citation can bind it across copies."""
    if verified_query_terms is None:
        return None, False
    copied_reason = _duplicate_match_claim_rejection_reason(item, item.get("provenance"))
    reason = _replay_promotion_item_match_rejection_reason(item, verified_query_terms) or copied_reason
    bound_refusal = copied_reason is not None or (
        reason in ("stale_match_count", "stale_matched_terms")
        and not _is_missing_snapshot_value(item.get("match_count"))
        and not _is_missing_snapshot_value(item.get("matched_terms"))
    )
    return reason, bound_refusal


def _normalize_query_scope(value: object) -> str | None:
    scope = _normalize_optional_text(value)
    if scope is None:
        return None
    if scope.startswith("doc:"):
        doc_id = scope.split(":", 1)[1].strip()
        return f"doc:{doc_id}" if doc_id else scope
    if scope.startswith("collection:"):
        collection_id = scope.split(":", 1)[1].strip()
        return f"collection:{collection_id}" if collection_id else scope
    return " ".join(scope.split())


def _replay_query_scope(payload: dict[str, object]) -> str | None:
    """Read the first stated run scope and require a current search scope."""
    query = payload.get("query")
    sources = (
        payload,
        payload.get("retrieval_provenance"),
        payload.get("retrieval_summary"),
        payload.get("retrieval_citation_bundle"),
        payload.get("retrieval_evidence"),
        payload.get("retrieval_diagnostics"),
    )
    for value in (
        query.get("scope") if isinstance(query, dict) else None,
        *(source.get("query_scope") for source in sources if isinstance(source, dict)),
    ):
        scope = _current_replay_query_scope(value)
        if scope is not None:
            return scope
    return None


def _current_replay_query_scope(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("unsupported replay query scope")
    scope = _normalize_query_scope(value)
    if scope is None or scope == "vault":
        return scope
    if not scope.startswith("doc:"):
        raise ValueError("unsupported replay query scope")
    try:
        _require_document_label(scope.removeprefix("doc:"))
    except ValueError:
        raise ValueError("unsupported replay query scope") from None
    return scope


def _replay_item_query_scope(
    item: dict[str, object], provenance: dict[str, object], run_scope: str | None
) -> tuple[str | None, str | None]:
    scope = run_scope
    for value in (item.get("query_scope"), provenance.get("query_scope")):
        try:
            claim = _current_replay_query_scope(value)
        except ValueError:
            return None, "invalid_query_scope"
        if claim is None:
            continue
        if scope is not None and claim != scope:
            return None, "stale_query_scope"
        scope = claim
    return scope, None


def _current_replay_query_intent(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        intent = value.strip().casefold()
        if not intent:
            return None
        if intent in _SUPPORTED_RETRIEVAL_INTENTS:
            return intent
    raise ValueError("unsupported replay query intent")


def _replay_query_intent(payload: dict[str, object]) -> str | None:
    """Resolve optional run intent before considering individual hit claims."""
    query = payload.get("query")
    sources = (
        payload,
        payload.get("retrieval_provenance"),
        payload.get("retrieval_summary"),
        payload.get("retrieval_citation_bundle"),
        payload.get("retrieval_evidence"),
        payload.get("retrieval_diagnostics"),
    )
    for value in (
        query.get("intent") if isinstance(query, dict) else None,
        *(source.get("query_intent") for source in sources if isinstance(source, dict)),
    ):
        intent = _current_replay_query_intent(value)
        if intent is not None:
            return intent
    return None


def _replay_item_query_intent(
    item: dict[str, object], provenance: dict[str, object], run_intent: str | None
) -> tuple[str | None, str | None]:
    intent = run_intent
    for value in (item.get("query_intent"), provenance.get("query_intent")):
        try:
            claim = _current_replay_query_intent(value)
        except ValueError:
            return None, "invalid_query_intent"
        if claim is None:
            continue
        if intent is not None and claim != intent:
            return None, "stale_query_intent"
        intent = claim
    return intent, None


_REPLAY_QUERY_CLAIM_NORMALIZERS = {
    "query_scope": _current_replay_query_scope,
    "query_intent": _current_replay_query_intent,
}
_RAW_RUN_IDENTITY_COPIES = ("query_fingerprint", "result_fingerprint")
_REPLAY_QUERY_REFUSAL_FIELDS = {
    **{
        f"{reason}_{field}": field
        for field in _REPLAY_QUERY_CLAIM_NORMALIZERS
        for reason in ("invalid", "stale")
    },
    **{f"stale_{field}": field for field in _RAW_RUN_IDENTITY_COPIES},
}
_INVALID_RAW_QUERY_DATE_RANGE = "invalid_query_date_range"
_REPLAY_QUERY_REFUSAL_FIELDS[_INVALID_RAW_QUERY_DATE_RANGE] = "query_date_range"
_REPLAY_QUERY_REFUSAL_FIELDS[_STALE_PROMOTION_QUERY_DATE_RANGE] = "query_date_range"
_STALE_PROMOTION_QUERY_CONSTRAINTS = "stale_query_constraints_fingerprint"
_REPLAY_QUERY_REFUSAL_FIELDS[_STALE_PROMOTION_QUERY_CONSTRAINTS] = "query_constraints_fingerprint"


def _cached_promotion_query_constraints_conflicts(
    item: dict[str, object], expected_constraints: dict[str, object] | None,
) -> dict[str, object]:
    constraints = item.get("query_constraints")
    if expected_constraints is None or not isinstance(constraints, dict):
        return {}
    conflicts: dict[str, object] = {}
    limit = constraints.get("max_results")
    if type(limit) is int and limit != expected_constraints["max_results"]:
        conflicts["max_results"] = limit
    doc_types = constraints.get("doc_types")
    if isinstance(doc_types, (list, tuple)) and all(type(value) is str for value in doc_types):
        canonical_types = _canonical_query_doc_types(doc_types)
        if canonical_types != expected_constraints["doc_types"]:
            conflicts["doc_types"] = canonical_types
    for key in ("require_citations", "prefer_exact_matches"):
        claimed = constraints.get(key)
        if type(claimed) is bool and claimed != expected_constraints[key]:
            conflicts[key] = claimed
    section_hint = constraints.get("section_hint")
    if type(section_hint) is str:
        hint = section_hint.strip()
        if hint and hint != expected_constraints["section_hint"]:
            conflicts["section_hint"] = hint
    return conflicts


def _query_claim_fingerprints(
    item: dict[str, object], provenance: dict[str, object], field: str,
    *,
    expected_date_range: list[object] | None = None,
    expected_constraints: dict[str, object] | None = None,
) -> list[str]:
    if field == "query_date_range":
        conflict = _promotion_query_date_range_conflict(item, expected=expected_date_range)
        return [_stable_fingerprint(claim) for claim in (conflict or ())]
    if field == "query_constraints_fingerprint":
        conflicts = _cached_promotion_query_constraints_conflicts(item, expected_constraints)
        if expected_constraints is not None and conflicts:
            # Missing optional item constraints inherit the verified run's values.
            return [_stable_fingerprint({**expected_constraints, **conflicts})]
        return []
    normalize = (
        _normalize_optional_text if field in _RAW_RUN_IDENTITY_COPIES else _REPLAY_QUERY_CLAIM_NORMALIZERS[field]
    )
    fingerprints: list[str] = []
    for value in (item.get(field), provenance.get(field)):
        try:
            claim = normalize(value)
        except ValueError:
            fingerprints.append("invalid")
        else:
            if claim is not None:
                fingerprints.append(_stable_fingerprint(claim))
    return fingerprints


def _query_refusal_from_fingerprints(
    fingerprints: object, expected_value: str | list[object] | dict[str, object] | None, field: str,
) -> str | None:
    if not isinstance(fingerprints, list) or not 1 <= len(fingerprints) <= 2:
        return None
    if any(
        claim != "invalid"
        and (not isinstance(claim, str) or len(claim) != 64 or any(c not in "0123456789abcdef" for c in claim))
        for claim in fingerprints
    ):
        return None
    expected = _stable_fingerprint(expected_value) if expected_value is not None else None
    for claim in fingerprints:
        if claim == "invalid":
            return f"invalid_{field}"
        if expected is not None and claim != expected:
            return f"stale_{field}"
        expected = claim
    return None


def _is_missing_snapshot_value(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, (dict, list, tuple, set)):
        return len(value) == 0
    return False


def _conflicting_snapshot_text_claim(outer: object, inner: object) -> bool:
    if _is_missing_snapshot_value(outer) or _is_missing_snapshot_value(inner):
        return False
    outer_text = _normalize_optional_text(outer)
    return outer_text is None or outer_text != _normalize_optional_text(inner)


def _backfill_sparse_snapshot(primary: dict[str, object], fallback: dict[str, object]) -> dict[str, object]:
    merged = copy.deepcopy(primary)
    for key, fallback_value in fallback.items():
        if key not in merged:
            merged[key] = copy.deepcopy(fallback_value)
            continue

        primary_value = merged[key]
        if isinstance(primary_value, dict) and isinstance(fallback_value, dict):
            if key == "retrieval_citation_bundle" and primary_value and (
                not _CITATION_REFERENCE_FIELDS.isdisjoint(primary_value)
                or not _CITATION_REFERENCE_FIELDS.isdisjoint(fallback_value)
            ):
                # The source reader validates the reference as one complete value.
                continue
            merged[key] = _backfill_sparse_snapshot(primary_value, fallback_value)
            continue

        if _is_missing_snapshot_value(primary_value) and not _is_missing_snapshot_value(fallback_value):
            merged[key] = copy.deepcopy(fallback_value)
    return merged


def _normalize_query_snapshot(query: object) -> dict[str, object]:
    if not isinstance(query, dict):
        return {}
    normalized = copy.deepcopy(query)
    query_text = _normalize_optional_text(normalized.get("query_text"))
    if query_text is not None:
        normalized["query_text"] = " ".join(query_text.split())
    scope = _normalize_query_scope(normalized.get("scope"))
    if scope is not None:
        normalized["scope"] = scope
    intent = _normalize_optional_text(normalized.get("intent"))
    if intent is not None:
        normalized["intent"] = intent.casefold()
    normalized["confidentiality_profile"] = _normalize_confidentiality_profile(
        normalized.get("confidentiality_profile")
    )
    constraints = normalized.get("constraints", {})
    if not isinstance(constraints, dict):
        constraints = {}
    else:
        constraints = copy.deepcopy(constraints)
    # Extra keys a stored snapshot carries are kept; the constraint fields are
    # replaced by their normalised values in place.
    constraints.update(_normalized_query_constraint_fields(constraints))
    normalized["constraints"] = constraints
    return normalized


def _normalize_query_constraints_snapshot(constraints: object) -> dict[str, object]:
    return dict(_normalize_query_snapshot({"constraints": constraints})["constraints"])


def _verified_replay_run_query_constraints(payload: dict[str, object]) -> dict[str, object] | None:
    query = payload.get("query")
    constraints = query.get("constraints") if isinstance(query, dict) else None
    if isinstance(constraints, dict) and constraints and _verified_replay_query_terms(payload) is not None:
        # Select the same fields proven by the canonical query fingerprint.
        return _normalized_query_constraint_fields(constraints)
    return None


def _raw_hit_date_validation(
    hit: dict[str, object], provenance: dict[str, object], expected: list[object] | None,
) -> tuple[tuple[str, str] | None, tuple[str, tuple[str, ...]] | None]:
    """Check the date aliases and return an agreed claim if the run supplied no date."""
    claims_by_placement: list[list[tuple[str, str]]] = []
    try:
        for record in (hit, provenance):
            claims: list[tuple[str, str]] = []
            constraints = record.get("query_constraints")
            nested = constraints.get("date_range") if isinstance(constraints, dict) else None
            for value in (record.get("query_date_range"), nested):
                if value is None:
                    continue
                if not isinstance(value, (list, tuple)):
                    return None, (_INVALID_RAW_QUERY_DATE_RANGE, ("invalid",))
                claim = _normalize_date_constraint_range(value)
                if claim != tuple(value):
                    return None, (_INVALID_RAW_QUERY_DATE_RANGE, ("invalid",))
                claims.append(claim)
            claims_by_placement.append(claims)
    except (TypeError, ValueError):
        return None, (_INVALID_RAW_QUERY_DATE_RANGE, ("invalid",))

    expected_pair = tuple(expected) if expected is not None else None
    agreed = None
    for claims in claims_by_placement:
        for claim in claims:
            reference = expected_pair if expected_pair is not None else agreed
            if reference is not None and claim != reference:
                # Without a run date, two contradictory claims establish the refusal.
                witnesses = (reference, claim) if expected is None else claims
                return None, (
                    _STALE_PROMOTION_QUERY_DATE_RANGE,
                    tuple(_stable_fingerprint(value) for value in witnesses),
                )
            agreed = claim
    return (agreed if expected is None else None), None


def _checked_replay_evidence(
    source: dict[str, object], run_fingerprints: Mapping[str, str | None], *, require_link: bool = False,
) -> dict[str, object] | None:
    """Read run evidence only when its claims and its own digest agree."""
    evidence = source.get("retrieval_evidence")
    if not isinstance(evidence, dict) or any(
        evidence.get(key) != fingerprint for key, fingerprint in run_fingerprints.items()
    ):
        return None
    digest = _raw_optional_text(evidence.get("retrieval_evidence_fingerprint"))
    provenance = source.get("retrieval_provenance")
    claimed = (
        source.get("retrieval_evidence_fingerprint"),
        provenance.get("retrieval_evidence_fingerprint") if isinstance(provenance, dict) else None,
    )
    if (
        digest is None or any(value not in (None, digest) for value in claimed)
        or (require_link and digest not in claimed)
    ):
        return None
    content = {key: value for key, value in evidence.items() if key != "retrieval_evidence_fingerprint"}
    try:
        if _stable_fingerprint(content) != digest:
            return None
    except (TypeError, ValueError):
        return None
    return evidence


def _checked_replay_excerpt_citations(
    source: dict[str, object], run_fingerprints: dict[str, str | None],
) -> list[object]:
    evidence = _checked_replay_evidence(source, run_fingerprints)
    return _normalize_list_like(evidence.get("excerpt_citations")) if evidence is not None else []


def _bound_replay_top_excerpt_conflicts(
    snapshot: dict[str, object], proof_source: dict[str, object],
) -> set[str]:
    """Bind each disputed document top to its independently issued run citation."""
    doc_hits = _normalize_list_like(snapshot.get("doc_hits"))
    run_identity = _replay_run_identity(proof_source)
    if not doc_hits or not all(run_identity) or _replay_run_identity(snapshot) != run_identity:
        return set()
    run_fingerprints = dict(zip(
        ("result_fingerprint", "query_fingerprint", "fts_match_query_fingerprint"),
        run_identity, strict=True,
    ))
    evidence = proof_source.get("retrieval_evidence")
    if not isinstance(evidence, dict):
        return set()
    citations: dict[str, list[dict[str, object]]] = {}
    for citation in _normalize_list_like(evidence.get("doc_citations")):
        if isinstance(citation, dict) and (doc_id := _raw_optional_text(citation.get("doc_id"))) is not None:
            citations.setdefault(doc_id, []).append(citation)
    disputed: set[str] = set()
    for hit in doc_hits:
        if not isinstance(hit, dict) or (doc_id := _raw_optional_text(hit.get("doc_id"))) is None:
            continue
        doc_citations = citations.get(doc_id, [])
        if len(doc_citations) != 1:
            continue
        citation = doc_citations[0]
        top_excerpt_id = _raw_optional_text(citation.get("top_excerpt_id"))
        provenance = hit.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {}
        if top_excerpt_id is None or all(
            claim is None or claim == top_excerpt_id
            for claim in (hit.get("top_excerpt_id"), provenance.get("top_excerpt_id"))
        ):
            continue
        if not all(citation.get(key) == value for key, value in run_fingerprints.items()):
            continue
        if any(
            hit.get(key) not in (None, value) or provenance.get(key) not in (None, value)
            for key, value in run_fingerprints.items()
        ):
            continue
        identity_fields = ("doc_id", "source_hash", "doc_fingerprint", "doc_identity_fingerprint")
        if all(
            (expected := _raw_optional_text(citation.get(key))) is not None
            and expected in (hit.get(key), provenance.get(key))
            and hit.get(key) in (None, expected) and provenance.get(key) in (None, expected)
            for key in identity_fields
        ):
            disputed.add(doc_id)
    # Matching ordinary snapshots need no new full evidence digest traversal.
    return disputed if disputed and _checked_replay_evidence(proof_source, run_fingerprints) else set()


def _bound_replay_fts_excerpt_id(
    record: dict[str, object], provenance: dict[str, object], citations: list[object],
    run_fingerprints: dict[str, str | None],
) -> str | None:
    """Locate this row in the unchanged run evidence using its identity and bytes."""
    claimed_ids = {
        _normalize_optional_text(record.get("excerpt_id")),
        _normalize_optional_text(provenance.get("excerpt_id")),
    }
    proof_fields = (
        "doc_id", "source_hash", "span", "excerpt_text", "excerpt_text_hash", "excerpt_fingerprint",
        "excerpt_lookup_fingerprint", "retrieval_backend", "retrieval_mode", *run_fingerprints,
    )
    bound_ids: set[str] = set()
    for citation in citations:
        if not isinstance(citation, dict):
            continue
        excerpt_id = _raw_optional_text(citation.get("excerpt_id"))
        if excerpt_id is None or excerpt_id not in claimed_ids or citation.get("source_strategy") != "fts":
            continue
        if any(
            _first_snapshot_value(record.get(key), provenance.get(key)) != citation.get(key)
            or any(
                value is not None and value != citation.get(key)
                for value in (record.get(key), provenance.get(key))
            )
            for key in proof_fields
        ):
            continue
        text = _raw_optional_text(citation.get("excerpt_text"))
        span = citation.get("span")
        doc_id = _raw_optional_text(citation.get("doc_id"))
        source_hash = _raw_optional_text(citation.get("source_hash"))
        backend = citation.get("retrieval_backend")
        mode = citation.get("retrieval_mode")
        if text is None or doc_id is None or source_hash is None or not isinstance(span, dict):
            continue
        if (
            not isinstance(backend, str) or backend not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_BACKENDS
            or not isinstance(mode, str) or mode not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES
        ):
            continue
        try:
            text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            continue
        if (
            citation.get("excerpt_text_hash") == text_hash
            and all(citation.get(key) == value for key, value in run_fingerprints.items())
            and citation.get("excerpt_fingerprint") == _build_excerpt_fingerprint(
                doc_id=doc_id, excerpt_id=excerpt_id, span=span, text_hash=text_hash, source_hash=source_hash,
            )
            and citation.get("excerpt_lookup_fingerprint") == _build_excerpt_lookup_fingerprint(
                excerpt_id=excerpt_id, doc_id=doc_id, source_hash=source_hash, span=span, text_hash=text_hash,
                source_strategy="fts", retrieval_backend=backend, retrieval_mode=mode, lookup_resolution="fts",
            )
        ):
            bound_ids.add(excerpt_id)
    return next(iter(bound_ids)) if len(bound_ids) == 1 else None


def _bound_raw_excerpt_text_digest_refusals(
    payload: dict[str, object], evidence_source: dict[str, object],
) -> set[str]:
    """Find verified FTS rows with a malformed or contradictory text digest alias."""
    run_identity = _replay_run_identity(evidence_source)
    if not all(run_identity) or run_identity != _replay_run_identity(payload):
        return set()
    run_fingerprints = dict(zip(
        ("result_fingerprint", "query_fingerprint", "fts_match_query_fingerprint"),
        run_identity, strict=True,
    ))
    refused: set[str] = set()
    checked_citations = None
    for hit in _normalize_list_like(payload.get("excerpt_hits")):
        if not isinstance(hit, dict):
            continue
        provenance = hit.get("provenance")
        if not isinstance(provenance, dict):
            continue
        alias_value = provenance.get("hash")
        alias = _normalize_optional_text(alias_value)
        if alias is None and (alias_value is None or isinstance(alias_value, str)):
            continue
        canonical = _first_text_value(hit.get("excerpt_text_hash"), provenance.get("excerpt_text_hash"))
        if canonical is None or alias == canonical:
            continue
        if checked_citations is None:
            checked_citations = _checked_replay_excerpt_citations(evidence_source, run_fingerprints)
        excerpt_id = _bound_replay_fts_excerpt_id(hit, provenance, checked_citations, run_fingerprints)
        if excerpt_id is not None:
            refused.add(excerpt_id)
    return refused


def _bound_raw_query_refusals(
    payload: dict[str, object], evidence_source: dict[str, object],
) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Bind disputed raw query claims before excluding other copies."""
    run_identity = _replay_run_identity(evidence_source)
    if not all(run_identity) or run_identity != _replay_run_identity(payload):
        return {}
    if _verified_replay_query_terms(evidence_source) is None:
        return {}
    run_fingerprints = dict(zip(
        ("result_fingerprint", "query_fingerprint", "fts_match_query_fingerprint"),
        run_identity, strict=True,
    ))
    scope = _replay_query_scope(evidence_source)
    intent = _replay_query_intent(evidence_source)
    refusals: dict[str, tuple[str, tuple[str, ...]]] = {}
    checked_citations = None
    for hit in _normalize_list_like(payload.get("excerpt_hits")):
        if not isinstance(hit, dict):
            continue
        provenance = hit.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {}
        run_conflicts = tuple(
            field for field in _RAW_RUN_IDENTITY_COPIES
            if _conflicting_snapshot_text_claim(hit.get(field), provenance.get(field))
        )
        _, scope_reason = _replay_item_query_scope(hit, provenance, scope)
        _, intent_reason = _replay_item_query_intent(hit, provenance, intent)
        reason = scope_reason or intent_reason
        checked_hit, checked_provenance = hit, provenance
        if run_conflicts and any(
            all(record.get(field) == run_fingerprints[field] for field in _RAW_RUN_IDENTITY_COPIES)
            for record in (hit, provenance)
        ):
            # One complete copy names this run. Verify the member against its
            # digest-checked citation with only the disputed copies replaced.
            expected = {field: run_fingerprints[field] for field in run_conflicts}
            checked_hit = {**hit, **expected}
            checked_provenance = {**provenance, **expected}
            reason = f"stale_{run_conflicts[0]}"
        if reason is None:
            continue
        if checked_citations is None:
            checked_citations = _checked_replay_excerpt_citations(evidence_source, run_fingerprints)
        excerpt_id = _bound_replay_fts_excerpt_id(
            checked_hit, checked_provenance, checked_citations, run_fingerprints,
        )
        if excerpt_id is not None:
            fingerprints = _query_claim_fingerprints(hit, provenance, _REPLAY_QUERY_REFUSAL_FIELDS[reason])
            refusals.setdefault(excerpt_id, (reason, tuple(fingerprints)))
    return refusals


def _replay_lifecycle_rejection_reason(
    item: dict[str, object],
    provenance: dict[str, object],
    doc_source_records: _DocSourceRecordTable,
    doc_id: str | None,
) -> str | None:
    """Compare each stated lifecycle claim with the selected document's status."""
    if doc_id is None or doc_source_records.invalid_reason(doc_id) is not None:
        return None
    doc_record = doc_source_records.get(doc_id)
    if doc_record is None or doc_record.get("lifecycle_status") is None:
        return None
    return _promotion_lifecycle_rejection_reason(
        item.get("lifecycle_status"), provenance.get("lifecycle_status"), doc_record["lifecycle_status"],
    )


def _bound_replay_lifecycle_refusals(
    candidates: list[object],
    doc_source_records: _DocSourceRecordTable,
    proof_source: dict[str, object],
    run_fingerprints: dict[str, str | None],
) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Allow only the exact FTS row in the selected run to dispute other copies."""
    refusals: dict[str, tuple[str, tuple[str, ...]]] = {}
    if not all(run_fingerprints.values()):
        return refusals
    checked_citations = None
    for item in candidates:
        if not isinstance(item, dict):
            continue
        provenance = item.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {}
        doc_id = _first_text_value(item.get("doc_id"), provenance.get("doc_id"))
        reason = _replay_lifecycle_rejection_reason(item, provenance, doc_source_records, doc_id)
        if reason is None:
            continue
        if checked_citations is None:
            checked_citations = _checked_replay_excerpt_citations(proof_source, run_fingerprints)
        excerpt_id = _bound_replay_fts_excerpt_id(item, provenance, checked_citations, run_fingerprints)
        if excerpt_id is not None:
            refusals.setdefault(excerpt_id, (reason, ()))
    return refusals


def _raw_hit_promotion_refusals(
    payload: dict[str, object],
    doc_source_records: _DocSourceRecordTable | None = None,
    *,
    evidence_source: dict[str, object] | None = None,
    disputed_hit_ids: dict[int, str] | None = None,
    verified_document_refusals: dict[str, _VerifiedPromotionDocumentRefusals] | None = None,
) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Check claims in raw hits of the fingerprint-bound run."""
    run_identity = _replay_run_identity(payload)
    if not all(run_identity):
        return {}
    run_fingerprints = dict(zip(
        ("result_fingerprint", "query_fingerprint", "fts_match_query_fingerprint"),
        run_identity,
        strict=True,
    ))
    expected = _verified_replay_run_query_constraints(payload)
    if expected is None:
        return {}
    expected_date_range = _explicit_replay_run_query_date_range(payload)
    if doc_source_records is None:
        doc_source_records = _doc_source_records_by_id_from_snapshot(payload)
    proof_source = payload if evidence_source is None else evidence_source
    disputed_top_docs = _bound_replay_top_excerpt_conflicts(payload, proof_source)
    refusals: dict[str, tuple[str, tuple[str, ...]]] = {}
    conflicting_source_excerpts: set[str] = set()
    conflicting_excerpt_ids: set[str] = set()
    conflicting_snippet_claims: dict[str, str] = {}
    conflicting_match_claims: dict[str, str] = {}
    conflicting_fts_rank_claims: set[str] = set()
    conflicting_lifecycle_claims: dict[str, str] = {}
    conflicting_doc_identity_claims: set[str] = set()
    conflicting_doc_fingerprint_claims: set[str] = set()
    unbound_date_claims: dict[str, set[tuple[str, str]]] = {}
    if verified_document_refusals is None:
        verified_document_refusals = {}
    checked_citations = None
    for index, hit in enumerate(_normalize_list_like(payload.get("excerpt_hits"))):
        if not isinstance(hit, dict):
            continue
        provenance = hit.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {}
        # Excerpt IDs are stable across runs. Match the candidate's fingerprint
        # precedence so a hit refused for another run cannot suppress this one.
        if any(
            _first_text_value(hit.get(key), provenance.get(key), fingerprint) != fingerprint
            for key, fingerprint in run_fingerprints.items()
        ):
            continue
        excerpt_id = _first_text_value(hit.get("excerpt_id"), provenance.get("excerpt_id"))
        id_conflict = _conflicting_snapshot_text_claim(hit.get("excerpt_id"), provenance.get("excerpt_id"))
        if id_conflict:
            if checked_citations is None:
                checked_citations = _checked_replay_excerpt_citations(
                    proof_source, run_fingerprints,
                )
            excerpt_id = _bound_replay_fts_excerpt_id(hit, provenance, checked_citations, run_fingerprints)
            if excerpt_id is not None and disputed_hit_ids is not None:
                disputed_hit_ids[index] = excerpt_id
        if excerpt_id is None:
            continue
        doc_id = _first_text_value(hit.get("doc_id"), provenance.get("doc_id"))
        if doc_id in doc_source_records.doc_ids_with_type_conflicts:
            conflicting_source_excerpts.add(excerpt_id)
        date_claim, date_refusal = _raw_hit_date_validation(hit, provenance, expected_date_range)
        if date_refusal is not None:
            refusals[excerpt_id] = date_refusal
            continue
        if date_claim is not None:
            unbound_date_claims.setdefault(excerpt_id, set()).add(date_claim)
        fingerprints = tuple(
            fingerprint
            for record in (hit, provenance)
            for fingerprint in _query_claim_fingerprints(
                record, {}, "query_constraints_fingerprint", expected_constraints=expected,
            )
        )
        if fingerprints:
            refusals.setdefault(excerpt_id, (_STALE_PROMOTION_QUERY_CONSTRAINTS, fingerprints))
            continue
        if id_conflict:
            conflicting_excerpt_ids.add(excerpt_id)
        outer_snippet = _raw_optional_text(hit.get("snippet"))
        nested_snippet = _raw_optional_text(provenance.get("snippet"))
        if outer_snippet is not None and nested_snippet is not None and outer_snippet != nested_snippet:
            conflicting_snippet_claims[excerpt_id] = "stale_snippet"
        elif _conflicting_snapshot_text_claim(hit.get("snippet_text_hash"), provenance.get("snippet_text_hash")):
            conflicting_snippet_claims.setdefault(excerpt_id, "stale_snippet_text_hash")
        match_reason = _duplicate_fts_match_claim_rejection_reason(hit, provenance)
        lifecycle_reason = _replay_lifecycle_rejection_reason(hit, provenance, doc_source_records, doc_id)
        embedded_records = _sparse_doc_source_embedded_records(hit, provenance)
        source_record_fingerprints = (
            _first_text_value(hit.get("doc_source_record_fingerprint")),
            _first_text_value(provenance.get("doc_source_record_fingerprint")),
        )
        doc_source_conflict = doc_id in disputed_top_docs
        if not doc_source_conflict and doc_id is not None and (embedded_records or any(source_record_fingerprints)):
            source_record = _promotion_doc_source_record_from_sparse_record(doc_source_records, doc_id)
            doc_source_conflict = source_record is not None and (
                any(record != source_record for record in embedded_records)
                or any(
                    fingerprint is not None and fingerprint != source_record["doc_source_record_fingerprint"]
                    for fingerprint in source_record_fingerprints
                )
            )
        doc_identity_conflict = _conflicting_snapshot_text_claim(
            hit.get("doc_identity_fingerprint"), provenance.get("doc_identity_fingerprint"),
        )
        doc_fingerprint_conflict = _conflicting_snapshot_text_claim(
            hit.get("doc_fingerprint"), provenance.get("doc_fingerprint"),
        )
        if not id_conflict and (
            match_reason is not None or lifecycle_reason is not None
            or doc_identity_conflict or doc_fingerprint_conflict or doc_source_conflict
        ):
            if checked_citations is None:
                checked_citations = _checked_replay_excerpt_citations(
                    proof_source, run_fingerprints,
                )
            if _bound_replay_fts_excerpt_id(hit, provenance, checked_citations, run_fingerprints) == excerpt_id:
                if match_reason == "invalid_fts_rank":
                    conflicting_fts_rank_claims.add(excerpt_id)
                elif match_reason is not None and (
                    excerpt_id not in conflicting_match_claims or match_reason == "stale_match_count"
                ):
                    conflicting_match_claims[excerpt_id] = match_reason
                if lifecycle_reason is not None:
                    conflicting_lifecycle_claims.setdefault(excerpt_id, lifecycle_reason)
                if doc_identity_conflict:
                    conflicting_doc_identity_claims.add(excerpt_id)
                if doc_fingerprint_conflict:
                    conflicting_doc_fingerprint_claims.add(excerpt_id)
                if doc_source_conflict:
                    conflicting_source_excerpts.add(excerpt_id)
                if lifecycle_reason is not None or doc_source_conflict:
                    existing = verified_document_refusals.get(excerpt_id, _VerifiedPromotionDocumentRefusals())
                    verified_document_refusals[excerpt_id] = _VerifiedPromotionDocumentRefusals(
                        lifecycle=conflicting_lifecycle_claims.get(excerpt_id),
                        source_record=_STALE_DOC_SOURCE_RECORD if doc_source_conflict else existing.source_record,
                    )
    for excerpt_id, claims in unbound_date_claims.items():
        prior = refusals.get(excerpt_id)
        if len(claims) > 1 and (prior is None or prior[0] == _STALE_PROMOTION_QUERY_CONSTRAINTS):
            # Coherent claims on individual copies can disagree across copies.
            # Date refusals take precedence over other query constraints.
            witnesses = tuple(_stable_fingerprint(value) for value in sorted(claims)[:2])
            refusals[excerpt_id] = (_STALE_PROMOTION_QUERY_DATE_RANGE, witnesses)
    for excerpt_id in conflicting_excerpt_ids:
        refusals.setdefault(excerpt_id, ("stale_excerpt_id", ()))
    for excerpt_id, reason in conflicting_snippet_claims.items():
        if (
            _promotion_evidence_rejection_reason(
                document=verified_document_refusals.get(excerpt_id), snippet_refusal=reason,
            ) == reason
            and (reason != "stale_snippet_text_hash" or excerpt_id not in conflicting_source_excerpts)
        ):
            refusals.setdefault(excerpt_id, (reason, ()))
    for excerpt_id, reason in conflicting_match_claims.items():
        refusals.setdefault(excerpt_id, (reason, ()))
    for excerpt_id in conflicting_fts_rank_claims:
        refusals.setdefault(excerpt_id, ("invalid_fts_rank", ()))
    for excerpt_id, reason in conflicting_lifecycle_claims.items():
        refusals.setdefault(excerpt_id, (reason, ()))
    for excerpt_id in conflicting_doc_identity_claims:
        refusals.setdefault(excerpt_id, ("stale_doc_identity_fingerprint", ()))
    for excerpt_id in conflicting_doc_fingerprint_claims:
        refusals.setdefault(excerpt_id, ("stale_doc_fingerprint", ()))
    for excerpt_id in conflicting_source_excerpts:
        refusals.setdefault(excerpt_id, (_STALE_DOC_SOURCE_RECORD, ()))
    for excerpt_id, refusal in _bound_raw_query_refusals(payload, proof_source).items():
        refusals.setdefault(excerpt_id, refusal)
    for excerpt_id in _bound_raw_excerpt_text_digest_refusals(payload, proof_source):
        refusals.setdefault(excerpt_id, ("stale_excerpt_text_hash", ()))
    return refusals


def _explicit_replay_run_query_date_range(payload: dict[str, object]) -> list[object] | None:
    """Read the date pair as stated in the snapshot, without coercion."""
    query = payload.get("query")
    constraints = query.get("constraints") if isinstance(query, dict) else None
    date_range = constraints.get("date_range") if isinstance(constraints, dict) else None
    if (
        isinstance(date_range, (list, tuple))
        and len(date_range) == 2
        and all(isinstance(bound, str) and bound for bound in date_range)
    ):
        return list(date_range)
    return None


def _verified_replay_run_query_date_range(payload: dict[str, object]) -> list[object] | None:
    """Get the explicit date pair covered by this snapshot's run proof."""
    date_range = _explicit_replay_run_query_date_range(payload)
    if (
        date_range is not None
        and all(_replay_run_identity(payload))
        and _verified_replay_run_query_constraints(payload) is not None
    ):
        return date_range
    return None


def _replay_run_query_constraints(payload: dict[str, object], fallback: object) -> dict[str, object]:
    return _verified_replay_run_query_constraints(payload) or _normalize_query_constraints_snapshot(fallback)


def _normalize_policy_snapshot(policy: object) -> dict[str, object]:
    if not isinstance(policy, dict):
        policy = {}
    normalized = copy.deepcopy(policy)
    _normalize_strategy_id_fields(normalized, field_name="retrieval_policy")
    normalized["retrieval_backend"] = _normalize_retrieval_backend(
        normalized.get("retrieval_backend"),
        field_name="retrieval_policy",
    )
    normalized["retrieval_mode"] = _normalize_retrieval_mode(
        normalized.get("retrieval_mode"),
        field_name="retrieval_policy",
    )
    return normalized


def _normalize_bundle_retrieval_identity(
    normalized: dict[str, object],
    *,
    field_name: str,
) -> None:
    retrieval_policy = normalized.get("retrieval_policy")
    if not isinstance(retrieval_policy, dict):
        retrieval_policy = {}
    if "retrieval_backend" in normalized:
        normalized["retrieval_backend"] = _normalize_retrieval_backend(
            _first_text_value(
                normalized.get("retrieval_backend"),
                retrieval_policy.get("retrieval_backend"),
            ),
            field_name=field_name,
        )
    if "retrieval_mode" in normalized:
        normalized["retrieval_mode"] = _normalize_retrieval_mode(
            _first_text_value(
                normalized.get("retrieval_mode"),
                retrieval_policy.get("retrieval_mode"),
            ),
            field_name=field_name,
        )


def _verified_citation_candidate_fields(citation: dict[str, object]) -> dict[str, object] | None:
    """Project diagnostic fields from the one fingerprinted candidate snapshot."""
    if not CandidateEvidenceRef.claimed_fields(citation):
        return None

    version = citation.get("candidate_evidence_schema_version")
    if type(version) is not int or version != CandidateEvidenceRef.VERSION:
        raise ValueError("unsupported citation candidate evidence version")
    candidate = citation.get("candidate_resolution")
    lifecycle = candidate.get("lifecycle_filter") if isinstance(candidate, dict) else None
    if not isinstance(candidate, dict) or not isinstance(lifecycle, dict):
        raise ValueError("incomplete citation candidate evidence")
    candidate_ids = candidate.get("candidate_doc_ids")
    shortlist = candidate.get("fts_shortlist_doc_ids")
    exclusions = lifecycle.get("excluded_doc_ids")
    raw_shortlist = candidate.get("raw_fts_shortlist_doc_ids")
    if (
        not isinstance(candidate_ids, list) or not isinstance(shortlist, list)
        or not isinstance(raw_shortlist, list) or not isinstance(exclusions, list)
    ):
        raise ValueError("invalid citation candidate evidence document lists")
    expected = CandidateEvidenceRef(_stable_fingerprint(candidate), _stable_fingerprint(lifecycle))
    if (
        candidate.get("lifecycle_filter_fingerprint") != expected.lifecycle_filter_fingerprint
        or any(citation.get(key) != value for key, value in expected.to_dict().items())
    ):
        raise ValueError("citation candidate evidence fingerprint mismatch")

    for candidate_key, citation_key in (
        ("query_fingerprint", "query_fingerprint"),
        ("scope", "query_scope"),
        ("query_scope", "query_scope"),
        ("query_intent", "query_intent"),
    ):
        claimed = citation.get(citation_key)
        if _raw_optional_text(claimed) is None or candidate.get(candidate_key) != claimed:
            raise ValueError(f"contradictory citation candidate evidence identity: {candidate_key}")
    for snapshot, key, total in (
        (candidate, "candidate_doc_count", len(candidate_ids)),
        (candidate, "fts_shortlist_count", len(shortlist)),
        (candidate, "raw_fts_shortlist_count", len(raw_shortlist)),
        (lifecycle, "excluded_doc_count", len(exclusions)),
    ):
        count = snapshot.get(key)
        if type(count) is not int or count != total:
            raise ValueError(f"contradictory citation candidate evidence count: {key}")

    return {
        **expected.to_dict(),
        "candidate_resolution": candidate,
        "candidate_doc_ids": candidate_ids,
        "candidate_doc_count": len(candidate_ids),
        "fts_shortlist_doc_ids": shortlist,
        "fts_shortlist_count": len(shortlist),
        "lifecycle_filter": lifecycle,
        "lifecycle_excluded_doc_ids": exclusions,
        "lifecycle_excluded_doc_count": len(exclusions),
    }


def _check_candidate_evidence_claims(
    snapshot: dict[str, object],
    verified_fields: dict[str, object],
    *,
    field_name: str,
) -> None:
    for key, expected in verified_fields.items():
        if key in snapshot and (type(snapshot[key]) is not type(expected) or snapshot[key] != expected):
            raise ValueError(f"contradictory {field_name} candidate evidence field: {key}")


def _normalize_summary_candidate_evidence(summary: object, citation: object) -> None:
    if not isinstance(summary, dict) or not isinstance(citation, dict):
        return
    verified_fields = _verified_citation_candidate_fields(citation)
    if verified_fields is None:
        return
    _check_candidate_evidence_claims(summary, verified_fields, field_name="retrieval summary")
    summary.pop("lifecycle_filter", None)
    summary.pop("lifecycle_excluded_doc_ids", None)


_PROVENANCE_CANDIDATE_DETAILS = (
    "candidate_resolution", "fts_shortlist_doc_ids", "lifecycle_filter", "lifecycle_excluded_doc_ids",
)

_SOURCE_NESTED_BUNDLES = (
    "retrieval_doc_bundle", "retrieval_excerpt_bundle", "retrieval_basket_promotion_bundle",
)
_CITATION_REFERENCE_FIELDS = {"citation_reference_version", "citation_reference_fingerprint"}
_MANIFEST_REFERENCE_FIELDS = {"manifest_reference_version", "manifest_reference_fingerprint"}


def _citation_matches_run(bundle: dict[str, object], citation: dict[str, object]) -> bool:
    return all(
        _raw_optional_text(citation.get(key)) is not None and bundle.get(key) == citation[key]
        for key in ("query_fingerprint", "result_fingerprint")
    )


def _compatible_fts_run_claims(*bundles: dict[str, object]) -> bool:
    # Some views omit this claim. Every explicit fingerprint must agree.
    claims = {
        fingerprint for bundle in bundles
        if (fingerprint := _raw_optional_text(bundle.get("fts_match_query_fingerprint"))) is not None
    }
    return len(claims) <= 1


def _compact_source_bundle_citations(source: dict[str, object]) -> None:
    """Write one complete citation for the nested views of this source run."""
    citation = source.get("retrieval_citation_bundle")
    if not isinstance(citation, dict) or not _citation_matches_run(source, citation):
        return
    reference = {
        "citation_reference_version": 1,
        "citation_reference_fingerprint": _stable_fingerprint(citation),
    }
    for key in _SOURCE_NESTED_BUNDLES:
        bundle = source.get(key)
        if (
            isinstance(bundle, dict)
            and _citation_matches_run(bundle, citation)
            and _compatible_fts_run_claims(source, bundle, citation)
            and bundle.get("retrieval_citation_bundle") == citation
        ):
            bundle["retrieval_citation_bundle"] = reference.copy()


def _expand_source_bundle_citation(
    source: dict[str, object],
    bundle: dict[str, object],
    *,
    fingerprint_citation: Callable[[dict[str, object]], str] | None = None,
) -> dict[str, object]:
    """Verify this source's citation reference and restore detached detail."""
    reference = bundle.get("retrieval_citation_bundle")
    if not isinstance(reference, dict) or not _CITATION_REFERENCE_FIELDS.intersection(reference):
        return bundle
    if (
        reference.keys() != _CITATION_REFERENCE_FIELDS
        or type(reference["citation_reference_version"]) is not int
        or reference["citation_reference_version"] != 1
    ):
        raise ValueError("malformed source citation reference")
    citation = source.get("retrieval_citation_bundle")
    if (
        not isinstance(citation, dict)
        or not _CITATION_REFERENCE_FIELDS.isdisjoint(citation)
        or not _citation_matches_run(bundle, citation)
        or not _compatible_fts_run_claims(source, bundle, citation)
        or any(
            key in source and source[key] != citation[key]
            for key in ("query_fingerprint", "result_fingerprint")
        )
    ):
        raise ValueError("source citation reference requires the matching source run")
    if reference["citation_reference_fingerprint"] != (fingerprint_citation or _stable_fingerprint)(citation):
        raise ValueError("source citation reference fingerprint does not match")
    return {**bundle, "retrieval_citation_bundle": copy.deepcopy(citation)}


def _expand_source_bundle_citations(source: dict[str, object]) -> None:
    owner_fingerprint: str | None = None

    def fingerprint_owner_once(citation: dict[str, object]) -> str:
        # The source citation stays unchanged while its nested views expand.
        nonlocal owner_fingerprint
        if owner_fingerprint is None:
            owner_fingerprint = _stable_fingerprint(citation)
        return owner_fingerprint

    for key in _SOURCE_NESTED_BUNDLES:
        bundle = source.get(key)
        if isinstance(bundle, dict):
            source[key] = _expand_source_bundle_citation(source, bundle, fingerprint_citation=fingerprint_owner_once)


def _check_source_citation_evidence_claim(source: dict[str, object]) -> None:
    """Check a citation's explicit digest against verified same-run evidence."""
    citation = source.get("retrieval_citation_bundle")
    evidence = source.get("retrieval_evidence")
    if not isinstance(citation, dict) or not isinstance(evidence, dict):
        return
    claim = _raw_optional_text(citation.get("retrieval_evidence_fingerprint"))
    if claim is None or claim == evidence.get("retrieval_evidence_fingerprint"):
        return
    run_fingerprints = {
        key: _raw_optional_text(citation.get(key))
        for key in ("result_fingerprint", "query_fingerprint", "fts_match_query_fingerprint")
    }
    if any(value is None or source.get(key) != value for key, value in run_fingerprints.items()):
        return
    if _checked_replay_evidence(source, run_fingerprints, require_link=True) is not None:
        raise ValueError("contradictory citation retrieval evidence fingerprint")


def _compact_nested_manifest(bundle: dict[str, object]) -> None:
    """Reference the same manifest in the bundle's own retrieval evidence."""
    manifest = bundle.get("retrieval_manifest")
    evidence = bundle.get("retrieval_evidence")
    fingerprint = _raw_optional_text(bundle.get("retrieval_evidence_fingerprint"))
    if (
        isinstance(manifest, dict) and manifest
        and isinstance(evidence, dict) and evidence.get("retrieval_manifest") == manifest
        and fingerprint is not None and evidence.get("retrieval_evidence_fingerprint") == fingerprint
        and _compatible_fts_run_claims(bundle, evidence)
        and all(
            _raw_optional_text(bundle.get(key)) is not None and bundle[key] == evidence.get(key)
            for key in ("query_fingerprint", "result_fingerprint")
        )
    ):
        bundle["retrieval_manifest"] = {
            "manifest_reference_version": 1,
            "manifest_reference_fingerprint": fingerprint,
        }


def _nested_manifest_reference(bundle: dict[str, object]) -> dict[str, object] | None:
    manifest = bundle.get("retrieval_manifest")
    if isinstance(manifest, dict) and _MANIFEST_REFERENCE_FIELDS & manifest.keys():
        return manifest
    return None


def _expand_nested_manifest(bundle: dict[str, object]) -> dict[str, object]:
    reference = _nested_manifest_reference(bundle)
    if reference is None:
        return bundle
    if (
        reference.keys() != _MANIFEST_REFERENCE_FIELDS
        or type(reference["manifest_reference_version"]) is not int
        or reference["manifest_reference_version"] != 1
    ):
        raise ValueError("malformed manifest reference")
    evidence = bundle.get("retrieval_evidence")
    fingerprint = _raw_optional_text(bundle.get("retrieval_evidence_fingerprint"))
    if (
        not isinstance(evidence, dict)
        or fingerprint is None
        or reference["manifest_reference_fingerprint"] != fingerprint
        or evidence.get("retrieval_evidence_fingerprint") != fingerprint
    ):
        raise ValueError("manifest reference requires verified retrieval evidence")
    manifest = evidence.get("retrieval_manifest")
    if (
        not isinstance(manifest, dict)
        or not _compatible_fts_run_claims(bundle, evidence)
        or any(
            _raw_optional_text(bundle.get(key)) is None or bundle[key] != evidence.get(key)
            for key in ("query_fingerprint", "result_fingerprint")
        )
        or _stable_fingerprint({
            key: value for key, value in evidence.items() if key != "retrieval_evidence_fingerprint"
        }) != fingerprint
    ):
        raise ValueError("manifest reference has contradictory retrieval evidence")
    return {**bundle, "retrieval_manifest": copy.deepcopy(manifest)}


def _project_provenance_candidate_evidence(
    provenance: dict[str, object],
    citation: dict[str, object],
    *,
    compact: bool = False,
) -> bool:
    """Read detailed provenance from the verified citation or retain a link to it."""
    reference = CandidateEvidenceRef.claimed_fields(provenance)
    verified = _verified_citation_candidate_fields(citation)
    if reference and (verified is None or len(reference) != len(CandidateEvidenceRef.FIELDS)):
        raise ValueError("incomplete provenance candidate evidence reference")
    if verified is None:
        return False
    _check_candidate_evidence_claims(provenance, verified, field_name="provenance")
    if compact or reference:
        for key in ("query_fingerprint", "result_fingerprint"):
            expected = _raw_optional_text(citation.get(key))
            if expected is None or provenance.get(key) != expected:
                raise ValueError(f"contradictory provenance candidate evidence identity: {key}")
    for key in ("candidate_doc_count", "lifecycle_filter_fingerprint", "lifecycle_excluded_doc_count"):
        provenance[key] = verified[key]
    if compact:
        for key in _PROVENANCE_CANDIDATE_DETAILS:
            provenance.pop(key, None)
        provenance.update({key: verified[key] for key in CandidateEvidenceRef.FIELDS})
    else:
        for key in _PROVENANCE_CANDIDATE_DETAILS:
            provenance[key] = copy.deepcopy(verified[key])
        provenance.pop("candidate_evidence_schema_version", None)
        provenance.pop("candidate_resolution_fingerprint", None)
    return True


def _project_nested_bundle_candidate_evidence(
    bundle: dict[str, object],
    *,
    source_citation: dict[str, object] | None = None,
) -> None:
    """Expand an explicit view, or compact it when writing it under its parent citation."""
    provenance = bundle.get("retrieval_provenance")
    if not isinstance(provenance, dict):
        return
    reference = CandidateEvidenceRef.claimed_fields(provenance)
    if not reference and source_citation is None:
        return
    citation = bundle.get("retrieval_citation_bundle")
    uses_source_citation = bool(reference) and "retrieval_citation_bundle" not in bundle
    if uses_source_citation:
        citation = source_citation
    if not isinstance(citation, dict):
        citation = {}
    if not reference and not CandidateEvidenceRef.claimed_fields(citation):
        return
    for key in ("query_fingerprint", "result_fingerprint"):
        if bundle.get(key) != citation.get(key):
            raise ValueError(f"contradictory nested bundle candidate evidence identity: {key}")
    if source_citation is not None:
        for key in ("query_fingerprint", "result_fingerprint", *CandidateEvidenceRef.FIELDS):
            if source_citation.get(key) != citation.get(key):
                raise ValueError(f"contradictory source and nested bundle candidate evidence: {key}")
    verified = _project_provenance_candidate_evidence(provenance, citation, compact=source_citation is not None)
    if uses_source_citation and verified:
        bundle["retrieval_citation_bundle"] = copy.deepcopy(citation)


def _normalize_citation_candidate_evidence(citation: dict[str, object]) -> None:
    verified_fields = _verified_citation_candidate_fields(citation)
    if verified_fields is None:
        candidate = citation.get("candidate_resolution")
        citation["fts_shortlist_doc_ids"] = _normalize_list_like(citation.get("fts_shortlist_doc_ids"))
        citation["candidate_resolution"] = candidate if isinstance(candidate, dict) else None
        return
    _check_candidate_evidence_claims(citation, verified_fields, field_name="citation")
    for key in ("fts_shortlist_doc_ids", "lifecycle_filter", "lifecycle_excluded_doc_ids"):
        citation.pop(key, None)


def _normalize_citation_bundle_snapshot(citation_bundle: dict[str, object]) -> dict[str, object]:
    normalized = copy.deepcopy(citation_bundle)
    normalized["query_constraints"] = _normalize_query_constraints_snapshot(
        normalized.get("query_constraints", {})
    )
    normalized["query_date_range"] = _normalize_optional_list_like(normalized.get("query_date_range"))
    _normalize_citation_candidate_evidence(normalized)
    _normalize_strategy_id_fields(normalized, field_name="citation_bundle")
    if "caches_used" in normalized:
        normalized["caches_used"] = _normalize_bool_map(normalized.get("caches_used"))
    excerpt_claims: dict[tuple[str, ...], CitationClaims | None] = {}
    excerpt_citations = _normalize_excerpt_citation_snapshots(
        normalized.get("excerpt_citations"), excerpt_claims=excerpt_claims, compact_run=normalized,
    )
    normalized["doc_citations"] = _normalize_doc_citation_snapshots(
        normalized.get("doc_citations"), excerpt_claims=excerpt_claims, compact_run=normalized,
    )
    normalized["excerpt_citations"] = excerpt_citations
    normalized["basket_promotion_items"] = _basket_promotion_items_from_snapshot(normalized)
    _write_basket_promotion_identity(normalized)
    normalized.pop(_COMPLETE_SPARSE_PROVENANCE_SNAPSHOT_KEY, None)
    retrieval_policy = normalized.get("retrieval_policy")
    if isinstance(retrieval_policy, dict):
        normalized["retrieval_policy"] = _normalize_policy_snapshot(retrieval_policy)
    _normalize_bundle_retrieval_identity(normalized, field_name="citation_bundle")
    if "citation_status" in normalized:
        normalized["citation_status"] = _normalize_citation_status_snapshot(normalized.get("citation_status"))
    return normalized


def _normalize_citation_claims(
    citation: dict[str, object], *, top_hit: CitationClaims | None = None,
) -> CitationClaims:
    """Read comparable current FTS evidence fields without rewriting the wire row."""
    canonical = citation.get("retrieval_source_strategy")
    alias = citation.get("source_strategy")
    canonical_missing = _is_missing_snapshot_value(canonical)
    fields = {
        **citation,
        "retrieval_source_strategy": None if canonical_missing else canonical,
        "source_strategy": None if _is_missing_snapshot_value(alias) else alias,
    }
    claims = CitationClaims.read(fields, top_hit=top_hit)
    if canonical_missing and claims.strategy is not None:
        citation["retrieval_source_strategy"] = claims.strategy
    return claims


def _normalize_doc_citation_snapshots(
    value: object, *,
    excerpt_claims: dict[tuple[str, ...], CitationClaims | None] | None = None,
    compact_run: Mapping[str, object] | None = None,
) -> list[object]:
    normalized: list[object] = []
    for citation in _normalize_list_like(value):
        if not isinstance(citation, dict):
            normalized.append(copy.deepcopy(citation))
            continue
        normalized_citation = copy.deepcopy(citation)
        binding = CitationClaims.top_binding(
            citation, citation.get("doc_id"), citation.get("top_excerpt_id"), compact_run=compact_run,
        )
        top_hit = excerpt_claims.get(binding) if excerpt_claims is not None and binding is not None else None
        claims = _normalize_citation_claims(normalized_citation, top_hit=top_hit)
        if (
            compact_run is not None
            and "fts_match_query_fingerprint" not in citation
            and top_hit is not None
            and claims.strategy == top_hit.strategy == _FTS_SOURCE_STRATEGY
        ):
            top_hit.check_top_excerpt(normalized_citation)
        normalized.append(normalized_citation)
    return normalized


def _normalize_excerpt_citation_snapshots(
    value: object, *,
    excerpt_claims: dict[tuple[str, ...], CitationClaims | None] | None = None,
    compact_run: Mapping[str, object] | None = None,
) -> list[object]:
    normalized: list[object] = []
    for citation in _normalize_list_like(value):
        if not isinstance(citation, dict):
            normalized.append(copy.deepcopy(citation))
            continue
        normalized_citation = copy.deepcopy(citation)
        claims = _normalize_citation_claims(normalized_citation)
        if excerpt_claims is not None:
            binding = CitationClaims.top_binding(
                citation, citation.get("doc_id"), citation.get("excerpt_id"), compact_run=compact_run,
            )
            if binding is not None:
                excerpt_claims[binding] = None if binding in excerpt_claims else claims
        basket_item_id = _normalize_fts_basket_item_id(normalized_citation.get("basket_item_id"))
        expected_basket_item_id = _basket_item_id_for_excerpt(
            source_strategy=claims.strategy,
            excerpt_id=normalized_citation.get("excerpt_id"),
        )
        if _is_missing_snapshot_value(basket_item_id):
            if expected_basket_item_id is not None:
                normalized_citation["basket_item_id"] = expected_basket_item_id
        elif basket_item_id != expected_basket_item_id:
            normalized_citation.pop("basket_item_id", None)
        else:
            normalized_citation["basket_item_id"] = basket_item_id
        normalized.append(normalized_citation)
    return normalized


def _normalize_doc_bundle_snapshot(
    doc_bundle: dict[str, object],
    *,
    source_citation: dict[str, object] | None = None,
) -> dict[str, object]:
    normalized = copy.deepcopy(doc_bundle)
    normalized["query_date_range"] = _normalize_optional_list_like(normalized.get("query_date_range"))
    _normalize_strategy_id_fields(normalized, field_name="doc_bundle")
    normalized["doc_hits"] = _normalize_list_like(normalized.get("doc_hits"))
    normalized["doc_citations"] = _normalize_doc_citation_snapshots(normalized.get("doc_citations"))
    if "caches_used" in normalized:
        normalized["caches_used"] = _normalize_bool_map(normalized.get("caches_used"))
    retrieval_policy = normalized.get("retrieval_policy")
    if isinstance(retrieval_policy, dict):
        normalized["retrieval_policy"] = _normalize_policy_snapshot(retrieval_policy)
    _normalize_bundle_retrieval_identity(normalized, field_name="doc_bundle")
    if "citation_status" in normalized:
        normalized["citation_status"] = _normalize_citation_status_snapshot(normalized.get("citation_status"))
    _fill_missing_evidence_fingerprint(normalized)
    _project_nested_bundle_candidate_evidence(normalized, source_citation=source_citation)
    return normalized


def _normalize_excerpt_bundle_snapshot(
    excerpt_bundle: dict[str, object],
    *,
    require_complete_sparse_provenance: bool = False,
    source_citation: dict[str, object] | None = None,
) -> dict[str, object]:
    normalized = copy.deepcopy(excerpt_bundle)
    requires_complete_sparse_promotion = (
        require_complete_sparse_provenance
        or _snapshot_requests_complete_sparse_provenance(normalized)
    )
    normalized["query_date_range"] = _normalize_optional_list_like(normalized.get("query_date_range"))
    _normalize_strategy_id_fields(normalized, field_name="excerpt_bundle")
    normalized["excerpt_hits"] = _normalize_list_like(normalized.get("excerpt_hits"))
    normalized["excerpt_citations"] = _normalize_excerpt_citation_snapshots(
        normalized.get("excerpt_citations")
    )
    if "caches_used" in normalized:
        normalized["caches_used"] = _normalize_bool_map(normalized.get("caches_used"))
    normalized["basket_promotion_items"] = _basket_promotion_items_from_snapshot(
        normalized,
        require_complete_sparse_provenance=requires_complete_sparse_promotion,
    )
    if requires_complete_sparse_promotion:
        normalized["basket_promotion_items"] = _without_sparse_strategy_only_promotion_markers(
            normalized["basket_promotion_items"]
        )
    _write_basket_promotion_identity(normalized)
    if requires_complete_sparse_promotion and normalized["basket_promotion_count"] == 0:
        _clear_basket_promotion_identity_surfaces(normalized)
    normalized.pop(_COMPLETE_SPARSE_PROVENANCE_SNAPSHOT_KEY, None)
    retrieval_policy = normalized.get("retrieval_policy")
    if isinstance(retrieval_policy, dict):
        normalized["retrieval_policy"] = _normalize_policy_snapshot(retrieval_policy)
    _normalize_bundle_retrieval_identity(normalized, field_name="excerpt_bundle")
    if "citation_status" in normalized:
        normalized["citation_status"] = _normalize_citation_status_snapshot(normalized.get("citation_status"))
    _project_nested_bundle_candidate_evidence(normalized, source_citation=source_citation)
    return normalized


def _normalize_retrieval_summary_snapshot(summary: dict[str, object]) -> dict[str, object]:
    normalized = copy.deepcopy(summary)
    normalized["canonical_demo_path_steps"] = list(RETRIEVAL_DEMO_PATH_STEPS)
    if "query_date_range" in normalized:
        normalized["query_date_range"] = _normalize_optional_list_like(normalized.get("query_date_range"))
    normalized["doc_ids"] = _normalize_list_like(normalized.get("doc_ids"))
    normalized["doc_fingerprints"] = _normalize_list_like(normalized.get("doc_fingerprints"))
    normalized["doc_identity_fingerprints"] = _normalize_list_like(normalized.get("doc_identity_fingerprints"))
    normalized["excerpt_ids"] = _normalize_list_like(normalized.get("excerpt_ids"))
    normalized["excerpt_fingerprints"] = _normalize_list_like(normalized.get("excerpt_fingerprints"))
    normalized["excerpt_lookup_fingerprints"] = _normalize_list_like(
        normalized.get("excerpt_lookup_fingerprints")
    )
    normalized["excerpt_text_hashes"] = _normalize_list_like(normalized.get("excerpt_text_hashes"))
    normalized["top_excerpt_fingerprints"] = _normalize_list_like(normalized.get("top_excerpt_fingerprints"))
    normalized["top_basket_item_ids"] = _stable_fts_basket_item_ids(normalized.get("top_basket_item_ids"))
    normalized["top_excerpt_lookup_fingerprints"] = _normalize_list_like(
        normalized.get("top_excerpt_lookup_fingerprints")
    )
    normalized["top_excerpt_text_hashes"] = _normalize_list_like(normalized.get("top_excerpt_text_hashes"))
    normalized["primary_basket_item_id"] = _normalize_fts_basket_item_id(
        normalized.get("primary_basket_item_id")
    )
    _normalize_strategy_id_fields(normalized, field_name="retrieval_summary")
    if "caches_used" in normalized:
        normalized["caches_used"] = _normalize_bool_map(normalized.get("caches_used"))
    basket_item_ids = normalized.get("basket_item_ids")
    normalized["basket_item_ids"] = _stable_fts_basket_item_ids(basket_item_ids)
    normalized["basket_item_fingerprints"] = _paired_basket_item_fingerprints(
        basket_item_ids,
        normalized.get("basket_item_fingerprints"),
    )
    count = normalized.get("basket_promotion_count")
    if not _is_count(count):
        normalized["basket_promotion_count"] = len(normalized["basket_item_ids"])
    normalized["basket_promotion_ready"] = _basket_promotion_ready_from_count(
        normalized["basket_promotion_count"]
    )
    retrieval_policy = normalized.get("retrieval_policy")
    if isinstance(retrieval_policy, dict):
        normalized["retrieval_policy"] = _normalize_policy_snapshot(retrieval_policy)
    _normalize_bundle_retrieval_identity(normalized, field_name="retrieval_summary")
    if "citation_status" in normalized:
        normalized["citation_status"] = _normalize_citation_status_snapshot(normalized.get("citation_status"))
    return normalized


def _normalize_retrieval_manifest_snapshot(manifest: dict[str, object]) -> dict[str, object]:
    normalized = copy.deepcopy(manifest)
    normalized["canonical_demo_path_steps"] = list(RETRIEVAL_DEMO_PATH_STEPS)
    normalized["doc_ids"] = _normalize_list_like(normalized.get("doc_ids"))
    normalized["doc_fingerprints"] = _normalize_list_like(normalized.get("doc_fingerprints"))
    normalized["doc_identity_fingerprints"] = _normalize_list_like(normalized.get("doc_identity_fingerprints"))
    normalized["top_excerpt_ids"] = _normalize_list_like(normalized.get("top_excerpt_ids"))
    normalized["top_basket_item_ids"] = _stable_fts_basket_item_ids(
        normalized.get("top_basket_item_ids")
    )
    normalized["top_excerpt_fingerprints"] = _normalize_list_like(normalized.get("top_excerpt_fingerprints"))
    normalized["top_excerpt_lookup_fingerprints"] = _normalize_list_like(
        normalized.get("top_excerpt_lookup_fingerprints")
    )
    normalized["top_excerpt_text_hashes"] = _normalize_list_like(normalized.get("top_excerpt_text_hashes"))
    normalized["excerpt_ids"] = _normalize_list_like(normalized.get("excerpt_ids"))
    normalized["excerpt_fingerprints"] = _normalize_list_like(normalized.get("excerpt_fingerprints"))
    normalized["excerpt_lookup_fingerprints"] = _normalize_list_like(
        normalized.get("excerpt_lookup_fingerprints")
    )
    normalized["excerpt_text_hashes"] = _normalize_list_like(normalized.get("excerpt_text_hashes"))
    basket_item_ids = normalized.get("basket_item_ids", [])
    normalized["basket_item_ids"] = _stable_fts_basket_item_ids(basket_item_ids)
    if "basket_item_fingerprints" in normalized:
        normalized["basket_item_fingerprints"] = _paired_basket_item_fingerprints(
            basket_item_ids,
            normalized.get("basket_item_fingerprints", [])
        )
    _normalize_strategy_id_fields(normalized, field_name="retrieval_manifest")
    retrieval_policy = normalized.get("retrieval_policy")
    if isinstance(retrieval_policy, dict):
        normalized["retrieval_policy"] = _normalize_policy_snapshot(retrieval_policy)
    _normalize_bundle_retrieval_identity(normalized, field_name="retrieval_manifest")
    return normalized


def _normalize_retrieval_evidence_snapshot(evidence: dict[str, object]) -> dict[str, object]:
    normalized = copy.deepcopy(evidence)
    query_constraints = normalized.get("query_constraints")
    if isinstance(query_constraints, dict):
        normalized["query_constraints"] = _normalize_query_snapshot({"constraints": query_constraints})[
            "constraints"
        ]
        normalized.setdefault(
            "query_constraints_fingerprint",
            _stable_fingerprint(normalized["query_constraints"]),
        )
    if "query_date_range" in normalized:
        normalized["query_date_range"] = _normalize_optional_list_like(normalized.get("query_date_range"))
    if "fts_shortlist_doc_ids" in normalized:
        normalized["fts_shortlist_doc_ids"] = _normalize_list_like(normalized.get("fts_shortlist_doc_ids"))
    _normalize_strategy_id_fields(normalized, field_name="retrieval_evidence", only_present=True)
    if "caches_used" in normalized:
        normalized["caches_used"] = _normalize_bool_map(normalized.get("caches_used"))
    if "doc_citations" in normalized:
        normalized["doc_citations"] = _normalize_doc_citation_snapshots(normalized.get("doc_citations"))
    if "excerpt_citations" in normalized:
        normalized["excerpt_citations"] = _normalize_excerpt_citation_snapshots(
            normalized.get("excerpt_citations")
        )
    normalized["basket_promotion_items"] = _basket_promotion_items_from_snapshot(normalized)
    _write_basket_promotion_identity(normalized)
    retrieval_policy = normalized.get("retrieval_policy")
    if isinstance(retrieval_policy, dict):
        normalized["retrieval_policy"] = _normalize_policy_snapshot(retrieval_policy)
    _normalize_bundle_retrieval_identity(normalized, field_name="retrieval_evidence")
    retrieval_manifest = normalized.get("retrieval_manifest")
    if isinstance(retrieval_manifest, dict):
        normalized["retrieval_manifest"] = _normalize_retrieval_manifest_snapshot(retrieval_manifest)
    if "citation_status" in normalized:
        normalized["citation_status"] = _normalize_citation_status_snapshot(normalized.get("citation_status"))
    if "canonical_demo_path_steps" in normalized:
        normalized["canonical_demo_path_steps"] = list(RETRIEVAL_DEMO_PATH_STEPS)
    _fill_missing_evidence_fingerprint(normalized)
    return normalized


def _normalize_basket_promotion_bundle_snapshot(
    bundle: dict[str, object], *, use_checked_promotion_aliases: bool = False
) -> dict[str, object]:
    if not isinstance(bundle, dict):
        return {}
    normalized = copy.deepcopy(bundle)
    query_constraints = normalized.get("query_constraints")
    if not isinstance(query_constraints, dict):
        query = normalized.get("query")
        if isinstance(query, dict):
            query_constraints = query.get("constraints", {})
        else:
            query_constraints = {}
    if isinstance(query_constraints, dict):
        normalized["query_constraints"] = _normalize_query_snapshot({"constraints": query_constraints})[
            "constraints"
        ]
    else:
        normalized["query_constraints"] = {}
    normalized["query_constraints_fingerprint"] = _stable_fingerprint(normalized["query_constraints"])
    normalized["query_date_range"] = _normalize_optional_list_like(normalized.get("query_date_range"))
    _normalize_strategy_id_fields(normalized, field_name="retrieval_basket_promotion_bundle")
    if "caches_used" in normalized:
        normalized["caches_used"] = _normalize_bool_map(normalized.get("caches_used"))
    normalized["retrieval_policy"] = _normalize_policy_snapshot(normalized.get("retrieval_policy", {}))
    normalized["retrieval_backend"] = _normalize_retrieval_backend(
        _first_text_value(
            normalized.get("retrieval_backend"),
            normalized["retrieval_policy"].get("retrieval_backend"),
        ),
        field_name="retrieval_basket_promotion_bundle",
    )
    normalized["retrieval_mode"] = _normalize_retrieval_mode(
        _first_text_value(
            normalized.get("retrieval_mode"),
            normalized["retrieval_policy"].get("retrieval_mode"),
        ),
        field_name="retrieval_basket_promotion_bundle",
    )
    retrieval_evidence_fingerprint = _first_text_value(normalized.get("retrieval_evidence_fingerprint"))
    if retrieval_evidence_fingerprint is not None:
        normalized["retrieval_evidence_fingerprint"] = retrieval_evidence_fingerprint
    normalized["promotion_target"] = _first_text_value(normalized.get("promotion_target")) or "context_basket"
    normalized["canonical_demo_path_steps"] = list(RETRIEVAL_DEMO_PATH_STEPS)
    requires_complete_sparse_promotion = _has_sparse_fts_promotion_records(normalized)
    doc_source_records_by_id = _doc_source_records_by_id_from_snapshot(normalized)
    basket_promotion_rejection_items = _normalize_list_like(
        normalized.get("basket_promotion_rejection_items")
    )
    explicit_empty_promotion_surfaces = (
        "promotion_items" in normalized
        and "basket_promotion_items" in normalized
        and not _normalize_list_like(normalized.get("promotion_items"))
        and not _normalize_list_like(normalized.get("basket_promotion_items"))
        and normalized.get("basket_promotion_ready") is False
    )
    promotion_items: list[object] = []
    for item in _normalize_list_like(normalized.get("promotion_items")):
        if not isinstance(item, dict):
            continue
        normalized_item = copy.deepcopy(item)
        item_fallbacks = {
            "result_fingerprint": normalized.get("result_fingerprint"),
            "query_fingerprint": normalized.get("query_fingerprint"),
            "query_scope": normalized.get("query_scope"),
            "query_intent": normalized.get("query_intent"),
            "query_constraints": normalized.get("query_constraints"),
            "query_constraints_fingerprint": normalized.get("query_constraints_fingerprint"),
            "query_date_range": normalized.get("query_date_range"),
            "citation_status": normalized.get("citation_status"),
            "retrieval_evidence_fingerprint": normalized.get("retrieval_evidence_fingerprint"),
            "retrieval_backend": normalized.get("retrieval_backend"),
            "retrieval_mode": normalized.get("retrieval_mode"),
            "retrieval_policy": normalized.get("retrieval_policy"),
            "canonical_demo_path_steps": normalized.get("canonical_demo_path_steps"),
        }
        for key, fallback_value in item_fallbacks.items():
            if _is_missing_snapshot_value(normalized_item.get(key)) and not _is_missing_snapshot_value(fallback_value):
                normalized_item[key] = copy.deepcopy(fallback_value)
        existing_item_id = _first_text_value(normalized_item.get("item_id"))
        existing_basket_item_id = _first_text_value(normalized_item.get("basket_item_id"))
        item_id = _canonical_basket_item_id_for_promotion_item(normalized_item)
        if item_id is not None and existing_item_id != item_id:
            normalized_item["item_id"] = item_id
        if (
            item_id is not None
            and existing_basket_item_id != item_id
            and (existing_basket_item_id is not None or existing_item_id is None)
        ):
            normalized_item["basket_item_id"] = item_id
        if "citation_status" in normalized_item:
            normalized_item["citation_status"] = _normalize_citation_status_snapshot(
                normalized_item.get("citation_status")
            )
        item_policy = normalized_item.get("retrieval_policy")
        if isinstance(item_policy, dict):
            normalized_item["retrieval_policy"] = _normalize_policy_snapshot(item_policy)
        item_constraints = normalized_item.get("query_constraints")
        if isinstance(item_constraints, dict):
            normalized_item["query_constraints"] = _normalize_query_snapshot({"constraints": item_constraints})[
                "constraints"
            ]
        elif not _is_missing_snapshot_value(normalized.get("query_constraints")):
            normalized_item["query_constraints"] = copy.deepcopy(normalized["query_constraints"])
        if isinstance(normalized_item.get("query_constraints"), dict):
            normalized_item["query_constraints_fingerprint"] = _stable_fingerprint(
                normalized_item["query_constraints"]
            )
        _normalize_basket_promotion_item_strategy_labels(normalized_item)
        if requires_complete_sparse_promotion and _is_sparse_fts_promotion_record(
            normalized_item
        ) and not _flat_promotion_record_is_complete(
            normalized_item,
            expected_query_fingerprint=normalized.get("query_fingerprint"),
            expected_fts_match_query_fingerprint=normalized.get("fts_match_query_fingerprint"),
        ):
            basket_promotion_rejection_items.append(
                _sparse_promotion_rejection_item_from_hit(
                    normalized_item,
                    provenance=normalized_item.get("provenance")
                    if isinstance(normalized_item.get("provenance"), dict)
                    else {},
                    reason="incomplete_sparse_promotion_provenance",
                    source_strategy=_first_text_value(
                        normalized_item.get("source_strategy"),
                        normalized_item.get("retrieval_source_strategy"),
                    ),
                    bundle_context=normalized,
                    doc_source_mismatch_fields=_sparse_promotion_doc_source_mismatch_fields(
                        normalized_item,
                        doc_source_records_by_id,
                    ),
                )
            )
            continue
        if (
            requires_complete_sparse_promotion
            and not _matches_sparse_doc_source_record(
                normalized_item,
                doc_source_records_by_id,
            )
        ):
            basket_promotion_rejection_items.append(
                _sparse_promotion_rejection_item_from_hit(
                    normalized_item,
                    provenance=normalized_item.get("provenance")
                    if isinstance(normalized_item.get("provenance"), dict)
                    else {},
                    reason=_sparse_promotion_doc_source_rejection_reason(
                        normalized_item,
                        doc_source_records_by_id,
                    ),
                    source_strategy=_first_text_value(
                        normalized_item.get("source_strategy"),
                        normalized_item.get("retrieval_source_strategy"),
                    ),
                    bundle_context=normalized,
                    doc_source_mismatch_fields=_sparse_promotion_doc_source_mismatch_fields(
                        normalized_item,
                        doc_source_records_by_id,
                    ),
                )
            )
            continue
        _with_promotion_item_fingerprint(normalized_item)
        promotion_items.append(normalized_item)
    normalized["promotion_items"] = promotion_items
    if requires_complete_sparse_promotion:
        normalized_basket_items: list[object] = []
        for item in _normalize_list_like(normalized.get("basket_promotion_items")):
            if not isinstance(item, dict):
                continue
            provenance = item.get("provenance") if isinstance(item.get("provenance"), dict) else {}
            if _is_sparse_fts_promotion_record(
                item
            ) and not _flat_promotion_record_is_complete(
                item,
                expected_query_fingerprint=normalized.get("query_fingerprint"),
                expected_fts_match_query_fingerprint=normalized.get("fts_match_query_fingerprint"),
            ):
                basket_promotion_rejection_items.append(
                    _sparse_promotion_rejection_item_from_hit(
                        item,
                        provenance=provenance,
                        reason="incomplete_sparse_promotion_provenance",
                        source_strategy=_first_text_value(
                            item.get("source_strategy"),
                            item.get("retrieval_source_strategy"),
                        ),
                        bundle_context=normalized,
                        doc_source_mismatch_fields=_sparse_promotion_doc_source_mismatch_fields(
                            item,
                            doc_source_records_by_id,
                        ),
                    )
                )
                continue
            if not _matches_sparse_doc_source_record(
                item,
                doc_source_records_by_id,
            ):
                basket_promotion_rejection_items.append(
                    _sparse_promotion_rejection_item_from_hit(
                        item,
                        provenance=provenance,
                        reason=_sparse_promotion_doc_source_rejection_reason(
                            item,
                            doc_source_records_by_id,
                        ),
                        source_strategy=_first_text_value(
                            item.get("source_strategy"),
                            item.get("retrieval_source_strategy"),
                        ),
                        bundle_context=normalized,
                        doc_source_mismatch_fields=_sparse_promotion_doc_source_mismatch_fields(
                            item,
                            doc_source_records_by_id,
                        ),
                    )
                )
                continue
            normalized_basket_items.append(item)
        normalized["basket_promotion_items"] = normalized_basket_items
    normalized["promotion_item_count"] = len(normalized["promotion_items"])
    if explicit_empty_promotion_surfaces:
        basket_promotion_items = []
    elif use_checked_promotion_aliases:
        basket_promotion_items = _normalize_basket_promotion_items(
            _normalize_list_like(normalized.get("basket_promotion_items")) or promotion_items
        )
    else:
        basket_promotion_items = _basket_promotion_items_from_snapshot(normalized)
    basket_item_by_id: dict[str, dict[str, object]] = {}
    for item in basket_promotion_items:
        if not isinstance(item, dict):
            continue
        for key in ("item_id", "basket_item_id"):
            item_id = item.get(key)
            if not _is_missing_snapshot_value(item_id):
                basket_item_by_id.setdefault(str(item_id), item)
    for item in promotion_items:
        if not isinstance(item, dict):
            continue
        basket_item = basket_item_by_id.get(str(item.get("item_id"))) or basket_item_by_id.get(
            str(item.get("basket_item_id"))
        )
        if not isinstance(basket_item, dict):
            continue
        lookup_fingerprint = basket_item.get("excerpt_lookup_fingerprint")
        if _is_missing_snapshot_value(item.get("excerpt_lookup_fingerprint")) and not _is_missing_snapshot_value(
            lookup_fingerprint
        ):
            item["excerpt_lookup_fingerprint"] = copy.deepcopy(lookup_fingerprint)
        rank_provenance_backfilled = False
        for rank_key in ("doc_rank", "fts_rank"):
            rank_value = basket_item.get(rank_key)
            if _is_missing_snapshot_value(item.get(rank_key)) and not _is_missing_snapshot_value(rank_value):
                item[rank_key] = copy.deepcopy(rank_value)
                rank_provenance_backfilled = True
        if rank_provenance_backfilled or not _is_missing_snapshot_value(item.get("excerpt_lookup_fingerprint")):
            _with_promotion_item_fingerprint(item)
    for item in promotion_items:
        if isinstance(item, dict) and _is_missing_snapshot_value(item.get("basket_item_fingerprint")):
            item["basket_item_fingerprint"] = _basket_item_fingerprint(item)
            _with_promotion_item_fingerprint(item)
    normalized["basket_promotion_items"] = basket_promotion_items
    if requires_complete_sparse_promotion and not promotion_items and not basket_promotion_items:
        _clear_basket_promotion_identity_surfaces(normalized)
        basket_promotion_items = normalized["basket_promotion_items"]
    elif explicit_empty_promotion_surfaces:
        normalized["basket_item_ids"] = []
        normalized["basket_item_fingerprints"] = []
        normalized["basket_promotion_count"] = 0
        normalized["basket_promotion_ready"] = False
    else:
        _write_basket_promotion_identity(normalized)
    normalized["basket_promotion_rejection_items"] = basket_promotion_rejection_items
    normalized["basket_promotion_rejection_count"] = len(basket_promotion_rejection_items)
    normalized["basket_promotion_rejection_reasons"] = _stable_text_values([
        item.get("basket_promotion_rejection_reason")
        for item in basket_promotion_rejection_items
        if isinstance(item, dict)
    ])
    normalized["basket_promotion_rejection_reason_counts"] = (
        _basket_promotion_rejection_reason_counts(basket_promotion_rejection_items)
    )
    if _has_sparse_excerpt_promotion_source(normalized) and normalized["basket_promotion_count"] == 0:
        _clear_basket_promotion_identity_surfaces(normalized)
    basket_promotion_items = _normalize_list_like(normalized.get("basket_promotion_items"))
    normalized["basket_promotion_links"] = _basket_promotion_links_from_items(basket_promotion_items)
    accepted_model_run_links = _accepted_model_run_links_from_basket_items(basket_promotion_items)
    normalized["accepted_model_run_links"] = accepted_model_run_links
    normalized["accepted_model_run_link_count"] = len(accepted_model_run_links)
    promotion_item_fingerprints = [
        item.get("promotion_item_fingerprint") for item in promotion_items if isinstance(item, dict)
    ]
    # Republish a supplied index from the same general items as the rebuilt digest.
    if normalized.get("promotion_item_fingerprints") is not None:
        normalized["promotion_item_fingerprints"] = promotion_item_fingerprints
    normalized["promotion_bundle_fingerprint"] = _stable_fingerprint(
        {
            "promotion_target": normalized.get("promotion_target"),
            "result_fingerprint": normalized.get("result_fingerprint"),
            "query_fingerprint": normalized.get("query_fingerprint"),
            "retrieval_evidence_fingerprint": normalized.get("retrieval_evidence_fingerprint"),
            "promotion_item_fingerprints": promotion_item_fingerprints,
            "basket_promotion_item_fingerprints": [
                item.get("promotion_item_fingerprint")
                for item in basket_promotion_items
                if isinstance(item, dict)
            ],
            "basket_promotion_links": normalized["basket_promotion_links"],
            "accepted_model_run_links": accepted_model_run_links,
            "basket_promotion_rejection_fingerprints": [
                item.get("basket_promotion_rejection_fingerprint")
                for item in basket_promotion_rejection_items
                if isinstance(item, dict)
            ],
            "basket_promotion_rejection_reasons": normalized["basket_promotion_rejection_reasons"],
            "basket_promotion_rejection_reason_counts": normalized[
                "basket_promotion_rejection_reason_counts"
            ],
        }
    )
    _normalize_bundle_retrieval_identity(normalized, field_name="retrieval_basket_promotion_bundle")
    if "citation_status" in normalized:
        normalized["citation_status"] = _normalize_citation_status_snapshot(normalized.get("citation_status"))
    return normalized


def _restore_matching_source_citation(source: dict[str, object]) -> None:
    """Restore an omitted citation when it reproduces the claimed source digest."""
    if "retrieval_citation_bundle" in source:
        return
    fingerprint = _raw_optional_text(source.get("source_bundle_fingerprint"))
    promotion = source.get("retrieval_basket_promotion_bundle")
    if fingerprint is None or not isinstance(promotion, dict):
        return
    citation = promotion.get("retrieval_citation_bundle")
    identity_fields = ("query_fingerprint", "result_fingerprint")
    if not isinstance(citation, dict) or any(
        _raw_optional_text(source.get(key)) is None or source[key] != citation.get(key)
        for key in identity_fields
    ):
        return
    restored = {key: value for key, value in source.items() if key != "source_bundle_fingerprint"}
    restored["retrieval_citation_bundle"] = citation
    nested_copies: dict[str, dict[str, object]] = {}
    try:
        if _stable_fingerprint(restored) != fingerprint:
            # Source projections may omit the copies in the doc and excerpt
            # bundles too. Accept those copies only if the original digest agrees.
            for key in ("retrieval_doc_bundle", "retrieval_excerpt_bundle"):
                bundle = source.get(key)
                if (
                    isinstance(bundle, dict)
                    and "retrieval_citation_bundle" not in bundle
                    and all(bundle.get(field) == citation[field] for field in identity_fields)
                ):
                    nested_copies[key] = {**bundle, "retrieval_citation_bundle": citation}
            if not nested_copies or _stable_fingerprint({**restored, **nested_copies}) != fingerprint:
                return
    except (TypeError, ValueError):
        return
    for bundle in nested_copies.values():
        bundle["retrieval_citation_bundle"] = copy.deepcopy(citation)
    source.update(nested_copies)
    source["retrieval_citation_bundle"] = copy.deepcopy(citation)


def _normalize_retrieval_source_bundle_snapshot(
    source_bundle: dict[str, object],
    *,
    promotion_refusals: set[str] | None = None,
    outer_promotion_refusals: tuple[_OuterPromotionRefusal, ...] = (),
) -> dict[str, object]:
    if not isinstance(source_bundle, dict):
        return {}
    if _COMPACT_SOURCE_VERSION_FIELD in source_bundle:
        raise ValueError("compact retrieval source requires CompactRetrievalReplay and an independent audit event")
    normalized = copy.deepcopy(source_bundle)
    _restore_matching_source_citation(normalized)
    if promotion_refusals is None:
        promotion_refusals = set()
    promotion_refusals.update(_verified_source_query_refusals(normalized))
    _expand_source_bundle_citations(normalized)
    _check_source_citation_evidence_claim(normalized)
    referenced_manifests = [
        key for key in _SOURCE_NESTED_BUNDLES
        if isinstance(normalized.get(key), dict) and _nested_manifest_reference(normalized[key]) is not None
    ]
    normalized["query"] = _normalize_query_snapshot(normalized.get("query", {}))
    normalized["policy"] = _normalize_policy_snapshot(
        normalized.get("policy", normalized.get("retrieval_policy", {}))
    )
    if "caches_used" in normalized:
        normalized["caches_used"] = _normalize_bool_map(normalized.get("caches_used"))
    citation_status = _replay_citation_status(normalized)
    citation_status = _linked_replay_citation_status(normalized, citation_status) or citation_status
    if citation_status or "citation_status" in normalized:
        normalized["citation_status"] = citation_status
    normalized["retrieval_summary"] = _normalize_retrieval_summary_snapshot(
        normalized.get("retrieval_summary", {})
    )
    if _is_missing_snapshot_value(normalized["retrieval_summary"].get("retrieval_policy")):
        normalized["retrieval_summary"]["retrieval_policy"] = copy.deepcopy(
            normalized.get("policy", normalized.get("retrieval_policy", {}))
        )
    normalized["retrieval_manifest"] = _normalize_retrieval_manifest_snapshot(
        normalized.get("retrieval_manifest", {})
    )
    normalized["retrieval_evidence"] = _normalize_retrieval_evidence_snapshot(
        normalized.get("retrieval_evidence", {})
    )
    normalized["canonical_demo_path_steps"] = list(RETRIEVAL_DEMO_PATH_STEPS)
    retrieval_evidence = normalized["retrieval_evidence"]
    retrieval_evidence_fingerprint = _first_text_value(
        normalized.get("retrieval_evidence_fingerprint"),
        retrieval_evidence.get("retrieval_evidence_fingerprint") if isinstance(retrieval_evidence, dict) else None,
    )
    if retrieval_evidence_fingerprint is not None:
        normalized["retrieval_evidence_fingerprint"] = retrieval_evidence_fingerprint
    citation = _build_retrieval_citation_bundle_from_payload(normalized)
    _normalize_summary_candidate_evidence(normalized["retrieval_summary"], citation)
    source_reference = CandidateEvidenceRef.claimed_fields(normalized)
    if source_reference:
        citation_reference = CandidateEvidenceRef.claimed_fields(citation)
        if len(source_reference) != len(CandidateEvidenceRef.FIELDS) or not citation_reference:
            raise ValueError("incomplete source bundle candidate evidence reference")
        _check_candidate_evidence_claims(source_reference, citation_reference, field_name="source bundle")
    normalized["retrieval_citation_bundle"] = citation
    normalized["retrieval_doc_bundle"] = _build_retrieval_doc_bundle_from_payload(
        normalized, source_citation=citation
    )
    excerpt_bundle = _build_retrieval_excerpt_bundle_from_payload(normalized, source_citation=citation)
    if excerpt_bundle["basket_promotion_count"] == 0:
        excerpt_bundle["promotion_items"] = []
        excerpt_bundle["promotion_item_count"] = 0
        excerpt_bundle["accepted_model_run_links"] = []
        excerpt_bundle["accepted_model_run_link_count"] = 0
    normalized["retrieval_excerpt_bundle"] = excerpt_bundle
    normalized["retrieval_provenance"] = _build_retrieval_provenance_from_payload(
        normalized, compact_candidate_evidence=True
    )
    normalized["retrieval_basket_promotion_bundle"] = _build_retrieval_basket_promotion_bundle_from_payload(
        normalized, promotion_refusals=promotion_refusals, outer_promotion_refusals=outer_promotion_refusals,
        evidence_source=source_bundle,
    )
    _exclude_refused_promotions(excerpt_bundle, promotion_refusals)
    normalized["doc_hits"] = _normalize_list_like(normalized.get("doc_hits", []))
    normalized["excerpt_hits"] = _normalize_list_like(normalized.get("excerpt_hits", []))
    doc_citations = []
    excerpt_citations = []
    citation_bundle = normalized.get("retrieval_citation_bundle")
    if isinstance(citation_bundle, dict):
        doc_citations = _normalize_list_like(citation_bundle.get("doc_citations", []))
        excerpt_citations = _normalize_list_like(citation_bundle.get("excerpt_citations", []))
    top_basket_item_ids = _stable_fts_basket_item_ids(
        normalized["retrieval_summary"].get("top_basket_item_ids")
    )
    if not top_basket_item_ids:
        top_basket_item_ids = _stable_fts_basket_item_ids(
            normalized["retrieval_manifest"].get("top_basket_item_ids")
        )
    if not top_basket_item_ids:
        top_basket_item_ids = _top_basket_item_ids_from_doc_snapshots(
            normalized["doc_hits"],
            doc_citations,
        )
    normalized["retrieval_summary"]["top_basket_item_ids"] = top_basket_item_ids
    if _is_missing_snapshot_value(normalized["retrieval_summary"].get("primary_basket_item_id")) and excerpt_citations:
        normalized["retrieval_summary"]["primary_basket_item_id"] = (
            _primary_basket_item_id_from_excerpt_snapshots(excerpt_citations)
        )
    normalized["retrieval_manifest"]["top_basket_item_ids"] = top_basket_item_ids
    normalized["basket_promotion_items"] = _basket_promotion_items_from_snapshot(normalized)
    raw_basket_item_ids = normalized.get("basket_item_ids")
    raw_basket_item_fingerprints = normalized.get("basket_item_fingerprints")
    normalized["basket_item_ids"] = _basket_item_ids_from_snapshot(
        normalized,
        basket_promotion_items=normalized["basket_promotion_items"],
    )
    normalized["basket_item_fingerprints"] = _basket_item_fingerprints_from_snapshot(
        normalized,
        basket_promotion_items=normalized["basket_promotion_items"],
    )
    paired_basket_item_fingerprints = _paired_basket_item_fingerprints(
        raw_basket_item_ids,
        raw_basket_item_fingerprints,
    )
    clears_sparse_promotion_identity = (
        _has_sparse_excerpt_promotion_source(normalized)
        and not normalized["basket_promotion_items"]
    )
    if not clears_sparse_promotion_identity and (
        raw_basket_item_ids is not None or raw_basket_item_fingerprints is not None
    ):
        normalized["basket_item_fingerprints"] = paired_basket_item_fingerprints
    elif len(paired_basket_item_fingerprints) == len(normalized["basket_item_ids"]):
        normalized["basket_item_fingerprints"] = paired_basket_item_fingerprints
    normalized["basket_promotion_count"] = _basket_promotion_count_from_snapshot(
        normalized,
        basket_promotion_items=normalized["basket_promotion_items"],
    )
    normalized["basket_promotion_ready"] = _basket_promotion_ready_from_count(
        normalized["basket_promotion_count"]
    )
    if clears_sparse_promotion_identity and normalized["basket_promotion_count"] == 0:
        _clear_nested_basket_promotion_identity_surfaces(normalized)
    _exclude_refused_promotions(normalized, promotion_refusals)
    retrieval_summary = normalized["retrieval_summary"]
    retrieval_provenance = normalized["retrieval_provenance"]
    retrieval_citation_bundle = normalized["retrieval_citation_bundle"]
    retrieval_policy = normalized["policy"]

    result_fingerprint = _first_text_value(
        normalized.get("result_fingerprint"),
        retrieval_summary.get("result_fingerprint"),
        retrieval_provenance.get("result_fingerprint"),
        retrieval_citation_bundle.get("result_fingerprint"),
    )
    if result_fingerprint is not None:
        normalized["result_fingerprint"] = result_fingerprint

    query_fingerprint = _first_text_value(
        normalized.get("query_fingerprint"),
        retrieval_summary.get("query_fingerprint"),
        retrieval_provenance.get("query_fingerprint"),
        retrieval_citation_bundle.get("query_fingerprint"),
    )
    if query_fingerprint is not None:
        normalized["query_fingerprint"] = query_fingerprint

    retrieval_manifest = normalized["retrieval_manifest"]
    fts_match_query_fingerprint = _first_text_value(
        normalized.get("fts_match_query_fingerprint"),
        retrieval_summary.get("fts_match_query_fingerprint"),
        retrieval_provenance.get("fts_match_query_fingerprint"),
        retrieval_citation_bundle.get("fts_match_query_fingerprint"),
        retrieval_manifest.get("fts_match_query_fingerprint"),
    )
    if fts_match_query_fingerprint is not None:
        normalized["fts_match_query_fingerprint"] = fts_match_query_fingerprint

    retrieval_evidence = normalized["retrieval_evidence"]
    retrieval_evidence_fingerprint = _first_text_value(
        normalized.get("retrieval_evidence_fingerprint"),
        retrieval_evidence.get("retrieval_evidence_fingerprint"),
        retrieval_summary.get("retrieval_evidence_fingerprint"),
        retrieval_provenance.get("retrieval_evidence_fingerprint"),
    )
    if retrieval_evidence_fingerprint is not None:
        normalized["retrieval_evidence_fingerprint"] = retrieval_evidence_fingerprint

    normalized["retrieval_backend"] = _normalize_retrieval_backend(
        _first_text_value(
            normalized.get("retrieval_backend"),
            retrieval_policy.get("retrieval_backend"),
            retrieval_summary.get("retrieval_backend"),
            retrieval_provenance.get("retrieval_backend"),
            retrieval_citation_bundle.get("retrieval_backend"),
        ),
        field_name="retrieval_source_bundle",
    )
    normalized["retrieval_mode"] = _normalize_retrieval_mode(
        _first_text_value(
            normalized.get("retrieval_mode"),
            retrieval_policy.get("retrieval_mode"),
            retrieval_summary.get("retrieval_mode"),
            retrieval_provenance.get("retrieval_mode"),
            retrieval_citation_bundle.get("retrieval_mode"),
        ),
        field_name="retrieval_source_bundle",
    )

    for key in referenced_manifests:
        _compact_nested_manifest(normalized[key])
    _compact_source_bundle_citations(normalized)
    normalized["source_bundle_fingerprint"] = _stable_fingerprint(
        {key: value for key, value in normalized.items() if key != "source_bundle_fingerprint"}
    )
    return normalized


def _build_retrieval_citation_bundle_from_payload(payload: dict[str, object]) -> dict[str, object]:
    """Return the deterministic citation bundle from a downstream payload snapshot."""

    citation_bundle = payload.get("retrieval_citation_bundle")
    if isinstance(citation_bundle, dict) and citation_bundle:
        return _normalize_citation_bundle_snapshot(citation_bundle)

    query = payload.get("query", {})
    if not isinstance(query, dict):
        query = {}
    query_fingerprint = _query_fingerprint_from_query_snapshot(query)
    query_constraints = query.get("constraints", {})
    if not isinstance(query_constraints, dict):
        query_constraints = {}

    provenance = payload.get("retrieval_provenance", {})
    summary = payload.get("retrieval_summary", {})
    diagnostics = payload.get("retrieval_diagnostics", {})
    evidence = payload.get("retrieval_evidence", {})
    manifest = payload.get("retrieval_manifest", {})
    doc_bundle = payload.get("retrieval_doc_bundle", {})
    excerpt_bundle = payload.get("retrieval_excerpt_bundle", {})
    if not isinstance(provenance, dict):
        provenance = {}
    if not isinstance(summary, dict):
        summary = {}
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    if not isinstance(evidence, dict):
        evidence = {}
    if not isinstance(manifest, dict):
        manifest = {}
    if not isinstance(doc_bundle, dict):
        doc_bundle = {}
    if not isinstance(excerpt_bundle, dict):
        excerpt_bundle = {}
    verified_query_constraints = _verified_replay_run_query_constraints(payload)
    normalized_query_constraints = verified_query_constraints or _normalize_query_constraints_snapshot(
        provenance.get(
            "query_constraints",
            evidence.get("query_constraints", query_constraints),
        ),
    )

    doc_citations = _normalize_list_like(
        provenance.get(
            "doc_citations",
            evidence.get("doc_citations", doc_bundle.get("doc_citations", [])),
        )
    )
    excerpt_citations = _normalize_list_like(
        provenance.get(
            "excerpt_citations",
            evidence.get("excerpt_citations", excerpt_bundle.get("excerpt_citations", [])),
        )
    )
    active_strategy_ids, deferred_strategy_ids = _normalized_strategy_id_pair(
        lambda key: provenance.get(key, summary.get(key, evidence.get(key, diagnostics.get(key)))),
        field_name="citation_bundle",
    )
    query_intent = _replay_query_intent(payload)
    if verified_query_constraints is not None:
        query_date_range = verified_query_constraints["date_range"]
    else:
        query_date_range = query_constraints.get(
            "date_range",
            provenance.get(
                "query_date_range",
                summary.get("query_date_range", evidence.get("query_date_range", diagnostics.get("date_range"))),
            ),
        )
    query_date_range = _normalize_optional_list_like(query_date_range)
    candidate_doc_count = provenance.get(
        "candidate_doc_count",
        summary.get(
            "candidate_doc_count",
            evidence.get("candidate_doc_count", diagnostics.get("candidate_doc_count")),
        ),
    )
    candidate_resolution = provenance.get(
        "candidate_resolution",
        evidence.get(
            "candidate_resolution",
            diagnostics.get("candidate_resolution"),
        ),
    )
    if isinstance(candidate_resolution, dict):
        candidate_resolution = copy.deepcopy(candidate_resolution)
    else:
        candidate_resolution = None
    fts_shortlist_doc_ids = _normalize_list_like(
        provenance.get(
            "fts_shortlist_doc_ids",
            summary.get(
                "fts_shortlist_doc_ids",
                evidence.get("fts_shortlist_doc_ids", diagnostics.get("fts_shortlist_doc_ids", [])),
            ),
        )
    )
    candidate_fields: dict[str, object] = {"fts_shortlist_doc_ids": fts_shortlist_doc_ids}
    payload_reference = CandidateEvidenceRef.claimed_fields(payload)
    diagnostic_reference = CandidateEvidenceRef.claimed_fields(diagnostics)
    if payload_reference:
        _check_candidate_evidence_claims(diagnostic_reference, payload_reference, field_name="diagnostic")
    candidate_fields.update(payload_reference or diagnostic_reference)
    return _normalize_citation_bundle_snapshot({
        "query_fingerprint": _first_text_value(
            provenance.get("query_fingerprint"),
            summary.get("query_fingerprint"),
            evidence.get("query_fingerprint"),
            diagnostics.get("query_fingerprint"),
            query_fingerprint,
        ),
        "result_fingerprint": provenance.get(
            "result_fingerprint",
            summary.get(
                "result_fingerprint",
                evidence.get("result_fingerprint", diagnostics.get("result_fingerprint")),
            ),
        ),
        "query_scope": _replay_query_scope(payload),
        "query_intent": query_intent,
        "query_constraints": normalized_query_constraints,
        "query_date_range": query_date_range,
        "candidate_doc_count": candidate_doc_count,
        "candidate_resolution": candidate_resolution,
        **candidate_fields,
        "retrieval_backend": provenance.get(
            "retrieval_backend",
            summary.get(
                "retrieval_backend",
                evidence.get("retrieval_backend", diagnostics.get("retrieval_backend")),
            ),
        ),
        "retrieval_mode": provenance.get(
            "retrieval_mode",
            summary.get(
                "retrieval_mode",
                evidence.get("retrieval_mode", diagnostics.get("retrieval_mode")),
            ),
        ),
        "retrieval_policy": copy.deepcopy(
            provenance.get(
                "retrieval_policy",
                summary.get(
                    "retrieval_policy",
                    evidence.get("retrieval_policy", diagnostics.get("retrieval_policy", {})),
                ),
            )
        ),
        "active_strategy_ids": list(active_strategy_ids),
        "deferred_strategy_ids": list(deferred_strategy_ids),
        "citation_status": _replay_citation_status(payload),
        "retrieval_evidence_fingerprint": _first_text_value(
            evidence.get("retrieval_evidence_fingerprint"),
            provenance.get("retrieval_evidence_fingerprint"),
            summary.get("retrieval_evidence_fingerprint"),
            diagnostics.get("retrieval_evidence_fingerprint"),
        ),
        "doc_count": provenance.get("doc_count", summary.get("doc_count", evidence.get("doc_count", len(doc_citations)))),
        "excerpt_count": provenance.get(
            "excerpt_count",
            summary.get("excerpt_count", evidence.get("excerpt_count", len(excerpt_citations))),
        ),
        "doc_hits_fingerprint": provenance.get(
            "doc_hits_fingerprint",
            summary.get(
                "doc_hits_fingerprint",
                evidence.get(
                    "doc_hits_fingerprint",
                    manifest.get("doc_hits_fingerprint", diagnostics.get("doc_hits_fingerprint")),
                ),
            ),
        ),
        "excerpt_hits_fingerprint": provenance.get(
            "excerpt_hits_fingerprint",
            summary.get(
                "excerpt_hits_fingerprint",
                evidence.get(
                    "excerpt_hits_fingerprint",
                    manifest.get("excerpt_hits_fingerprint", diagnostics.get("excerpt_hits_fingerprint")),
                ),
            ),
        ),
        "doc_citations": copy.deepcopy(doc_citations),
        "excerpt_citations": copy.deepcopy(excerpt_citations),
        "basket_promotion_items": _basket_promotion_items_from_snapshot(payload),
    })


@dataclass(frozen=True)
class _OuterPromotionRefusal:
    identity: tuple[str, ...]
    reason: str
    claim_fingerprints: tuple[str, ...]


_PROMOTION_OFFER_IDENTITY_FIELDS = (
    "result_fingerprint", "query_fingerprint", "fts_match_query_fingerprint",
    "doc_id", "doc_version", "source_hash", "doc_source_record_fingerprint",
    "excerpt_id", "excerpt_fingerprint", "excerpt_lookup_fingerprint",
)


def _promotion_offer_identity(item: dict[str, object]) -> tuple[str, ...] | None:
    identity: list[str] = []
    for field in _PROMOTION_OFFER_IDENTITY_FIELDS:
        value = _first_text_value(item.get(field))
        if value is None:
            return None
        identity.append(value)
    return tuple(identity)


def _bound_excerpt_final_ranks(snapshot: dict[str, object]) -> dict[tuple[str, ...], int | None]:
    """Read final ranks from current hits that still carry their exact issued offer."""
    ranks: dict[tuple[str, ...], int | None] = {}
    for hit in _normalize_list_like(snapshot.get("excerpt_hits")):
        if not isinstance(hit, dict):
            continue
        offer = hit.get("basket_promotion_item")
        source = hit.get("doc_source_record")
        provenance = hit.get("provenance")
        if not isinstance(offer, dict) or not isinstance(source, dict) or not isinstance(provenance, dict):
            continue
        identity = _promotion_offer_identity(offer)
        hit_identity = _promotion_offer_identity({**hit, "doc_version": source.get("doc_version")})
        if identity is None or identity != hit_identity:
            continue
        claims = (
            provenance.get("hybrid_rank"),
            hit.get("hybrid_rank"),
            hit.get("rank"),
            provenance.get("rank"),
        )
        rank_claim = next((claim for claim in claims if claim is not None), None)
        if rank_claim is None:
            continue
        rank = FinalRankProvenance.read_rank(rank_claim, *claims)
        ranks[identity] = rank if ranks.get(identity, rank) == rank else None
    return ranks


def _replay_run_identity(snapshot: dict[str, object]) -> tuple[str | None, str | None, str | None]:
    return _first_text_value(snapshot.get("result_fingerprint")), *_replay_query_fingerprints(snapshot)


def _promotion_aggregate_matches_run(
    aggregate: dict[str, object], run_identity: tuple[str | None, str | None, str | None],
) -> bool:
    result, query, fts_match = _replay_run_identity(aggregate)
    expected_result, expected_query, expected_fts_match = run_identity
    return (
        all(run_identity)
        and result == expected_result
        and query == expected_query
        # Some current outer aggregates carry this digest only on their items.
        and fts_match in (None, expected_fts_match)
    )


def _promotion_query_claim_replacements(
    aggregate: dict[str, object], source: dict[str, object],
) -> dict[str, object]:
    """Return verified replacements for disputed claims on the enclosing bundle."""
    if (
        not _promotion_aggregate_matches_run(aggregate, _replay_run_identity(source))
        or _verified_replay_query_terms(source) is None
    ):
        return {}
    canonical_claims = {
        "query_scope": _replay_query_scope(source),
        "query_intent": _replay_query_intent(source),
    }
    replacements: dict[str, object] = {}
    for field, expected in canonical_claims.items():
        try:
            claim = _REPLAY_QUERY_CLAIM_NORMALIZERS[field](aggregate.get(field))
        except ValueError:
            replacements[field] = expected
            continue
        if claim is not None and claim != expected:
            replacements[field] = expected
    constraint_claim = aggregate.get("query_constraints")
    query = source.get("query")
    canonical_constraints = query.get("constraints") if isinstance(query, dict) else None
    if (
        isinstance(canonical_constraints, dict)
        and canonical_constraints
        and isinstance(constraint_claim, dict)
        and constraint_claim
    ):
        expected_constraints = _normalized_query_constraint_fields(canonical_constraints)
        normalized_claim = _normalize_query_constraints_snapshot(constraint_claim)
        if any(normalized_claim[key] != value for key, value in expected_constraints.items()):
            normalized_claim.update(expected_constraints)
            replacements["query_constraints"] = normalized_claim
        digest = _stable_fingerprint(normalized_claim)
        claimed_digest = aggregate.get("query_constraints_fingerprint")
        if "query_constraints" in replacements or (
            not _is_missing_snapshot_value(claimed_digest) and claimed_digest != digest
        ):
            replacements["query_constraints_fingerprint"] = digest
    return replacements


def _outer_promotion_refusals_from_payload(
    payload: dict[str, object], source: dict[str, object],
) -> tuple[_OuterPromotionRefusal, ...]:
    """Read disputed claims in a same-run outer cache without importing its evidence."""
    outer = payload.get("retrieval_basket_promotion_bundle")
    run_identity = _replay_run_identity(source)
    if run_identity != _replay_run_identity(payload):
        return ()
    if not isinstance(outer, dict) or not _promotion_aggregate_matches_run(outer, run_identity):
        outer = {}
    verified_query_terms = _verified_replay_query_terms(source)
    if verified_query_terms is None:
        return ()
    run_fingerprints = dict(zip(
        ("result_fingerprint", "query_fingerprint", "fts_match_query_fingerprint"), run_identity, strict=True,
    ))
    scope = _replay_query_scope(source)
    intent = _replay_query_intent(source)
    date_range = _verified_replay_run_query_date_range(source)
    constraints = _verified_replay_run_query_constraints(source)
    query_refusals: list[_OuterPromotionRefusal] = []
    match_refusals: list[_OuterPromotionRefusal] = []
    checked_citations = None
    for key in ("promotion_items", "basket_promotion_items"):
        offers = outer.get(key)
        if not isinstance(offers, list):
            continue
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            identity = _promotion_offer_identity(offer)
            if identity is None:
                continue
            provenance = offer.get("provenance")
            if not isinstance(provenance, dict):
                provenance = {}
            _, scope_reason = _replay_item_query_scope(offer, provenance, scope)
            _, intent_reason = _replay_item_query_intent(offer, provenance, intent)
            reason = scope_reason or intent_reason
            if reason is None and _promotion_query_date_range_conflict(offer, expected=date_range) is not None:
                reason = _STALE_PROMOTION_QUERY_DATE_RANGE
            if reason is None and _cached_promotion_query_constraints_conflicts(offer, constraints):
                reason = _STALE_PROMOTION_QUERY_CONSTRAINTS
            if reason:
                field = _REPLAY_QUERY_REFUSAL_FIELDS[reason]
                fingerprints = _query_claim_fingerprints(
                    offer, provenance, field, expected_date_range=date_range, expected_constraints=constraints,
                )
                query_refusals.append(_OuterPromotionRefusal(identity, reason, tuple(fingerprints)))
                continue
            reason, bind_match_refusal = _cached_fts_match_refusal(offer, verified_query_terms)
            if reason is None or not bind_match_refusal:
                continue
            if checked_citations is None:
                checked_citations = _checked_replay_excerpt_citations(source, run_fingerprints)
            # The wrapper can dispute only the exact excerpt bound to the selected run.
            excerpt_id = _bound_replay_fts_excerpt_id(offer, provenance, checked_citations, run_fingerprints)
            if excerpt_id is None or excerpt_id != offer.get("excerpt_id"):
                continue
            match_refusals.append(_OuterPromotionRefusal(identity, reason, ()))
    query_refused_identities = {refusal.identity for refusal in query_refusals}
    query_refusals.extend(refusal for refusal in match_refusals if refusal.identity not in query_refused_identities)
    raw_refusals = _bound_raw_query_refusals(payload, source)
    for excerpt_id in _bound_raw_excerpt_text_digest_refusals(payload, source):
        raw_refusals.setdefault(excerpt_id, ("stale_excerpt_text_hash", ()))
    lifecycle_candidates = _normalize_list_like(payload.get("excerpt_hits")) + [
        item
        for key in ("promotion_items", "basket_promotion_items")
        for item in _normalize_list_like(outer.get(key))
    ]
    if lifecycle_candidates:
        for excerpt_id, refusal in _bound_replay_lifecycle_refusals(
            lifecycle_candidates, _doc_source_records_by_id_from_snapshot(source), source, run_fingerprints,
        ).items():
            raw_refusals.setdefault(excerpt_id, refusal)
    selected = source.get("retrieval_basket_promotion_bundle")
    disputed_top_docs = _bound_replay_top_excerpt_conflicts(payload, source)
    if (raw_refusals or disputed_top_docs) and isinstance(selected, dict):
        refused_identities = {refusal.identity for refusal in query_refusals}
        for key in ("promotion_items", "basket_promotion_items"):
            for offer in _normalize_list_like(selected.get(key)):
                if not isinstance(offer, dict):
                    continue
                excerpt_id = _sparse_promotion_excerpt_id(offer)
                refusal = raw_refusals.get(excerpt_id) if excerpt_id is not None else None
                doc_id = _raw_optional_text(offer.get("doc_id"))
                if refusal is None and doc_id in disputed_top_docs:
                    if checked_citations is None:
                        checked_citations = _checked_replay_excerpt_citations(source, run_fingerprints)
                    if _bound_replay_fts_excerpt_id(offer, {}, checked_citations, run_fingerprints) is not None:
                        refusal = (_STALE_DOC_SOURCE_RECORD, ())
                identity = _promotion_offer_identity(offer)
                if refusal is not None and identity is not None and identity not in refused_identities:
                    query_refusals.append(_OuterPromotionRefusal(identity, *refusal))
                    refused_identities.add(identity)
    return tuple(query_refusals)


def _source_bundle_snapshot_from_payload(payload: dict[str, object]) -> dict[str, object] | None:
    source_bundle = payload.get("retrieval_source_bundle")
    if not isinstance(source_bundle, dict):
        source_bundle = payload.get("source_bundle")
    return source_bundle if isinstance(source_bundle, dict) else None


def _recorded_replay_evidence_fingerprint(source: dict[str, object]) -> str | None:
    """Read the digest claim before checking the original run evidence."""
    evidence = source.get("retrieval_evidence")
    return _raw_optional_text(evidence.get("retrieval_evidence_fingerprint")) if isinstance(evidence, dict) else None


def _cached_replay_run_link_conflicts(item: dict[str, object], evidence_fingerprint: str | None) -> bool:
    claimed = _raw_optional_text(item.get("retrieval_evidence_fingerprint"))
    return evidence_fingerprint is not None and claimed is not None and claimed != evidence_fingerprint


def _has_cached_promotion_replay_conflict(source: dict[str, object]) -> bool:
    if _bound_raw_query_refusals(source, source) or _bound_raw_excerpt_text_digest_refusals(source, source):
        return True
    if _bound_replay_top_excerpt_conflicts(source, source):
        return True
    promotion = source.get("retrieval_basket_promotion_bundle")
    date_range = _verified_replay_run_query_date_range(source)
    run_constraints = _verified_replay_run_query_constraints(source) if all(_replay_run_identity(source)) else None
    verified_query_terms = _verified_replay_query_terms(source)
    evidence_fingerprint = _recorded_replay_evidence_fingerprint(source)
    if isinstance(promotion, dict):
        lifecycle_candidates = _normalize_list_like(source.get("excerpt_hits")) + [
            item
            for key in ("promotion_items", "basket_promotion_items")
            for item in _normalize_list_like(promotion.get(key))
        ]
        run_fingerprints = dict(zip(
            ("result_fingerprint", "query_fingerprint", "fts_match_query_fingerprint"),
            _replay_run_identity(source), strict=True,
        ))
        if lifecycle_candidates and _bound_replay_lifecycle_refusals(
            lifecycle_candidates, _doc_source_records_by_id_from_snapshot(source), source, run_fingerprints,
        ):
            return True
    return isinstance(promotion, dict) and any(
        _promotion_query_date_range_conflict(offer, expected=date_range) is not None
        or _cached_promotion_query_constraints_conflicts(offer, run_constraints)
        or _cached_fts_match_refusal(offer, verified_query_terms)[1]
        or _cached_replay_run_link_conflicts(offer, evidence_fingerprint)
        for key in ("promotion_items", "basket_promotion_items")
        for offer in _normalize_list_like(promotion.get(key))
        if isinstance(offer, dict)
    )


def _build_retrieval_source_bundle_from_payload(
    payload: dict[str, object], *, promotion_refusals: set[str] | None = None
) -> dict[str, object]:
    """Return the deterministic retrieval source bundle from a downstream payload snapshot."""
    source_bundle = _source_bundle_snapshot_from_payload(payload)
    if source_bundle is not None:
        return _normalize_retrieval_source_bundle_snapshot(
            source_bundle,
            promotion_refusals=promotion_refusals,
            outer_promotion_refusals=_outer_promotion_refusals_from_payload(payload, source_bundle),
        )
    if "retrieval_backend" in payload:
        _normalize_retrieval_backend(
            payload.get("retrieval_backend"),
            field_name="retrieval_source_bundle",
        )
    if "retrieval_mode" in payload:
        _normalize_retrieval_mode(
            payload.get("retrieval_mode"),
            field_name="retrieval_source_bundle",
        )
    retrieval_doc_bundle = payload.get("retrieval_doc_bundle")
    if not isinstance(retrieval_doc_bundle, dict):
        retrieval_doc_bundle = _build_retrieval_doc_bundle_from_payload(payload)
    retrieval_excerpt_bundle = payload.get("retrieval_excerpt_bundle")
    if not isinstance(retrieval_excerpt_bundle, dict):
        retrieval_excerpt_bundle = _build_retrieval_excerpt_bundle_from_payload(payload)
    query_snapshot = _normalize_query_snapshot(payload.get("query", {}))
    policy_snapshot = _normalize_policy_snapshot(payload.get("policy", payload.get("retrieval_policy", {})))
    requires_complete_sparse_promotion = _snapshot_requests_complete_sparse_provenance(
        payload
    ) or _requires_complete_sparse_promotion_provenance(payload)
    basket_promotion_items = _basket_promotion_items_from_snapshot(
        payload,
        require_complete_sparse_provenance=requires_complete_sparse_promotion,
    )
    basket_item_ids, basket_item_fingerprints, basket_promotion_count = (
        _basket_promotion_identity_from_snapshot(payload, basket_promotion_items)
    )
    return _normalize_retrieval_source_bundle_snapshot({
        "retrieval_basket_promotion_bundle": payload.get("retrieval_basket_promotion_bundle"),
        "result_fingerprint": payload.get("result_fingerprint"),
        "query_fingerprint": payload.get("query_fingerprint"),
        "fts_match_query_fingerprint": payload.get("fts_match_query_fingerprint"),
        "query": query_snapshot,
        "policy": policy_snapshot,
        "retrieval_backend": payload.get("retrieval_backend"),
        "retrieval_mode": payload.get("retrieval_mode"),
        "citation_status": _replay_citation_status(payload),
        "retrieval_citation_bundle": copy.deepcopy(payload.get("retrieval_citation_bundle", {})),
        "retrieval_summary": copy.deepcopy(payload.get("retrieval_summary", {})),
        "retrieval_doc_bundle": copy.deepcopy(retrieval_doc_bundle),
        "retrieval_excerpt_bundle": copy.deepcopy(retrieval_excerpt_bundle),
        "doc_hits": copy.deepcopy(payload.get("doc_hits", [])),
        "excerpt_hits": copy.deepcopy(payload.get("excerpt_hits", [])),
        "retrieval_manifest": copy.deepcopy(payload.get("retrieval_manifest", {})),
        "retrieval_evidence": copy.deepcopy(payload.get("retrieval_evidence", {})),
        "retrieval_evidence_fingerprint": payload.get("retrieval_evidence_fingerprint"),
        "retrieval_provenance": copy.deepcopy(payload.get("retrieval_provenance", {})),
        "basket_promotion_items": copy.deepcopy(basket_promotion_items),
        "basket_promotion_count": basket_promotion_count,
        "basket_promotion_ready": _basket_promotion_ready_from_count(basket_promotion_count),
        "basket_item_ids": copy.deepcopy(basket_item_ids),
        "basket_item_fingerprints": copy.deepcopy(basket_item_fingerprints),
    }, promotion_refusals=promotion_refusals)


def _backfill_downstream_payload_from_context_bundle(
    payload: dict[str, object],
    context_bundle: dict[str, object],
) -> dict[str, object]:
    """Backfill a detached downstream snapshot from the surrounding context."""
    merged = copy.deepcopy(payload)
    source_bundle = context_bundle.get("retrieval_source_bundle")
    if isinstance(source_bundle, dict):
        merged = _backfill_sparse_snapshot(
            merged,
            _build_retrieval_downstream_payload_from_source_bundle(source_bundle),
        )
    context_backfill = {
        "audit_ref": context_bundle.get("audit_ref"),
        "result_fingerprint": context_bundle.get("result_fingerprint"),
        "query": context_bundle.get("query"),
        "retrieval_policy": context_bundle.get("retrieval_policy"),
        "retrieval_manifest": context_bundle.get("retrieval_manifest"),
        "retrieval_summary": context_bundle.get("retrieval_summary"),
        "citation_status": context_bundle.get("citation_status"),
        "retrieval_citation_bundle": context_bundle.get("retrieval_citation_bundle"),
        "retrieval_doc_bundle": context_bundle.get("retrieval_doc_bundle"),
        "retrieval_excerpt_bundle": context_bundle.get("retrieval_excerpt_bundle"),
        "retrieval_provenance": context_bundle.get("retrieval_provenance"),
        "retrieval_basket_promotion_bundle": context_bundle.get("retrieval_basket_promotion_bundle"),
        "retrieval_source_bundle": context_bundle.get("retrieval_source_bundle"),
        "retrieval_evidence": context_bundle.get("retrieval_evidence"),
        "basket_promotion_items": context_bundle.get("basket_promotion_items"),
        "basket_promotion_count": context_bundle.get("basket_promotion_count"),
        "basket_promotion_ready": context_bundle.get("basket_promotion_ready"),
        "basket_item_ids": context_bundle.get("basket_item_ids"),
        "basket_item_fingerprints": context_bundle.get("basket_item_fingerprints"),
        "query_fingerprint": context_bundle.get("query_fingerprint"),
        "fts_match_query_fingerprint": context_bundle.get("fts_match_query_fingerprint"),
    }
    merged = _backfill_sparse_snapshot(
        merged,
        {key: value for key, value in context_backfill.items() if value is not None},
    )
    _normalize_summary_candidate_evidence(
        merged.get("retrieval_summary"), merged.get("retrieval_citation_bundle")
    )
    return merged


def _retrieval_context_bundle_from_parts(
    *,
    basket_promotion_items: list[object],
    clear_promotion_identity: bool = False,
    **parts: object,
) -> dict[str, object]:
    """Assemble a rebuilt retrieval context bundle with the shared assembler.

    Both rebuild paths (from a downstream payload and from a source bundle)
    build their bundle through ``payload._context_bundle_from_parts``, the
    assembler the live ``RetrievalResult`` bundle uses, so all three carry the
    same keys.  The rebuild adds two things of its own: its add kwargs, which
    leave out incomplete sparse promotion records, and, when
    ``clear_promotion_identity`` is set, clearing the promotion identity
    surfaces of the bundle and its nested bundles before the fingerprint.
    """

    return _context_bundle_from_parts(
        basket_promotion_items=basket_promotion_items,
        basket_item_add_kwargs=_basket_item_add_kwargs_from_promotion_items(basket_promotion_items),
        before_fingerprint=(
            _clear_nested_basket_promotion_identity_surfaces if clear_promotion_identity else None
        ),
        **parts,
    )


def _build_retrieval_context_bundle_from_source_bundle(source_bundle: dict[str, object]) -> dict[str, object]:
    return _build_retrieval_context_bundle_from_normalized_source_bundle(
        _normalize_retrieval_source_bundle_snapshot(source_bundle),
    )


def _build_retrieval_context_bundle_from_normalized_source_bundle(
    source_bundle: dict[str, object],
) -> dict[str, object]:
    """Build context and downstream views from the same normalized source bundle."""

    requires_complete_sparse_promotion = _snapshot_requests_complete_sparse_provenance(
        source_bundle
    ) or _requires_complete_sparse_promotion_provenance(source_bundle)
    downstream_payload = _build_retrieval_downstream_payload_from_normalized_source_bundle(source_bundle)
    retrieval_citation_bundle = source_bundle["retrieval_citation_bundle"]
    retrieval_doc_bundle = downstream_payload["retrieval_doc_bundle"]
    retrieval_excerpt_bundle = downstream_payload["retrieval_excerpt_bundle"]
    retrieval_provenance = downstream_payload["retrieval_provenance"]
    basket_promotion_items = _basket_promotion_items_from_snapshot(
        source_bundle,
        require_complete_sparse_provenance=requires_complete_sparse_promotion,
        use_explicit_promotion_items=True,
    )
    basket_item_fingerprints = _basket_item_fingerprints_from_snapshot(
        source_bundle,
        basket_promotion_items=basket_promotion_items,
    )
    basket_promotion_count = _basket_promotion_count_from_snapshot(
        source_bundle,
        basket_promotion_items=basket_promotion_items,
    )
    source_promotion_bundle = source_bundle.get("retrieval_basket_promotion_bundle", {})
    if isinstance(source_promotion_bundle, dict):
        retrieval_basket_promotion_bundle = downstream_payload["retrieval_basket_promotion_bundle"]
    else:
        retrieval_basket_promotion_bundle = _build_retrieval_basket_promotion_bundle_from_payload(source_bundle)
    clears_sparse_promotion_identity = (
        _has_sparse_excerpt_promotion_source(source_bundle)
        and bool(source_bundle["basket_promotion_items"])
        and basket_promotion_count == 0
    )
    if clears_sparse_promotion_identity:
        basket_promotion_items = []
        basket_item_fingerprints = []
        if isinstance(source_promotion_bundle, dict) and source_promotion_bundle is not retrieval_basket_promotion_bundle:
            # Clearing sparse identity can change the evidence behind a reference.
            source_bundle["retrieval_basket_promotion_bundle"] = retrieval_basket_promotion_bundle
        _clear_nested_basket_promotion_identity_surfaces(source_bundle)
        _clear_nested_basket_promotion_identity_surfaces(downstream_payload)
        _clear_nested_basket_promotion_identity_surfaces(retrieval_basket_promotion_bundle)
    basket_item_ids = _basket_item_ids_from_snapshot(
        source_bundle,
        basket_promotion_items=basket_promotion_items,
    )
    basket_promotion_rejection_items = _normalize_list_like(
        retrieval_basket_promotion_bundle.get("basket_promotion_rejection_items")
    )
    basket_promotion_provenance = _basket_promotion_provenance_from_snapshot(
        downstream_payload,
        basket_promotion_bundle=retrieval_basket_promotion_bundle,
        basket_promotion_items=basket_promotion_items,
        basket_promotion_rejection_items=basket_promotion_rejection_items,
        basket_promotion_count=basket_promotion_count,
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
        source_bundle_fingerprint=source_bundle.get("source_bundle_fingerprint"),
    )
    return _retrieval_context_bundle_from_parts(
        # Source-bundle-only reconstruction keeps the top-level context auditless.
        audit_ref=None,
        result_fingerprint=source_bundle.get("result_fingerprint"),
        query_fingerprint=source_bundle.get("query_fingerprint"),
        fts_match_query_fingerprint=source_bundle.get("fts_match_query_fingerprint"),
        query=copy.deepcopy(downstream_payload.get("query", source_bundle.get("query", {}))),
        retrieval_policy=copy.deepcopy(
            downstream_payload.get("retrieval_policy", source_bundle.get("policy", {}))
        ),
        retrieval_manifest=copy.deepcopy(
            downstream_payload.get("retrieval_manifest", source_bundle.get("retrieval_manifest", {}))
        ),
        retrieval_summary=copy.deepcopy(
            downstream_payload.get("retrieval_summary", source_bundle.get("retrieval_summary", {}))
        ),
        citation_status=copy.deepcopy(
            downstream_payload.get("citation_status", source_bundle.get("citation_status", {}))
        ),
        # The builder created this payload for the context. The other context
        # surfaces take their own copies of any fields they expose from it.
        downstream_payload=downstream_payload,
        citation_bundle=copy.deepcopy(retrieval_citation_bundle),
        doc_bundle=copy.deepcopy(retrieval_doc_bundle),
        excerpt_bundle=copy.deepcopy(retrieval_excerpt_bundle),
        provenance=copy.deepcopy(retrieval_provenance),
        basket_promotion_bundle=copy.deepcopy(retrieval_basket_promotion_bundle),
        source_bundle=copy.deepcopy(source_bundle),
        evidence=copy.deepcopy(source_bundle.get("retrieval_evidence", {})),
        basket_promotion_provenance=basket_promotion_provenance,
        basket_promotion_items=basket_promotion_items,
        basket_promotion_rejection_items=basket_promotion_rejection_items,
        basket_promotion_count=basket_promotion_count,
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
        clear_promotion_identity=clears_sparse_promotion_identity,
    )


def _build_retrieval_bundle_context_from_payload(payload: dict[str, object]) -> dict[str, object]:
    """Return the shared retrieval snapshot fields from a downstream payload snapshot."""

    provenance = payload.get("retrieval_provenance", {})
    summary = payload.get("retrieval_summary", {})
    diagnostics = payload.get("retrieval_diagnostics", {})
    if not isinstance(provenance, dict):
        provenance = {}
    if not isinstance(summary, dict):
        summary = {}
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    query = payload.get("query", {})
    if not isinstance(query, dict):
        query = {}
    query_fingerprint, fts_match_query_fingerprint = _replay_query_fingerprints(payload)
    normalized_query_constraints = _replay_run_query_constraints(
        payload,
        provenance.get("query_constraints", query.get("constraints", {})),
    )
    citation_bundle = payload.get("retrieval_citation_bundle", {})
    if not isinstance(citation_bundle, dict):
        citation_bundle = _build_retrieval_citation_bundle_from_payload(payload)
    raw_evidence = payload.get("retrieval_evidence", {})
    evidence_was_provided = isinstance(raw_evidence, dict) and bool(raw_evidence)
    evidence = raw_evidence if isinstance(raw_evidence, dict) else {}
    evidence = _normalize_retrieval_evidence_snapshot(evidence)
    query_date_range = _normalize_optional_list_like(
        normalized_query_constraints.get(
            "date_range",
            provenance.get("query_date_range", summary.get("query_date_range", diagnostics.get("date_range"))),
        )
    )
    return {
        "result_fingerprint": payload.get("result_fingerprint"),
        "query_fingerprint": query_fingerprint or _query_fingerprint_from_query_snapshot(query),
        "fts_match_query_fingerprint": fts_match_query_fingerprint,
        "query_scope": _replay_query_scope(payload),
        "query_intent": _replay_query_intent(payload),
        "query_constraints": normalized_query_constraints,
        "query_constraints_fingerprint": _stable_fingerprint(normalized_query_constraints),
        "query_date_range": query_date_range,
        "retrieval_backend": payload.get("retrieval_backend", summary.get("retrieval_backend", diagnostics.get("retrieval_backend"))),
        "retrieval_mode": payload.get("retrieval_mode", summary.get("retrieval_mode", diagnostics.get("retrieval_mode"))),
        "retrieval_policy": _normalize_policy_snapshot(
            payload.get("retrieval_policy", payload.get("policy", summary.get("retrieval_policy", diagnostics.get("retrieval_policy", {}))))
        ),
        "active_strategy_ids": _normalize_active_strategy_ids(
            provenance.get(
                "active_strategy_ids",
                summary.get("active_strategy_ids", diagnostics.get("active_strategy_ids")),
            ),
            field_name="bundle_context",
        ),
        "deferred_strategy_ids": _normalize_deferred_strategy_ids(
            provenance.get(
                "deferred_strategy_ids",
                summary.get("deferred_strategy_ids", diagnostics.get("deferred_strategy_ids")),
            ),
            field_name="bundle_context",
        ),
        "citation_status": _replay_citation_status(payload),
        "retrieval_evidence_fingerprint": _first_text_value(
            evidence.get("retrieval_evidence_fingerprint") if evidence_was_provided else None,
            provenance.get("retrieval_evidence_fingerprint"),
            summary.get("retrieval_evidence_fingerprint"),
            citation_bundle.get("retrieval_evidence_fingerprint"),
            diagnostics.get("retrieval_evidence_fingerprint"),
        ),
        "retrieval_citation_bundle": copy.deepcopy(citation_bundle),
        "retrieval_manifest": copy.deepcopy(payload.get("retrieval_manifest", {})),
        "retrieval_provenance": copy.deepcopy(provenance),
        "retrieval_evidence": copy.deepcopy(evidence),
    }


def _build_retrieval_doc_bundle_from_payload(
    payload: dict[str, object],
    *,
    source_citation: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return the deterministic doc-focused bundle from a downstream payload snapshot."""

    doc_bundle = payload.get("retrieval_doc_bundle")
    if isinstance(doc_bundle, dict):
        return _normalize_doc_bundle_snapshot(
            _expand_nested_manifest(_expand_source_bundle_citation(payload, doc_bundle)),
            source_citation=source_citation,
        )
    bundle_context = _build_retrieval_bundle_context_from_payload(payload)
    provenance = bundle_context["retrieval_provenance"]
    citation_bundle = bundle_context["retrieval_citation_bundle"]
    doc_hits = _normalize_list_like(payload.get("doc_hits", []))
    doc_citations: list[object] = []
    if isinstance(provenance, dict):
        doc_citations = _normalize_list_like(provenance.get("doc_citations", []))
    if not doc_citations and isinstance(citation_bundle, dict):
        doc_citations = _normalize_list_like(citation_bundle.get("doc_citations", []))
    doc_bundle = {
        **bundle_context,
        "doc_count": len(doc_hits),
        "doc_hits": doc_hits,
        "doc_citations": doc_citations,
    }
    return _normalize_doc_bundle_snapshot(doc_bundle, source_citation=source_citation)


def _build_retrieval_excerpt_bundle_from_payload(
    payload: dict[str, object],
    *,
    require_complete_sparse_provenance: bool = False,
    source_citation: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return the deterministic excerpt-focused bundle from a downstream payload snapshot."""

    requires_complete_sparse_promotion = (
        require_complete_sparse_provenance
        or _snapshot_requests_complete_sparse_provenance(payload)
        or _requires_complete_sparse_promotion_provenance(payload)
    )
    excerpt_bundle = payload.get("retrieval_excerpt_bundle")
    if isinstance(excerpt_bundle, dict):
        return _normalize_excerpt_bundle_snapshot(
            _expand_nested_manifest(_expand_source_bundle_citation(payload, excerpt_bundle)),
            require_complete_sparse_provenance=requires_complete_sparse_promotion,
            source_citation=source_citation,
        )
    bundle_context = _build_retrieval_bundle_context_from_payload(payload)
    provenance = bundle_context["retrieval_provenance"]
    citation_bundle = bundle_context["retrieval_citation_bundle"]
    excerpt_hits = _normalize_list_like(payload.get("excerpt_hits", []))
    excerpt_citations: list[dict[str, object]] = []
    if isinstance(provenance, dict):
        excerpt_citations = _normalize_list_like(provenance.get("excerpt_citations", []))
    if not excerpt_citations and isinstance(citation_bundle, dict):
        excerpt_citations = _normalize_list_like(citation_bundle.get("excerpt_citations", []))
    basket_promotion_items = _basket_promotion_items_from_snapshot(
        payload,
        require_complete_sparse_provenance=requires_complete_sparse_promotion,
    )
    if requires_complete_sparse_promotion:
        basket_promotion_items = _without_sparse_strategy_only_promotion_markers(basket_promotion_items)
    bundle_snapshot = {
        **bundle_context,
        "doc_count": len(_normalize_list_like(payload.get("doc_hits", []))),
        "excerpt_count": len(excerpt_hits) if excerpt_hits else len(excerpt_citations),
        "excerpt_hits": excerpt_hits,
        "excerpt_citations": excerpt_citations,
        "basket_promotion_items": basket_promotion_items,
    }
    bundle_snapshot.pop(_COMPLETE_SPARSE_PROVENANCE_SNAPSHOT_KEY, None)
    normalized = _normalize_excerpt_bundle_snapshot(
        bundle_snapshot,
        require_complete_sparse_provenance=requires_complete_sparse_promotion,
        source_citation=source_citation,
    )
    return normalized


def _sparse_promotion_rejection_item_from_hit(
    hit: dict[str, object],
    *,
    provenance: dict[str, object],
    reason: str,
    source_strategy: str | None,
    bundle_context: dict[str, object],
    doc_source_mismatch_fields: list[str] | None = None,
    query_claim_fingerprints: tuple[str, ...] | None = None,
    bound_excerpt_id: str | None = None,
) -> dict[str, object]:
    fields = _PromotionHitFields(hit, provenance)
    excerpt_id = (
        bound_excerpt_id
        if _conflicting_snapshot_text_claim(hit.get("excerpt_id"), provenance.get("excerpt_id"))
        else fields.text("excerpt_id")
    )
    basket_item_id = _basket_item_id_for_excerpt(
        source_strategy=source_strategy,
        excerpt_id=excerpt_id,
    )
    expected_query_fingerprint = _first_text_value(bundle_context.get("query_fingerprint"))
    expected_fts_match_query_fingerprint = _first_text_value(
        bundle_context.get("fts_match_query_fingerprint")
    )
    expected_result_fingerprint = _first_text_value(
        bundle_context.get("result_fingerprint")
    )
    item = {
        "doc_id": fields.text("doc_id"),
        "excerpt_id": excerpt_id,
        "title_hint": fields.text("title_hint"),
        "source_strategy": source_strategy,
        "retrieval_source_strategy": source_strategy,
        "basket_item_id": basket_item_id,
        "basket_promotion_rejection_reason": reason,
        "basket_promotion_source": "fts_sparse_payload",
        "source_hash": fields.text("source_hash"),
        "doc_type": fields.text("doc_type"),
        "source_type": fields.text("source_type"),
        "doc_fingerprint": fields.text("doc_fingerprint"),
        "doc_identity_fingerprint": fields.text("doc_identity_fingerprint"),
        "doc_source_record": fields.snapshot("doc_source_record"),
        "doc_source_record_fingerprint": fields.text("doc_source_record_fingerprint"),
        "excerpt_text": fields.excerpt_text(),
        "snippet": fields.snippet(),
        "span": fields.snapshot("span"),
        "excerpt_text_hash": fields.excerpt_text_hash(include_rejected_outer_alias=True),
        "snippet_text_hash": fields.text("snippet_text_hash"),
        "excerpt_fingerprint": fields.text("excerpt_fingerprint"),
        "excerpt_lookup_fingerprint": fields.text("excerpt_lookup_fingerprint"),
        "retrieval_backend": fields.text("retrieval_backend", bundle_context["retrieval_backend"]),
        "retrieval_mode": fields.text("retrieval_mode", bundle_context["retrieval_mode"]),
        "query_fingerprint": fields.text("query_fingerprint", bundle_context.get("query_fingerprint")),
        "fts_match_query_fingerprint": fields.text("fts_match_query_fingerprint", bundle_context.get("fts_match_query_fingerprint")),
        "result_fingerprint": fields.text("result_fingerprint", bundle_context.get("result_fingerprint")),
        "rank": fields.snapshot("rank"),
        "fts_rank": fields.snapshot("fts_rank"),
        "matched_terms": fields.snapshot("matched_terms"),
        "match_count": fields.snapshot("match_count"),
        "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
    }
    if expected_query_fingerprint is not None:
        item["expected_query_fingerprint"] = expected_query_fingerprint
    if expected_fts_match_query_fingerprint is not None:
        item["expected_fts_match_query_fingerprint"] = expected_fts_match_query_fingerprint
    if expected_result_fingerprint is not None:
        item["expected_result_fingerprint"] = expected_result_fingerprint
    query_mismatch_fields = _fingerprint_mismatch_fields(
        item,
        ("query_fingerprint", "fts_match_query_fingerprint"),
    )
    if query_mismatch_fields:
        item["query_mismatch_fields"] = query_mismatch_fields
    result_mismatch_fields = _fingerprint_mismatch_fields(item, ("result_fingerprint",))
    if result_mismatch_fields:
        item["result_mismatch_fields"] = result_mismatch_fields
    if doc_source_mismatch_fields:
        item["doc_source_mismatch_fields"] = list(doc_source_mismatch_fields)
    field = _REPLAY_QUERY_REFUSAL_FIELDS.get(reason)
    if field is not None:
        item[f"{field}_claim_fingerprints"] = (
            list(query_claim_fingerprints) if query_claim_fingerprints is not None
            else _query_claim_fingerprints(hit, provenance, field)
        )
    return _fingerprint_promotion_rejection(item)


def _verified_source_query_refusals(source: dict[str, object]) -> set[str]:
    """Recover the checked query decisions from a serialized current source bundle."""
    promotion = source.get("retrieval_basket_promotion_bundle")
    if not isinstance(promotion, dict):
        return set()
    rejections = [
        item for item in _normalize_list_like(promotion.get("basket_promotion_rejection_items"))
        if isinstance(item, dict)
        and any(f"{field}_claim_fingerprints" in item for field in _REPLAY_QUERY_REFUSAL_FIELDS.values())
    ]
    fingerprint = _raw_optional_text(source.get("source_bundle_fingerprint"))
    result_fingerprint = _raw_optional_text(source.get("result_fingerprint"))
    if (
        not rejections
        or fingerprint is None
        or result_fingerprint is None
        or _verified_replay_query_terms(source) is None
    ):
        return set()
    content = {key: value for key, value in source.items() if key != "source_bundle_fingerprint"}
    try:
        if _stable_fingerprint(content) != fingerprint:
            return set()
    except (TypeError, ValueError):
        return set()
    aliases = (promotion.get("promotion_items"), promotion.get("basket_promotion_items"))
    if any(not isinstance(items, list) for items in aliases):
        return set()
    offered = {
        _sparse_promotion_excerpt_id(item)
        for items in aliases
        for item in items
        if isinstance(item, dict)
    }
    query_fingerprint, fts_query_fingerprint = _replay_query_fingerprints(source)
    query_claims = {
        "query_scope": _replay_query_scope(source),
        "query_intent": _replay_query_intent(source),
        "query_date_range": _verified_replay_run_query_date_range(source),
        "query_constraints_fingerprint": _verified_replay_run_query_constraints(source),
        "query_fingerprint": query_fingerprint,
        "result_fingerprint": result_fingerprint,
    }
    identity_fields = ("doc_id", "excerpt_id", "excerpt_fingerprint", "doc_source_record_fingerprint")
    proven_excerpts = {
        tuple(_first_text_value(hit.get(key)) for key in identity_fields)
        for hit in _sparse_promotion_provenance_candidates({"excerpt_hits": source.get("excerpt_hits")})
    }
    refused: set[str] = set()
    for item in rejections:
        excerpt_id = _first_text_value(item.get("excerpt_id"))
        reason = _first_text_value(item.get("basket_promotion_rejection_reason"))
        field = _REPLAY_QUERY_REFUSAL_FIELDS.get(reason or "")
        if field is None or (field == "query_constraints_fingerprint" and query_claims[field] is None):
            continue
        verified_reason = _query_refusal_from_fingerprints(
            item.get(f"{field}_claim_fingerprints"), query_claims[field], field,
        )
        identity = tuple(_first_text_value(item.get(key)) for key in identity_fields)
        if (
            excerpt_id is None
            or excerpt_id in offered
            or verified_reason != reason
            or None in identity
            or identity not in proven_excerpts
            or item.get("expected_query_fingerprint") != query_fingerprint
            or item.get("expected_fts_match_query_fingerprint") != fts_query_fingerprint
            or item.get("expected_result_fingerprint") != result_fingerprint
        ):
            continue
        claimed = item.get("basket_promotion_rejection_fingerprint")
        proof = {key: value for key, value in item.items() if key != "basket_promotion_rejection_fingerprint"}
        if _fingerprint_promotion_rejection(proof)["basket_promotion_rejection_fingerprint"] == claimed:
            refused.add(excerpt_id)
    return refused


def _sparse_promotion_doc_source_mismatch_fields(
    item: dict[str, object],
    doc_source_records_by_id: dict[str, dict[str, object]],
) -> list[str]:
    """Return the doc-source fields that prevent sparse basket promotion.

    An empty list means the item agrees with its document's authoritative
    source record; ``_matches_sparse_doc_source_record`` is defined as that.
    Identity fields and the doc fingerprint are required on both sides; the
    title hint is optional but must agree when either side has one; routing
    fields must hold their required values on the record and, when present,
    on the item; an item's record fingerprint is optional but must match the
    canonical record when present; every embedded record must equal the
    canonical record.
    """

    provenance = item.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {}
    doc_id = _first_text_value(item.get("doc_id"), provenance.get("doc_id"))
    if doc_id is None:
        return ["doc_id"]
    source_record = doc_source_records_by_id.get(doc_id)
    if not isinstance(source_record, dict):
        return ["doc_source_record"]
    if _doc_source_record_invalid_reason(doc_source_records_by_id, doc_id) is not None:
        return ["doc_source_record"]
    embedded_records = _sparse_doc_source_embedded_records(item, provenance)
    routing_keys = tuple(key for key, _required_value in _REQUIRED_SPARSE_DOC_SOURCE_ROUTING)

    def item_value(key: str) -> str | None:
        value = _first_text_value(item.get(key), provenance.get(key))
        if value is None:
            value = _first_text_value(*(record.get(key) for record in embedded_records))
        return value

    def required_mismatch(actual: str | None, expected: str | None) -> bool:
        return expected is None or actual is None or actual != expected

    def optional_mismatch(actual: str | None, expected: str | None) -> bool:
        if expected is None:
            return actual is not None
        return actual != expected

    mismatch_fields: list[str] = []
    for key in (*_DOC_SOURCE_IDENTITY_KEYS, "doc_fingerprint"):
        if required_mismatch(item_value(key), _first_text_value(source_record.get(key))):
            mismatch_fields.append(key)
    if optional_mismatch(item_value("title_hint"), _first_text_value(source_record.get("title_hint"))):
        mismatch_fields.append("title_hint")

    for key, required_value in _REQUIRED_SPARSE_DOC_SOURCE_ROUTING:
        expected_value = _first_text_value(source_record.get(key))
        actual_value = _first_text_value(item.get(key), provenance.get(key))
        if not _sparse_doc_source_routing_value_matches(key, expected_value, required_value):
            mismatch_fields.append(f"doc_source_record.{key}")
        elif actual_value is not None and not _sparse_doc_source_routing_value_matches(
            key,
            actual_value,
            required_value,
        ):
            mismatch_fields.append(key)

    expected_record = _promotion_doc_source_record_from_sparse_record(doc_source_records_by_id, doc_id)
    item_record_fingerprint = _first_text_value(
        item.get("doc_source_record_fingerprint"),
        provenance.get("doc_source_record_fingerprint"),
    )
    if item_record_fingerprint is not None:
        if expected_record is None:
            mismatch_fields.append("doc_source_record")
        elif item_record_fingerprint != expected_record["doc_source_record_fingerprint"]:
            mismatch_fields.append("doc_source_record_fingerprint")

    for embedded_record in embedded_records:
        if expected_record is None or embedded_record != expected_record:
            mismatch_fields.append("doc_source_record")
        record_fingerprint = _first_text_value(embedded_record.get("doc_source_record_fingerprint"))
        expected_fingerprint = _promotion_doc_source_record_fingerprint(embedded_record)
        if record_fingerprint is None or record_fingerprint != expected_fingerprint:
            mismatch_fields.append("doc_source_record.doc_source_record_fingerprint")
        top_level_record_fingerprint = _first_text_value(item.get("doc_source_record_fingerprint"))
        if (
            top_level_record_fingerprint is not None
            and top_level_record_fingerprint != expected_fingerprint
        ):
            mismatch_fields.append("doc_source_record_fingerprint")
        for key in (*_DOC_SOURCE_IDENTITY_KEYS, "doc_fingerprint", *routing_keys):
            if required_mismatch(
                _first_text_value(embedded_record.get(key)),
                _first_text_value(source_record.get(key)),
            ):
                mismatch_fields.append(f"doc_source_record.{key}")
        if optional_mismatch(
            _first_text_value(embedded_record.get("title_hint")),
            _first_text_value(source_record.get("title_hint")),
        ):
            mismatch_fields.append("doc_source_record.title_hint")

    return sorted(set(mismatch_fields))


def _sparse_promotion_doc_source_rejection_reason(
    item: dict[str, object],
    doc_source_records_by_id: dict[str, dict[str, object]],
) -> str:
    provenance = item.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {}
    doc_id = _first_text_value(item.get("doc_id"), provenance.get("doc_id"))
    doc_source_record = doc_source_records_by_id.get(doc_id or "")
    if not isinstance(doc_source_record, dict):
        return "missing_doc_source_record"
    invalid_reason = _doc_source_record_invalid_reason(doc_source_records_by_id, doc_id or "")
    if invalid_reason is not None:
        return invalid_reason
    if any(
        _first_text_value(doc_source_record.get(key)) is None
        for key, _required_value in _REQUIRED_SPARSE_DOC_SOURCE_ROUTING
    ):
        return "incomplete_doc_source_record"
    return "stale_doc_source_record"


def _build_retrieval_basket_promotion_bundle_from_payload(
    payload: dict[str, object],
    *,
    promotion_refusals: set[str] | None = None,
    outer_promotion_refusals: tuple[_OuterPromotionRefusal, ...] = (),
    evidence_source: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return deterministic FTS evidence items ready for context-basket promotion."""

    basket_bundle = payload.get("retrieval_basket_promotion_bundle")
    if isinstance(basket_bundle, dict):
        replay_intent = _replay_query_intent(payload)
        normalized_basket_bundle = copy.deepcopy(
            _expand_nested_manifest(_expand_source_bundle_citation(payload, basket_bundle))
        )
        normalized_basket_bundle.update(_promotion_query_claim_replacements(normalized_basket_bundle, payload))
        validate_sparse_promotion = _has_sparse_excerpt_promotion_source(
            payload
        ) or _has_sparse_fts_promotion_records(normalized_basket_bundle)
        refused_excerpt_ids: set[str] = set()
        if validate_sparse_promotion:
            validation_payload = (
                payload
                if _has_sparse_excerpt_promotion_source(payload)
                else normalized_basket_bundle
            )
            bundle_context = _build_retrieval_bundle_context_from_payload(validation_payload)
            replay_scope = _replay_query_scope(payload) or _replay_query_scope(normalized_basket_bundle)
            replay_intent = replay_intent or _replay_query_intent(normalized_basket_bundle)
            verified_query_terms = _verified_replay_query_terms(validation_payload)
            date_range = _verified_replay_run_query_date_range(payload) if validation_payload is payload else None
            run_constraints = (
                _verified_replay_run_query_constraints(payload)
                if validation_payload is payload and all(_replay_run_identity(payload))
                else None
            )
            doc_source_records_by_id = _doc_source_records_by_id_from_snapshot(validation_payload)
            run_identity = _replay_run_identity(validation_payload)
            bound_final_ranks = _bound_excerpt_final_ranks(validation_payload)
            run_fingerprints = dict(zip(
                ("result_fingerprint", "query_fingerprint", "fts_match_query_fingerprint"),
                run_identity,
                strict=True,
            ))
            proof_source = validation_payload if evidence_source is None else evidence_source
            disputed_top_docs = _bound_replay_top_excerpt_conflicts(validation_payload, proof_source)
            evidence_fingerprint = _recorded_replay_evidence_fingerprint(proof_source)
            checked_citations: list[object] | None = None
            rejection_items = _normalize_list_like(
                normalized_basket_bundle.get("basket_promotion_rejection_items")
            )
            rejection_fingerprints = {
                fingerprint
                for item in rejection_items
                if isinstance(item, dict)
                for fingerprint in [_first_text_value(item.get("basket_promotion_rejection_fingerprint"))]
                if fingerprint is not None
            }
            rejection_doc_id_reasons: set[tuple[str, str]] = {
                (doc_id, reason)
                for item in rejection_items
                if isinstance(item, dict)
                for doc_id in [_first_text_value(item.get("doc_id")) or ""]
                for reason in [_first_text_value(item.get("basket_promotion_rejection_reason")) or ""]
            }

            def _doc_source_rejection_reason(item: dict[str, object]) -> str | None:
                provenance = item.get("provenance")
                if not isinstance(provenance, dict):
                    provenance = {}
                doc_id = _first_text_value(item.get("doc_id"), provenance.get("doc_id"))
                doc_record = doc_source_records_by_id.get(doc_id or "")
                if not isinstance(doc_record, dict):
                    return "missing_doc_source_record"
                invalid_reason = _doc_source_record_invalid_reason(doc_source_records_by_id, doc_id or "")
                if invalid_reason is not None:
                    return invalid_reason
                for key, required_value in _REQUIRED_SPARSE_DOC_SOURCE_ROUTING:
                    routing_value = _first_text_value(doc_record.get(key))
                    if routing_value is None:
                        return "incomplete_doc_source_record"
                    if not _sparse_doc_source_routing_value_matches(key, routing_value, required_value):
                        return "stale_doc_source_record"
                return None

            def _add_rejection(
                item: dict[str, object], reason: str, *, query_claim_fingerprints: tuple[str, ...] | None = None,
            ) -> None:
                doc_id = _first_text_value(item.get("doc_id")) or ""
                doc_id_reason_key = (doc_id, reason)
                if (
                    reason == "incomplete_doc_source_record"
                    and (doc_id, "stale_doc_source_record") in rejection_doc_id_reasons
                ):
                    return
                if doc_id_reason_key in rejection_doc_id_reasons and reason not in _REPLAY_QUERY_REFUSAL_FIELDS:
                    return
                provenance = item.get("provenance")
                if not isinstance(provenance, dict):
                    provenance = {}
                doc_source_mismatch = _sparse_promotion_doc_source_mismatch_fields(
                    item, doc_source_records_by_id
                ) if reason in {
                    "missing_doc_source_record",
                    "stale_doc_source_record",
                    "incomplete_doc_source_record",
                } else None
                rejection_item = _sparse_promotion_rejection_item_from_hit(
                    item,
                    provenance=provenance,
                    reason=reason,
                    source_strategy=_first_text_value(
                        item.get("source_strategy"),
                        item.get("retrieval_source_strategy"),
                        provenance.get("source_strategy"),
                        provenance.get("retrieval_source_strategy"),
                    ),
                    bundle_context=bundle_context,
                    doc_source_mismatch_fields=doc_source_mismatch,
                    query_claim_fingerprints=query_claim_fingerprints,
                )
                rejection_fingerprint = _first_text_value(
                    rejection_item.get("basket_promotion_rejection_fingerprint")
                )
                if rejection_fingerprint not in rejection_fingerprints:
                    rejection_doc_id_reasons.add(doc_id_reason_key)
                    if rejection_fingerprint is not None:
                        rejection_fingerprints.add(rejection_fingerprint)
                    rejection_items.append(rejection_item)

            def _cached_item_fingerprint_rejection_reason(
                item: dict[str, object], field: str
            ) -> str | None:
                provenance = item.get("provenance")
                if not isinstance(provenance, dict):
                    provenance = {}
                expected = _first_text_value(bundle_context.get(field))
                actuals = (
                    _first_text_value(item.get(field)),
                    _first_text_value(provenance.get(field)),
                )
                if all(actual is None for actual in actuals):
                    return f"missing_{field}"
                for actual in actuals:
                    if actual is not None and _expected_fingerprint_problem(actual, expected):
                        return f"stale_{field}"
                return None

            def _cached_item_routing_rejection_reason(item: dict[str, object]) -> str | None:
                provenance = item.get("provenance")
                if not isinstance(provenance, dict):
                    provenance = {}
                retrieval_backend = _first_text_value(provenance.get("retrieval_backend"))
                if (
                    retrieval_backend is not None
                    and retrieval_backend.casefold() not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_BACKENDS
                ):
                    return "non_fts_backend"
                retrieval_mode = _first_text_value(provenance.get("retrieval_mode"))
                if (
                    retrieval_mode is not None
                    and retrieval_mode.casefold() not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES
                ):
                    return "non_fts_backend"
                return None

            def _verified_cached_document_refusal(
                item: dict[str, object], item_provenance: dict[str, object], doc_id: str,
            ) -> str:
                nonlocal checked_citations
                match_reason, bind_match_refusal = _cached_fts_match_refusal(item, verified_query_terms)
                lifecycle_reason = _replay_lifecycle_rejection_reason(
                    item, item_provenance, doc_source_records_by_id, doc_id,
                )
                if not bind_match_refusal and lifecycle_reason is None:
                    return _STALE_DOC_SOURCE_RECORD
                if _promotion_doc_source_record_from_sparse_record(doc_source_records_by_id, doc_id) is None:
                    return _STALE_DOC_SOURCE_RECORD
                if checked_citations is None:
                    checked_citations = _checked_replay_excerpt_citations(proof_source, run_fingerprints)
                excerpt_id = _bound_replay_fts_excerpt_id(
                    item, item_provenance, checked_citations, run_fingerprints,
                )
                if excerpt_id is None:
                    return _STALE_DOC_SOURCE_RECORD
                refused_excerpt_ids.add(excerpt_id)
                return _promotion_evidence_rejection_reason(
                    match_refusal=match_reason if bind_match_refusal else None,
                    document=_VerifiedPromotionDocumentRefusals(lifecycle_reason, _STALE_DOC_SOURCE_RECORD),
                ) or _STALE_DOC_SOURCE_RECORD

            def normalize_existing_items(items: list[object]) -> list[dict[str, object]]:
                nonlocal checked_citations
                normalized_items: list[dict[str, object]] = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    item_provenance = item.get("provenance")
                    if not isinstance(item_provenance, dict):
                        item_provenance = {}
                    doc_id = _first_text_value(item.get("doc_id"), item_provenance.get("doc_id"))
                    doc_record = doc_source_records_by_id.get(doc_id or "")
                    if not isinstance(doc_record, dict):
                        doc_record = {}
                    lifecycle_status = _first_text_value(
                        item.get("lifecycle_status"),
                        item_provenance.get("lifecycle_status"),
                        doc_record.get("lifecycle_status"),
                    )
                    if lifecycle_status is not None and lifecycle_status.casefold() in _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES:
                        _add_rejection(item, "deleted_sparse_source_record")
                        continue
                    routing_reason = _cached_item_routing_rejection_reason(item)
                    if routing_reason is not None:
                        _add_rejection(item, routing_reason)
                        continue
                    _normalize_basket_promotion_item_strategy_labels(item)
                    if _is_sparse_fts_promotion_record(item) and _normalize_optional_text(item.get("doc_fingerprint")) is None:
                        # Try to recover identity from an embedded doc_source_record.
                        # If none is present, synthesize one from doc_source_records_by_id
                        # so basket items can inherit provenance from their paired promotion item.
                        # An incoming embedded record that carries the invalid-record
                        # marker key is not used; nothing here writes that key any more.
                        _embedded = item.get("doc_source_record")
                        if not isinstance(_embedded, dict) or _embedded.get("__invalid_doc_source_record"):
                            _doc_id = _first_text_value(item.get("doc_id"))
                            if _doc_id:
                                _canonical = _promotion_doc_source_record_from_sparse_record(
                                    doc_source_records_by_id, _doc_id
                                )
                                if _canonical is not None:
                                    item["doc_source_record"] = _canonical
                                    item["doc_source_record_fingerprint"] = _canonical[
                                        "doc_source_record_fingerprint"
                                    ]
                                    _embedded = _canonical
                        if isinstance(_embedded, dict) and not _embedded.get("__invalid_doc_source_record"):
                            for _key in (
                                *(key for key in _DOC_SOURCE_RECORD_REQUIRED_KEYS if key != "doc_id"),
                                "title_hint",
                            ):
                                if _normalize_optional_text(item.get(_key)) is None:
                                    _val = _first_text_value(_embedded.get(_key))
                                    if _val is not None:
                                        item[_key] = _val
                        if _normalize_optional_text(item.get("doc_fingerprint")) is None:
                            # Recovery failed; reject with the doc source reason when
                            # there is one.
                            _ds_reason = None
                            if not _matches_sparse_doc_source_record(item, doc_source_records_by_id):
                                _ds_reason = _doc_source_rejection_reason(item)
                            _add_rejection(
                                item, _ds_reason or "incomplete_sparse_promotion_provenance"
                            )
                            continue
                    item_provenance = item.get("provenance")
                    if not isinstance(item_provenance, dict):
                        item_provenance = {}
                    if _first_text_value(
                        item.get("doc_source_record_fingerprint"),
                        item_provenance.get("doc_source_record_fingerprint"),
                    ) is None:
                        _add_rejection(
                            item,
                            _doc_source_rejection_reason(item) or "incomplete_doc_source_record",
                        )
                        continue
                    if not _matches_sparse_doc_source_record(item, doc_source_records_by_id):
                        if (
                            doc_id in doc_source_records_by_id.doc_ids_with_type_conflicts
                            and _promotion_aggregate_matches_run(item, run_identity)
                            and (excerpt_id := _sparse_promotion_excerpt_id(item)) is not None
                        ):
                            refused_excerpt_ids.add(excerpt_id)
                        doc_source_reason = (
                            _doc_source_rejection_reason(item)
                            or _sparse_promotion_doc_source_rejection_reason(
                                item,
                                doc_source_records_by_id,
                            )
                        )
                        if doc_source_reason == _STALE_DOC_SOURCE_RECORD and doc_id is not None:
                            doc_source_reason = _verified_cached_document_refusal(item, item_provenance, doc_id)
                        _add_rejection(
                            item, doc_source_reason or "incomplete_sparse_promotion_provenance"
                        )
                        continue
                    query_reason = _cached_item_fingerprint_rejection_reason(
                        item, "query_fingerprint"
                    ) or _cached_item_fingerprint_rejection_reason(
                        item, "fts_match_query_fingerprint"
                    )
                    if query_reason is not None:
                        _add_rejection(item, query_reason)
                        continue
                    result_reason = _cached_item_fingerprint_rejection_reason(
                        item, "result_fingerprint"
                    )
                    if result_reason is not None:
                        _add_rejection(item, result_reason)
                        continue
                    match_reason, bind_match_refusal = _cached_fts_match_refusal(item, verified_query_terms)
                    if match_reason is not None:
                        if bind_match_refusal and all(run_identity):
                            # Only a citation-bound claim can refuse the other copies of an offer.
                            if checked_citations is None:
                                checked_citations = _checked_replay_excerpt_citations(
                                    proof_source, run_fingerprints,
                                )
                            excerpt_id = _bound_replay_fts_excerpt_id(
                                item, item_provenance, checked_citations, run_fingerprints,
                            )
                            if excerpt_id is not None:
                                refused_excerpt_ids.add(excerpt_id)
                        _add_rejection(item, match_reason)
                        continue
                    lifecycle_reason = _replay_lifecycle_rejection_reason(
                        item, item_provenance, doc_source_records_by_id, doc_id,
                    )
                    if lifecycle_reason is not None:
                        if checked_citations is None:
                            checked_citations = _checked_replay_excerpt_citations(proof_source, run_fingerprints)
                        excerpt_id = _bound_replay_fts_excerpt_id(
                            item, item_provenance, checked_citations, run_fingerprints,
                        )
                        if excerpt_id is not None:
                            refused_excerpt_ids.add(excerpt_id)
                        _add_rejection(item, lifecycle_reason)
                        continue
                    if doc_id in disputed_top_docs:
                        if checked_citations is None:
                            checked_citations = _checked_replay_excerpt_citations(proof_source, run_fingerprints)
                        excerpt_id = _bound_replay_fts_excerpt_id(
                            item, item_provenance, checked_citations, run_fingerprints,
                        )
                        if excerpt_id is not None:
                            refused_excerpt_ids.add(excerpt_id)
                            _add_rejection(item, _STALE_DOC_SOURCE_RECORD)
                            continue
                    enriched_item = _with_sparse_promotion_provenance_from_payload(
                        item,
                        validation_payload,
                        bundle_context,
                    )
                    if enriched_item and _flat_promotion_record_is_complete(enriched_item):
                        offer_identity = _promotion_offer_identity(enriched_item)
                        if offer_identity is not None and offer_identity in bound_final_ranks:
                            rank = FinalRankProvenance.read_rank(
                                enriched_item.get("rank"),
                                item.get("hybrid_rank"),
                                item_provenance.get("rank"),
                                item_provenance.get("hybrid_rank"),
                            )
                            if rank is None or rank != bound_final_ranks[offer_identity]:
                                excerpt_id = _sparse_promotion_excerpt_id(enriched_item)
                                if excerpt_id is not None:
                                    refused_excerpt_ids.add(excerpt_id)
                                _add_rejection(item, "invalid_rank")
                                continue
                        item_scope, scope_reason = _replay_item_query_scope(item, item_provenance, replay_scope)
                        item_intent, intent_reason = _replay_item_query_intent(item, item_provenance, replay_intent)
                        query_reason = scope_reason or intent_reason
                        query_claims = (
                            _query_claim_fingerprints(
                                item, item_provenance, "query_date_range", expected_date_range=date_range,
                            )
                            if query_reason is None else []
                        )
                        if query_claims:
                            query_reason = _STALE_PROMOTION_QUERY_DATE_RANGE
                        if query_reason is None and run_constraints is not None:
                            query_claims = _query_claim_fingerprints(
                                item, item_provenance, "query_constraints_fingerprint",
                                expected_constraints=run_constraints,
                            )
                            if query_claims:
                                query_reason = _STALE_PROMOTION_QUERY_CONSTRAINTS
                        if query_reason is not None:
                            excerpt_id = _sparse_promotion_excerpt_id(enriched_item)
                            if excerpt_id is not None:
                                refused_excerpt_ids.add(excerpt_id)
                            _add_rejection(item, query_reason, query_claim_fingerprints=tuple(query_claims) or None)
                            continue
                        if _cached_replay_run_link_conflicts(item, evidence_fingerprint) and all(run_identity):
                            # Bind the refusal before excluding other copies of the offer.
                            if checked_citations is None:
                                checked_citations = _checked_replay_excerpt_citations(proof_source, run_fingerprints)
                            excerpt_id = _bound_replay_fts_excerpt_id(
                                item, item_provenance, checked_citations, run_fingerprints,
                            )
                            if excerpt_id is not None and excerpt_id == item.get("excerpt_id"):
                                refused_excerpt_ids.add(excerpt_id)
                                _add_rejection(item, "stale_retrieval_evidence_fingerprint")
                                continue
                        if item_scope is not None:
                            enriched_item["query_scope"] = item_scope
                        if item_intent is not None:
                            enriched_item["query_intent"] = item_intent
                        item_constraints = enriched_item.get("query_constraints")
                        if run_constraints is not None and isinstance(item_constraints, dict):
                            # Restore omitted fields before normalization inserts defaults.
                            inherited = {
                                key: run_constraints[key]
                                for key in ("max_results", "doc_types", "require_citations", "prefer_exact_matches")
                                if item_constraints.get(key) is None
                            }
                            section_hint = item_constraints.get("section_hint")
                            if run_constraints["section_hint"] is not None and (
                                section_hint is None or (type(section_hint) is str and not section_hint.strip())
                            ):
                                inherited["section_hint"] = run_constraints["section_hint"]
                            if inherited:
                                restored = _normalize_query_constraints_snapshot({**item_constraints, **inherited})
                                enriched_item["query_constraints"] = restored
                                enriched_item["query_constraints_fingerprint"] = _stable_fingerprint(restored)
                                item_fingerprint = _basket_item_fingerprint(enriched_item)
                                enriched_item["basket_item_fingerprint"] = item_fingerprint
                                enriched_item["basket_item_fingerprints"] = [item_fingerprint]
                        normalized_items.append(enriched_item)
                        continue
                    # Every item that is not kept is reported, so an item never
                    # leaves both the promotion list and the rejection list.
                    _add_rejection(
                        item,
                        _sparse_promotion_item_identity_rejection_reason(item)
                        or "incomplete_sparse_promotion_provenance",
                    )
                return normalized_items

            alias_items = {
                key: normalize_existing_items(_normalize_list_like(normalized_basket_bundle.get(key)))
                for key in ("promotion_items", "basket_promotion_items")
            }
            raw_refusals = _bound_raw_query_refusals(payload, proof_source)
            for excerpt_id in _bound_raw_excerpt_text_digest_refusals(payload, proof_source):
                raw_refusals.setdefault(excerpt_id, ("stale_excerpt_text_hash", ()))
            for excerpt_id, refusal in _bound_replay_lifecycle_refusals(
                _normalize_list_like(payload.get("excerpt_hits")),
                doc_source_records_by_id,
                proof_source,
                run_fingerprints,
            ).items():
                raw_refusals.setdefault(excerpt_id, refusal)
            if raw_refusals:
                for items in alias_items.values():
                    for item in items:
                        excerpt_id = _sparse_promotion_excerpt_id(item)
                        if excerpt_id is not None and excerpt_id in raw_refusals:
                            reason, fingerprints = raw_refusals[excerpt_id]
                            refused_excerpt_ids.add(excerpt_id)
                            _add_rejection(item, reason, query_claim_fingerprints=fingerprints)
            if outer_promotion_refusals:
                selected_offers = {
                    _promotion_offer_identity(item): item
                    for items in alias_items.values()
                    for item in items
                }
                for refusal in outer_promotion_refusals:
                    selected_offer = selected_offers.get(refusal.identity)
                    if selected_offer is None:
                        continue
                    excerpt_id = _sparse_promotion_excerpt_id(selected_offer)
                    if excerpt_id is None:
                        continue
                    refused_excerpt_ids.add(excerpt_id)
                    _add_rejection(
                        selected_offer, refusal.reason, query_claim_fingerprints=refusal.claim_fingerprints,
                    )
            for key, items in alias_items.items():
                normalized_basket_bundle[key] = [
                    item for item in items if _sparse_promotion_excerpt_id(item) not in refused_excerpt_ids
                ]
            normalized_basket_bundle["basket_promotion_rejection_items"] = rejection_items
            if (
                not normalized_basket_bundle["promotion_items"]
                and not normalized_basket_bundle["basket_promotion_items"]
            ):
                _clear_basket_promotion_identity_surfaces(normalized_basket_bundle)
        if promotion_refusals is not None:
            promotion_refusals.update(refused_excerpt_ids)
        # An excluded offer cannot reappear through an unchecked nested copy.
        return _normalize_basket_promotion_bundle_snapshot(
            normalized_basket_bundle, use_checked_promotion_aliases=bool(refused_excerpt_ids)
        )
    bundle_context = _build_retrieval_bundle_context_from_payload(payload)
    verified_query_terms = _verified_replay_query_terms(payload)
    verified_citation_status = _linked_replay_citation_status(payload)
    if verified_citation_status is not None:
        bundle_context["citation_status"] = verified_citation_status
    promotion_items: list[dict[str, object]] = []
    basket_promotion_rejection_items: list[dict[str, object]] = []
    doc_rank_by_id = _doc_rank_by_id_from_snapshot(payload)
    doc_source_records_by_id = _doc_source_records_by_id_from_snapshot(payload)
    disputed_hit_ids: dict[int, str] = {}
    verified_document_refusals: dict[str, _VerifiedPromotionDocumentRefusals] = {}
    raw_refusals = _raw_hit_promotion_refusals(
        payload, doc_source_records_by_id, evidence_source=evidence_source, disputed_hit_ids=disputed_hit_ids,
        verified_document_refusals=verified_document_refusals,
    )
    fts_rank_by_excerpt_id = _fts_rank_by_excerpt_id_from_snapshot(payload)
    retrieval_policy = bundle_context["retrieval_policy"]
    query_scope = _normalize_query_scope(bundle_context["query_scope"])
    query_intent = _normalize_optional_text(bundle_context["query_intent"])
    for index, hit in enumerate(_normalize_list_like(payload.get("excerpt_hits", []))):
        if not isinstance(hit, dict):
            continue
        excerpt_id = hit.get("excerpt_id")
        if excerpt_id is None:
            continue
        provenance = hit.get("provenance", {})
        if not isinstance(provenance, dict):
            provenance = {}
        fields = _PromotionHitFields(hit, provenance)
        source_strategy = _explicit_fts_source_strategy_from_values(
            hit.get("source_strategy"),
            hit.get("retrieval_source_strategy"),
            provenance.get("source_strategy"),
            provenance.get("retrieval_source_strategy"),
            context="sparse promotion item",
        )
        if source_strategy is None:
            source_strategy = _fts_source_strategy_from_sparse_hit_envelope(
                hit=hit,
                provenance=provenance,
                retrieval_backend=bundle_context["retrieval_backend"],
                retrieval_mode=bundle_context["retrieval_mode"],
                retrieval_policy=retrieval_policy,
            )
            if source_strategy is None:
                basket_promotion_rejection_items.append(
                    _sparse_promotion_rejection_item_from_hit(
                        hit,
                        provenance=provenance,
                        reason="non_fts_source_strategy",
                        source_strategy=None,
                        bundle_context=bundle_context,
                    )
                )
                continue
        doc_id = fields.text("doc_id")
        source_hash = fields.text("source_hash")
        excerpt_lookup_fingerprint = fields.text("excerpt_lookup_fingerprint")
        excerpt_text_hash = fields.excerpt_text_hash()
        span = fields.snapshot("span")
        id_conflict = _conflicting_snapshot_text_claim(excerpt_id, provenance.get("excerpt_id"))
        candidate = _SparsePromotionCandidate.from_hit(
            fields,
            source_strategy=source_strategy,
            context=bundle_context,
        )
        bound_excerpt_id = disputed_hit_ids.get(index)
        refusal_id = bound_excerpt_id if id_conflict else _first_text_value(excerpt_id, provenance.get("excerpt_id"))
        raw_refusal = raw_refusals.get(refusal_id or "")
        document_refusals = verified_document_refusals.get(refusal_id or "")
        if raw_refusal is None or raw_refusal[0] != _promotion_evidence_rejection_reason(document=document_refusals):
            document_refusals = None
        provenance_rejection_reason = (
            "stale_excerpt_id"
            if id_conflict
            else candidate.rejection_reason(
                require_hit_evidence=True,
                query_terms=verified_query_terms,
                verified_document_refusals=document_refusals,
            )
        )
        hit_scope, scope_reason = _replay_item_query_scope(hit, provenance, query_scope)
        hit_intent, intent_reason = _replay_item_query_intent(hit, provenance, query_intent)
        provenance_rejection_reason = provenance_rejection_reason or scope_reason or intent_reason
        query_claim_fingerprints = None
        if id_conflict:
            provenance_rejection_reason, query_claim_fingerprints = raw_refusal or ("stale_excerpt_id", ())
        elif raw_refusal is not None and (
            provenance_rejection_reason is None
            or raw_refusal[0] == provenance_rejection_reason
            or (
                raw_refusal[0] == "stale_excerpt_text_hash"
                and provenance_rejection_reason == "incomplete_sparse_promotion_provenance"
            )
            or (
                raw_refusal[0] == _STALE_DOC_SOURCE_RECORD
                and provenance_rejection_reason == "stale_snippet_text_hash"
            )
        ):
            provenance_rejection_reason, query_claim_fingerprints = raw_refusal
        if provenance_rejection_reason is not None:
            doc_source_mismatch = (
                _sparse_promotion_doc_source_mismatch_fields(hit, doc_source_records_by_id)
                if provenance_rejection_reason == _STALE_DOC_SOURCE_RECORD else None
            )
            basket_promotion_rejection_items.append(
                _sparse_promotion_rejection_item_from_hit(
                    hit,
                    provenance=provenance,
                    reason=provenance_rejection_reason,
                    source_strategy=source_strategy,
                    bundle_context=bundle_context,
                    query_claim_fingerprints=query_claim_fingerprints,
                    bound_excerpt_id=bound_excerpt_id,
                    doc_source_mismatch_fields=doc_source_mismatch,
                )
            )
            continue
        doc_source_check = {
            "doc_id": doc_id,
            "source_hash": source_hash,
            "doc_identity_fingerprint": fields.text("doc_identity_fingerprint"),
            "doc_fingerprint": fields.text("doc_fingerprint"),
            "doc_source_record_fingerprint": fields.text("doc_source_record_fingerprint"),
            "doc_type": fields.text("doc_type"),
            "source_type": fields.text("source_type"),
            "title_hint": fields.text("title_hint"),
        }
        if not _matches_sparse_doc_source_record(doc_source_check, doc_source_records_by_id):
            basket_promotion_rejection_items.append(
                _sparse_promotion_rejection_item_from_hit(
                    hit,
                    provenance=provenance,
                    reason=_sparse_promotion_doc_source_rejection_reason(
                        doc_source_check,
                        doc_source_records_by_id,
                    ),
                    source_strategy=source_strategy,
                    bundle_context=bundle_context,
                    doc_source_mismatch_fields=_sparse_promotion_doc_source_mismatch_fields(
                        hit,
                        doc_source_records_by_id,
                    ),
                )
            )
            continue
        doc_source_record = _promotion_doc_source_record_from_sparse_record(
            doc_source_records_by_id, doc_id or ""
        )
        if doc_source_record is None:
            basket_promotion_rejection_items.append(
                _sparse_promotion_rejection_item_from_hit(
                    hit,
                    provenance=provenance,
                    reason="missing_doc_source_record",
                    source_strategy=source_strategy,
                    bundle_context=bundle_context,
                )
            )
            continue
        doc_source_record_fingerprint = doc_source_record["doc_source_record_fingerprint"]
        # Use the id the provenance check above validated (the first non-blank text
        # of the hit's and its provenance's excerpt_id, stripped), not the raw value,
        # which may be padded or not text at all.
        excerpt_id = fields.text("excerpt_id")
        basket_item_id = _basket_item_id_for_excerpt(
            source_strategy=source_strategy,
            excerpt_id=excerpt_id,
        )
        # Use the validated, stripped claims when projecting the general offer.
        promotion_item = _build_basket_promotion_offer(
            basket_item_id=basket_item_id,
            doc_id=doc_id,
            doc_type=doc_source_check["doc_type"],
            source_type=doc_source_check["source_type"],
            title_hint=fields.text("title_hint"),
            source_hash=source_hash,
            doc_fingerprint=doc_source_check["doc_fingerprint"],
            doc_identity_fingerprint=doc_source_check["doc_identity_fingerprint"],
            doc_source_record=doc_source_record,
            doc_source_record_fingerprint=doc_source_record_fingerprint,
            excerpt_id=excerpt_id,
            excerpt_text=fields.excerpt_text(),
            snippet=fields.snippet(),
            snippet_text_hash=fields.text("snippet_text_hash"),
            excerpt_fingerprint=fields.text("excerpt_fingerprint"),
            excerpt_lookup_fingerprint=excerpt_lookup_fingerprint,
            excerpt_text_hash=excerpt_text_hash,
            span=span,
            route_evidence={
                "score": hit.get("score"),
                "doc_rank": fields.present("doc_rank", doc_rank_by_id.get(doc_id or "")),
                "rank": candidate.rank,
                "fts_rank": fields.snapshot("fts_rank", fts_rank_by_excerpt_id.get(excerpt_id or "")),
                "source_strategy": source_strategy,
                "retrieval_source_strategy": source_strategy,
                "result_fingerprint": fields.text("result_fingerprint", bundle_context["result_fingerprint"]),
                "query_fingerprint": fields.text("query_fingerprint", bundle_context["query_fingerprint"]),
                "fts_match_query_fingerprint": fields.text("fts_match_query_fingerprint", bundle_context.get("fts_match_query_fingerprint")),
                "query_scope": hit_scope,
                "query_intent": hit_intent,
                "query_constraints": copy.deepcopy(
                    fields.present("query_constraints", bundle_context["query_constraints"])
                ),
                "query_constraints_fingerprint": fields.present("query_constraints_fingerprint", bundle_context["query_constraints_fingerprint"]),
                "query_date_range": copy.deepcopy(
                    fields.present("query_date_range", bundle_context["query_date_range"])
                ),
                "citation_status": _normalize_citation_status_snapshot(
                    verified_citation_status
                    if verified_citation_status is not None
                    else fields.snapshot("citation_status", bundle_context["citation_status"])
                ),
                "retrieval_evidence_fingerprint": fields.present("retrieval_evidence_fingerprint", bundle_context["retrieval_evidence_fingerprint"]),
                "retrieval_backend": fields.text("retrieval_backend", bundle_context["retrieval_backend"]),
                "retrieval_mode": fields.text("retrieval_mode", bundle_context["retrieval_mode"]),
                "matched_terms": fields.snapshot("matched_terms"),
                "match_count": fields.snapshot("match_count"),
                "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
            },
            general_replay=True,
        )
        promotion_items.append(promotion_item)
    bundle_snapshot = {
        **bundle_context,
        "promotion_target": "context_basket",
        "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
        "promotion_item_count": len(promotion_items),
        "promotion_items": promotion_items,
        "basket_promotion_rejection_items": basket_promotion_rejection_items,
    }
    if not promotion_items:
        bundle_snapshot["basket_promotion_items"] = []
        bundle_snapshot["basket_item_ids"] = []
        bundle_snapshot["basket_item_fingerprints"] = []
        bundle_snapshot["basket_promotion_count"] = 0
        bundle_snapshot["basket_promotion_ready"] = False
    normalized_bundle = _normalize_basket_promotion_bundle_snapshot(bundle_snapshot)
    if promotion_items:
        basket_promotion_items = _basket_promotion_items_from_snapshot(payload)
        if basket_promotion_items:
            normalized_bundle["basket_promotion_items"] = copy.deepcopy(basket_promotion_items)
            normalized_bundle["basket_item_ids"] = [
                item.get("basket_item_id", item.get("item_id"))
                for item in basket_promotion_items
                if isinstance(item, dict)
            ]
            normalized_bundle["basket_item_fingerprints"] = [
                item["basket_item_fingerprint"]
                for item in basket_promotion_items
                if isinstance(item, dict) and item.get("basket_item_fingerprint") is not None
            ]
            normalized_bundle["basket_promotion_count"] = len(basket_promotion_items)
            normalized_bundle["basket_promotion_ready"] = _basket_promotion_ready_from_count(
                len(basket_promotion_items)
            )
    if raw_refusals:
        refused_excerpt_ids = set(raw_refusals)
        if promotion_refusals is not None:
            promotion_refusals.update(refused_excerpt_ids)
        _exclude_refused_promotions(normalized_bundle, refused_excerpt_ids)
    if not promotion_items and _has_sparse_excerpt_promotion_source(payload):
        _clear_basket_promotion_identity_surfaces(normalized_bundle)
    return normalized_bundle


def _build_retrieval_context_bundle_from_payload(payload: dict[str, object]) -> dict[str, object]:
    """Return the deterministic retrieval context bundle from a downstream payload snapshot."""

    requires_complete_sparse_promotion = _snapshot_requests_complete_sparse_provenance(
        payload
    ) or _requires_complete_sparse_promotion_provenance(payload)
    basket_promotion_items = _basket_promotion_items_from_snapshot(
        payload,
        require_complete_sparse_provenance=requires_complete_sparse_promotion,
    )
    if requires_complete_sparse_promotion:
        basket_promotion_items = _without_sparse_strategy_only_promotion_markers(basket_promotion_items)
    basket_item_ids, basket_item_fingerprints, basket_promotion_count = (
        _basket_promotion_identity_from_snapshot(payload, basket_promotion_items)
    )
    clears_sparse_promotion_identity = (
        _has_sparse_excerpt_promotion_source(payload) and basket_promotion_count == 0
    )
    if clears_sparse_promotion_identity:
        basket_promotion_items = []
        basket_item_ids = []
        basket_item_fingerprints = []
    normalized_payload = copy.deepcopy(payload)
    citation_status = _linked_replay_citation_status(payload, payload.get("citation_status"))
    if citation_status is not None:
        normalized_payload["citation_status"] = citation_status
    selected_source = _source_bundle_snapshot_from_payload(normalized_payload)
    promotion_bundle = normalized_payload.get("retrieval_basket_promotion_bundle")
    if isinstance(promotion_bundle, dict):
        promotion_bundle = _expand_nested_manifest(promotion_bundle)
        if selected_source is not None and _replay_run_identity(selected_source) == _replay_run_identity(payload):
            promotion_bundle.update(_promotion_query_claim_replacements(promotion_bundle, selected_source))
        normalized_payload["retrieval_basket_promotion_bundle"] = promotion_bundle
    retrieval_summary = normalized_payload.get("retrieval_summary")
    if isinstance(retrieval_summary, dict):
        normalized_payload["retrieval_summary"] = _normalize_retrieval_summary_snapshot(retrieval_summary)
    _store_basket_promotion_fields(
        normalized_payload,
        basket_promotion_items=basket_promotion_items,
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
        basket_promotion_count=basket_promotion_count,
    )
    if clears_sparse_promotion_identity:
        _clear_basket_promotion_identity_surfaces(normalized_payload)
    normalized_payload["canonical_demo_path_steps"] = list(RETRIEVAL_DEMO_PATH_STEPS)
    promotion_refusals: set[str] = set()
    source_bundle = _build_retrieval_source_bundle_from_payload(
        normalized_payload, promotion_refusals=promotion_refusals
    )
    rebuilt_payload = _build_retrieval_downstream_payload_from_normalized_source_bundle(source_bundle)
    if selected_source is not None:
        selected_aggregate = selected_source.get("retrieval_basket_promotion_bundle")
        if isinstance(selected_aggregate, dict) and _promotion_query_claim_replacements(
            selected_aggregate, selected_source,
        ):
            key = (
                "retrieval_source_bundle"
                if normalized_payload.get("retrieval_source_bundle") is selected_source
                else "source_bundle"
            )
            normalized_payload[key] = rebuilt_payload["retrieval_source_bundle"]
            normalized_payload["source_bundle_fingerprint"] = source_bundle["source_bundle_fingerprint"]
    normalized_payload = _backfill_sparse_snapshot(normalized_payload, rebuilt_payload)
    if requires_complete_sparse_promotion and not basket_promotion_items:
        excerpt_hits = _normalize_list_like(normalized_payload.get("excerpt_hits", []))
        if not excerpt_hits:
            excerpt_bundle = normalized_payload.get("retrieval_excerpt_bundle")
            if isinstance(excerpt_bundle, dict):
                excerpt_hits = _normalize_list_like(excerpt_bundle.get("excerpt_hits", []))
        if excerpt_hits:
            basket_promotion_items = _basket_promotion_items_from_excerpt_hits(
                normalized_payload,
                excerpt_hits,
            )
            basket_item_ids = _basket_item_ids_from_items(basket_promotion_items)
            basket_item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
            basket_promotion_count = len(basket_promotion_items)
            _store_basket_promotion_fields(
                normalized_payload,
                basket_promotion_items=basket_promotion_items,
                basket_item_ids=basket_item_ids,
                basket_item_fingerprints=basket_item_fingerprints,
                basket_promotion_count=basket_promotion_count,
            )
            if basket_promotion_count:
                clears_sparse_promotion_identity = False
    if clears_sparse_promotion_identity:
        _clear_nested_basket_promotion_identity_surfaces(normalized_payload)
        _clear_nested_basket_promotion_identity_surfaces(source_bundle)
    retrieval_basket_promotion_bundle = normalized_payload.get("retrieval_basket_promotion_bundle", {})
    if promotion_refusals:
        retrieval_basket_promotion_bundle = _expand_nested_manifest(
            _expand_source_bundle_citation(source_bundle, source_bundle["retrieval_basket_promotion_bundle"])
        )
        normalized_payload["retrieval_basket_promotion_bundle"] = retrieval_basket_promotion_bundle
        _exclude_refused_promotions(normalized_payload, promotion_refusals)
        basket_promotion_items = normalized_payload["basket_promotion_items"]
        basket_item_ids = normalized_payload["basket_item_ids"]
        basket_item_fingerprints = normalized_payload["basket_item_fingerprints"]
        basket_promotion_count = normalized_payload["basket_promotion_count"]
    elif not isinstance(retrieval_basket_promotion_bundle, dict):
        retrieval_basket_promotion_bundle = _build_retrieval_basket_promotion_bundle_from_payload(normalized_payload)
    if clears_sparse_promotion_identity:
        _clear_nested_basket_promotion_identity_surfaces(retrieval_basket_promotion_bundle)
    basket_promotion_rejection_items = _normalize_list_like(
        retrieval_basket_promotion_bundle.get("basket_promotion_rejection_items")
    )
    basket_promotion_provenance = _basket_promotion_provenance_from_snapshot(
        normalized_payload,
        basket_promotion_bundle=retrieval_basket_promotion_bundle,
        basket_promotion_items=basket_promotion_items,
        basket_promotion_rejection_items=basket_promotion_rejection_items,
        basket_promotion_count=basket_promotion_count,
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
        source_bundle_fingerprint=(
            source_bundle["source_bundle_fingerprint"]
            if promotion_refusals
            else normalized_payload.get("source_bundle_fingerprint")
        ),
    )
    citation_bundle = _build_retrieval_citation_bundle_from_payload(normalized_payload)
    _normalize_summary_candidate_evidence(normalized_payload.get("retrieval_summary"), citation_bundle)
    # The excerpt builder detaches its own projection.
    excerpt_bundle = _build_retrieval_excerpt_bundle_from_payload(
        normalized_payload,
        require_complete_sparse_provenance=requires_complete_sparse_promotion,
    )
    _exclude_refused_promotions(excerpt_bundle, promotion_refusals)
    if promotion_refusals:
        normalized_payload["retrieval_source_bundle"] = copy.deepcopy(source_bundle)
        normalized_payload["source_bundle_fingerprint"] = source_bundle["source_bundle_fingerprint"]
        normalized_payload["retrieval_excerpt_bundle"] = copy.deepcopy(excerpt_bundle)
        normalized_payload["basket_promotion_provenance"] = copy.deepcopy(basket_promotion_provenance)
    return _retrieval_context_bundle_from_parts(
        audit_ref=normalized_payload.get("audit_ref"),
        result_fingerprint=normalized_payload.get("result_fingerprint"),
        query_fingerprint=normalized_payload.get("query_fingerprint"),
        fts_match_query_fingerprint=normalized_payload.get("fts_match_query_fingerprint"),
        query=copy.deepcopy(normalized_payload.get("query", {})),
        retrieval_policy=copy.deepcopy(normalized_payload.get("retrieval_policy", {})),
        retrieval_manifest=copy.deepcopy(normalized_payload.get("retrieval_manifest", {})),
        retrieval_summary=copy.deepcopy(normalized_payload.get("retrieval_summary", {})),
        citation_status=copy.deepcopy(normalized_payload.get("citation_status", {})),
        downstream_payload=normalized_payload,
        citation_bundle=citation_bundle,
        doc_bundle=_build_retrieval_doc_bundle_from_payload(normalized_payload),
        excerpt_bundle=excerpt_bundle,
        provenance=_build_retrieval_provenance_from_payload(normalized_payload),
        basket_promotion_bundle=copy.deepcopy(retrieval_basket_promotion_bundle),
        source_bundle=source_bundle,
        evidence=copy.deepcopy(normalized_payload.get("retrieval_evidence", {})),
        basket_promotion_provenance=basket_promotion_provenance,
        basket_promotion_items=basket_promotion_items,
        basket_promotion_rejection_items=basket_promotion_rejection_items,
        basket_promotion_count=basket_promotion_count,
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
        clear_promotion_identity=clears_sparse_promotion_identity,
    )


def _raw_fts_shortlist_count(normalized: dict[str, object]) -> int:
    """The stored shortlist count, or the number of stored shortlist ids when it is not a count."""

    count = normalized.get("raw_fts_shortlist_count")
    if _is_count(count):
        return count
    return len(_normalize_list_like(normalized.get("raw_fts_shortlist_doc_ids")))


# Source-level evidence keys that belong under ``retrieval_diagnostics`` in the
# rebuilt downstream payload.
_DIAGNOSTICS_ONLY_SOURCE_BUNDLE_KEYS = (
    "warnings",
    "retrieval_resolution",
    "fts_only_request_prefix",
    "vector_strategy_status",
    "fallback_reason",
    "strategy_run_summary",
    "lifecycle_filter",
    "lifecycle_filter_fingerprint",
    "lifecycle_excluded_doc_count",
    "lifecycle_excluded_doc_ids",
    "lifecycle_suppression",
    "lifecycle_suppression_fingerprint",
    "lifecycle_suppressed_hit_count",
    "lifecycle_suppressed_hit_doc_ids",
    "vector_candidate_filter",
    "vector_candidate_filter_fingerprint",
    "raw_fts_shortlist_doc_ids",
    "raw_fts_shortlist_count",
)

# Keys of a source bundle that a rebuilt downstream payload does not carry at its
# top level (``source_bundle_fingerprint`` is handled separately).
_SOURCE_BUNDLE_ONLY_PAYLOAD_KEYS = (
    "query_fingerprint",
    "retrieval_evidence_fingerprint",
    "candidate_evidence_schema_version",
    "candidate_resolution_fingerprint",
    "query_constraints",
    "query_constraints_fingerprint",
    "basket_item_add_kwargs",
    "basket_promotion_item_fingerprints",
    "basket_promotion_rejection_fingerprints",
)


def _build_retrieval_diagnostics_from_source_bundle(source_bundle: dict[str, object]) -> dict[str, object]:
    """Return a best-effort diagnostics snapshot from a source bundle snapshot."""

    return _build_retrieval_diagnostics_from_normalized_source_bundle(
        _normalize_retrieval_source_bundle_snapshot(source_bundle)
    )


def _candidate_diagnostics_from_source_bundle(
    source: dict[str, object],
    citation: dict[str, object],
    evidence: dict[str, object],
) -> dict[str, object]:
    verified_fields = _verified_citation_candidate_fields(citation)
    if verified_fields is not None:
        _check_candidate_evidence_claims(source, verified_fields, field_name="source bundle")
        _check_candidate_evidence_claims(evidence, verified_fields, field_name="retrieval evidence")
        return {key: copy.deepcopy(value) for key, value in verified_fields.items()}

    # Sparse callers can supply the original unversioned diagnostic view.
    candidate = evidence.get("candidate_resolution", citation.get("candidate_resolution"))
    candidate = candidate if isinstance(candidate, dict) else None
    candidate_doc_ids = evidence.get("candidate_doc_ids", candidate.get("candidate_doc_ids") if candidate else [])
    shortlist = _normalize_list_like(citation.get("fts_shortlist_doc_ids", []))
    return {
        "candidate_doc_count": citation.get("candidate_doc_count"),
        "candidate_doc_ids": _normalize_list_like(candidate_doc_ids),
        "candidate_resolution": copy.deepcopy(candidate),
        "fts_shortlist_count": len(shortlist),
        "fts_shortlist_doc_ids": shortlist,
        "lifecycle_filter": copy.deepcopy(source.get("lifecycle_filter")),
        "lifecycle_filter_fingerprint": source.get("lifecycle_filter_fingerprint"),
        "lifecycle_excluded_doc_count": source.get("lifecycle_excluded_doc_count"),
        "lifecycle_excluded_doc_ids": list(source.get("lifecycle_excluded_doc_ids") or []),
    }


def _build_retrieval_diagnostics_from_normalized_source_bundle(
    normalized: dict[str, object],
) -> dict[str, object]:
    """Return the diagnostics snapshot from a bundle the source-bundle normaliser returned.

    The caller has already normalised the bundle, so it is not normalised again.  A
    second pass is not a no-op in general: a bundle with nothing to promote gains the
    cleared promotion keys on its excerpt bundle, which changes the source-bundle
    fingerprint.  This builder reads neither of those, so skipping the pass leaves the
    diagnostics unchanged.  It does not mutate ``normalized``.
    """

    citation_bundle = normalized.get("retrieval_citation_bundle", {})
    if not isinstance(citation_bundle, dict):
        citation_bundle = _build_retrieval_citation_bundle_from_payload(normalized)

    query = normalized.get("query", {})
    if not isinstance(query, dict):
        query = {}
    query_fingerprint = _query_fingerprint_from_query_snapshot(query)
    query_constraints = query.get("constraints", {})
    if not isinstance(query_constraints, dict):
        query_constraints = {}

    retrieval_policy = _normalize_policy_snapshot(
        normalized.get("policy", normalized.get("retrieval_policy", {}))
    )
    active_strategy_ids, deferred_strategy_ids = _normalized_strategy_id_pair(
        lambda key: citation_bundle.get(key, retrieval_policy.get(key)),
        field_name="retrieval_diagnostics",
    )
    query_scope = citation_bundle.get("query_scope", query.get("scope"))
    query_intent = citation_bundle.get("query_intent", query.get("intent"))
    query_date_range = _normalize_optional_list_like(
        citation_bundle.get("query_date_range", query_constraints.get("date_range"))
    )
    retrieval_evidence = normalized.get("retrieval_evidence", {})
    if not isinstance(retrieval_evidence, dict):
        retrieval_evidence = {}
    retrieval_evidence = _normalize_retrieval_evidence_snapshot(retrieval_evidence)
    max_results_int = _normalize_query_max_results(
        query_constraints.get("max_results", citation_bundle.get("doc_count", 10))
    )
    fts_shortlist_limit = _fts_shortlist_limit(max_results_int)
    fts_candidate_scan_limit = _fts_candidate_scan_limit(fts_shortlist_limit, date_range=query_date_range)
    candidate_fields = _candidate_diagnostics_from_source_bundle(normalized, citation_bundle, retrieval_evidence)
    strategy_run_summary = normalized.get("strategy_run_summary")
    strategies_used = completed_strategy_ids(active_strategy_ids, strategy_run_summary)
    caches_used = _normalize_bool_map(citation_bundle.get("caches_used", normalized.get("caches_used", {})))
    if not caches_used:
        caches_used = {strategy_id: False for strategy_id in active_strategy_ids}
    fts_shortlist_query_fingerprint = _first_text_value(
        normalized.get("fts_shortlist_query_fingerprint"),
        citation_bundle.get("fts_shortlist_query_fingerprint"),
        retrieval_evidence.get("fts_shortlist_query_fingerprint"),
    )
    retrieval_summary = normalized.get("retrieval_summary", {})
    if not isinstance(retrieval_summary, dict):
        retrieval_summary = {}
    retrieval_manifest = normalized.get("retrieval_manifest", {})
    if not isinstance(retrieval_manifest, dict):
        retrieval_manifest = {}
    fts_match_query_fingerprint = _first_text_value(
        normalized.get("fts_match_query_fingerprint"),
        citation_bundle.get("fts_match_query_fingerprint"),
        retrieval_evidence.get("fts_match_query_fingerprint"),
        retrieval_summary.get("fts_match_query_fingerprint"),
        retrieval_manifest.get("fts_match_query_fingerprint"),
    )

    diagnostics = {
        "retrieval_policy": copy.deepcopy(retrieval_policy),
        "retrieval_backend": _normalize_retrieval_backend(
            citation_bundle.get(
                "retrieval_backend",
                normalized.get("retrieval_backend"),
            ),
            field_name="retrieval_diagnostics",
        ),
        "retrieval_mode": _normalize_retrieval_mode(
            citation_bundle.get(
                "retrieval_mode",
                normalized.get("retrieval_mode"),
            ),
            field_name="retrieval_diagnostics",
        ),
        "active_strategy_ids": active_strategy_ids,
        "deferred_strategy_ids": deferred_strategy_ids,
        "query_fingerprint": _first_text_value(
            citation_bundle.get("query_fingerprint"),
            normalized.get("query_fingerprint"),
            query_fingerprint,
        ),
        "fts_match_query_fingerprint": fts_match_query_fingerprint,
        "query_scope": query_scope,
        "query_intent": query_intent,
        "doc_scope_id": query_scope.split(":", 1)[1] if isinstance(query_scope, str) and query_scope.startswith("doc:") else None,
        "date_range": query_date_range,
        "query_constraints": copy.deepcopy(query_constraints),
        "fts_shortlist_limit": fts_shortlist_limit,
        "fts_candidate_scan_limit": fts_candidate_scan_limit,
        **candidate_fields,
        "strategies_used": strategies_used,
        "elapsed_ms_by_strategy": {strategy_id: 0 for strategy_id in active_strategy_ids},
        "caches_used": caches_used,
        "elapsed_ms_total": 0,
        "doc_hits_count": citation_bundle.get("doc_count", len(_normalize_list_like(normalized.get("doc_hits", [])))),
        "excerpt_hits_count": citation_bundle.get("excerpt_count", len(_normalize_list_like(normalized.get("excerpt_hits", [])))),
        "doc_hits_fingerprint": citation_bundle.get("doc_hits_fingerprint"),
        "excerpt_hits_fingerprint": citation_bundle.get("excerpt_hits_fingerprint"),
        "citation_status": _normalize_citation_status_snapshot(
            citation_bundle.get("citation_status", normalized.get("citation_status", {}))
        ),
        "retrieval_manifest": copy.deepcopy(normalized.get("retrieval_manifest", {})),
        "retrieval_evidence": copy.deepcopy(retrieval_evidence),
        "retrieval_evidence_fingerprint": retrieval_evidence.get("retrieval_evidence_fingerprint"),
        "result_fingerprint": citation_bundle.get(
            "result_fingerprint",
            normalized.get("result_fingerprint"),
        ),
        "warnings": copy.deepcopy(normalized.get("warnings", [])),
        "retrieval_resolution": normalized.get("retrieval_resolution"),
        "fts_only_request_prefix": normalized.get("fts_only_request_prefix"),
        "vector_strategy_status": normalized.get("vector_strategy_status"),
        "fallback_reason": normalized.get("fallback_reason"),
        "strategy_run_summary": copy.deepcopy(strategy_run_summary),
        "lifecycle_suppression": copy.deepcopy(normalized.get("lifecycle_suppression")),
        "lifecycle_suppression_fingerprint": normalized.get("lifecycle_suppression_fingerprint"),
        "lifecycle_suppressed_hit_count": normalized.get("lifecycle_suppressed_hit_count"),
        "lifecycle_suppressed_hit_doc_ids": list(normalized.get("lifecycle_suppressed_hit_doc_ids") or []),
        "vector_candidate_filter": copy.deepcopy(normalized.get("vector_candidate_filter")),
        "vector_candidate_filter_fingerprint": normalized.get("vector_candidate_filter_fingerprint"),
        "raw_fts_shortlist_doc_ids": list(normalized.get("raw_fts_shortlist_doc_ids") or []),
        "raw_fts_shortlist_count": _raw_fts_shortlist_count(normalized),
    }
    retrieval_manifest_fingerprint = normalized.get("retrieval_manifest_fingerprint")
    if retrieval_manifest_fingerprint is not None:
        diagnostics["retrieval_manifest_fingerprint"] = retrieval_manifest_fingerprint
    if fts_shortlist_query_fingerprint is not None:
        diagnostics["fts_shortlist_query_fingerprint"] = fts_shortlist_query_fingerprint
    return diagnostics


def _build_retrieval_provenance_from_payload(
    payload: dict[str, object],
    *,
    compact_candidate_evidence: bool = False,
) -> dict[str, object]:
    """Return the deterministic retrieval provenance snapshot from a downstream payload snapshot."""

    provenance = payload.get("retrieval_provenance")
    if isinstance(provenance, dict):
        normalized = copy.deepcopy(provenance)
    else:
        normalized = {}
    summary = payload.get("retrieval_summary", {})
    diagnostics = payload.get("retrieval_diagnostics", {})
    evidence = payload.get("retrieval_evidence", {})
    if not isinstance(summary, dict):
        summary = {}
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    if not isinstance(evidence, dict):
        evidence = {}
    evidence = _normalize_retrieval_evidence_snapshot(evidence)
    query = payload.get("query", {})
    if not isinstance(query, dict):
        query = {}
    query_fingerprint = _query_fingerprint_from_query_snapshot(query)
    query_constraints = query.get("constraints", {})
    if not isinstance(query_constraints, dict):
        query_constraints = {}
    citation_bundle = payload.get("retrieval_citation_bundle", {})
    if not isinstance(citation_bundle, dict):
        citation_bundle = {}
    verified_query_constraints = _verified_replay_run_query_constraints(payload)
    normalized_query_constraints = verified_query_constraints or _normalize_query_constraints_snapshot(
        normalized.get(
            "query_constraints",
            citation_bundle.get("query_constraints", query_constraints),
        ),
    )
    normalized["query_constraints"] = normalized_query_constraints
    if _is_missing_snapshot_value(normalized.get("query_fingerprint")):
        normalized["query_fingerprint"] = _first_text_value(
            summary.get("query_fingerprint"),
            diagnostics.get("query_fingerprint"),
            query_fingerprint,
        )
    if _normalize_query_scope(normalized.get("query_scope")) is None:
        normalized["query_scope"] = _replay_query_scope(payload)
    if _is_missing_snapshot_value(normalized.get("query_intent")):
        normalized["query_intent"] = summary.get("query_intent", diagnostics.get("query_intent", query.get("intent")))
    if verified_query_constraints is not None:
        normalized["query_date_range"] = copy.deepcopy(verified_query_constraints["date_range"])
    elif _is_missing_snapshot_value(normalized.get("query_date_range")):
        normalized["query_date_range"] = _normalize_optional_list_like(
            summary.get(
                "query_date_range",
                diagnostics.get("date_range", normalized_query_constraints.get("date_range")),
            )
        )
    else:
        normalized["query_date_range"] = _normalize_optional_list_like(normalized.get("query_date_range"))
    if _is_missing_snapshot_value(normalized.get("result_fingerprint")):
        normalized["result_fingerprint"] = summary.get("result_fingerprint", diagnostics.get("result_fingerprint"))
    if _is_missing_snapshot_value(normalized.get("retrieval_backend")):
        normalized["retrieval_backend"] = summary.get("retrieval_backend", diagnostics.get("retrieval_backend"))
    if _is_missing_snapshot_value(normalized.get("retrieval_mode")):
        normalized["retrieval_mode"] = summary.get("retrieval_mode", diagnostics.get("retrieval_mode"))
    if "retrieval_policy" not in normalized:
        normalized["retrieval_policy"] = _normalize_policy_snapshot(
            summary.get("retrieval_policy", diagnostics.get("retrieval_policy", {}))
        )
    else:
        normalized["retrieval_policy"] = _normalize_policy_snapshot(normalized["retrieval_policy"])
    policy = normalized["retrieval_policy"]
    if not isinstance(policy, dict):
        policy = {}
    explicit_retrieval_mode = _first_text_value(normalized.get("retrieval_mode"))
    policy_retrieval_mode = _first_text_value(policy.get("retrieval_mode"))
    if (
        explicit_retrieval_mode is not None
        and policy_retrieval_mode is not None
        and explicit_retrieval_mode != policy_retrieval_mode
    ):
        raise ValueError("retrieval_provenance retrieval_mode must match its retrieval_policy retrieval_mode")
    normalized["retrieval_backend"] = _normalize_retrieval_backend(
        _first_text_value(normalized.get("retrieval_backend"), policy.get("retrieval_backend")),
        field_name="retrieval_provenance",
    )
    normalized["retrieval_mode"] = _normalize_retrieval_mode(
        _first_text_value(normalized.get("retrieval_mode"), policy.get("retrieval_mode")),
        field_name="retrieval_provenance",
    )
    normalized["active_strategy_ids"], normalized["deferred_strategy_ids"] = _normalized_strategy_id_pair(
        lambda key: normalized[key] if key in normalized else summary.get(key, diagnostics.get(key)),
        field_name="retrieval_provenance",
    )
    if "strategy_run_summary" not in normalized:
        normalized["strategy_run_summary"] = copy.deepcopy(diagnostics.get("strategy_run_summary"))
    if _is_missing_snapshot_value(normalized.get("candidate_doc_count")):
        normalized.pop("candidate_doc_count", None)
    projected = _project_provenance_candidate_evidence(
        normalized, citation_bundle, compact=compact_candidate_evidence
    )
    if not projected:
        if "candidate_doc_count" not in normalized:
            normalized["candidate_doc_count"] = diagnostics.get("candidate_doc_count")
        normalized["fts_shortlist_doc_ids"] = _normalize_list_like(
            normalized.get("fts_shortlist_doc_ids", diagnostics.get("fts_shortlist_doc_ids", []))
        )
    if "primary_doc_id" not in normalized:
        normalized["primary_doc_id"] = summary.get("primary_doc_id")
    if "primary_doc_fingerprint" not in normalized:
        normalized["primary_doc_fingerprint"] = summary.get("primary_doc_fingerprint")
    if "primary_doc_identity_fingerprint" not in normalized:
        normalized["primary_doc_identity_fingerprint"] = summary.get("primary_doc_identity_fingerprint")
    if "primary_excerpt_id" not in normalized:
        normalized["primary_excerpt_id"] = summary.get("primary_excerpt_id")
    if "primary_basket_item_id" not in normalized:
        normalized["primary_basket_item_id"] = _normalize_fts_basket_item_id(
            summary.get("primary_basket_item_id")
        )
    else:
        normalized["primary_basket_item_id"] = _normalize_fts_basket_item_id(
            normalized["primary_basket_item_id"]
        )
    if "top_basket_item_ids" not in normalized:
        normalized["top_basket_item_ids"] = _stable_fts_basket_item_ids(
            summary.get("top_basket_item_ids")
        )
    else:
        normalized["top_basket_item_ids"] = _stable_fts_basket_item_ids(
            normalized["top_basket_item_ids"]
        )
    if "primary_excerpt_fingerprint" not in normalized:
        normalized["primary_excerpt_fingerprint"] = summary.get("primary_excerpt_fingerprint")
    if "primary_excerpt_lookup_fingerprint" not in normalized:
        normalized["primary_excerpt_lookup_fingerprint"] = summary.get(
            "primary_excerpt_lookup_fingerprint"
        )
    if "primary_excerpt_text_hash" not in normalized:
        normalized["primary_excerpt_text_hash"] = summary.get("primary_excerpt_text_hash")
    if _is_missing_snapshot_value(normalized.get("doc_hits_fingerprint")):
        normalized["doc_hits_fingerprint"] = summary.get(
            "doc_hits_fingerprint",
            diagnostics.get("doc_hits_fingerprint"),
        )
    if _is_missing_snapshot_value(normalized.get("excerpt_hits_fingerprint")):
        normalized["excerpt_hits_fingerprint"] = summary.get(
            "excerpt_hits_fingerprint",
            diagnostics.get("excerpt_hits_fingerprint"),
        )
    if "citation_status" not in normalized:
        normalized["citation_status"] = _normalize_citation_status_snapshot(summary.get("citation_status", {}))
    if "retrieval_evidence_fingerprint" not in normalized:
        normalized["retrieval_evidence_fingerprint"] = (
            evidence.get("retrieval_evidence_fingerprint")
            or summary.get("retrieval_evidence_fingerprint")
            or diagnostics.get("retrieval_evidence_fingerprint")
        )
    if "doc_count" not in normalized:
        normalized["doc_count"] = summary.get("doc_count")
    if "excerpt_count" not in normalized:
        normalized["excerpt_count"] = summary.get("excerpt_count")
    citation_bundle = payload.get("retrieval_citation_bundle", {})
    if not isinstance(citation_bundle, dict):
        citation_bundle = {}
    doc_citations = citation_bundle.get("doc_citations", [])
    if not isinstance(doc_citations, list):
        doc_citations = []
    excerpt_citations = citation_bundle.get("excerpt_citations", [])
    if not isinstance(excerpt_citations, list):
        excerpt_citations = []
    if "doc_citations" not in normalized:
        normalized["doc_citations"] = copy.deepcopy(doc_citations)
    if not normalized["top_basket_item_ids"]:
        normalized["top_basket_item_ids"] = _top_basket_item_ids_from_doc_snapshots(
            normalized.get("doc_citations", []),
            payload.get("doc_hits", []),
        )
    if "excerpt_citations" not in normalized:
        normalized["excerpt_citations"] = copy.deepcopy(excerpt_citations)
    else:
        normalized["excerpt_citations"] = _normalize_list_like(normalized["excerpt_citations"])
    if _is_missing_snapshot_value(normalized.get("primary_doc_id")) and doc_citations:
        first_doc_citation = doc_citations[0]
        if isinstance(first_doc_citation, dict):
            normalized["primary_doc_id"] = first_doc_citation.get("doc_id")
            if _is_missing_snapshot_value(normalized.get("primary_doc_fingerprint")):
                normalized["primary_doc_fingerprint"] = first_doc_citation.get("doc_fingerprint")
            if _is_missing_snapshot_value(normalized.get("primary_doc_identity_fingerprint")):
                normalized["primary_doc_identity_fingerprint"] = first_doc_citation.get("doc_identity_fingerprint")
    if excerpt_citations:
        first_excerpt_citation = excerpt_citations[0]
        if isinstance(first_excerpt_citation, dict):
            if _is_missing_snapshot_value(normalized.get("primary_excerpt_id")):
                normalized["primary_excerpt_id"] = first_excerpt_citation.get("excerpt_id")
            if _is_missing_snapshot_value(normalized.get("primary_basket_item_id")):
                normalized["primary_basket_item_id"] = _primary_basket_item_id_from_excerpt_snapshots(
                    excerpt_citations
                )
            if _is_missing_snapshot_value(normalized.get("primary_excerpt_fingerprint")):
                normalized["primary_excerpt_fingerprint"] = first_excerpt_citation.get("excerpt_fingerprint")
            if _is_missing_snapshot_value(normalized.get("primary_excerpt_lookup_fingerprint")):
                normalized["primary_excerpt_lookup_fingerprint"] = first_excerpt_citation.get(
                    "excerpt_lookup_fingerprint"
                )
            if _is_missing_snapshot_value(normalized.get("primary_excerpt_text_hash")):
                normalized["primary_excerpt_text_hash"] = first_excerpt_citation.get("excerpt_text_hash")
    return normalized


def build_retrieval_provenance_from_result(result: object) -> dict[str, object]:
    """Return the deterministic retrieval provenance snapshot for a result."""

    provenance_source = getattr(result, "retrieval_provenance_bundle", None)
    if callable(provenance_source):
        return copy.deepcopy(provenance_source())
    payload = build_retrieval_downstream_payload_from_result(result)
    return _build_retrieval_provenance_from_payload(payload)


def build_retrieval_downstream_payload_from_result(result: object) -> dict[str, object]:
    """Return a snapshot-safe copy of a retrieval result payload.

    No product code calls this builder or the other
    ``build_retrieval_*_from_result`` builders: they are exported through the
    retrieval facade and exercised by tests.  The live path builds its payload
    and bundles on ``RetrievalResult`` itself.

    ``result`` is any object with one of these zero-argument methods, tried in
    this order: ``as_downstream_payload``, ``as_dict``,
    ``retrieval_context_bundle`` (a context bundle carrying a downstream
    payload or a source bundle), ``retrieval_source_bundle`` or
    ``source_bundle``, and ``to_downstream_payload``.  The other
    ``build_retrieval_*_from_result`` builders first try their own bundle
    method (``retrieval_provenance_bundle``, ``citation_bundle``,
    ``retrieval_doc_bundle``, ``retrieval_excerpt_bundle``) and then fall back
    to the same shapes.
    """
    payload_source = getattr(result, "as_downstream_payload", None)
    if callable(payload_source):
        return copy.deepcopy(payload_source())
    payload_source = getattr(result, "as_dict", None)
    if callable(payload_source):
        return copy.deepcopy(payload_source())
    context_bundle_source = getattr(result, "retrieval_context_bundle", None)
    if callable(context_bundle_source):
        context_bundle = context_bundle_source()
        if isinstance(context_bundle, dict):
            downstream_payload = context_bundle.get("retrieval_downstream_payload")
            if isinstance(downstream_payload, dict):
                return _backfill_downstream_payload_from_context_bundle(
                    downstream_payload,
                    context_bundle,
                )
            source_bundle = context_bundle.get("retrieval_source_bundle")
            if isinstance(source_bundle, dict):
                return _build_retrieval_downstream_payload_from_source_bundle(source_bundle)
    source_bundle = _build_retrieval_source_bundle_from_result_source(result)
    if source_bundle is not None:
        return _build_retrieval_downstream_payload_from_normalized_source_bundle(source_bundle)
    if not hasattr(result, "to_downstream_payload"):
        raise AttributeError(
            "result must expose a downstream payload, context bundle, or source bundle"
        )
    return copy.deepcopy(result.to_downstream_payload())


def _build_retrieval_downstream_payload_from_source_bundle(
    source_bundle: dict[str, object],
) -> dict[str, object]:
    return _build_retrieval_downstream_payload_from_normalized_source_bundle(
        _normalize_retrieval_source_bundle_snapshot(source_bundle),
    )


def _build_retrieval_downstream_payload_from_normalized_source_bundle(
    normalized: dict[str, object],
) -> dict[str, object]:
    payload = copy.deepcopy(normalized)
    _expand_source_bundle_citations(payload)
    policy_snapshot = _normalize_policy_snapshot(payload.get("policy", payload.get("retrieval_policy", {})))
    source_bundle_fingerprint = payload.pop("source_bundle_fingerprint", None)
    for key in (
        "retrieval_diagnostics",
        "retrieval_source_bundle",
        *_SOURCE_BUNDLE_ONLY_PAYLOAD_KEYS,
        *_DIAGNOSTICS_ONLY_SOURCE_BUNDLE_KEYS,
    ):
        payload.pop(key, None)
    payload["policy"] = copy.deepcopy(policy_snapshot)
    payload["retrieval_policy"] = copy.deepcopy(policy_snapshot)
    payload["audit_ref"] = payload.get("audit_ref")
    payload["retrieval_diagnostics"] = _build_retrieval_diagnostics_from_normalized_source_bundle(normalized)
    _project_provenance_candidate_evidence(payload["retrieval_provenance"], payload["retrieval_citation_bundle"])
    for key in _SOURCE_NESTED_BUNDLES:
        payload[key] = _expand_nested_manifest(payload[key])
    for key in ("retrieval_doc_bundle", "retrieval_excerpt_bundle"):
        _project_nested_bundle_candidate_evidence(payload[key])
    if source_bundle_fingerprint is not None:
        payload["source_bundle_fingerprint"] = source_bundle_fingerprint
    payload["retrieval_source_bundle"] = copy.deepcopy(normalized)
    basket_promotion_items = _normalize_list_like(payload.get("basket_promotion_items", []))
    basket_item_ids = _basket_item_ids_from_snapshot(payload, basket_promotion_items=basket_promotion_items)
    basket_item_fingerprints = _basket_item_fingerprints_from_snapshot(
        payload, basket_promotion_items=basket_promotion_items
    )
    basket_promotion_count = _basket_promotion_count_from_snapshot(
        payload, basket_promotion_items=basket_promotion_items
    )
    basket_promotion_bundle = payload.get("retrieval_basket_promotion_bundle", {})
    if not isinstance(basket_promotion_bundle, dict):
        basket_promotion_bundle = {}
    basket_promotion_rejection_items = _normalize_list_like(
        basket_promotion_bundle.get("basket_promotion_rejection_items")
    )
    payload["basket_promotion_provenance"] = _basket_promotion_provenance_from_snapshot(
        payload,
        basket_promotion_bundle=basket_promotion_bundle,
        basket_promotion_items=basket_promotion_items,
        basket_promotion_rejection_items=basket_promotion_rejection_items,
        basket_promotion_count=basket_promotion_count,
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
        source_bundle_fingerprint=source_bundle_fingerprint,
    )
    return payload


def _build_retrieval_source_bundle_from_result_source(
    result: object, *, promotion_refusals: set[str] | None = None
) -> dict[str, object] | None:
    """Return a normalized source bundle from a result-like object when available."""

    for attr_name in ("retrieval_source_bundle", "source_bundle"):
        bundle_source = getattr(result, attr_name, None)
        if not callable(bundle_source):
            continue
        source_bundle = bundle_source()
        if isinstance(source_bundle, dict):
            return _build_retrieval_source_bundle_from_payload(
                {"retrieval_source_bundle": source_bundle}, promotion_refusals=promotion_refusals
            )
    return None


def build_retrieval_citation_bundle_from_result(result: object) -> dict[str, object]:
    """Return the deterministic doc and excerpt citation snapshot for a result."""
    bundle_source = getattr(result, "citation_bundle", None)
    if callable(bundle_source):
        citation_bundle = bundle_source()
        if isinstance(citation_bundle, dict):
            return _normalize_citation_bundle_snapshot(citation_bundle)
        return copy.deepcopy(citation_bundle)
    payload = build_retrieval_downstream_payload_from_result(result)
    return _build_retrieval_citation_bundle_from_payload(payload)


def build_retrieval_source_bundle_from_result(result: object) -> dict[str, object]:
    """Return the deterministic retrieval source bundle rebuilt from a result-like object."""
    source_bundle = _build_retrieval_source_bundle_from_result_source(result)
    if source_bundle is not None:
        return source_bundle
    payload = build_retrieval_downstream_payload_from_result(result)
    return _build_retrieval_source_bundle_from_payload(payload)


def build_retrieval_doc_bundle_from_result(result: object) -> dict[str, object]:
    """Return the deterministic doc-focused bundle rebuilt from a result-like object."""

    bundle_source = getattr(result, "retrieval_doc_bundle", None)
    if callable(bundle_source):
        return _build_retrieval_doc_bundle_from_payload({"retrieval_doc_bundle": bundle_source()})
    source_bundle = _build_retrieval_source_bundle_from_result_source(result)
    if source_bundle is not None:
        return _build_retrieval_doc_bundle_from_payload(source_bundle)
    payload = build_retrieval_downstream_payload_from_result(result)
    return _build_retrieval_doc_bundle_from_payload(payload)


def build_retrieval_excerpt_bundle_from_result(result: object) -> dict[str, object]:
    """Return the deterministic excerpt-focused snapshot rebuilt from a result-like object."""

    bundle_source = getattr(result, "retrieval_excerpt_bundle", None)
    if callable(bundle_source):
        return _build_retrieval_excerpt_bundle_from_payload({"retrieval_excerpt_bundle": bundle_source()})
    promotion_refusals: set[str] = set()
    source_bundle = _build_retrieval_source_bundle_from_result_source(
        result, promotion_refusals=promotion_refusals
    )
    if source_bundle is not None:
        bundle = _build_retrieval_excerpt_bundle_from_payload(source_bundle)
        _exclude_refused_promotions(bundle, promotion_refusals)
        return bundle
    payload = build_retrieval_downstream_payload_from_result(result)
    bundle = _build_retrieval_excerpt_bundle_from_payload(payload)
    source_snapshot = _source_bundle_snapshot_from_payload(payload)
    if source_snapshot is not None and _replay_run_identity(bundle) == _replay_run_identity(source_snapshot):
        promotion_refusals = _verified_source_query_refusals(source_snapshot)
        outer_refusals = _outer_promotion_refusals_from_payload(payload, source_snapshot)
        if outer_refusals or _has_cached_promotion_replay_conflict(source_snapshot):
            _normalize_retrieval_source_bundle_snapshot(
                source_snapshot, promotion_refusals=promotion_refusals, outer_promotion_refusals=outer_refusals,
            )
        _exclude_refused_promotions(bundle, promotion_refusals)
    elif source_snapshot is None and not isinstance(payload.get("retrieval_basket_promotion_bundle"), dict):
        _exclude_refused_promotions(bundle, set(_raw_hit_promotion_refusals(payload)))
    return bundle


def build_retrieval_context_bundle_from_result(result: object) -> dict[str, object]:
    """Return the deterministic retrieval context bundle rebuilt from a result-like object."""

    context_source = getattr(result, "retrieval_context_bundle", None)
    if callable(context_source):
        context_bundle = context_source()
        if isinstance(context_bundle, dict):
            to_payload_source = getattr(result, "to_downstream_payload", None)
            if callable(to_payload_source):
                # A live RetrievalResult builds its own context bundle, which is returned
                # unchanged.  A rebuilt bundle has the same keys, but its nested
                # payload and bundles are rebuilt from snapshots rather than taken from
                # the result, so its values and context_bundle_fingerprint can differ
                # and it cannot stand in for a live one.
                return copy.deepcopy(context_bundle)
            downstream_payload = context_bundle.get("retrieval_downstream_payload")
            if isinstance(downstream_payload, dict):
                downstream_payload = _backfill_downstream_payload_from_context_bundle(
                    downstream_payload,
                    context_bundle,
                )
                return _build_retrieval_context_bundle_from_payload(downstream_payload)
            source_bundle = context_bundle.get("retrieval_source_bundle")
            if isinstance(source_bundle, dict):
                return _build_retrieval_context_bundle_from_source_bundle(source_bundle)
    source_bundle = _build_retrieval_source_bundle_from_result_source(result)
    if source_bundle is not None:
        return _build_retrieval_context_bundle_from_normalized_source_bundle(source_bundle)
    payload = build_retrieval_downstream_payload_from_result(result)
    return _build_retrieval_context_bundle_from_payload(payload)
