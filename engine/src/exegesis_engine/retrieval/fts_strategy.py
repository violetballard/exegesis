"""
FTS Retrieval Strategy implementation for the M5A trust-substrate.

The strategy runs keyword (SQLite FTS) retrieval for one ``RetrievalQuery``
over a tuple of candidate document ids.  The query is validated when it is
built (``RetrievalQuery`` and ``RetrievalConstraints``); this module checks the
candidate ids, derives the query the runner receives, and keeps the result of
the last search so an identical repeat can be answered without the runner.

"""

from __future__ import annotations

import copy
import dataclasses
import logging
import time
from collections.abc import Iterable
from typing import Any, Callable

from exegesis_engine.retrieval.fingerprints import QUERY_TERM_PATTERN as _QUERY_TERM_PATTERN
from exegesis_engine.retrieval.interface import StrategyRun
from exegesis_engine.retrieval.models import (
    RetrievalConstraints,
    RetrievalDocHit,
    RetrievalHit,
    RetrievalQuery,
    _require_document_label,
)

logger = logging.getLogger(__name__)


def _snapshot_hits(hits: Iterable[Any]) -> list[Any] | None:
    """Return an isolated hit snapshot, or ``None`` when one is not possible.

    The retrieval protocol deliberately permits arbitrary hit values.  Cache
    isolation is therefore optional for values that cannot be deep-copied;
    they remain valid runner results but must not enter the cache.
    """
    try:
        originals = list(hits)
        snapshot = list(copy.deepcopy(originals))
        # The retrieval protocol permits arbitrary values, but deterministic cache
        # evidence must be limited to a recursively safe built-in shape.  This is
        # deliberately stricter than looking for identity preservation after
        # deepcopy: extension containers can hide a nested object whose custom
        # ``__deepcopy__`` returns itself.  Those values remain valid runner
        # results, but bypass the cache.
        if not all(_is_cache_safe_hit(value) for value in (*originals, *snapshot)):
            return None
    except Exception:
        return None
    return snapshot


_CACHE_SAFE_SHARED_TYPES = (
    type(None),
    bool,
    int,
    float,
    complex,
    str,
    bytes,
)

# The engine's hit records.  They are frozen dataclasses that carry mutable
# provenance/span mappings which downstream ranking enriches, so they are
# cache-safe only when every field is; ``_snapshot_hits`` still deep-copies both
# the cached and the returned values so callers cannot mutate cache state.
_CACHE_SAFE_HIT_RECORDS = (RetrievalHit, RetrievalDocHit)


def _is_cache_safe_hit(value: Any, seen: set[int] | None = None) -> bool:
    """Whether ``value`` is a cacheable, recursively built-in hit shape."""
    try:
        if type(value) in _CACHE_SAFE_SHARED_TYPES:
            return True
        seen = set() if seen is None else seen
        value_id = id(value)
        if value_id in seen:
            return True
        seen.add(value_id)
        if type(value) in _CACHE_SAFE_HIT_RECORDS:
            return all(
                _is_cache_safe_hit(getattr(value, field.name), seen)
                for field in dataclasses.fields(value)
            )
        if type(value) not in (dict, list, set, tuple, frozenset):
            return False

        if type(value) is dict:
            return all(
                _is_cache_safe_hit(key, seen) and _is_cache_safe_hit(item, seen)
                for key, item in value.items()
            )
        return all(_is_cache_safe_hit(item, seen) for item in value)
    except Exception:
        return False


def _has_searchable_term(value: str) -> bool:
    """True when ``value`` holds at least one word of the keyword tokenizer."""
    return _QUERY_TERM_PATTERN.search(value) is not None


def _strip_filter_quotes(value: str) -> str:
    """Trim whitespace, then surrounding quote characters, then whitespace."""
    return value.strip().strip("'\"").strip()


def _doc_type_filters(doc_types: tuple[str, ...]) -> tuple[str, ...]:
    """Return the document-type filters the keyword runner applies.

    Each filter loses surrounding quotes and a filter holding commas names one
    type per comma-separated part; empty and repeated filters are dropped and
    first-seen order is kept.  The query's own ``doc_types`` are recorded as
    given, so this applies only to the runner's copy of the query.
    """
    filters: list[str] = []
    for doc_type in doc_types:
        text = _strip_filter_quotes(doc_type)
        parts = [_strip_filter_quotes(part) for part in text.split(",")] if "," in text else [text]
        for part in parts:
            if part and part not in filters:
                filters.append(part)
    return tuple(filters)


def _runner_query(query: RetrievalQuery, doc_type_filters: tuple[str, ...]) -> RetrievalQuery:
    """Return the query the runner receives: ``query`` with its type filters split.

    Rebuilding the constraints validates every field again with the messages
    ``RetrievalConstraints`` uses, so a split that yields too many filters is
    refused there.
    """
    constraints = dataclasses.replace(query.constraints, doc_types=doc_type_filters)
    return dataclasses.replace(query, constraints=constraints)


def _require_query(query: Any) -> RetrievalQuery:
    if not isinstance(query, RetrievalQuery):
        raise TypeError("query must be a RetrievalQuery")
    if not isinstance(query.constraints, RetrievalConstraints):
        raise TypeError("query constraints must be RetrievalConstraints")
    return query


class FTSStrategy:
    id = "fts"

    def __init__(self, runner: Callable[[RetrievalQuery, tuple[str, ...]], list[Any]], *, now_fn=None) -> None:
        """Initialize the FTS retrieval strategy.

        Args:
            runner: The query executor callable.
            now_fn: Optional function returning the current time in nanoseconds.

        Note: FTSStrategy forms the core FTS retrieval strategy that returns
        structured literal search hits with auditable provenance.
        """
        if not callable(runner):
            raise TypeError("runner must be callable")
        self._runner = runner
        self._now_fn = now_fn or time.perf_counter_ns
        # The last search: its cache key, its candidate ids and a snapshot of
        # its hits, or ``None`` when nothing is cached.
        self._cached: tuple[tuple[RetrievalQuery, tuple[str, ...]], tuple[str, ...], tuple[Any, ...]] | None = None

    def __repr__(self) -> str:
        runner_name = getattr(self._runner, "__name__", repr(self._runner))
        return f"FTSStrategy(runner={runner_name})"

    def supports(self, query: Any) -> bool:
        """Return True for a ``RetrievalQuery`` whose text holds a searchable term."""
        if not isinstance(query, RetrievalQuery):
            logger.debug("FTSStrategy: unsupported query type")
            return False
        supported = _has_searchable_term(query.query_text)
        if not supported:
            logger.debug("FTSStrategy: query string contains no word characters")
        return supported

    def clear_cache(self) -> None:
        """Forget the last search's hits."""
        if self._cached is not None:
            self._cached = None
            logger.debug("FTSStrategy: clear_cache called, cleared materialized query cache")
        else:
            logger.debug("FTSStrategy: clear_cache called (noop)")

    def retrieve(self, query: RetrievalQuery, *, candidate_doc_ids: tuple[str, ...]) -> StrategyRun:
        """Execute the underlying ``runner`` against the current FTS index."""
        query = _require_query(query)
        if not self.supports(query):
            logger.debug("FTSStrategy: retrieve bypassed due to unsupported query")
            return StrategyRun(strategy_id=self.id, hits=[], elapsed_ms=0, cache_used=False)

        if candidate_doc_ids is None:
            raise TypeError("candidate_doc_ids cannot be None")
        if isinstance(candidate_doc_ids, str):
            raise TypeError("candidate_doc_ids cannot be a string")
        try:
            candidate_doc_ids_tuple = tuple(candidate_doc_ids)
        except TypeError:
            raise TypeError("candidate_doc_ids must be iterable")

        candidate_docs = tuple(dict.fromkeys(_require_document_label(doc_id) for doc_id in candidate_doc_ids_tuple))
        if len(candidate_docs) != len(candidate_doc_ids_tuple):
            logger.debug(
                "FTSStrategy: candidate doc IDs deduplicated from %d to %d",
                len(candidate_doc_ids_tuple),
                len(candidate_docs),
            )

        doc_type_filters = _doc_type_filters(query.constraints.doc_types)
        runner_query = _runner_query(query, doc_type_filters)
        # The runner's query is canonical (its type filters are sorted), so the
        # filters' first-seen order joins the key: two queries share cached hits
        # only when the runner would receive the same filters in the same order.
        cache_key = (runner_query, doc_type_filters)

        cached = self._cached
        if cached is not None and cached[0] == cache_key and cached[1] == candidate_docs:
            # Never hand the cache's list back to callers.  Retrieval results are
            # commonly enriched with ranking/provenance data downstream; a caller
            # clearing or appending to its result must not corrupt the next FTS
            # lookup for the same deterministic query.  A previously cacheable
            # object may still reject a later deepcopy, so treat that as a cache
            # miss instead of failing retrieval.
            cached_result = _snapshot_hits(cached[2])
            if cached_result is not None:
                logger.info("FTSStrategy: retrieved %d hits from cache", len(cached[2]))
                return StrategyRun(
                    strategy_id=self.id,
                    hits=cached_result,
                    elapsed_ms=0,
                    cache_used=True,
                )
            self.clear_cache()
            logger.debug("FTSStrategy: invalidated cache with no longer copyable hits")

        logger.debug("FTSStrategy: executing search with %d candidate doc IDs", len(candidate_docs))
        started = int(self._now_fn())
        try:
            hits_raw = self._runner(runner_query, candidate_docs)
            if not isinstance(hits_raw, (list, tuple)):
                try:
                    hits = list(hits_raw)
                except TypeError:
                    raise TypeError("FTS runner must return a sequence or iterable of hits")
            else:
                hits = list(hits_raw)
            # Snapshot cached hits so downstream ranking/provenance enrichment
            # cannot mutate evidence returned by the next FTS-only fallback or
            # hybrid merge run.  The runner contract permits arbitrary values,
            # so uncopyable hits remain valid results but opt out of caching.
            cached_hits = _snapshot_hits(hits)
            result_hits = _snapshot_hits(cached_hits) if cached_hits is not None else None
            if cached_hits is None or result_hits is None:
                self.clear_cache()
                logger.debug("FTSStrategy: skipping cache for uncopyable runner hits")
            else:
                self._cached = (cache_key, candidate_docs, tuple(cached_hits))
        except Exception as e:
            self.clear_cache()
            logger.error("FTSStrategy: runner failed (%s)", type(e).__name__)
            raise
        elapsed_ns = max(0, int(self._now_fn()) - started)
        elapsed_ms = elapsed_ns // 1_000_000
        logger.info("FTSStrategy: retrieved %d hits in %d ms", len(hits), elapsed_ms)
        # Copyable results come from the isolated cache snapshot.  Arbitrary
        # uncopyable runner values are still valid under StrategyRun's Any
        # contract, but intentionally bypass caching rather than weakening
        # cache isolation for later FTS-only or hybrid retrievals.
        return StrategyRun(
            strategy_id=self.id,
            hits=result_hits if result_hits is not None else hits,
            elapsed_ms=elapsed_ms,
            cache_used=False,
        )


__all__ = ["FTSStrategy"]
