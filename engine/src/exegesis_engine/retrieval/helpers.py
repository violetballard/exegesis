"""Keyword-argument entry points over RetrievalService searches.

Each query entry point builds the canonical RetrievalQuery with
build_retrieval_query, runs one search (RetrievalService.retrieve_fts or
retrieve_auto) and returns the result or one of its views.  This module is
the only layer of these entry points: the service has the two searches and
the result has the views.  The entry points are generated from one table so
that a misspelled view name fails when this module is imported, not when the
entry point is first called.
"""

from __future__ import annotations

import operator
from collections.abc import Callable
from typing import Any, Protocol, TypeAlias, TypeVar, Union, cast

from exegesis_engine.retrieval.constants import (
    FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE,
    FTS_PROMOTION_RETRIEVAL_BACKENDS as _FTS_PROMOTION_RETRIEVAL_BACKENDS,
)
from exegesis_engine.retrieval.facade import build_retrieval_query
from exegesis_engine.retrieval.payload_rebuild import (
    _duplicate_fts_match_claim_rejection_reason,
    _promotion_offer_identity,
)
from exegesis_engine.retrieval.promotion import _FTS_RESULT_BASKET_PROMOTION_SOURCE
from exegesis_engine.retrieval.service import (
    RETRIEVAL_DEMO_PATH_STEPS,
    RetrievalConstraints,
    RetrievalDocHit,
    RetrievalHit,
    RetrievalQuery,
    RetrievalResult,
    RetrievalService,
    _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES,
    _basket_item_add_kwargs_from_promotion_item,
    _basket_item_add_kwargs_from_promotion_items,
)

RetrievalConstraintInput: TypeAlias = Union[dict[str, object], RetrievalConstraints, None]

_ResultT_co = TypeVar("_ResultT_co", covariant=True)


class _ServiceQueryCall(Protocol[_ResultT_co]):
    """Call signature shared by every generated query entry point."""

    def __call__(
        self,
        service: RetrievalService,
        *,
        query_text: str,
        scope: str,
        intent: str,
        constraints: RetrievalConstraintInput = None,
        confidentiality_profile: str = "confidential",
    ) -> _ResultT_co: ...


_SearchRun: TypeAlias = Callable[[RetrievalService, RetrievalQuery], RetrievalResult]
_ResultView: TypeAlias = Callable[[RetrievalResult], Any]


def _fts_run(service: RetrievalService, query: RetrievalQuery) -> RetrievalResult:
    """One keyword-only search; RetrievalService.retrieve_fts clears the query cache itself."""

    return service.retrieve_fts(query)


def _auto_run(service: RetrievalService, query: RetrievalQuery) -> RetrievalResult:
    """One retrieve_auto search."""

    return service.retrieve_auto(query)


def _uncached_auto_run(service: RetrievalService, query: RetrievalQuery) -> RetrievalResult:
    """One retrieve_auto search with the query cache cleared before and after it.

    The bundle and payload entry points of the auto path answer from a fresh
    search, so a view is never built from rows cached by an earlier query.
    """

    service.clear_cache()
    try:
        return service.retrieve_auto(query)
    finally:
        service.clear_cache()


def _result_view(method_name: str) -> _ResultView:
    """Return a view that calls ``result.<method_name>()``; a misspelled name fails at import."""

    if not callable(getattr(RetrievalResult, method_name, None)):
        raise AttributeError(f"RetrievalResult has no view method {method_name!r}")
    return operator.methodcaller(method_name)


def _result_identity(result: RetrievalResult) -> RetrievalResult:
    return result


def _add_kwargs_view(result: RetrievalResult) -> list[dict[str, object]]:
    return _basket_item_add_kwargs_from_promotion_items(result.basket_promotion_items())


def _service_query(
    name: str,
    doc: str,
    *,
    run: _SearchRun,
    view: _ResultView = _result_identity,
) -> _ServiceQueryCall[Any]:
    """Return an entry point that builds the query, runs one search and returns ``view(result)``."""

    def call(
        service: RetrievalService,
        *,
        query_text: str,
        scope: str,
        intent: str,
        constraints: RetrievalConstraintInput = None,
        confidentiality_profile: str = "confidential",
    ) -> Any:
        query = build_retrieval_query(
            query_text=query_text,
            scope=scope,
            intent=intent,
            constraints=constraints,
            confidentiality_profile=confidentiality_profile,
        )
        return view(run(service, query))

    call.__name__ = call.__qualname__ = name
    call.__doc__ = doc
    return call


_AUTO_PATH = "the auto path (hybrid when the vector index is current, FTS-only otherwise)"

retrieve_fts: _ServiceQueryCall[RetrievalResult] = _service_query(
    "retrieve_fts",
    "Return the RetrievalResult of a single FTS-only retrieval.",
    run=_fts_run,
)
retrieve_fts_payload: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_fts_payload",
    "Return the canonical downstream payload for FTS-first retrieval.",
    run=_fts_run,
    view=_result_view("as_downstream_payload"),
)
retrieve_fts_context_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_fts_context_bundle",
    "Return the canonical retrieval context bundle for a single FTS retrieval.",
    run=_fts_run,
    view=_result_view("retrieval_context_bundle"),
)
retrieve_fts_citation_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_fts_citation_bundle",
    "Return the canonical citation/provenance bundle for a single FTS retrieval.",
    run=_fts_run,
    view=_result_view("citation_bundle"),
)
retrieve_fts_source_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_fts_source_bundle",
    "Return the canonical source bundle for a single FTS retrieval.",
    run=_fts_run,
    view=_result_view("source_bundle"),
)
retrieve_fts_provenance_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_fts_provenance_bundle",
    "Return the canonical provenance bundle for a single FTS retrieval.",
    run=_fts_run,
    view=_result_view("retrieval_provenance_bundle"),
)
retrieve_fts_doc_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_fts_doc_bundle",
    "Return the canonical doc-focused bundle for a single FTS retrieval.",
    run=_fts_run,
    view=_result_view("retrieval_doc_bundle"),
)
retrieve_fts_excerpt_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_fts_excerpt_bundle",
    "Return the canonical excerpt-focused bundle for a single FTS retrieval.",
    run=_fts_run,
    view=_result_view("retrieval_excerpt_bundle"),
)
retrieve_fts_basket_promotion_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_fts_basket_promotion_bundle",
    "Return FTS evidence items ready for context-basket promotion.\n\n"
    "Retrieval, lifecycle filtering, provenance and promotion links all happen\n"
    "in RetrievalService.retrieve_fts and\n"
    "RetrievalResult.retrieval_basket_promotion_bundle, not here.",
    run=_fts_run,
    view=_result_view("retrieval_basket_promotion_bundle"),
)
retrieve_fts_basket_promotion_items: _ServiceQueryCall[list[dict[str, object]]] = _service_query(
    "retrieve_fts_basket_promotion_items",
    "Return canonical FTS promotion items ready for context-basket insertion.",
    run=_fts_run,
    view=_result_view("basket_promotion_items"),
)
retrieve_fts_basket_item_add_kwargs: _ServiceQueryCall[list[dict[str, object]]] = _service_query(
    "retrieve_fts_basket_item_add_kwargs",
    "Return validated add_basket_item kwargs for a single FTS retrieval.",
    run=_fts_run,
    view=_add_kwargs_view,
)
retrieve_auto: _ServiceQueryCall[RetrievalResult] = _service_query(
    "retrieve_auto",
    f"Return the RetrievalResult of {_AUTO_PATH}.",
    run=_auto_run,
)
retrieve_auto_payload: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_auto_payload",
    f"Return the canonical downstream payload for {_AUTO_PATH}.\n\n"
    "Engine callers that need deterministic provenance for drafting or export\n"
    "should use this helper instead of reassembling the result object by hand.",
    run=_uncached_auto_run,
    view=_result_view("as_downstream_payload"),
)
retrieve_auto_context_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_auto_context_bundle",
    f"Return the canonical retrieval context bundle for {_AUTO_PATH}.",
    run=_uncached_auto_run,
    view=_result_view("retrieval_context_bundle"),
)
retrieve_auto_citation_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_auto_citation_bundle",
    f"Return the canonical citation/provenance bundle for {_AUTO_PATH}.",
    run=_uncached_auto_run,
    view=_result_view("citation_bundle"),
)
retrieve_auto_source_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_auto_source_bundle",
    f"Return the canonical source bundle for {_AUTO_PATH}.",
    run=_uncached_auto_run,
    view=_result_view("source_bundle"),
)
retrieve_auto_provenance_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_auto_provenance_bundle",
    f"Return the canonical provenance bundle for {_AUTO_PATH}.",
    run=_uncached_auto_run,
    view=_result_view("retrieval_provenance_bundle"),
)
retrieve_auto_doc_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_auto_doc_bundle",
    f"Return the canonical doc-focused bundle for {_AUTO_PATH}.",
    run=_uncached_auto_run,
    view=_result_view("retrieval_doc_bundle"),
)
retrieve_auto_excerpt_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_auto_excerpt_bundle",
    f"Return the canonical excerpt-focused bundle for {_AUTO_PATH}.",
    run=_uncached_auto_run,
    view=_result_view("retrieval_excerpt_bundle"),
)
retrieve_auto_basket_promotion_bundle: _ServiceQueryCall[dict[str, object]] = _service_query(
    "retrieve_auto_basket_promotion_bundle",
    f"Return evidence items ready for context-basket promotion from {_AUTO_PATH}.",
    run=_uncached_auto_run,
    view=_result_view("retrieval_basket_promotion_bundle"),
)
retrieve_auto_basket_promotion_items: _ServiceQueryCall[list[dict[str, object]]] = _service_query(
    "retrieve_auto_basket_promotion_items",
    f"Return canonical promotion items for {_AUTO_PATH}.",
    run=_uncached_auto_run,
    view=_result_view("basket_promotion_items"),
)
retrieve_auto_basket_item_add_kwargs: _ServiceQueryCall[list[dict[str, object]]] = _service_query(
    "retrieve_auto_basket_item_add_kwargs",
    f"Return validated add_basket_item kwargs for {_AUTO_PATH}.",
    run=_uncached_auto_run,
    view=_add_kwargs_view,
)
retrieve_relevant_material: _ServiceQueryCall[RetrievalResult] = _service_query(
    "retrieve_relevant_material",
    "Execute the FTS-first retrieval demo-path step (step 1 of 2).\n\n"
    "This is retrieve_fts under the step name recorded in\n"
    "RETRIEVAL_DEMO_PATH_STEPS. The result carries deterministic FTS\n"
    "provenance ready for basket promotion via promote_context_to_basket.",
    run=_fts_run,
)


def retrieve_fts_excerpt(
    service: RetrievalService,
    *,
    excerpt_id: str,
) -> dict[str, object]:
    """Return an excerpt payload using the canonical FTS-only lookup path."""

    return service.retrieve_fts_excerpt(excerpt_id)


def fetch_fts_excerpt(
    service: RetrievalService,
    *,
    excerpt_id: str,
) -> dict[str, object]:
    """Look up one excerpt as retrieve_fts_excerpt does, recorded under this entry point's name."""

    return service.fetch_fts_excerpt(excerpt_id)


def fetch_excerpt(
    service: RetrievalService,
    *,
    excerpt_id: str,
) -> dict[str, object]:
    """Return an excerpt payload using the canonical FTS-only lookup path."""

    return service.fetch_excerpt(excerpt_id)


def promote_context_to_basket(result: RetrievalResult) -> list[dict[str, object]]:
    """Extract promotion-ready items from an FTS retrieval result (step 2 of 2).

    Only items with complete sparse FTS provenance are included; items that
    fail provenance checks are excluded with rejection reasons tracked on the
    result.
    """
    return result.basket_promotion_items()


def build_basket_item_add_kwargs(
    promotion_item: dict[str, object],
) -> dict[str, object]:
    """Convert one basket promotion item to keyword arguments for add_basket_item.

    Bridges the output of promote_context_to_basket to the call signature of
    ExegesisAppService.add_basket_item so engine-run callers do not need to
    know the internal field names.

    The returned dict carries four of the keyword arguments add_basket_item
    accepts: item_id, item_type, label, and payload (the revalidated canonical
    promotion item, for downstream provenance tracking). The caller supplies
    any confirmation or source arguments its entry point requires.
    """
    return _basket_item_add_kwargs_from_promotion_item(promotion_item)


def basket_item_add_kwargs_from_result(result: RetrievalResult) -> list[dict[str, object]]:
    """Return add_basket_item kwargs for every promotion-ready item in a retrieval result.

    Combines promote_context_to_basket and build_basket_item_add_kwargs so
    engine-run callers get a flat list of ready-to-use kwargs without an
    explicit loop.  Items that fail provenance checks are silently excluded,
    matching the behaviour of promote_context_to_basket.
    """
    return [build_basket_item_add_kwargs(item) for item in promote_context_to_basket(result)]


def retrieve_relevant_material_basket_item_add_kwargs(
    service: RetrievalService,
    *,
    query_text: str,
    scope: str,
    intent: str,
    constraints: RetrievalConstraintInput = None,
    confidentiality_profile: str = "confidential",
) -> list[dict[str, object]]:
    """Run the named FTS demo path and return validated add_basket_item kwargs."""

    result = retrieve_relevant_material(
        service,
        query_text=query_text,
        scope=scope,
        intent=intent,
        constraints=constraints,
        confidentiality_profile=confidentiality_profile,
    )
    return basket_item_add_kwargs_from_result(result)


def retrieve_relevant_material_context_bundle(
    service: RetrievalService,
    *,
    query_text: str,
    scope: str,
    intent: str,
    constraints: RetrievalConstraintInput = None,
    confidentiality_profile: str = "confidential",
) -> dict[str, object]:
    """Run the named FTS demo path and return its basket-ready context bundle."""

    return retrieve_relevant_material(
        service,
        query_text=query_text,
        scope=scope,
        intent=intent,
        constraints=constraints,
        confidentiality_profile=confidentiality_profile,
    ).retrieval_context_bundle()


def retrieve_relevant_material_basket_promotion_bundle(
    service: RetrievalService,
    *,
    query_text: str,
    scope: str,
    intent: str,
    constraints: RetrievalConstraintInput = None,
    confidentiality_profile: str = "confidential",
) -> dict[str, object]:
    """Run the named FTS demo path and return its context-basket promotion bundle."""

    return retrieve_relevant_material(
        service,
        query_text=query_text,
        scope=scope,
        intent=intent,
        constraints=constraints,
        confidentiality_profile=confidentiality_profile,
    ).retrieval_basket_promotion_bundle()


def retrieve_relevant_material_source_bundle(
    service: RetrievalService,
    *,
    query_text: str,
    scope: str,
    intent: str,
    constraints: RetrievalConstraintInput = None,
    confidentiality_profile: str = "confidential",
) -> dict[str, object]:
    """Run the named FTS demo path and return its deterministic source bundle."""

    return retrieve_relevant_material(
        service,
        query_text=query_text,
        scope=scope,
        intent=intent,
        constraints=constraints,
        confidentiality_profile=confidentiality_profile,
    ).source_bundle()


def _required_bundle_text(
    promotion_bundle: dict[str, object],
    field_name: str,
) -> str:
    value = promotion_bundle.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"promotion_bundle must carry a non-empty {field_name}")
    return value


def _bundle_item_values(
    promotion_items: list[dict[str, object]],
    field_name: str,
) -> list[object]:
    return [item.get(field_name) for item in promotion_items]


def _validate_demo_path_steps(value: object, *, surface: str) -> None:
    if value != list(RETRIEVAL_DEMO_PATH_STEPS):
        raise ValueError(f"promotion_bundle {surface} canonical_demo_path_steps is stale")


def _validate_promotion_bundle_snapshot(
    promotion_bundle: dict[str, object],
    promotion_items: list[dict[str, object]],
) -> None:
    if _required_bundle_text(promotion_bundle, "promotion_target") != "context_basket":
        raise ValueError("promotion_bundle must target context_basket")
    if _required_bundle_text(promotion_bundle, "basket_promotion_source") not in {
        _FTS_RESULT_BASKET_PROMOTION_SOURCE,
        FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE,
    }:
        raise ValueError("promotion_bundle must carry FTS basket_promotion_source")
    if _required_bundle_text(promotion_bundle, "retrieval_backend") not in _FTS_PROMOTION_RETRIEVAL_BACKENDS:
        raise ValueError("promotion_bundle must carry sqlite_fts retrieval_backend")
    if (
        _required_bundle_text(promotion_bundle, "retrieval_mode")
        not in _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES
    ):
        raise ValueError("promotion_bundle must carry fts_first retrieval_mode (or hybrid)")
    _validate_demo_path_steps(
        promotion_bundle.get("canonical_demo_path_steps"),
        surface="top-level",
    )
    promotion_count = promotion_bundle.get("basket_promotion_count")
    if promotion_count != len(promotion_items):
        raise ValueError("promotion_bundle basket_promotion_count is stale")
    promotion_ready = promotion_bundle.get("basket_promotion_ready")
    if promotion_ready is not (len(promotion_items) > 0):
        raise ValueError("promotion_bundle basket_promotion_ready is stale")
    for bundle_field, item_field in (
        ("basket_item_ids", "basket_item_id"),
        ("basket_item_fingerprints", "basket_item_fingerprint"),
        ("basket_promotion_item_fingerprints", "promotion_item_fingerprint"),
    ):
        bundle_values = promotion_bundle.get(bundle_field)
        if bundle_values is not None and bundle_values != _bundle_item_values(promotion_items, item_field):
            raise ValueError(f"promotion_bundle {bundle_field} is stale")
    for item in promotion_items:
        _validate_demo_path_steps(
            item.get("canonical_demo_path_steps"),
            surface="item",
        )


def basket_item_add_kwargs_from_promotion_bundle(
    promotion_bundle: dict[str, object],
) -> list[dict[str, object]]:
    """Return add_basket_item kwargs from a structured FTS promotion bundle.

    This lets engine-run callers continue from retrieve_fts_basket_promotion_bundle
    without holding the RetrievalResult object.  The helper derives kwargs from
    basket_promotion_items after validating their FTS provenance. Any cached
    kwargs and any duplicate offer text must agree with the validated items.
    Duplicate match claims must also agree for the same offer in the current run.
    An excerpt lookup bundle's supplied lookup fingerprint must agree with
    its single validated offer. A supplied general promotion fingerprint
    vector must agree with the complete ordered general promotion list.
    """
    promotion_items = promotion_bundle.get("basket_promotion_items")
    if not isinstance(promotion_items, list):
        raise ValueError("promotion_bundle must carry basket_promotion_items")
    if not all(isinstance(item, dict) for item in promotion_items):
        raise ValueError("promotion_bundle basket_promotion_items must be dictionaries")
    typed_promotion_items = cast(list[dict[str, object]], promotion_items)
    _validate_promotion_bundle_snapshot(promotion_bundle, typed_promotion_items)
    add_kwargs = _basket_item_add_kwargs_from_promotion_items(typed_promotion_items)
    cached_add_kwargs = promotion_bundle.get("basket_item_add_kwargs")
    if cached_add_kwargs is not None and cached_add_kwargs != add_kwargs:
        raise ValueError("promotion_bundle basket_item_add_kwargs is stale")
    duplicate_items = promotion_bundle.get("promotion_items")
    match_reason = None
    if isinstance(duplicate_items, list):
        items_by_id = {item["basket_item_id"]: item for item in typed_promotion_items}
        source = promotion_bundle["basket_promotion_source"]
        run = promotion_bundle.get("result_fingerprint") if source == _FTS_RESULT_BASKET_PROMOTION_SOURCE else None
        for item in duplicate_items:
            if not isinstance(item, dict):
                continue
            item_id = item.get("basket_item_id")
            if not isinstance(item_id, str) or item_id not in items_by_id:
                continue
            canonical = items_by_id[item_id]
            if any(item.get(key) not in (None, canonical["excerpt_text"]) for key in ("excerpt_text", "snippet")):
                raise ValueError("promotion_bundle promotion_items has conflicting excerpt text")
            if match_reason is None and run is not None and item.get("result_fingerprint") == run:
                identity = _promotion_offer_identity(item)
                if identity is not None and identity == _promotion_offer_identity(canonical):
                    match_reason = _duplicate_fts_match_claim_rejection_reason(item, canonical)
    lookup_fingerprint = promotion_bundle.get("excerpt_lookup_fingerprint")
    if (
        promotion_bundle["basket_promotion_source"] == FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE
        and len(typed_promotion_items) == 1
        and lookup_fingerprint is not None
        and lookup_fingerprint != typed_promotion_items[0]["excerpt_lookup_fingerprint"]
    ):
        raise ValueError("promotion_bundle excerpt_lookup_fingerprint is stale")
    promotion_fingerprints = promotion_bundle.get("promotion_item_fingerprints")
    if promotion_fingerprints is not None and isinstance(duplicate_items, list):
        observed = [
            item.get("promotion_item_fingerprint") if isinstance(item, dict) else None
            for item in duplicate_items
        ]
        if all(isinstance(value, str) and value.strip() for value in observed) and promotion_fingerprints != observed:
            raise ValueError("promotion_bundle promotion_item_fingerprints is stale")
    if match_reason is not None:
        raise ValueError(f"promotion_bundle promotion_items has conflicting match evidence ({match_reason})")
    return add_kwargs


__all__ = [
    "RETRIEVAL_DEMO_PATH_STEPS",
    "RetrievalConstraints",
    "RetrievalDocHit",
    "RetrievalHit",
    "RetrievalQuery",
    "RetrievalResult",
    "RetrievalService",
    "build_retrieval_query",
    "retrieve_fts",
    "retrieve_fts_payload",
    "retrieve_fts_context_bundle",
    "retrieve_fts_source_bundle",
    "retrieve_fts_provenance_bundle",
    "retrieve_fts_doc_bundle",
    "retrieve_fts_excerpt_bundle",
    "retrieve_fts_basket_promotion_bundle",
    "retrieve_fts_basket_promotion_items",
    "retrieve_fts_basket_item_add_kwargs",
    "retrieve_fts_excerpt",
    "fetch_fts_excerpt",
    "fetch_excerpt",
    "retrieve_fts_citation_bundle",
    "retrieve_auto",
    "retrieve_auto_context_bundle",
    "retrieve_auto_citation_bundle",
    "retrieve_auto_source_bundle",
    "retrieve_auto_provenance_bundle",
    "retrieve_auto_doc_bundle",
    "retrieve_auto_excerpt_bundle",
    "retrieve_auto_basket_promotion_bundle",
    "retrieve_auto_basket_promotion_items",
    "retrieve_auto_basket_item_add_kwargs",
    "retrieve_auto_payload",
    "retrieve_relevant_material",
    "promote_context_to_basket",
    "build_basket_item_add_kwargs",
    "basket_item_add_kwargs_from_result",
    "retrieve_relevant_material_basket_item_add_kwargs",
    "retrieve_relevant_material_context_bundle",
    "retrieve_relevant_material_basket_promotion_bundle",
    "retrieve_relevant_material_source_bundle",
    "basket_item_add_kwargs_from_promotion_bundle",
]
