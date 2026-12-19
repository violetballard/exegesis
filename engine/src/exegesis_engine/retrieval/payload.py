"""Downstream retrieval payload, basket promotion links and shared fingerprints.

This module holds what the live retrieval path uses.  The builders that rebuild
bundles from a ``RetrievalResult`` or a stored snapshot live in
``retrieval.payload_rebuild``.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Callable

from exegesis_engine.retrieval.constants import (
    SOURCE_REF_KEYS,
    basket_item_id_for_excerpt as _basket_item_id_for_excerpt,
)
from exegesis_engine.retrieval.fingerprints import (
    stable_fingerprint as _stable_fingerprint,
)
from exegesis_engine.retrieval.source_backing import _LiveSourceBackingV1, _VerifiedLiveSource


RETRIEVAL_DEMO_PATH_STEPS: tuple[str, ...] = ("retrieve_relevant_material", "promote_context_to_basket")


def _normalize_list_like(value: object) -> list[object]:
    if isinstance(value, (list, tuple)):
        return copy.deepcopy(list(value))
    if value is None:
        return []
    return [value]


def _normalize_optional_text(value: object) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


def _normalize_int_like(value: object) -> object:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text:
            try:
                return int(text)
            except ValueError:
                return value
    return value


_TRUE_TEXT_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TEXT_TOKENS = frozenset({"0", "false", "no", "off"})


def _normalize_bool_like(value: object) -> object:
    """A bool for a bool, 0 or 1, or a recognised boolean word; otherwise the value unchanged."""

    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in _TRUE_TEXT_TOKENS:
            return True
        if text in _FALSE_TEXT_TOKENS:
            return False
    return value


def _is_count(value: object) -> bool:
    """Whether a stored value is a usable count: a non-negative int that is not a bool."""

    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _basket_item_identity(item: dict[str, object]) -> str | None:
    for key in ("basket_item_id", "item_id"):
        item_id = _normalize_fts_basket_item_id(item.get(key))
        if item_id is not None:
            return item_id
    return None


def _canonical_basket_item_id_for_promotion_item(item: dict[str, object]) -> str | None:
    item_id = _basket_item_identity(item)
    if item_id is not None:
        return item_id

    derived_item_id = _basket_item_id_for_excerpt(
        source_strategy=_first_text_value(
            item.get("source_strategy"),
            item.get("retrieval_source_strategy"),
        ),
        excerpt_id=item.get("excerpt_id"),
    )
    if derived_item_id is not None:
        return derived_item_id

    for key in ("basket_item_id", "item_id"):
        item_id = _normalize_optional_text(item.get(key))
        if item_id is not None and item_id.casefold().startswith("retrieval:"):
            raise ValueError("basket promotion item must use retrieval:fts basket identity")
    return None


def _basket_item_ids_from_items(items: list[object]) -> list[str]:
    item_ids: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = _basket_item_identity(item)
        if item_id is None or item_id in seen:
            continue
        seen.add(item_id)
        item_ids.append(item_id)
    return item_ids


def _basket_item_fingerprints_from_items(items: list[object]) -> list[str]:
    item_fingerprints: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        if _basket_item_identity(item) is None:
            continue
        item_fingerprint = _normalize_optional_text(item.get("basket_item_fingerprint"))
        if item_fingerprint is None or item_fingerprint in seen:
            continue
        seen.add(item_fingerprint)
        item_fingerprints.append(item_fingerprint)
    return item_fingerprints


def _normalize_optional_ref_text(value: object) -> str | None:
    if value is not None and isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        if text:
            return text
    return None


def _merge_dict_sources(outer: object, inner: object) -> dict[str, object]:
    """Merge inner (wrapped) and outer (top-level) dictionary sources.

    Keys whose value is None are dropped from both sides.  For every other key the
    outer value wins, with one exception that applies to every key, not only to the
    reference keys: when the inner value is a reference (a non-blank string or a
    non-bool integer) and the outer value is not (a blank string, a bool, a float,
    a container or any other type), the inner value is kept.  A non-dict side
    contributes nothing.
    """
    merged: dict[str, object] = {}
    if isinstance(inner, dict):
        for k, v in inner.items():
            if v is not None:
                merged[k] = v
    if isinstance(outer, dict):
        for k, v in outer.items():
            if v is None:
                continue
            if k in merged:
                inner_v = merged[k]
                if (
                    _normalize_optional_ref_text(v) is None
                    and _normalize_optional_ref_text(inner_v) is not None
                ):
                    continue
            merged[k] = v
    return merged


_PROMOTION_ITEM_NESTED_SOURCE_KEYS = (
    "doc_source_record",
    "provenance",
    "retrieval_provenance",
    "metadata",
    "doc_metadata",
    "payload",
)


def _promotion_item_sources(item: dict[str, object]) -> dict[str, dict[str, object]]:
    """The places a promotion item may carry a field, by name.

    ``item`` is the item itself and ``item_metadata`` its metadata dict; each
    nested source is the item's own dict merged over the copy under
    ``item_metadata`` (see ``_merge_dict_sources``).
    """

    item_metadata = item.get("item_metadata")
    if not isinstance(item_metadata, dict):
        item_metadata = {}
    sources: dict[str, dict[str, object]] = {"item": item, "item_metadata": item_metadata}
    for key in _PROMOTION_ITEM_NESTED_SOURCE_KEYS:
        sources[key] = _merge_dict_sources(item.get(key), item_metadata.get(key))
    return sources


def _first_ref_text(*values: object) -> str | None:
    for value in values:
        normalized = _normalize_optional_ref_text(value)
        if normalized is not None:
            return normalized
    return None


_HIT_SOURCES = ("item", "provenance", "retrieval_provenance")
_HIT_THEN_RECORD_SOURCES = (*_HIT_SOURCES, "doc_source_record")
_RECORD_THEN_HIT_SOURCES = ("item", "doc_source_record", "provenance", "retrieval_provenance")
_PROMOTION_LINK_LIFECYCLE_SOURCES = (
    "item",
    "doc_source_record",
    "provenance",
    "retrieval_provenance",
    "metadata",
    "item_metadata",
)
# Where each promotion link field is read from, in order, and how: "value" takes
# the first non-blank string or other non-None value, "text" the first non-blank
# string.  Routing and span fields are hit provenance, so the doc source record is
# their last resort; the doc identity fields belong to the doc source record, so it
# comes straight after the item.  The orders are fingerprinted downstream and are
# kept exactly as they were when these chains were written out by hand.
_PROMOTION_LINK_FIELDS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("source_strategy", "value", _HIT_THEN_RECORD_SOURCES),
    ("retrieval_backend", "value", _HIT_THEN_RECORD_SOURCES),
    ("retrieval_mode", "value", _HIT_THEN_RECORD_SOURCES),
    ("retrieval_resolution", "value", _HIT_THEN_RECORD_SOURCES),
    ("query_fingerprint", "value", _HIT_SOURCES),
    ("fts_match_query_fingerprint", "value", _HIT_SOURCES),
    ("result_fingerprint", "value", _HIT_SOURCES),
    ("lifecycle_status", "text", _PROMOTION_LINK_LIFECYCLE_SOURCES),
    ("lifecycle_filter_fingerprint", "value", _HIT_SOURCES),
    ("source_hash", "value", _RECORD_THEN_HIT_SOURCES),
    ("doc_fingerprint", "value", _RECORD_THEN_HIT_SOURCES),
    ("doc_identity_fingerprint", "value", _RECORD_THEN_HIT_SOURCES),
    ("doc_source_record_fingerprint", "value", _RECORD_THEN_HIT_SOURCES),
    ("excerpt_fingerprint", "value", _HIT_SOURCES),
    ("excerpt_lookup_fingerprint", "value", _HIT_SOURCES),
    ("excerpt_text_hash", "value", _HIT_SOURCES),
    ("snippet_text_hash", "value", _HIT_SOURCES),
    ("span", "value", _HIT_THEN_RECORD_SOURCES),
    ("basket_item_fingerprint", "value", _HIT_SOURCES),
    ("promotion_item_fingerprint", "value", _HIT_SOURCES),
)
# Optional link fields, added only when present.
_PROMOTION_LINK_OPTIONAL_LIFECYCLE_KEYS = (
    "lifecycle_updated_at",
    "lifecycle_transition_fingerprint",
    "lifecycle_transition_source_hash",
    "lifecycle_previous_status",
)
_PROMOTION_LINK_REF_SOURCES = (
    "item",
    "doc_source_record",
    "provenance",
    "retrieval_provenance",
    "metadata",
    "doc_metadata",
    "payload",
    "item_metadata",
)
_PROMOTION_LINK_SCOPE_SOURCES = (*_HIT_SOURCES, "metadata")
# Fields of an accepted-run link besides its two identity keys, each read as a
# reference from the sources in this order.
_ACCEPTED_RUN_LINK_KEYS = (
    "doc_id",
    "excerpt_id",
    "doc_version",
    "block_id",
    "anchor_id",
    "chunk_id",
    "model_run_id",
    "source_strategy",
    "retrieval_source_strategy",
    "query_fingerprint",
    "result_fingerprint",
    "lifecycle_status",
    "lifecycle_previous_status",
    "lifecycle_updated_at",
    "lifecycle_transition_fingerprint",
    "lifecycle_transition_source_hash",
)
_ACCEPTED_RUN_LINK_SOURCES = (
    "item",
    "provenance",
    "retrieval_provenance",
    "doc_source_record",
    "metadata",
    "doc_metadata",
    "payload",
    "item_metadata",
)


def _is_foreign_retrieval_identity(basket_item_id: str | None) -> bool:
    return (
        basket_item_id is not None
        and basket_item_id.casefold().startswith("retrieval:")
        and _normalize_fts_basket_item_id(basket_item_id) is None
    )


def _basket_promotion_links_from_items(items: list[object]) -> list[dict[str, object]]:
    links: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sources = _promotion_item_sources(item)

        def read(key: str, source_names: tuple[str, ...]) -> list[object]:
            return [sources[name].get(key) for name in source_names]

        # Resolve basket item identity: prefer top-level basket_item_id, then
        # derive canonical identity, then check legacy item_id and nested contexts.
        basket_item_id = _first_text_value(item.get("basket_item_id"))

        # Explicit non-FTS retrieval identities (e.g. retrieval:pageindex:..., retrieval:vector:...)
        # cannot produce valid FTS promotion links; skip them cleanly to honor suppression.
        if _is_foreign_retrieval_identity(basket_item_id):
            continue

        if basket_item_id is None:
            try:
                canonical_item_id = _canonical_basket_item_id_for_promotion_item(item)
            except ValueError:
                # Non-FTS retrieval identity on legacy item_id or derivation;
                # skip record cleanly rather than crashing the batch.
                continue
            basket_item_id = _first_text_value(
                canonical_item_id,
                item.get("item_id"),
                *read(
                    "basket_item_id",
                    ("provenance", "retrieval_provenance", "metadata", "item_metadata", "payload"),
                ),
            )
            if _is_foreign_retrieval_identity(basket_item_id):
                continue

        doc_id = _first_text_value(*read(
            "doc_id",
            (
                "item",
                "doc_source_record",
                "provenance",
                "retrieval_provenance",
                "metadata",
                "doc_metadata",
                "item_metadata",
                "payload",
            ),
        ))
        excerpt_id = _first_text_value(*read(
            "excerpt_id",
            (
                "item",
                "provenance",
                "retrieval_provenance",
                "metadata",
                "doc_metadata",
                "item_metadata",
                "doc_source_record",
                "payload",
            ),
        ))
        if basket_item_id is None or excerpt_id is None or doc_id is None:
            continue

        link: dict[str, object] = {
            "basket_item_id": basket_item_id,
            "doc_id": doc_id,
            "excerpt_id": excerpt_id,
        }
        for key, kind, source_names in _PROMOTION_LINK_FIELDS:
            values = read(key, source_names)
            if kind == "text":
                link[key] = _first_text_value(*values)
            else:
                link[key] = copy.deepcopy(_first_val(*values))
        for ref_key in SOURCE_REF_KEYS:
            ref_val = _first_ref_text(*read(ref_key, _PROMOTION_LINK_REF_SOURCES))
            if ref_val is not None:
                link[ref_key] = ref_val
        source_ref_scope = _first_val(*read("source_ref_scope", _PROMOTION_LINK_SCOPE_SOURCES))
        if isinstance(source_ref_scope, dict):
            link["source_ref_scope"] = copy.deepcopy(source_ref_scope)
        for lifecycle_key in _PROMOTION_LINK_OPTIONAL_LIFECYCLE_KEYS:
            transition_value = _first_text_value(*read(lifecycle_key, _PROMOTION_LINK_LIFECYCLE_SOURCES))
            if transition_value is not None:
                link[lifecycle_key] = transition_value
        links.append(link)
    return links


def _accepted_model_run_links_from_basket_items(
    items: list[object],
) -> list[dict[str, object]]:
    """Return content-free accepted-run links derived from surviving basket items."""

    links: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        sources = _promotion_item_sources(item)

        def first_ref(key: str) -> str | None:
            return _first_ref_text(*(sources[name].get(key) for name in _ACCEPTED_RUN_LINK_SOURCES))

        accepted_model_run_id = first_ref("accepted_model_run_id")
        if accepted_model_run_id is None:
            continue
        # Persisted promotions from older payloads may carry their durable
        # identity as ``item_id``.  Use the same canonicalization as basket
        # promotion so accepted-run provenance is not lost during replay, and
        # skip an item whose identity belongs to another retrieval strategy
        # exactly as _basket_promotion_links_from_items does: such an item has
        # no basket identity, so it has no accepted-run link either.
        try:
            basket_item_id = _canonical_basket_item_id_for_promotion_item(item)
        except ValueError:
            continue
        if basket_item_id is None:
            continue
        link_key = (basket_item_id, accepted_model_run_id)
        if link_key in seen:
            continue
        seen.add(link_key)
        link: dict[str, object] = {
            "basket_item_id": basket_item_id,
            "accepted_model_run_id": accepted_model_run_id,
        }
        for key in _ACCEPTED_RUN_LINK_KEYS:
            value = first_ref(key)
            if value is not None:
                link[key] = value
        links.append(link)
    return links


def _stable_text_values(values: object) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for value in _normalize_list_like(values):
        text = _normalize_optional_text(value)
        if text is None or text in seen:
            continue
        seen.add(text)
        normalized.append(text)
    return normalized


def _stable_number_values(values: object) -> list[object]:
    normalized: list[object] = []
    seen: set[str] = set()
    for value in _normalize_list_like(values):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        if not math.isfinite(value):
            continue
        key = f"{type(value).__name__}:{value!r}"
        if key in seen:
            continue
        seen.add(key)
        normalized.append(value)
    return normalized


def _basket_promotion_rejection_reason_counts(items: list[object]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        reason = _normalize_optional_text(item.get("basket_promotion_rejection_reason"))
        if reason is not None:
            counts[reason] = counts.get(reason, 0) + 1
    return counts


def _basket_promotion_match_provenance_items(items: list[object]) -> list[dict[str, object]]:
    snapshots: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        match_snapshot: dict[str, object] = {}
        for key in ("basket_item_id", "excerpt_id", "doc_id"):
            text = _normalize_optional_text(item.get(key))
            if text is not None:
                match_snapshot[key] = text
        for key in ("doc_rank", "rank", "fts_rank"):
            value = item.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                match_snapshot[key] = value
        matched_terms = _stable_text_values(item.get("matched_terms"))
        if matched_terms:
            match_snapshot["matched_terms"] = matched_terms
        match_count = item.get("match_count")
        if isinstance(match_count, int) and not isinstance(match_count, bool):
            match_snapshot["match_count"] = match_count
        if any(
            key in match_snapshot
            for key in ("doc_rank", "rank", "fts_rank", "matched_terms", "match_count")
        ):
            snapshots.append(match_snapshot)
    return snapshots


# Per-item lists in the promotion provenance summary: (summary key, item key, kind).
# "text" keeps distinct non-blank strings, "number" distinct finite non-bool
# numbers, and "terms" the distinct non-blank strings of every item's list.
_BASKET_PROMOTION_SUMMARY_ITEM_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("basket_promotion_doc_ids", "doc_id", "text"),
    ("basket_promotion_excerpt_ids", "excerpt_id", "text"),
    ("basket_promotion_source_hashes", "source_hash", "text"),
    ("basket_promotion_source_types", "source_type", "text"),
    ("basket_promotion_lifecycle_statuses", "lifecycle_status", "text"),
    ("basket_promotion_doc_fingerprints", "doc_fingerprint", "text"),
    ("basket_promotion_doc_identity_fingerprints", "doc_identity_fingerprint", "text"),
    ("basket_promotion_doc_source_record_fingerprints", "doc_source_record_fingerprint", "text"),
    ("basket_promotion_excerpt_text_hashes", "excerpt_text_hash", "text"),
    ("basket_promotion_snippet_text_hashes", "snippet_text_hash", "text"),
    ("basket_promotion_doc_ranks", "doc_rank", "number"),
    ("basket_promotion_ranks", "rank", "number"),
    ("basket_promotion_fts_ranks", "fts_rank", "number"),
    ("basket_promotion_matched_terms", "matched_terms", "terms"),
    ("basket_promotion_match_counts", "match_count", "number"),
)


def _basket_promotion_provenance_snapshot(
    *,
    basket_promotion_bundle: dict[str, object],
    basket_promotion_items: list[object],
    basket_promotion_rejection_items: list[object],
    basket_promotion_count: int,
    basket_promotion_ready: bool,
    basket_item_ids: list[str],
    basket_item_fingerprints: list[str],
    source_bundle_fingerprint: object,
    result_fingerprint: object,
    query_fingerprint: object,
    retrieval_backend: object,
    retrieval_mode: object,
    retrieval_evidence_fingerprint: object,
    fts_match_query_fingerprint: object,
) -> dict[str, object]:
    """Return the stable root summary for context-basket promotion provenance."""

    promotion_items = _normalize_list_like(basket_promotion_bundle.get("promotion_items"))
    item_dicts = [item for item in basket_promotion_items if isinstance(item, dict)]
    per_item_values: dict[str, object] = {}
    for summary_key, item_key, kind in _BASKET_PROMOTION_SUMMARY_ITEM_FIELDS:
        if kind == "terms":
            per_item_values[summary_key] = _stable_text_values([
                term for item in item_dicts for term in _normalize_list_like(item.get(item_key))
            ])
        elif kind == "number":
            per_item_values[summary_key] = _stable_number_values([item.get(item_key) for item in item_dicts])
        else:
            per_item_values[summary_key] = _stable_text_values([item.get(item_key) for item in item_dicts])
    promotion_match_provenance_items = _basket_promotion_match_provenance_items(
        basket_promotion_items
    )
    promotion_spans = [
        copy.deepcopy(item["span"])
        for item in basket_promotion_items
        if isinstance(item, dict) and isinstance(item.get("span"), dict)
    ]
    basket_promotion_rejection_reason_counts = _basket_promotion_rejection_reason_counts(
        basket_promotion_rejection_items
    )
    snapshot = {
        "promotion_target": _first_text_value(
            basket_promotion_bundle.get("promotion_target")
        )
        or "context_basket",
        "basket_promotion_source": _first_text_value(
            basket_promotion_bundle.get("basket_promotion_source")
        )
        or "fts_retrieval_result",
        "basket_promotion_ready": basket_promotion_ready,
        "basket_promotion_count": basket_promotion_count,
        "source_strategy": "fts",
        "retrieval_source_strategy": "fts",
        "retrieval_backend": _first_text_value(
            basket_promotion_bundle.get("retrieval_backend"),
            retrieval_backend,
        ),
        "retrieval_mode": _first_text_value(
            basket_promotion_bundle.get("retrieval_mode"),
            retrieval_mode,
        ),
        "source_bundle_fingerprint": _first_text_value(source_bundle_fingerprint),
        "result_fingerprint": _first_text_value(
            basket_promotion_bundle.get("result_fingerprint"),
            result_fingerprint,
        ),
        "query_fingerprint": _first_text_value(
            basket_promotion_bundle.get("query_fingerprint"),
            query_fingerprint,
        ),
        "retrieval_evidence_fingerprint": _first_text_value(
            basket_promotion_bundle.get("retrieval_evidence_fingerprint"),
            retrieval_evidence_fingerprint,
        ),
        "fts_match_query_fingerprint": _first_text_value(
            basket_promotion_bundle.get("fts_match_query_fingerprint"),
            fts_match_query_fingerprint,
        ),
        "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
        "promotion_item_count": len(promotion_items),
        "basket_promotion_rejection_count": len(basket_promotion_rejection_items),
        "basket_promotion_rejection_reasons": _stable_text_values([
            item.get("basket_promotion_rejection_reason")
            for item in basket_promotion_rejection_items
            if isinstance(item, dict)
        ]),
        "basket_promotion_rejection_reason_counts": basket_promotion_rejection_reason_counts,
        "basket_item_ids": list(basket_item_ids),
        "basket_item_fingerprints": list(basket_item_fingerprints),
        **per_item_values,
        "basket_promotion_match_provenance_items": promotion_match_provenance_items,
        "basket_promotion_spans": promotion_spans,
        "promotion_item_fingerprints": _stable_text_values([
            item.get("promotion_item_fingerprint")
            for item in promotion_items
            if isinstance(item, dict)
        ]),
        "basket_promotion_item_fingerprints": _stable_text_values([
            item.get("promotion_item_fingerprint")
            for item in basket_promotion_items
            if isinstance(item, dict)
        ]),
        "basket_promotion_links": _basket_promotion_links_from_items(basket_promotion_items),
        "basket_promotion_rejection_fingerprints": _stable_text_values([
            item.get("basket_promotion_rejection_fingerprint")
            for item in basket_promotion_rejection_items
            if isinstance(item, dict)
        ]),
        "promotion_bundle_fingerprint": _first_text_value(
            basket_promotion_bundle.get("promotion_bundle_fingerprint")
        ),
    }
    snapshot["basket_promotion_provenance_fingerprint"] = _stable_fingerprint(snapshot)
    return snapshot


def _basket_promotion_provenance_from_snapshot(
    snapshot: dict[str, object],
    *,
    basket_promotion_bundle: dict[str, object],
    basket_promotion_items: list[object],
    basket_promotion_rejection_items: list[object],
    basket_promotion_count: int,
    basket_item_ids: list[str],
    basket_item_fingerprints: list[str],
    source_bundle_fingerprint: object,
) -> dict[str, object]:
    evidence = snapshot.get("retrieval_evidence")
    if not isinstance(evidence, dict):
        evidence = {}
    diagnostics = snapshot.get("retrieval_diagnostics")
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    source_bundle = snapshot.get("retrieval_source_bundle")
    if not isinstance(source_bundle, dict):
        source_bundle = {}
    provenance_basket_promotion_items = basket_promotion_items or _normalize_list_like(
        basket_promotion_bundle.get("basket_promotion_items")
    )
    return _basket_promotion_provenance_snapshot(
        basket_promotion_bundle=basket_promotion_bundle,
        basket_promotion_items=provenance_basket_promotion_items,
        basket_promotion_rejection_items=basket_promotion_rejection_items,
        basket_promotion_count=basket_promotion_count,
        basket_promotion_ready=_basket_promotion_ready_from_count(basket_promotion_count),
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
        source_bundle_fingerprint=source_bundle_fingerprint,
        result_fingerprint=snapshot.get("result_fingerprint"),
        query_fingerprint=_first_text_value(
            snapshot.get("query_fingerprint"),
            diagnostics.get("query_fingerprint"),
            source_bundle.get("query_fingerprint"),
        ),
        retrieval_backend=_first_text_value(
            snapshot.get("retrieval_backend"),
            diagnostics.get("retrieval_backend"),
        ),
        retrieval_mode=_first_text_value(
            snapshot.get("retrieval_mode"),
            diagnostics.get("retrieval_mode"),
        ),
        retrieval_evidence_fingerprint=evidence.get("retrieval_evidence_fingerprint"),
        fts_match_query_fingerprint=_first_text_value(
            snapshot.get("fts_match_query_fingerprint"),
            diagnostics.get("fts_match_query_fingerprint"),
        ),
    )


def _normalize_fts_basket_item_id(value: object) -> str | None:
    text = _normalize_optional_text(value)
    if text is None:
        return None
    prefix = "retrieval:fts:"
    if not text.casefold().startswith(prefix):
        return None
    excerpt_id = text[len(prefix):]
    excerpt_id = excerpt_id.strip()
    if not excerpt_id:
        return None
    return f"retrieval:fts:{excerpt_id}"


def _basket_promotion_count_from_items(items: list[object]) -> int:
    return len(_basket_item_ids_from_items(items))


def _basket_promotion_ready_from_count(count: object) -> bool:
    return _is_count(count) and count > 0


def _first_text_value(*values: object) -> str | None:
    for value in values:
        text = _normalize_optional_text(value)
        if text is not None:
            return text
    return None


def _first_val(*values: object) -> object | None:
    for value in values:
        if isinstance(value, str):
            text = _normalize_optional_text(value)
            if text is not None:
                return text
            continue
        if value is not None:
            return value
    return None


def _context_bundle_fingerprint(bundle: dict[str, object]) -> str:
    """Hash the published bundle without its receipt and transient diagnostics."""
    payload = bundle.copy()
    payload.pop("context_bundle_fingerprint", None)
    payload.pop("audit_ref", None)
    downstream_payload = payload.get("retrieval_downstream_payload")
    if isinstance(downstream_payload, dict):
        downstream_payload = downstream_payload.copy()
        payload["retrieval_downstream_payload"] = downstream_payload
        downstream_payload.pop("audit_ref", None)
        diagnostics = downstream_payload.get("retrieval_diagnostics")
        if isinstance(diagnostics, dict):
            diagnostics = diagnostics.copy()
            downstream_payload["retrieval_diagnostics"] = diagnostics
            diagnostics.pop("elapsed_ms_total", None)
            diagnostics.pop("elapsed_ms_by_strategy", None)
    return _stable_fingerprint(payload)


def _present_text_values_of(items: list[object], key: str) -> list[str]:
    """Each dict item's stripped ``key`` text in item order, skipping blanks; duplicates are kept."""

    values: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = _normalize_optional_text(item.get(key))
        if text is not None:
            values.append(text)
    return values


def _context_bundle_from_parts(
    *,
    audit_ref: object,
    result_fingerprint: object,
    query_fingerprint: object,
    fts_match_query_fingerprint: object,
    query: object,
    retrieval_policy: object,
    retrieval_manifest: object,
    retrieval_summary: object,
    citation_status: object,
    downstream_payload: object,
    citation_bundle: object,
    doc_bundle: object,
    excerpt_bundle: object,
    provenance: object,
    basket_promotion_bundle: object,
    source_bundle: object,
    evidence: object,
    basket_promotion_provenance: object,
    basket_promotion_items: list[object],
    basket_item_add_kwargs: list[dict[str, object]],
    basket_promotion_rejection_items: list[object],
    basket_promotion_count: int,
    basket_item_ids: list[object],
    basket_item_fingerprints: list[object],
    before_fingerprint: Callable[[dict[str, object]], None] | None = None,
) -> dict[str, object]:
    """Assemble a retrieval context bundle from its parts and fingerprint it.

    The live bundle (``RetrievalResult.retrieval_context_bundle``) and both
    rebuilt bundles are built here, so they carry the same keys in the same
    order.  The values are stored as given; callers pass copies where they
    need them.  The accepted-run links, the rejection summaries, readiness and
    the two promotion fingerprint lists are derived from the items.  The add
    kwargs are passed in, because the live path and the rebuild build them
    with different checks.  ``before_fingerprint``, when given, may change the
    assembled bundle in place before the fingerprint is taken.
    """

    accepted_model_run_links = _accepted_model_run_links_from_basket_items(basket_promotion_items)
    bundle: dict[str, object] = {
        "audit_ref": audit_ref,
        "result_fingerprint": result_fingerprint,
        "fts_match_query_fingerprint": fts_match_query_fingerprint,
        "query_fingerprint": query_fingerprint,
        "query": query,
        "retrieval_policy": retrieval_policy,
        "retrieval_manifest": retrieval_manifest,
        "retrieval_summary": retrieval_summary,
        "citation_status": citation_status,
        "retrieval_downstream_payload": downstream_payload,
        "retrieval_citation_bundle": citation_bundle,
        "retrieval_doc_bundle": doc_bundle,
        "retrieval_excerpt_bundle": excerpt_bundle,
        "retrieval_provenance": provenance,
        "retrieval_basket_promotion_bundle": basket_promotion_bundle,
        "retrieval_source_bundle": source_bundle,
        "retrieval_evidence": evidence,
        "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
        "basket_promotion_provenance": basket_promotion_provenance,
        "basket_promotion_items": basket_promotion_items,
        "accepted_model_run_links": accepted_model_run_links,
        "accepted_model_run_link_count": len(accepted_model_run_links),
        "basket_item_add_kwargs": basket_item_add_kwargs,
        "basket_promotion_rejection_items": basket_promotion_rejection_items,
        "basket_promotion_rejection_count": len(basket_promotion_rejection_items),
        "basket_promotion_rejection_reasons": _stable_text_values([
            item.get("basket_promotion_rejection_reason")
            for item in basket_promotion_rejection_items
            if isinstance(item, dict)
        ]),
        "basket_promotion_rejection_reason_counts": _basket_promotion_rejection_reason_counts(
            basket_promotion_rejection_items
        ),
        "basket_promotion_count": basket_promotion_count,
        "basket_promotion_ready": _basket_promotion_ready_from_count(basket_promotion_count),
        "basket_item_ids": basket_item_ids,
        "basket_item_fingerprints": basket_item_fingerprints,
        "basket_promotion_item_fingerprints": _present_text_values_of(
            basket_promotion_items, "promotion_item_fingerprint"
        ),
        "basket_promotion_rejection_fingerprints": _present_text_values_of(
            basket_promotion_rejection_items, "basket_promotion_rejection_fingerprint"
        ),
    }
    if before_fingerprint is not None:
        before_fingerprint(bundle)
    bundle["context_bundle_fingerprint"] = _context_bundle_fingerprint(bundle)
    return bundle


def _normalize_query_bool(value: object, *, default: bool = False) -> bool:
    """The strict form of ``_normalize_bool_like`` for query constraints.

    It accepts the same values, plus None (the default) and a blank string
    (False), and raises for anything else instead of returning it.
    """

    if value is None:
        return default
    if isinstance(value, str) and not value.strip():
        return False
    normalized = _normalize_bool_like(value)
    if isinstance(normalized, bool):
        return normalized
    if isinstance(value, str):
        raise ValueError(f"unsupported boolean constraint value: {value}")
    raise TypeError("boolean constraints must be bools, 0/1 integers, text booleans, or None")


def _normalize_citation_status_snapshot(citation_status: object) -> dict[str, object]:
    if not isinstance(citation_status, dict):
        return {}
    normalized = copy.deepcopy(citation_status)
    for key in ("required", "available", "satisfied"):
        if key in normalized:
            normalized[key] = _normalize_bool_like(normalized.get(key))
    for key in ("doc_count", "excerpt_count"):
        if key in normalized:
            normalized[key] = _normalize_int_like(normalized.get(key))
    return normalized


def build_retrieval_downstream_payload(
    *,
    query: dict[str, object],
    policy: dict[str, object],
    audit_ref: str,
    result_fingerprint: str,
    retrieval_backend: str,
    retrieval_mode: str,
    citation_status: dict[str, object],
    retrieval_citation_bundle: dict[str, object],
    retrieval_doc_bundle: dict[str, object],
    retrieval_excerpt_bundle: dict[str, object],
    retrieval_summary: dict[str, object],
    doc_hits: list[dict[str, object]],
    excerpt_hits: list[dict[str, object]],
    retrieval_diagnostics: dict[str, object],
    retrieval_manifest: dict[str, object],
    retrieval_evidence: dict[str, object],
    retrieval_provenance: dict[str, object],
    retrieval_basket_promotion_bundle: dict[str, object],
    source_bundle_fingerprint: str,
    retrieval_source_bundle: dict[str, object],
    basket_promotion_items: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Return the deterministic downstream retrieval contract for engine consumers.

    Every argument is copied; promotion items whose identity is an FTS basket
    identity are marked as excerpts, and the basket promotion counts, ids,
    fingerprints, links and provenance summary are derived from them.
    """

    return _build_retrieval_downstream_payload(
        query=query,
        policy=policy,
        audit_ref=audit_ref,
        result_fingerprint=result_fingerprint,
        retrieval_backend=retrieval_backend,
        retrieval_mode=retrieval_mode,
        citation_status=citation_status,
        retrieval_citation_bundle=retrieval_citation_bundle,
        retrieval_doc_bundle=retrieval_doc_bundle,
        retrieval_excerpt_bundle=retrieval_excerpt_bundle,
        retrieval_summary=retrieval_summary,
        doc_hits=doc_hits,
        excerpt_hits=excerpt_hits,
        retrieval_diagnostics=retrieval_diagnostics,
        retrieval_manifest=retrieval_manifest,
        retrieval_evidence=retrieval_evidence,
        retrieval_provenance=retrieval_provenance,
        retrieval_basket_promotion_bundle=retrieval_basket_promotion_bundle,
        source_bundle_fingerprint=source_bundle_fingerprint,
        retrieval_source_bundle=retrieval_source_bundle,
        basket_promotion_items=basket_promotion_items,
    )


def _build_retrieval_downstream_payload(
    *,
    query: dict[str, object],
    policy: dict[str, object],
    audit_ref: str,
    result_fingerprint: str,
    retrieval_backend: str,
    retrieval_mode: str,
    citation_status: dict[str, object],
    retrieval_citation_bundle: dict[str, object],
    retrieval_doc_bundle: dict[str, object],
    retrieval_excerpt_bundle: dict[str, object],
    retrieval_summary: dict[str, object],
    doc_hits: list[dict[str, object]],
    excerpt_hits: list[dict[str, object]],
    retrieval_diagnostics: dict[str, object],
    retrieval_manifest: dict[str, object],
    retrieval_evidence: dict[str, object],
    retrieval_provenance: dict[str, object],
    retrieval_basket_promotion_bundle: dict[str, object],
    retrieval_source_bundle: dict[str, object] | _LiveSourceBackingV1,
    source_bundle_fingerprint: str | None = None,
    basket_promotion_items: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    policy = copy.deepcopy(policy)
    diagnostics = copy.deepcopy(retrieval_diagnostics)
    manifest = copy.deepcopy(retrieval_manifest)
    evidence = copy.deepcopy(retrieval_evidence)
    provenance = copy.deepcopy(retrieval_provenance)
    basket_promotion_bundle = copy.deepcopy(retrieval_basket_promotion_bundle)
    summary = copy.deepcopy(retrieval_summary)
    source: dict[str, object] | _VerifiedLiveSource
    if isinstance(retrieval_source_bundle, _LiveSourceBackingV1):
        source = retrieval_source_bundle.verify(
            audit_ref=audit_ref,
            result_fingerprint=result_fingerprint,
            diagnostics=retrieval_diagnostics,
        )
        source_bundle_fingerprint = source.fingerprint
        source_claim = source.run_claim
    else:
        source = copy.deepcopy(retrieval_source_bundle)
        source_claim = source.get
    basket_promotion_items = _normalize_list_like(basket_promotion_items)
    for item in basket_promotion_items:
        if isinstance(item, dict) and _canonical_basket_item_id_for_promotion_item(item) is not None:
            item["item_type"] = "excerpt"
    for promotion_list_key in ("promotion_items", "basket_promotion_items"):
        if _normalize_list_like(basket_promotion_bundle.get(promotion_list_key)):
            promotion_items = _normalize_list_like(basket_promotion_bundle.get(promotion_list_key))
            for item in promotion_items:
                if isinstance(item, dict) and _canonical_basket_item_id_for_promotion_item(item) is not None:
                    item["item_type"] = "excerpt"
            basket_promotion_bundle[promotion_list_key] = promotion_items
    basket_promotion_rejection_items = _normalize_list_like(
        basket_promotion_bundle.get("basket_promotion_rejection_items")
    )
    basket_promotion_rejection_reasons = _stable_text_values([
        item.get("basket_promotion_rejection_reason")
        for item in basket_promotion_rejection_items
        if isinstance(item, dict)
    ])
    basket_promotion_rejection_reason_counts = _basket_promotion_rejection_reason_counts(
        basket_promotion_rejection_items
    )
    basket_promotion_bundle["basket_promotion_rejection_reason_counts"] = (
        basket_promotion_rejection_reason_counts
    )
    basket_promotion_count = _basket_promotion_count_from_items(basket_promotion_items)
    basket_promotion_ready = _basket_promotion_ready_from_count(basket_promotion_count)
    basket_item_ids = _basket_item_ids_from_items(basket_promotion_items)
    basket_item_fingerprints = _basket_item_fingerprints_from_items(basket_promotion_items)
    basket_promotion_links = _basket_promotion_links_from_items(basket_promotion_items)
    fts_match_query_fingerprint = _first_text_value(
        diagnostics.get("fts_match_query_fingerprint"),
        manifest.get("fts_match_query_fingerprint"),
        evidence.get("fts_match_query_fingerprint"),
        summary.get("fts_match_query_fingerprint"),
        source_claim("fts_match_query_fingerprint"),
    )
    query_fingerprint = _first_text_value(
        diagnostics.get("query_fingerprint"),
        manifest.get("query_fingerprint"),
        summary.get("query_fingerprint"),
        source_claim("query_fingerprint"),
    )
    basket_promotion_provenance = _basket_promotion_provenance_snapshot(
        basket_promotion_bundle=basket_promotion_bundle,
        basket_promotion_items=basket_promotion_items,
        basket_promotion_rejection_items=basket_promotion_rejection_items,
        basket_promotion_count=basket_promotion_count,
        basket_promotion_ready=basket_promotion_ready,
        basket_item_ids=basket_item_ids,
        basket_item_fingerprints=basket_item_fingerprints,
        source_bundle_fingerprint=source_bundle_fingerprint,
        result_fingerprint=result_fingerprint,
        query_fingerprint=query_fingerprint,
        retrieval_backend=retrieval_backend,
        retrieval_mode=retrieval_mode,
        retrieval_evidence_fingerprint=evidence.get("retrieval_evidence_fingerprint"),
        fts_match_query_fingerprint=fts_match_query_fingerprint,
    )
    return {
        "query": copy.deepcopy(query),
        "policy": policy,
        "retrieval_policy": copy.deepcopy(policy),
        "audit_ref": audit_ref,
        "result_fingerprint": result_fingerprint,
        "fts_match_query_fingerprint": fts_match_query_fingerprint,
        "retrieval_backend": retrieval_backend,
        "retrieval_mode": retrieval_mode,
        "citation_status": _normalize_citation_status_snapshot(citation_status),
        "retrieval_citation_bundle": copy.deepcopy(retrieval_citation_bundle),
        "retrieval_doc_bundle": copy.deepcopy(retrieval_doc_bundle),
        "retrieval_excerpt_bundle": copy.deepcopy(retrieval_excerpt_bundle),
        "retrieval_summary": summary,
        "doc_hits": [copy.deepcopy(doc_hit) for doc_hit in doc_hits],
        "excerpt_hits": [copy.deepcopy(hit) for hit in excerpt_hits],
        "retrieval_diagnostics": diagnostics,
        "retrieval_manifest": manifest,
        "retrieval_evidence": evidence,
        "retrieval_provenance": provenance,
        "retrieval_basket_promotion_bundle": basket_promotion_bundle,
        "source_bundle_fingerprint": source_bundle_fingerprint,
        "retrieval_source_bundle": (
            source.detailed() if isinstance(source, _VerifiedLiveSource) else source
        ),
        "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
        "basket_promotion_provenance": basket_promotion_provenance,
        "basket_promotion_items": basket_promotion_items,
        "basket_promotion_rejection_items": basket_promotion_rejection_items,
        "basket_promotion_rejection_count": len(basket_promotion_rejection_items),
        "basket_promotion_rejection_reasons": basket_promotion_rejection_reasons,
        "basket_promotion_rejection_reason_counts": basket_promotion_rejection_reason_counts,
        "basket_promotion_count": basket_promotion_count,
        "basket_promotion_ready": basket_promotion_ready,
        "basket_item_ids": basket_item_ids,
        "basket_item_fingerprints": basket_item_fingerprints,
        "basket_promotion_links": basket_promotion_links,
    }

